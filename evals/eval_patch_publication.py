"""Patch publication safety: SHA races, gate failures and crash-safe claims."""

import asyncio
import base64
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import backend.github.publication as publication
import storage.db as database
from backend.runtime.config import settings
from storage.models import Base, DebateSession, GithubWebhookDelivery, PatchPublication

OLD = "a" * 40
NEW = "b" * 40
BASE = "d" * 40


@pytest.fixture
def proposed(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'patch.db'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(database, "_engine", engine)
    monkeypatch.setattr(database, "_SessionFactory", sessionmaker(bind=engine, expire_on_commit=False))
    monkeypatch.setattr(publication, "settings", replace(settings, USE_CONTAINERIZED_GATE=True))
    monkeypatch.setattr(publication, "github_headers", lambda *a: {"Authorization": "Bearer fake"})
    with database.get_session() as db:
        row = DebateSession(id="debate", repo_ref="owner/repo", target_file="a.py", ticket="fix", tenant_id="one",
                            status="completed", merged=True, reviewer_verdict="PASS", needs_human_review=False,
                            pr_repo="owner/repo", pr_number=1, pr_branch="feature", commit_sha=OLD,
                            github_installation_id=42)
        row.final_gate = {"passed": True, "checks": []}
        db.add(row)
        db.add(GithubWebhookDelivery(payload_digest="digest", debate_id="debate", apply_patch_allowed=True,
                                     patch_base_sha=BASE))
    publication.store_proposal("debate", {"a.py": base64.b64encode(b"fixed\n").decode()})
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "a.py").write_bytes(b"fixed\n")
    monkeypatch.setattr(publication, "materialize_github_repo", lambda *a: checkout)
    monkeypatch.setattr(publication, "sandbox_copy", lambda *a: checkout)
    monkeypatch.setattr(publication, "cleanup_materialized_repo", lambda *a: None)
    monkeypatch.setattr(publication, "run_full_gate", lambda *a: {"passed": True, "checks": []})
    yield checkout
    engine.dispose()


def mock_github(monkeypatch, *, head=OLD, base=BASE, error=False, changed_policy=False):
    requests = []

    def respond(request):
        requests.append(request)
        if request.method == "GET":
            if request.url.path.endswith("/contents/janus.yaml"):
                return httpx.Response(200, json={"sha": "changed" if changed_policy and request.url.params["ref"] == OLD else "trusted"})
            return httpx.Response(200, json={"state": "open", "draft": False,
                "head": {"sha": head, "ref": "feature", "repo": {"full_name": "owner/repo"}},
                "base": {"repo": {"full_name": "owner/repo"}, "sha": base, "ref": "main"}})
        commit_input = json.loads(request.content)["variables"]["input"]
        assert commit_input["branch"] == {"repositoryNameWithOwner": "owner/repo", "branchName": "feature"}
        assert commit_input["expectedHeadOid"] == OLD
        if error:
            return httpx.Response(200, json={"errors": [{"message": "head moved"}]})
        return httpx.Response(200, json={"data": {"createCommitOnBranch": {"commit": {"oid": NEW}}}})

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(publication.httpx, "Client", lambda **kwargs: client)
    return requests


def test_publish_exact_sha_gate_and_never_publish_twice(proposed, monkeypatch):
    requests = mock_github(monkeypatch)
    assert publication.publish_and_validate("debate") == NEW
    assert publication.publication_summary("debate")["status"] == "validated"
    assert publication.publish_and_validate("debate") is None
    assert len(requests) == 4
    with database.get_session() as db:
        assert db.get(DebateSession, "debate").commit_sha == OLD


@pytest.mark.parametrize("head,error", [("c" * 40, False), (OLD, True)])
def test_racing_head_blocks_publication(proposed, monkeypatch, head, error):
    requests = mock_github(monkeypatch, head=head, error=error)
    assert publication.publish_and_validate("debate") is None
    assert publication.publication_summary("debate")["status"] == ("unknown" if error else "blocked")
    assert len(requests) == (4 if error else 1)


