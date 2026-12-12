"""Exercise workflow recording, delivery, and deployment database contracts."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import storage.db as database
from api.app import app
from api.auth import key_store
from backend.review.orchestrator import debate_loop, events
from backend.runtime.config import settings
from backend.worker.service import Worker
from storage import workflow as workflow_store
from storage.models import DebateEvent, DebateSession, Round
from storage.workflow import NodeEvent, parent, write_events

TENANT_A = "workflow-tenant-a"
TENANT_B = "workflow-tenant-b"
KEY_A = {"X-API-Key": "workflow-test-tenant-a"}
KEY_B = {"X-API-Key": "workflow-test-tenant-b"}
ADMIN = {"X-API-Key": "workflow-test-admin"}


@pytest.fixture
def store(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'workflow.db'}")
    monkeypatch.setattr(database, "_engine", engine)
    monkeypatch.setattr(database, "_SessionFactory", sessionmaker(bind=engine, expire_on_commit=False))
    database.run_migrations()
    key_store.register_key(KEY_A["X-API-Key"], TENANT_A)
    key_store.register_key(KEY_B["X-API-Key"], TENANT_B)
    key_store.register_key(ADMIN["X-API-Key"], "workflow-operator", role="admin")
    yield
    engine.dispose()


def add_debate(debate_id, **overrides):
    values = dict(
        id=debate_id, tenant_id=TENANT_A, repo_ref="sample", target_file="example.py",
        ticket="Improve the greeting", status="running",
    )
    with database.get_session() as db:
        db.add(DebateSession(**(values | overrides)))


def finish_debate(debate_id):
    with database.get_session() as db:
        debate = db.get(DebateSession, debate_id)
        assert debate is not None
        debate.status = "merged"
        debate.merged = True


def read_events(response):
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    frames = [
        (int(lines[0][4:]), json.loads(lines[2][6:]))
        for message in response.text.strip().split("\n\n")
        if (lines := message.splitlines()) and lines[0].startswith("id: ")
    ]
    assert all(seq == event["seq"] for seq, event in frames)
    return [event for _, event in frames]


def test_snapshot_resume_replay_and_scope(store):
    add_debate("sample-a")
    add_debate("sample-b", tenant_id=TENANT_B)
    write_events("sample-a", [NodeEvent("trigger", "trigger", "Entry point", "succeeded")])
    write_events("sample-b", [NodeEvent("trigger", "trigger", "Entry point", "succeeded")])
    started = datetime.now(UTC) - timedelta(seconds=3)
    review = NodeEvent(
        "r0.reviewer", "reviewer", "Reviewer", "running", 0,
        (parent("trigger"),), started_at=started,
    )
    write_events("sample-a", [review])

    client = TestClient(app)
    url = "/debates/sample-a"
    snapshot = client.get(f"{url}/graph", headers=KEY_A).json()
    assert snapshot["reconstructed"] is False
    assert [node["status"] for node in snapshot["nodes"]] == ["succeeded", "running"]
    running = snapshot["nodes"][-1]
    assert running["started_at"] == started.isoformat()
    assert running["duration_ms"] is None
    cursor = snapshot["last_seq"]
    assert cursor > snapshot["nodes"][0]["seq"] + 1
    for suffix in ("graph", "events", "nodes/r0.reviewer"):
        assert client.get(f"{url}/{suffix}", headers=KEY_B).status_code == 404
        assert client.get(f"/admin{url}/{suffix}", headers=KEY_A).status_code == 403

    finish_debate("sample-a")
    write_events("sample-a", [replace(
        review, status="succeeded", finished_at=datetime.now(UTC), duration_ms=3000,
        detail={
            "final_answer": "\x1b[31mReview complete\x1b[0m\n"
                      '{"name":"example_tool","arguments":{"path":"/tmp/adv_review_sandbox_sample/"}}\n'
                      "Sandbox /tmp/adv_review_sandbox_sample/ and Bearer fixture-token-value\n" + "x" * 20_000,
            "example_ids": ["operator-example"],
            "system_prompt": "operator-private-instructions",
        },
    )], close=True)

    complete = client.get(f"{url}/graph", headers=KEY_A).json()
    assert [node["node_id"] for node in complete["nodes"]] == ["trigger", "r0.reviewer", "outcome"]
    terminal_review = complete["nodes"][1]
    assert terminal_review["duration_ms"] == 3000
    assert terminal_review["detail"]["truncated"] is True
    detail = client.get(f"{url}/nodes/r0.reviewer", headers=KEY_A).json()["detail"]
    assert len(detail["final_answer"]) > 16 * 1024
    assert detail["final_answer"].startswith("Review complete")
    for payload in (complete, detail):
        encoded = json.dumps(payload)
        for forbidden in ("example_tool", "operator-example", "sandbox_sample", "fixture-token-value", "operator-private-instructions", "\\u001b"):
            assert forbidden not in encoded

    replay = read_events(client.get(f"{url}/events", headers=KEY_A))
    assert [event["status"] for event in replay] == ["succeeded", "running", "succeeded", "succeeded"]
    assert replay[-1]["kind"] == "outcome"
    assert sorted({event["seq"] for event in replay}) == [event["seq"] for event in replay]
    assert [event["seq"] for event in read_events(client.get(
        f"{url}/events?after_seq={cursor}", headers=KEY_A,
    ))] == [event["seq"] for event in replay[-2:]]
    assert [event["node_id"] for event in read_events(client.get(
        f"{url}/events?after_seq=0", headers=KEY_A | {"Last-Event-ID": str(cursor)},
    ))] == ["r0.reviewer", "outcome"]
    assert client.get(f"{url}/events", headers=KEY_A | {"Last-Event-ID": "not-an-id"}).status_code == 422
    assert read_events(client.get(f"{url}/events?after_seq={replay[-1]['seq']}", headers=KEY_A)) == []
    admin = client.get(f"/admin{url}/nodes/r0.reviewer", headers=ADMIN).json()["detail"]
    assert admin["example_ids"] == ["operator-example"]
    assert "system_prompt" not in admin


def test_eventless_session_reconstructs_and_queued_session_waits(store):
    add_debate("before-workflow", status="rejected")
    add_debate("waiting", status="queued")
    with database.get_session() as db:
        db.add(Round(
            session_id="before-workflow", round_num=0, reviewer_text="Wait, I am still reviewing.",
            reviewer_verdict="INCONCLUSIVE", patch_text="",
        ))
    client = TestClient(app)
    legacy = client.get("/debates/before-workflow/graph", headers=KEY_A).json()
    assert legacy["reconstructed"]
    assert [node["kind"] for node in legacy["nodes"]] == ["trigger", "reviewer", "decision", "outcome"]
    assert all(node["duration_ms"] is None and node["started_at"] is None for node in legacy["nodes"])
    assert legacy["nodes"][1]["detail"]["final_answer"] is None
    detail = client.get("/debates/before-workflow", headers=KEY_A).json()
    assert detail["rounds"][0]["reviewer_text"] == ""
    assert "still reviewing" not in json.dumps(legacy)
    waiting = client.get("/debates/waiting/graph", headers=KEY_A).json()
    assert not waiting["reconstructed"]
    assert waiting["nodes"] == [] and waiting["last_seq"] == 0


def test_stored_legacy_node_prose_is_hidden_on_every_graph_route(store):
    debate_id = "old-graph"
    add_debate(debate_id, status="rejected")
    with database.get_session() as db:
        db.add(DebateEvent(
            session_id=debate_id, node_id="r0.reviewer", kind="reviewer", label="Reviewer",
            status="succeeded", round_num=0, parents_json="[]", summary_json='{"verdict":"INCONCLUSIVE"}',
            detail_json='{"output":"Wait, I am still reviewing."}', created_at=datetime.now(UTC),
        ))
    write_events(debate_id, [], close=True)

    client = TestClient(app)
    for prefix, headers in (("", KEY_A), ("/admin", ADMIN)):
        for route in ("graph", "events", "nodes/r0.reviewer"):
            response = client.get(f"{prefix}/debates/{debate_id}/{route}", headers=headers)
            assert response.status_code == 200
            assert "still reviewing" not in response.text
            assert "INCONCLUSIVE" in response.text


def test_admission_savepoint_is_independent_of_telemetry_failure(store, monkeypatch):
    def fail(*_args):
        raise RuntimeError("Telemetry unavailable")

    monkeypatch.setattr(workflow_store, "_event_row", fail)
    with database.get_session() as db:
        debate = DebateSession(id="accepted", repo_ref="sample", target_file="example.py", ticket="Review")
        db.add(debate)
        workflow_store.record_queued_entry(db, debate, "API")
    with database.get_session() as db:
        assert db.get(DebateSession, "accepted") is not None
        assert db.query(DebateEvent).count() == 0


def test_sweeper_terminates_running_nodes_and_excludes_late_writes(store):
    add_debate("stale-review", updated_at=datetime.now(UTC) - timedelta(hours=1))
    write_events("stale-review", [NodeEvent(
        "r0.reviewer", "reviewer", "Reviewer", "running", started_at=datetime.now(UTC) - timedelta(minutes=40),
    )])
    assert database.sweep_zombie_session_ids(30)["swept_running"] == ["stale-review"]
    write_events("stale-review", [NodeEvent("r0.reviewer", "reviewer", "Reviewer", "succeeded")])
    client = TestClient(app)
    events = read_events(client.get("/debates/stale-review/events", headers=KEY_A))
    assert [(node["node_id"], node["status"]) for node in events] == [
        ("r0.reviewer", "running"), ("r0.reviewer", "timed_out"), ("outcome", "timed_out"),
    ]
    assert events[-2]["duration_ms"] > 0


@pytest.mark.parametrize(("failure", "status"), [
    (RuntimeError, "failed"), (TimeoutError, "timed_out"), (asyncio.CancelledError, "cancelled"),
])
def test_step_exceptions_record_terminal_events(store, failure, status):
    add_debate("interrupted")

    async def scenario():
        recorder = events.WorkflowRecorder("interrupted")
        with pytest.raises(failure), recorder.node("r0.reviewer", "reviewer", "Reviewer"):
            raise failure()
        await recorder.finish("cancelled" if status == "cancelled" else "failed")

    asyncio.run(scenario())
    client = TestClient(app)
    recorded = read_events(client.get("/debates/interrupted/events", headers=KEY_A))
    assert [event["status"] for event in recorded[:2]] == ["running", status]
    assert recorded[-1]["kind"] == "outcome"


@pytest.mark.parametrize("drop_events", [False, True])
def test_worker_records_steps_without_changing_review_outcome(store, tmp_path, monkeypatch, drop_events):
    from backend.knowledge import repo_context, retrieval
    from backend.notifications import service as notifications
    from backend.review.orchestrator import counterexample
    from backend.sandbox import gate, path_safety

    source = tmp_path / "source"
    sandbox = tmp_path / "candidate"
    baseline = tmp_path / "baseline"
    for directory in (source, sandbox, baseline):
        directory.mkdir()
        (directory / "example.py").write_text("greeting = 'hi'\n", encoding="utf-8")
    add_debate("workflow-example", repo_ref=str(source), pr_repo="example/repo", pr_number=3)
    monkeypatch.setattr(path_safety, "settings", replace(settings, ALLOWED_REPO_ROOTS=str(tmp_path)))
    copies = iter((sandbox, baseline))
    monkeypatch.setattr(debate_loop, "sandbox_copy", lambda _: next(copies))
    monkeypatch.setattr(retrieval, "retrieve_examples", lambda *args, **kwargs: [])
    monkeypatch.setattr(repo_context, "retrieve_repo_context", lambda *args, **kwargs: {})
    monkeypatch.setattr(debate_loop, "build_reviewer", lambda *args, **kwargs: (None, None))
    monkeypatch.setattr(debate_loop, "build_patcher", lambda *args, **kwargs: (None, None))
    monkeypatch.setattr(debate_loop, "InMemoryRunner", lambda **kwargs: SimpleNamespace(
        session_service=SimpleNamespace(create_session=AsyncMock()),
    ))
    monkeypatch.setattr(debate_loop, "close_agent_toolsets", AsyncMock())
    turn = iter((
        {"verdict": "ISSUE_FOUND", "final_answer": "Use the expected greeting."},
        {"replacement_code": "greeting = 'hello'\n", "final_answer": "Updated the greeting."},
        {"verdict": "PASS", "final_answer": "The greeting matches the requirement."},
    ))

    async def ask(runner, session, *_args, **_kwargs):
        message = next(turn)
        if message.get("verdict") == "ISSUE_FOUND":
            tests = sandbox / "tests"
            tests.mkdir()
            (tests / "test_greeting.py").write_text("def test_greeting():\n    assert True\n", encoding="utf-8")
        return f"Wait, I am still considering the task.\n```json\n{json.dumps(message)}\n```", runner, session, None

    monkeypatch.setattr(debate_loop, "_ask", ask)
    monkeypatch.setattr(counterexample, "run_candidate_test", lambda *_args, **_kwargs: {
        "executed": True, "failure_ids": ["tests/test_greeting.py::test_greeting"],
    })
    for name in ("linter", "type_check", "tests", "security_scan"):
        monkeypatch.setattr(gate, f"run_{name}", lambda *_args, check=name: {
            "check": check, "passed": True, "detail": "clean",
        })
    monkeypatch.setattr(notifications, "notify_debate_outcome", lambda **kwargs: {
        "review_state": "APPROVE", "review_posted": True, "delivered": True,
    })
    if drop_events:
        def unavailable(*_args, **_kwargs):
            raise RuntimeError("Telemetry storage unavailable")
        monkeypatch.setattr(events, "write_events", unavailable)

    asyncio.run(Worker()._run_debate("workflow-example"))

    with database.get_session() as db:
        debate = db.get(DebateSession, "workflow-example")
        assert debate is not None and debate.status == "merged" and debate.merged
        assert len(debate.rounds) == 2
        assert debate.rounds[0].reviewer_final_answer == "Use the expected greeting."
        assert debate.rounds[1].patch_final_answer == "Updated the greeting."
        assert "still considering" not in json.dumps([item.to_dict() for item in debate.rounds])
        if drop_events:
            assert db.query(DebateEvent).count() == 0
            return

    graph = TestClient(app).get("/debates/workflow-example/graph", headers=KEY_A).json()
    nodes = {node["node_id"]: node for node in graph["nodes"]}
    assert nodes["r0.counterexample"]["detail"]["confirmed"] is True
    assert nodes["r1.patcher"]["parents"] == [{"node_id": "r0.decision", "branch": "issue_found"}]
    assert "+greeting = 'hello'" in nodes["r1.patcher"]["detail"]["patch_diff"]
    assert nodes["r1.patcher"]["detail"]["final_answer"] == "Updated the greeting."
    assert nodes["r1.reviewer"]["detail"]["final_answer"] == "The greeting matches the requirement."
    assert "still considering" not in json.dumps(graph)
    assert nodes["r1.gate.tests"]["duration_ms"] is not None
    assert nodes["final.gate.linter"]["status"] == "succeeded"
    assert nodes["publish"]["detail"]["review_state"] == "APPROVE"
    assert nodes["merge"]["status"] == "skipped"
    assert nodes["outcome"]["status"] == "succeeded"
    assert all(node["status"] not in {"running", "pending"} for node in nodes.values())
