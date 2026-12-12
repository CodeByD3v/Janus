"""Publish an opted-in proposal with a SHA compare-and-swap, then gate that commit.

A worker can recover a lost GitHub response using the exact parent, commit
message, changed paths, and bytes from the durable proposal.
"""

from __future__ import annotations

import base64
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from time import time
from typing import Any

import httpx
from sqlalchemy import or_, update
from sqlalchemy.orm import Session

from backend.accounts.tenants import account_enabled
from backend.github.credentials import github_headers
from backend.github.materializer import cleanup_materialized_repo, materialize_github_repo
from backend.runtime.config import settings
from backend.sandbox.commands import immutable_workspace
from backend.sandbox.counterexamples import run_candidate_test
from backend.sandbox.gate import run_full_gate
from backend.sandbox.path_safety import looks_like_path_traversal
from backend.sandbox.workspace import sandbox_copy
from storage.db import get_session
from storage.models import DebateSession, GithubWebhookDelivery, PatchPublication

_SHA = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")
_MAX_BYTES = 2 * 1024 * 1024
_MAX_FILES = 50
_MUTATION = """mutation Publish($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) { commit { oid } }
}"""


def _safe_file(root: Path, name: str) -> Path:
    if looks_like_path_traversal(name) or "\\" in name or any(
        part.startswith(".") or part in {"__pycache__", "node_modules"}
        for part in name.split("/")
    ):
        raise ValueError("Patch contains an unsupported path")
    path = root / name
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("Patch path escapes the repository")
    if any(parent.is_symlink() for parent in (path, *path.parents)):
        raise ValueError("Patch contains a symbolic link")
    if not path.is_file() or path.stat().st_size > _MAX_BYTES:
        raise ValueError("Patch file is missing or exceeds the size limit")
    return path


def capture_proposal(original: Path, candidate: Path, target: str, confirmed_tests: set[str]) -> dict[str, str]:
    """Only publish the target source and newly written counterexample tests.

    Existing test edits, deleted files, caches, configs and unrelated sources
    never become publishable through this boundary. The resulting commit is
    checked again in isolation because the sandbox may contain other changes.
    """
    names = [target]
    tests = candidate / "tests"
    if tests.is_symlink():
        raise ValueError("Tests directory cannot be a symbolic link")
    for filename in confirmed_tests:
        name = f"tests/{filename}"
        if not filename.endswith(".py") or (original / name).exists():
            raise ValueError("Publication requires newly written Python counterexamples")
        names.append(name)
    files: dict[str, str] = {}
    total = 0
    for name in sorted(set(names)):
        data = _safe_file(candidate, name).read_bytes()
        old = original / name
        if old.is_file() and _safe_file(original, name).read_bytes() == data:
            continue
        total += len(data)
        if total > _MAX_BYTES or len(files) >= _MAX_FILES:
            raise ValueError("Patch exceeds publication limits")
        files[name] = base64.b64encode(data).decode("ascii")
    return files if target in files else {}


def store_proposal(session_id: str, files: dict[str, str]) -> None:
    with get_session() as db:
        if db.get(PatchPublication, session_id) is not None:
            raise RuntimeError("A proposal already exists for this debate")
        db.add(PatchPublication(session_id=session_id, files_json=json.dumps(files)))


def publication_summary(session_id: str, *, db: Session | None = None) -> dict[str, Any] | None:
    if db is None:
        with get_session() as session:
            return publication_summary(session_id, db=session)
    row = db.get(PatchPublication, session_id)
    if row is None:
        return None
    return {
        "status": row.status, "published_sha": row.published_sha,
        "files": sorted(json.loads(row.files_json)),
        "gate": json.loads(row.gate_json) if row.gate_json else None,
        "error": row.error,
    }


_RECOVERABLE = ("publishing", "unknown", "published")
_RETRY_DELAYS = (5, 15, 45)
_LEASE_SECONDS = 30 * 60


@dataclass(frozen=True)
class _Publication:
    session_id: str
    repo: str
    number: int
    branch: str
    expected: str
    base: str
    installation: int
    tenant: str
    target: str
    files: dict[str, str]
    lease: int
    attempts: int
    published_sha: str | None

    @property
    def headline(self) -> str:
        return f"[Janus] Apply validated fix ({self.session_id})"