def test_untrusted_validation_policy_cannot_publish(proposed, monkeypatch):
    requests = mock_github(monkeypatch, changed_policy=True)
    assert publication.publish_and_validate("debate") is None
    assert publication.publication_summary("debate")["status"] == "blocked"
    assert all(request.method == "GET" for request in requests)


def test_gate_failure_leaves_patch_unmerged(proposed, monkeypatch):
    mock_github(monkeypatch)
    monkeypatch.setattr(publication, "run_full_gate", lambda *a: {"passed": False, "checks": []})
    assert publication.publish_and_validate("debate") is None
    summary = publication.publication_summary("debate")
    assert summary["published_sha"] == NEW
    assert summary["status"] == "validation_failed"


def test_no_base_opt_in_or_inconclusive_never_calls_github(proposed, monkeypatch):
    def network_forbidden(**kwargs):
        pytest.fail("unexpected network call")
    monkeypatch.setattr(publication.httpx, "Client", network_forbidden)
    with database.get_session() as db:
        db.query(GithubWebhookDelivery).update({"apply_patch_allowed": False})
    assert publication.publish_and_validate("debate") is None
    with database.get_session() as db:
        db.query(GithubWebhookDelivery).update({"apply_patch_allowed": True})
        db.get(DebateSession, "debate").needs_human_review = True
    assert publication.publish_and_validate("debate") is None


def test_gate_cannot_mutate_proposed_bytes(proposed, monkeypatch):
    mock_github(monkeypatch)

    def tamper(*args):
        (proposed / "a.py").write_bytes(b"changed by tests")
        return {"passed": True, "checks": []}

    monkeypatch.setattr(publication, "run_full_gate", tamper)
    assert publication.publish_and_validate("debate") is None


def test_skipped_counterexample_blocks_the_published_commit(proposed, monkeypatch):
    mock_github(monkeypatch)
    name = "tests/test_regression.py"
    test_file = proposed / name
    test_file.parent.mkdir()
    test_file.write_bytes(b"test evidence")
    with database.get_session() as db:
        row = db.get(PatchPublication, "debate")
        row.files_json = json.dumps({**json.loads(row.files_json), name: "dGVzdCBldmlkZW5jZQ=="})
    monkeypatch.setattr(publication, "run_candidate_test", lambda *a, **k: {
        "passed": True, "executed": False, "detail": "1 skipped",
    })
    assert publication.publish_and_validate("debate") is None
    assert publication.publication_summary("debate")["status"] == "validation_failed"


def test_published_gate_requires_container_with_readonly_checkout(tmp_path, monkeypatch):
    from backend.sandbox import commands

    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return commands.subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(commands.subprocess, "run", run)
    with commands.immutable_workspace():
        monkeypatch.setattr(commands, "settings", replace(settings, USE_CONTAINERIZED_GATE=False))
        assert commands._run(["pytest"], tmp_path)[0] != 0
        assert calls == []
        monkeypatch.setattr(commands, "settings", replace(settings, USE_CONTAINERIZED_GATE=True))
        assert commands._run(["pytest"], tmp_path)[0] == 0
    docker = calls[-1]
    assert docker[docker.index("--mount") + 1].endswith(",readonly")


def test_capture_excludes_unrelated_changes_and_existing_tests(tmp_path):
    original, candidate = tmp_path / "original", tmp_path / "candidate"
    for root in (original, candidate):
        (root / "tests").mkdir(parents=True)
        (root / "a.py").write_text("original")
        (root / "tests/test_existing.py").write_text("old")
    (candidate / "a.py").write_text("fixed")
    (candidate / "tests/test_existing.py").write_text("tampered")
    (candidate / "tests/test_new.py").write_text("assert True")
    (candidate / "janus.yaml").write_text("auto_merge: true")
    (candidate / "tests/test_unconfirmed.py").write_text("assert True")
    assert set(publication.capture_proposal(original, candidate, "a.py", {"test_new.py"})) == {"a.py", "tests/test_new.py"}


