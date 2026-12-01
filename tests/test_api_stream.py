"""
tests/test_api_stream.py — Test SSE streaming updates for live debate tracking.
"""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from api.app import _stream_debate_events, app
from api.auth import key_store
from storage.db import get_session, run_migrations
from storage.models import DebateSession, Round, WorkerHeartbeat


@pytest.fixture(autouse=True)
def setup_db():
    run_migrations()
    key_store.register_key("test-key", "test-tenant-123", role="tenant")
    key_store.register_key("admin-test-key", "admin-op", role="admin")


def test_sse_stream_generator_emits_in_order():
    """Test that _stream_debate_events emits rounds and completes session."""
    async def _test():
        debate_id = str(uuid.uuid4())
        tenant_id = "test-tenant-123"

        with get_session() as db:
            session = DebateSession(
                id=debate_id,
                repo_ref="demo_repo",
                target_file="inventory.py",
                ticket="Fix inventory bug",
                status="running",
                tenant_id=tenant_id,
            )
            db.add(session)

        events = []

        async def _consume_stream():
            async for chunk in _stream_debate_events(debate_id, tenant_id=tenant_id):
                events.append(chunk)

        async def _add_rounds():
            await asyncio.sleep(0.1)
            with get_session() as db:
                db.add(
                    Round(
                        session_id=debate_id,
                        round_num=1,
                        patch_text="def fix1(): pass",
                        reviewer_text="Issue found in fix1",
                        reviewer_verdict="ISSUE_FOUND",
                    )
                )
            await asyncio.sleep(0.1)
            with get_session() as db:
                db.add(
                    Round(
                        session_id=debate_id,
                        round_num=2,
                        patch_text="def fix2(): pass",
                        reviewer_text="Looks good",
                        reviewer_verdict="PASS",
                    )
                )
                s = db.query(DebateSession).filter_by(id=debate_id).first()
                if s:
                    s.status = "completed"
                    s.reviewer_verdict = "PASS"
                    s.merged = True

        await asyncio.gather(_consume_stream(), _add_rounds())

        full_stream_text = "\n".join(events)
        assert "event: round" in full_stream_text
        assert "event: session_complete" in full_stream_text
        assert "fix1" in full_stream_text
        assert "fix2" in full_stream_text

    asyncio.run(_test())



def test_sse_stream_backlog_replay():
    """Verify stream replays existing completed session rounds immediately."""
    debate_id = str(uuid.uuid4())
    tenant_id = "test-tenant-123"

    with get_session() as db:
        session = DebateSession(
            id=debate_id,
            repo_ref="demo_repo",
            target_file="inventory.py",
            ticket="Fix bug",
            status="completed",
            reviewer_verdict="PASS",
            merged=True,
            tenant_id=tenant_id,
        )
        db.add(session)
        db.add(
            Round(
                session_id=debate_id,
                round_num=1,
                patch_text="def patch(): return True",
                reviewer_text="PASS",
                reviewer_verdict="PASS",
            )
        )

    client = TestClient(app)
    response = client.get(f"/debates/{debate_id}/stream", headers={"X-API-Key": "test-key"})
    assert response.status_code == 200
    assert "event: round" in response.text
    assert "event: session_complete" in response.text
    assert "patch" in response.text
    completion = response.text.split("event: session_complete\ndata: ", 1)[1]
    detail = client.get(f"/debates/{debate_id}", headers={"X-API-Key": "test-key"})
    assert json.loads(completion)["updated_at"] == detail.json()["updated_at"]

@pytest.mark.parametrize("owner", ["test-tenant-123", "another-tenant", None])
def test_debate_read_surfaces_enforce_ownership_and_redact(owner):
    debate_id = str(uuid.uuid4())
    secret_text = "Bearer example-secret"
    with get_session() as db:
        db.add(
            DebateSession(
                id=debate_id,
                repo_ref="demo_repo",
                target_file="inventory.py",
                ticket="Fix bug",
                status="completed",
                tenant_id=owner,
            )
        )
        db.add(
            Round(
                session_id=debate_id,
                round_num=1,
                patch_text=secret_text,
                reviewer_text="PASS",
            )
        )

    client = TestClient(app)
    tenant_headers = {"X-API-Key": "test-key"}
    admin_headers = {"X-API-Key": "admin-test-key"}
    url = f"/debates/{debate_id}"
    detail = client.get(url, headers=tenant_headers)
    stream = client.get(f"{url}/stream", headers=tenant_headers)
    if owner == "test-tenant-123":
        assert detail.status_code == 200
        assert detail.json()["rounds"][0]["patch_text"] == "[REDACTED_SECRET]"
        assert "[REDACTED_SECRET]" in stream.text
    else:
        assert detail.status_code == 404
        assert "event: error" in stream.text
        assert "event: round" not in stream.text

    admin_detail = client.get(f"/admin{url}", headers=admin_headers)
    assert admin_detail.status_code == 200
    assert admin_detail.json()["rounds"][0]["patch_text"] == "[REDACTED_SECRET]"
    assert secret_text not in stream.text

def test_operator_health_reports_live_and_stale_sqlite_heartbeats():
    live_id, stale_id = str(uuid.uuid4()), str(uuid.uuid4())
    now = datetime.now(UTC)
    with get_session() as db:
        db.add_all([
            WorkerHeartbeat(worker_id=live_id, hostname="fixture", pid=1, last_heartbeat=now),
            WorkerHeartbeat(worker_id=stale_id, hostname="fixture", pid=2, last_heartbeat=now - timedelta(minutes=5)),
        ])

    client = TestClient(app)
    assert client.get("/admin/health", headers={"X-API-Key": "test-key"}).status_code == 403
    response = client.get("/admin/health", headers={"X-API-Key": "admin-test-key"})
    assert response.status_code == 200
    body = response.json()
    assert body["db_reachable"] is True
    workers = {worker["worker_id"]: worker for worker in body["workers"]}
    assert workers[live_id]["is_alive"] is True
    assert workers[stale_id]["is_alive"] is False
    assert datetime.fromisoformat(workers[live_id]["last_heartbeat"]) == now
    assert body["active_workers_count"] == sum(worker["is_alive"] for worker in workers.values())


def test_operator_calibration_counts_recorded_verdicts_and_round_caps():
    client = TestClient(app)
    headers = {"X-API-Key": "admin-test-key"}
    before = client.get("/admin/calibration", headers=headers).json()

    debate_id, queued_id = str(uuid.uuid4()), str(uuid.uuid4())
    with get_session() as db:
        db.add_all([
            DebateSession(id=debate_id, repo_ref="fixture", target_file="demo.py", ticket="Check", status="completed", reviewer_verdict="INCONCLUSIVE"),
            DebateSession(id=queued_id, repo_ref="fixture", target_file="demo.py", ticket="Check", status="queued"),
            Round(session_id=debate_id, round_num=1, stop_reason="max_rounds_reached", reviewer_verdict="INCONCLUSIVE"),
        ])

    response = client.get("/admin/calibration", headers=headers)
    assert response.status_code == 200
    after = response.json()
    assert after["total_debates"] == before["total_debates"] + 2
    assert after["verdict_sample_size"] == before["verdict_sample_size"] + 1
    assert after["max_round_terminations"] == before["max_round_terminations"] + 1
    assert after["counterexample_rejections"] == before["counterexample_rejections"] + 1
    assert sum(after[key] for key in ("pass_rate", "issue_found_rate", "inconclusive_rate")) == pytest.approx(1, abs=0.002)
