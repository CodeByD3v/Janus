"""
evals/eval_storage_db.py — database layer tests, focused on
sweep_zombie_sessions (zombie-session recovery).

Covers a real, verified gap: if a worker process is killed outright
(OOM kill, SIGKILL, hardware failure) mid-debate, nothing in the process
survives to update the DebateSession row — it stays status='running'
forever. sweep_zombie_sessions() finds and recovers these.

Uses a real in-memory SQLite DB (via storage.db's StaticPool handling)
rather than mocking the DB layer, since the actual bug this suite caught
during development (naive-vs-aware datetime comparison, a real
SQLAlchemy+SQLite quirk) only surfaces against a real database round-trip
— mocking would have hidden it entirely.
"""

from __future__ import annotations

import os
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

import storage.db
from backend.review.orchestrator.models import RoundLog
from backend.review.orchestrator.persistence import (
    _persist_round,
    _persist_session_end,
    _persist_session_start,
)
from storage.db import get_session, run_migrations, sweep_zombie_session_ids, sweep_zombie_sessions
from storage.models import DebateSession, Round

run_migrations()


def _make_session(
    status: str, updated_minutes_ago: float, session_id: str | None = None
) -> str:
    session_id = session_id or str(uuid.uuid4())
    with get_session() as db:
        s = DebateSession(
            id=session_id,
            repo_ref="r",
            target_file="f.py",
            ticket="t",
            status=status,
        )
        ts = datetime.now(UTC) - timedelta(minutes=updated_minutes_ago)
        s.updated_at = ts
        s.created_at = ts
        db.add(s)
    return session_id


def _get_status(session_id: str) -> str:
    with get_session() as db:
        s = db.query(DebateSession).filter_by(id=session_id).first()
        return s.status  # type: ignore


def _add_round(session_id: str, minutes_ago: float, round_num: int = 1) -> None:
    with get_session() as db:
        r = Round(
            session_id=session_id,
            round_num=round_num,
            patch_text="x",
            reviewer_text="y",
        )
        r.created_at = datetime.now(UTC) - timedelta(minutes=minutes_ago)
        db.add(r)


# ---------------------------------------------------------------------------
# Core sweep behavior
# ---------------------------------------------------------------------------

def test_sweeps_a_genuine_zombie_with_no_rounds():
    """The base case this fix exists for: a session claimed a long time
    ago, no rounds ever persisted (worker died before round 1), well past
    the timeout."""
    sid = _make_session("running", updated_minutes_ago=60)
    result = sweep_zombie_sessions(timeout_minutes=30)
    assert result["swept_running"] >= 1
    assert _get_status(sid) == "error"


def test_does_not_sweep_a_healthy_long_running_debate():
    """The false-positive this fix must avoid: session.updated_at is only
    touched at claim time, never per-round — a genuinely healthy,
    still-in-progress multi-round debate must not be swept just because
    its CLAIM happened a while ago, as long as it has a recent round."""
    sid = _make_session("running", updated_minutes_ago=60)
    _add_round(sid, minutes_ago=1)
    sweep_zombie_sessions(timeout_minutes=30)
    assert _get_status(sid) == "running"


def test_does_not_sweep_a_completed_session():
    sid = _make_session("merged", updated_minutes_ago=120)
    sweep_zombie_sessions(timeout_minutes=30)
    assert _get_status(sid) == "merged"


def test_does_not_sweep_a_recently_claimed_session():
    """A session claimed moments ago, no rounds yet — not stale, must
    not be swept just for having zero rounds."""
    sid = _make_session("running", updated_minutes_ago=1)
    sweep_zombie_sessions(timeout_minutes=30)
    assert _get_status(sid) == "running"


def test_sweeps_a_session_whose_rounds_are_also_stale():
    """A debate that DID make progress, but stalled — its most recent
    round is also past the timeout, so it's a genuine zombie, not a
    healthy long-running one."""
    sid = _make_session("running", updated_minutes_ago=90)
    _add_round(sid, minutes_ago=90, round_num=1)
    _add_round(sid, minutes_ago=61, round_num=2)  # still past the 30min cutoff
    result = sweep_zombie_sessions(timeout_minutes=30)
    assert result["swept_running"] >= 1
    assert _get_status(sid) == "error"


def test_error_message_explains_the_sweep():
    sid = _make_session("running", updated_minutes_ago=60)
    sweep_zombie_sessions(timeout_minutes=30)
    with get_session() as db:
        s = db.query(DebateSession).filter_by(id=sid).first()
        assert s.error_message is not None
        assert "zombie" in s.error_message.lower() or "crashed" in s.error_message.lower()


def test_sweeps_multiple_zombies_in_one_call():
    sid1 = _make_session("running", updated_minutes_ago=60)
    sid2 = _make_session("running", updated_minutes_ago=90)
    result = sweep_zombie_sessions(timeout_minutes=30)
    assert result["swept_running"] >= 2
    assert _get_status(sid1) == "error"
    assert _get_status(sid2) == "error"