def _claim(session_id: str, *, recovery: bool) -> _Publication | None:
    now = int(time())
    columns = PatchPublication.__table__.c
    with get_session() as db:
        row = db.get(PatchPublication, session_id)
        if row is None or row.status not in (_RECOVERABLE if recovery else ("proposed",)):
            return None
        if recovery and row.recovery_at is not None and row.recovery_at > now:
            return None
        session = db.get(DebateSession, session_id)
        delivery = db.query(GithubWebhookDelivery).filter_by(debate_id=session_id).first()
        eligible = (
            session is not None and delivery is not None and delivery.apply_patch_allowed
            and session.merged is True and not session.needs_human_review and session.reviewer_verdict == "PASS"
            and session.final_gate and session.final_gate.get("passed") is True
            and session.pr_repo and session.pr_number and session.pr_branch
            and session.commit_sha and _SHA.fullmatch(session.commit_sha)
            and session.github_installation_id and session.tenant_id
            and delivery.patch_base_sha and _SHA.fullmatch(delivery.patch_base_sha)
        )
        claim = update(PatchPublication).where(
            columns.session_id == session_id, columns.status == row.status, columns.recovery_at == row.recovery_at,
        )
        if not eligible:
            if recovery:
                db.execute(claim.values(status="blocked", error="Publication is no longer eligible", recovery_at=None))
            return None
        assert session is not None and delivery is not None
        lease = now + _LEASE_SECONDS
        attempts = row.recovery_attempts + int(recovery)
        if db.execute(claim.values(
            status=row.status if recovery else "publishing", recovery_at=lease, recovery_attempts=attempts,
        )).rowcount != 1:
            return None

        assert session.pr_repo and session.pr_number and session.pr_branch and session.commit_sha
        assert session.github_installation_id and session.tenant_id and delivery.patch_base_sha
        return _Publication(session_id, session.pr_repo, session.pr_number, session.pr_branch,
                            session.commit_sha, delivery.patch_base_sha, session.github_installation_id,
                            session.tenant_id, session.target_file, json.loads(row.files_json),
                            lease, attempts, row.published_sha)


def _record(work: _Publication, **values: Any) -> bool:
    # A slow worker must not overwrite a decision made after another worker took its lease.
    with get_session() as db:
        columns = PatchPublication.__table__.c
        return db.execute(update(PatchPublication).where(
            columns.session_id == work.session_id, columns.recovery_at == work.lease,
        ).values(**values)).rowcount == 1


def _finish(work: _Publication, status: str, *, error: str | None = None, **values: Any) -> bool:
    return _record(work, status=status, error=error, recovery_at=None, **values)


def _defer(work: _Publication, *, error: str) -> bool:
    if work.attempts > len(_RETRY_DELAYS):
        return _finish(work, "blocked", error=error)
    delay = _RETRY_DELAYS[work.attempts - 1] if work.attempts else 0
    _record(work, status="published" if work.published_sha else "unknown",
            recovery_at=int(time()) + delay, error=error)
    return False


def _eligible_head(pr: dict, work: _Publication) -> str | None:
    head, base = pr.get("head") or {}, pr.get("base") or {}
    sha = head.get("sha")
    if (
        pr.get("state") != "open" or pr.get("draft") is True
        or head.get("ref") != work.branch or head.get("ref") == base.get("ref")
        or (head.get("repo") or {}).get("full_name") != work.repo
        or (base.get("repo") or {}).get("full_name") != work.repo or base.get("sha") != work.base
        or not isinstance(sha, str) or not _SHA.fullmatch(sha)
    ):
        return None
    return sha


def _matching_recovery_commit(
    client: httpx.Client, repo_url: str, sha: str, headers: dict[str, str], work: _Publication,
) -> bool:
    response = client.get(f"{repo_url}/commits/{sha}", headers=headers, params={"per_page": 100})
    response.raise_for_status()
    commit = response.json()
    files = commit.get("files") or []
    return (
        commit.get("sha") == sha
        and [parent.get("sha") for parent in commit.get("parents", [])] == [work.expected]
        and (commit.get("commit") or {}).get("message", "").rstrip("\n") == work.headline
        and "next" not in response.links
        and len(files) == len(work.files)
        and {file.get("filename") for file in files} == set(work.files)
        and all(file.get("status") in {"added", "modified"} for file in files)
    )


def _trusted_policy(client: httpx.Client, repo_url: str, headers: dict[str, str], work: _Publication) -> bool:
    blobs = []
    for revision in (work.base, work.expected):
        response = client.get(f"{repo_url}/contents/janus.yaml", headers=headers, params={"ref": revision})
        if response.status_code == 404:
            return False
        response.raise_for_status()
        blobs.append(response.json().get("sha"))
    return bool(blobs[0]) and blobs[0] == blobs[1]