@pytest.mark.parametrize("validated", [True, False])
def test_worker_only_merges_the_validated_published_sha(proposed, monkeypatch, validated):
    import backend.github.auto_merge as auto_merge
    import backend.github.materializer as materializer
    import backend.notifications.service as notifications
    import backend.review.orchestrator as orchestrator
    import backend.worker.service as worker
    from backend.review.orchestrator.models import DebateResult, RoundLog
    from backend.worker import debates

    with database.get_session() as db:
        db.query(GithubWebhookDelivery).update({"auto_merge_allowed": True})
    monkeypatch.setattr(debates, "settings", replace(settings, USE_CONTAINERIZED_GATE=True))
    monkeypatch.setattr(materializer, "materialize_github_repo", lambda *a, **k: proposed)
    monkeypatch.setattr(materializer, "cleanup_materialized_repo", lambda *a: None)
    result = DebateResult(merged=True, reviewer_verdict="PASS", proposed_files={"a.py": "Zml4ZWQK"},
                          rounds=[RoundLog(0, "", "issue", {}), RoundLog(1, "fixed", "pass", {})],
                          final_gate={"passed": True, "checks": []})

    async def debate(**kwargs):
        return result

    monkeypatch.setattr(orchestrator, "run_debate", debate)
    monkeypatch.setattr(publication, "publish_and_validate", lambda *_: NEW if validated else None)
    monkeypatch.setattr(publication, "publication_summary", lambda *_: {
        "status": "validated" if validated else "validation_failed", "published_sha": NEW,
        "gate": {"passed": validated, "checks": []},
    })
    merges, reports = [], []
    monkeypatch.setattr(auto_merge, "execute_auto_merge", lambda **kwargs: merges.append(kwargs) or True)
    monkeypatch.setattr(notifications, "notify_debate_outcome", lambda **kwargs: reports.append(kwargs) or {"delivered": True})
    asyncio.run(worker.Worker()._run_debate("debate"))
    assert len(merges) == int(validated)
    if validated:
        assert merges[0]["commit_sha"] == NEW
    assert reports[0]["commit_sha"] == NEW
    assert reports[0]["merged"] is validated
    assert reports[0]["needs_human_review"] is False


@pytest.mark.parametrize("inconclusive", [False, True])
def test_worker_distinguishes_failed_gate_from_inconclusive_review(proposed, monkeypatch, inconclusive):
    import backend.github.materializer as materializer
    import backend.notifications.service as notifications
    import backend.review.orchestrator as orchestrator
    import backend.worker.service as worker
    from backend.review.orchestrator.models import DebateResult, RoundLog
    from backend.worker import debates

    verdict = "INCONCLUSIVE" if inconclusive else "PASS"
    gate = None if inconclusive else {"passed": False, "checks": [{"check": "tests", "passed": False}]}
    result = DebateResult(merged=False, reviewer_verdict=verdict, needs_human_review=inconclusive,
                          rounds=[RoundLog(0, "", "review", {}, reviewer_verdict=verdict)], final_gate=gate)
    with database.get_session() as db:
        db.get(DebateSession, "debate").merged = False
    monkeypatch.setattr(debates, "settings", replace(settings, USE_CONTAINERIZED_GATE=True))
    monkeypatch.setattr(materializer, "materialize_github_repo", lambda *a, **k: proposed)
    monkeypatch.setattr(materializer, "cleanup_materialized_repo", lambda *a: None)

    async def debate(**kwargs):
        return result

    monkeypatch.setattr(orchestrator, "run_debate", debate)
    reviews = []
    monkeypatch.setattr(notifications, "submit_github_pr_review", lambda *a, **k: reviews.append(k["event"]) or True)
    from backend.github import statuses

    monkeypatch.setattr(statuses, "post_commit_status", lambda **kwargs: True)
    asyncio.run(worker.Worker()._run_debate("debate"))
    assert reviews == (["COMMENT"] if inconclusive else ["REQUEST_CHANGES"])