def test_no_running_sessions_is_a_safe_noop():
    """Sweeping when nothing NEW has gone stale must not error and must
    report 0 — self-contained: first sweep clears anything already stale
    (from earlier tests sharing this in-memory DB), then a second,
    immediate call has nothing left to find."""
    sweep_zombie_sessions(timeout_minutes=30)  # clear any pre-existing zombies
    result = sweep_zombie_sessions(timeout_minutes=30)
    assert result["swept_running"] == 0
    assert result["swept_queued"] == 0


def test_returns_the_correct_count():
    sweep_zombie_sessions(timeout_minutes=30)  # clear any pre-existing zombies
    sid = _make_session("running", updated_minutes_ago=999)
    result = sweep_zombie_sessions(timeout_minutes=30)
    assert result["swept_running"] == 1
    assert _get_status(sid) == "error"


# ---------------------------------------------------------------------------
# Queued-session sweep (Task 3)
# ---------------------------------------------------------------------------

def test_sweeps_stuck_queued_session():
    """A session stuck in 'queued' past the queued timeout should be swept."""
    sid = _make_session("queued", updated_minutes_ago=120)
    result = sweep_zombie_sessions(timeout_minutes=30, queued_timeout_minutes=60)
    assert result["swept_queued"] >= 1
    assert _get_status(sid) == "error"
    with get_session() as db:
        s = db.query(DebateSession).filter_by(id=sid).first()
        assert "queued" in s.error_message.lower()


def test_does_not_sweep_recently_queued_session():
    """A session queued moments ago should not be swept."""
    sid = _make_session("queued", updated_minutes_ago=5)
    sweep_zombie_sessions(timeout_minutes=30, queued_timeout_minutes=60)
    assert _get_status(sid) == "queued"


def test_queued_sweep_disabled_by_default():
    """Without queued_timeout_minutes, queued sessions are untouched."""
    sid = _make_session("queued", updated_minutes_ago=999)
    result = sweep_zombie_sessions(timeout_minutes=30)
    assert _get_status(sid) == "queued"
    assert result["swept_queued"] == 0


def test_concurrent_sqlite_bootstrap_upgrades_legacy_rounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    monkeypatch.setattr(storage.db, "_engine", engine)
    monkeypatch.setattr(storage.db, "_SessionFactory", sessionmaker(bind=engine))
    try:
        run_migrations()
        with get_session() as db:
            db.add(DebateSession(id="legacy", repo_ref="fixture", target_file="demo.py", ticket="Check"))
            db.add(Round(session_id="legacy", round_num=1, reviewer_text="Original review"))
        missing = (
            "patch_diff",
            "patch_final_answer",
            "reviewer_final_answer",
            "reviewer_verdict",
            "repo_context_signals_json",
            "stop_reason",
            "code_extraction_failed",
            "reviewer_skipped_counterexample",
        )
        with engine.begin() as connection:
            for column in missing:
                connection.exec_driver_sql(f"ALTER TABLE debate_rounds DROP COLUMN {column}")

        with ThreadPoolExecutor(max_workers=2) as executor:
            migrations = [executor.submit(run_migrations) for _ in range(2)]
            for migration in migrations:
                migration.result(timeout=10)

        assert set(missing) <= {column["name"] for column in inspect(engine).get_columns("debate_rounds")}
        with get_session() as db:
            legacy_round = db.query(Round).filter_by(session_id="legacy").one()
            assert legacy_round.reviewer_text == "Original review"
            assert legacy_round.patch_diff is None
            assert legacy_round.patch_final_answer is None
            assert legacy_round.reviewer_final_answer is None
            assert legacy_round.code_extraction_failed is False
            assert legacy_round.reviewer_skipped_counterexample is False
    finally:
        engine.dispose()

def test_concurrent_sweeps_do_not_duplicate_ids_or_allow_late_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'sweep.db'}")
    monkeypatch.setattr(storage.db, "_engine", engine)
    monkeypatch.setattr(storage.db, "_SessionFactory", sessionmaker(bind=engine))
    try:
        run_migrations()
        debate_id = _make_session("running", updated_minutes_ago=120)
        with ThreadPoolExecutor(max_workers=2) as executor:
            sweeps = [executor.submit(sweep_zombie_session_ids, 30) for _ in range(2)]
            changed = [debate for sweep in sweeps for debate in sweep.result(timeout=10)["swept_running"]]
        assert changed == [debate_id]

        _persist_session_start(debate_id, "fixture", "demo.py", "Late start")
        _persist_round(debate_id, RoundLog(1, "", "Late round", {}))
        _persist_session_end(debate_id, True, {"passed": True}, None, None)
        with get_session() as db:
            session = db.query(DebateSession).filter_by(id=debate_id).one()
            assert session.status == "error" and session.merged is None
            assert session.rounds == []
    finally:
        engine.dispose()