def _validate_commit(work: _Publication, sha: str) -> tuple[str | None, bool]:
    if not _record(work, status="published", published_sha=sha, error=None):
        return None, False
    materialized = validation_copy = None
    try:
        materialized = materialize_github_repo(work.repo, sha, work.installation, work.tenant)
        validation_copy = sandbox_copy(str(materialized))

        def matches_proposal() -> bool:
            return all(_safe_file(validation_copy, name).read_bytes() == base64.b64decode(content, validate=True)
                       for name, content in work.files.items())

        if not matches_proposal():
            return None, _finish(work, "validation_failed", error="Published files differ from the proposal")
        with immutable_workspace():
            gate = run_full_gate(str(validation_copy))
            for name in work.files:
                if name == work.target:
                    continue
                evidence = run_candidate_test(str(validation_copy), name.removeprefix("tests/"), include_failure_ids=True)
                passed = evidence.get("passed") is True and evidence.get("executed") is True
                gate["checks"].append({"check": f"counterexample:{name}", "passed": passed,
                                       "detail": evidence.get("detail", "")})
                gate["passed"] = gate["passed"] is True and passed
        if not matches_proposal():
            gate = {"passed": False, "checks": [{"check": "published_files", "passed": False,
                                                "detail": "Validation modified proposed files"}]}
        passed = gate.get("passed") is True
        recorded = _finish(work, "validated" if passed else "validation_failed", gate_json=json.dumps(gate))
        return (sha if passed and recorded else None), recorded
    except Exception:
        return None, _finish(work, "validation_failed", error="Could not validate the published commit")
    finally:
        if validation_copy is not None:
            shutil.rmtree(validation_copy, ignore_errors=True)
        if materialized is not None:
            cleanup_materialized_repo(materialized)


def _run_publication(work: _Publication, *, recovery: bool) -> tuple[str | None, bool]:
    try:
        if recovery and not account_enabled(work.tenant):
            return None, _finish(work, "blocked", error="Tenant account is disabled")
        headers = github_headers(work.installation, work.tenant)
        if not headers:
            return None, _finish(work, "blocked", error="GitHub credentials unavailable")
        api = settings.GITHUB_API_URL.rstrip("/")
        repo_url = f"{api}/repos/{work.repo}"
        graphql = f"{api}/graphql" if not api.endswith("/api/v3") else api[:-7] + "/api/graphql"
        with httpx.Client(timeout=30.0) as client:
            response = client.get(f"{repo_url}/pulls/{work.number}", headers=headers)
            response.raise_for_status()
            head = _eligible_head(response.json(), work)
            if head is None or (not recovery and head != work.expected):
                return None, _finish(work, "blocked", error="PR head, base, or eligibility changed")

            if recovery and head == work.expected:
                return None, _defer(work, error="GitHub did not show the proposed commit on the PR")
            if recovery and (
                (work.published_sha and work.published_sha != head)
                or not _matching_recovery_commit(client, repo_url, head, headers, work)
            ):
                return None, _finish(work, "blocked", error="PR head does not match the proposed commit")
            if not _trusted_policy(client, repo_url, headers, work):
                return None, _finish(work, "blocked", error="PR validation policy differs from its base")

            if recovery:
                sha = head
            else:
                response = client.post(graphql, headers=headers, json={
                    "query": _MUTATION,
                    "variables": {"input": {
                        "branch": {"repositoryNameWithOwner": work.repo, "branchName": work.branch},
                        "expectedHeadOid": work.expected,
                        "message": {"headline": work.headline},
                        "fileChanges": {"additions": [
                            {"path": path, "contents": content} for path, content in work.files.items()
                        ]},
                    }},
                })
                response.raise_for_status()
                payload = response.json()
                published = (payload.get("data") or {}).get("createCommitOnBranch") or {}
                candidate_sha = (published.get("commit") or {}).get("oid")
                if not isinstance(candidate_sha, str) or not _SHA.fullmatch(candidate_sha):
                    return None, _defer(work, error="GitHub did not confirm publication")
                sha = candidate_sha
        return _validate_commit(work, sha)
    except Exception:
        return None, _defer(work, error="Could not confirm publication with GitHub")


def publish_and_validate(session_id: str) -> str | None:
    """Return a merge-eligible SHA only after gating the exact published commit."""
    if not settings.USE_CONTAINERIZED_GATE:
        return None
    work = _claim(session_id, recovery=False)
    return _run_publication(work, recovery=False)[0] if work else None


def due_publication() -> str | None:
    """Return one due publication ID without taking a lease."""
    if not settings.USE_CONTAINERIZED_GATE:
        return None
    columns = PatchPublication.__table__.c
    with get_session() as db:
        row = db.query(PatchPublication).filter(
            columns.status.in_(_RECOVERABLE),
            or_(columns.recovery_at.is_(None), columns.recovery_at <= int(time())),
        ).order_by(columns.recovery_at.asc().nulls_first(), columns.session_id).first()
        return row.session_id if row is not None else None


def recover_next_publication(session_id: str | None = None) -> str | None:
    """Recover one due publication. Return its debate ID only on a terminal decision."""
    if not settings.USE_CONTAINERIZED_GATE:
        return None
    session_id = session_id or due_publication()
    if session_id is None:
        return None
    work = _claim(session_id, recovery=True)
    if work and _run_publication(work, recovery=True)[1]:
        return session_id
    return None