def recovery_github(monkeypatch, *, lost_response=False, landed=True, unrelated=False, extra_file=False):
    observed = {"posts": 0, "head": OLD if lost_response or not landed else NEW}
    original_client = httpx.Client

    def respond(request):
        if request.method == "POST":
            observed["posts"] += 1
            if landed:
                observed["head"] = NEW
            raise httpx.ReadTimeout("response lost", request=request)
        if "/commits/" in request.url.path:
            files = [{"filename": "a.py", "status": "modified"}]
            if extra_file:
                files.append({"filename": "other.py", "status": "modified"})
            return httpx.Response(200, json={
                "sha": NEW,
                "parents": [{"sha": OLD}],
                "commit": {"message": "Manual edit" if unrelated else "[Janus] Apply validated fix (debate)\n"},
                "files": files,
            })
        if request.url.path.endswith("/contents/janus.yaml"):
            return httpx.Response(200, json={"sha": "trusted"})
        return httpx.Response(200, json={
            "state": "open",
            "head": {"sha": observed["head"], "ref": "feature", "repo": {"full_name": "owner/repo"}},
            "base": {"sha": BASE, "ref": "main", "repo": {"full_name": "owner/repo"}},
        })

    monkeypatch.setattr(
        publication.httpx, "Client", lambda **_: original_client(transport=httpx.MockTransport(respond)),
    )
    return observed


def test_lost_write_response_recovers_exact_sha_without_resending(proposed, monkeypatch):
    observed = recovery_github(monkeypatch, lost_response=True)
    assert publication.publish_and_validate("debate") is None
    assert publication.publication_summary("debate")["status"] == "unknown"
    assert publication.recover_next_publication() == "debate"
    assert publication.publication_summary("debate")["status"] == "validated"
    assert publication.publication_summary("debate")["published_sha"] == NEW
    assert publication.recover_next_publication() is None
    assert observed["posts"] == 1


@pytest.mark.parametrize("status,recorded_sha", [("publishing", None), ("published", NEW)])
def test_resumes_after_worker_crash(proposed, monkeypatch, status, recorded_sha):
    observed = recovery_github(monkeypatch)
    with database.get_session() as db:
        row = db.get(PatchPublication, "debate")
        row.status = status
        row.published_sha = recorded_sha
        row.recovery_at = 200
    monkeypatch.setattr(publication, "time", lambda: 199)
    assert publication.recover_next_publication() is None
    monkeypatch.setattr(publication, "time", lambda: 201)
    assert publication.recover_next_publication() == "debate"
    assert publication.publication_summary("debate")["status"] == "validated"
    assert observed["posts"] == 0


@pytest.mark.parametrize("unrelated,extra_file,wrong_bytes", [
    (True, False, False), (False, True, False), (False, False, True),
])
def test_recovery_never_approves_unrelated_or_altered_head(proposed, monkeypatch, unrelated, extra_file, wrong_bytes):
    observed = recovery_github(monkeypatch, lost_response=True, unrelated=unrelated, extra_file=extra_file)
    if wrong_bytes:
        (proposed / "a.py").write_bytes(b"unexpected")
    assert publication.publish_and_validate("debate") is None
    assert publication.recover_next_publication() == "debate"
    expected = "validation_failed" if wrong_bytes else "blocked"
    assert publication.publication_summary("debate")["status"] == expected
    assert observed["posts"] == 1


def test_missing_commit_exhausts_read_only_retries(proposed, monkeypatch):
    observed = recovery_github(monkeypatch, lost_response=True, landed=False)
    clock = [100]
    monkeypatch.setattr(publication, "time", lambda: clock[0])
    assert publication.publish_and_validate("debate") is None
    for _ in publication._RETRY_DELAYS:
        assert publication.recover_next_publication() is None
        assert publication.due_publication() is None
        clock[0] += 100
    assert publication.recover_next_publication() == "debate"
    assert publication.publication_summary("debate")["status"] == "blocked"
    assert observed["posts"] == 1


def test_only_one_worker_recovers_a_due_publication(proposed, monkeypatch):
    observed = recovery_github(monkeypatch, lost_response=True)
    assert publication.publish_and_validate("debate") is None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(publication.recover_next_publication, ["debate", "debate"]))

    assert outcomes.count("debate") == 1 and outcomes.count(None) == 1
    assert publication.publication_summary("debate")["status"] == "validated"
    assert observed["posts"] == 1
