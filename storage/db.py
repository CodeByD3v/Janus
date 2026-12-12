"""
storage/db.py — database connection, session management, and migrations.

Provides:
- Engine and session factory driven by DATABASE_URL (SQLite dev, Postgres prod)
- get_session() context manager for safe transactional access
- run_migrations() for schema creation/updates
- claim_queued_session() for safe worker concurrency (atomic claim)

Usage:
    from storage.db import get_session, run_migrations
    run_migrations()
    with get_session() as session:
        session.add(DebateSession(...))
"""

from __future__ import annotations

import contextlib
from collections.abc import Generator
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import cast

from sqlalchemy import Table, create_engine, event, exists, inspect, or_, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.elements import ColumnElement

from backend.runtime.config import settings
from backend.runtime.observability import get_logger
from storage.models import Base, DebateSession, GithubInstallation, Round

logger = get_logger(__name__)


def _is_in_memory_sqlite(database_url: str) -> bool:
    """True for `sqlite:///:memory:` and the ambiguous bare `sqlite:///`
    form (no path at all) — both create a private, connection-scoped
    database under SQLAlchemy's default pooling, NOT a real shared file.

    This matters: without StaticPool, every new connection checkout (e.g.
    every FastAPI request routed through Starlette's threadpool for a
    sync `def` endpoint — see api/app.py) gets its OWN fresh, empty
    database, completely disconnected from whatever run_migrations()
    created tables in. Symptom: `OperationalError: no such table` on
    every query, even immediately after a successful migration.

    A real file path (`sqlite:///./app.db`) is unaffected by this and
    does not need StaticPool — the file itself is the shared state, not
    the connection.
    """
    if not database_url.startswith("sqlite"):
        return False
    # sqlite:///:memory:  -> path component is exactly ":memory:"
    # sqlite:///           -> path component is empty
    path = database_url.split("///", 1)[-1] if "///" in database_url else ""
    return path in ("", ":memory:")


_engine_kwargs: dict = {
    "echo": False,
    "pool_pre_ping": True,
}

if settings.DATABASE_URL.startswith("sqlite"):
    _engine_kwargs["connect_args"] = {"check_same_thread": False}
    if _is_in_memory_sqlite(settings.DATABASE_URL):
        # StaticPool reuses a single connection for every checkout, so
        # the database migrations create and the database every request
        # queries are guaranteed to be the same one. Without this, an
        # in-memory SQLite URL is effectively unusable the moment more
        # than one connection is ever opened against it.
        _engine_kwargs["poolclass"] = StaticPool
        logger.info(
            "in_memory_sqlite_detected",
            detail="Using StaticPool so all connections share one database.",
        )

# Engine and session factory — created once at module level.
_engine = create_engine(settings.DATABASE_URL, **_engine_kwargs)
_SessionFactory = sessionmaker(bind=_engine, expire_on_commit=False)
session_write_deadline: ContextVar[float | None] = ContextVar("session_write_deadline", default=None)


if _engine.dialect.name == "sqlite":
    @event.listens_for(_engine, "connect")
    def _enable_sqlite_foreign_keys(connection, _record) -> None:
        connection.execute("PRAGMA foreign_keys=ON")


@contextlib.contextmanager
def get_session() -> Generator[Session, None, None]:
    """Yield a transactional DB session. Commits on success, rolls back on error."""
    session = _SessionFactory()
    try:
        deadline = session_write_deadline.get()
        if deadline is not None:
            remaining_ms = int((deadline - monotonic()) * 1000)
            if remaining_ms <= 0:
                raise TimeoutError("Database write deadline expired")
            if session.get_bind().dialect.name == "postgresql":
                session.execute(text("SELECT set_config('statement_timeout', :timeout, true)"), {
                    "timeout": f"{remaining_ms}ms",
                })
        yield session
        if deadline is not None:
            session.flush()
            if monotonic() >= deadline:
                raise TimeoutError("Database write deadline expired before commit")
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def run_migrations() -> None:
    """Create tables and add missing additive columns.

    ``create_all`` does not alter existing tables, so deployments that already
    have a v1 database need the small additive migration below as well. All
    statements are fixed, internal schema definitions; no user input is
    interpolated into SQL.
    """
    logger.info("running_migrations", database_url=_sanitize_url(settings.DATABASE_URL))
    additive_columns = {
        "github_installations": {"account_id": "VARCHAR(32)"},
        "patch_publications": {
            "recovery_at": "BIGINT",
            "recovery_attempts": "INTEGER NOT NULL DEFAULT 0",
        },
        "github_webhook_deliveries": {
            "auto_merge_allowed": "BOOLEAN NOT NULL DEFAULT FALSE",
            "apply_patch_allowed": "BOOLEAN NOT NULL DEFAULT FALSE",
            "patch_base_sha": "VARCHAR(64)",
        },
        "debate_sessions": {
            "reviewer_verdict": "VARCHAR(32)",
            "needs_human_review": "BOOLEAN DEFAULT FALSE",
            "model_provider": "VARCHAR(32)",
            "model_name": "VARCHAR(128)",
            "model_api_key_encrypted": "TEXT",
            "pr_branch": "VARCHAR(256)",
            "pr_author": "VARCHAR(256)",
            "github_installation_id": "INTEGER",
        },
        "debate_rounds": {
            "patch_diff": "TEXT",
            "patch_final_answer": "TEXT",
            "reviewer_final_answer": "TEXT",
            "review_details_json": "TEXT",
            "reviewer_verdict": "VARCHAR(32)",
            "repo_context_signals_json": "TEXT",
            "stop_reason": "VARCHAR(64)",
            "code_extraction_failed": "BOOLEAN NOT NULL DEFAULT FALSE",
            "reviewer_skipped_counterexample": "BOOLEAN NOT NULL DEFAULT FALSE",
        },
    }
    with _engine.begin() as connection:
        if connection.dialect.name == "postgresql":
            # Serialize bootstrap across API, worker, and deployment jobs.
            connection.execute(text("SELECT pg_advisory_xact_lock(746251738)"))
        elif connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        Base.metadata.create_all(connection)
        inspector = inspect(connection)
        for table, columns in additive_columns.items():
            existing = {column["name"] for column in inspector.get_columns(table)}
            for column, sql_type in columns.items():
                if column in existing:
                    continue
                connection.execute(
                    text(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")
                )
                logger.info("migration_column_added", table=table, column=column)
    logger.info("migrations_complete")


def _sanitize_url(url: str) -> str:
    """Strip credentials from a DB URL for logging."""
    parsed = make_url(url)
    # Query parameters may carry credentials or TLS material.
    return parsed.set(query={}).render_as_string(hide_password=True)


def github_installation_tenant(installation_id: int) -> str | None:
    """Resolve tenant ownership from a registered GitHub App installation."""
    with get_session() as db:
        installation = db.query(GithubInstallation).filter_by(installation_id=installation_id).first()
        return installation.tenant_id if installation else None


def claim_queued_session(worker_id: str) -> str | None:
    """Atomically claim a queued DebateSession for processing.

    Uses an atomic UPDATE ... WHERE to prevent double-processing by
    multiple worker processes. Returns the session ID if one was claimed,
    or None if no queued sessions are available.

    For PostgreSQL, this uses UPDATE ... RETURNING for true atomicity.
    For SQLite, we use a SELECT + UPDATE within a transaction (sufficient
    for the single-writer dev case).
    """
    session = _SessionFactory()
    try:
        if settings.DATABASE_URL.startswith("sqlite"):
            # Select a candidate, then condition the UPDATE on the row still
            # being queued. If another worker won the race, rowcount is zero.
            debate = (
                session.query(DebateSession)
                .filter(DebateSession.status == "queued")  # type: ignore
                .order_by(DebateSession.created_at)  # type: ignore
                .first()
            )
            if debate is None:
                return None
            debate_id = debate.id
            updated = (
                session.query(DebateSession)
                .filter(
                    DebateSession.id == debate_id,  # type: ignore
                    DebateSession.status == "queued",  # type: ignore
                )
                .update(
                    {
                        DebateSession.status: "running",
                        DebateSession.updated_at: datetime.now(UTC),  # type: ignore
                    },
                    synchronize_session=False,
                )
            )
            if updated != 1:
                session.rollback()
                return None
            session.commit()
            return debate_id
        else:
            # PostgreSQL: atomic UPDATE ... RETURNING
            result = session.execute(
                text(
                    """
                    UPDATE debate_sessions
                    SET status = 'running', updated_at = NOW()
                    WHERE id = (
                        SELECT id FROM debate_sessions
                        WHERE status = 'queued'
                        ORDER BY created_at
                        LIMIT 1
                        FOR UPDATE SKIP LOCKED
                    )
                    RETURNING id
                    """
                )
            )
            row = result.fetchone()
            session.commit()
            return str(row[0]) if row else None
    except Exception:
        session.rollback()
        logger.warning("claim_session_failed", worker_id=worker_id, exc_info=True)
        return None
    finally:
        session.close()


def sweep_zombie_sessions(
    timeout_minutes: int,
    queued_timeout_minutes: int | None = None,
) -> dict[str, int]:
    """Recover stale sessions and return counts by previous state."""
    swept = sweep_zombie_session_ids(timeout_minutes, queued_timeout_minutes)
    return {key: len(ids) for key, ids in swept.items()}


def sweep_zombie_session_ids(
    timeout_minutes: int,
    queued_timeout_minutes: int | None = None,
) -> dict[str, list[str]]:
    """Atomically fail stale sessions and return only IDs changed by this sweep.

    Claiming and recovery both condition updates on the current status.
    Recent rounds also keep running sessions active, including legacy rows
    whose parent timestamp was updated only when claimed.
    """
    now = datetime.now(UTC)
    running_cutoff = now - timedelta(minutes=timeout_minutes)
    debates = cast(Table, DebateSession.__table__)
    rounds = Round.__table__
    recent_round = exists().where(
        rounds.c.session_id == debates.c.id,
        rounds.c.created_at >= running_cutoff,
    )

    def mark_stale(
        db: Session, conditions: tuple[ColumnElement[bool], ...], message: str
    ) -> list[str]:
        statement = (
            debates.update()
            .where(*conditions)
            .values(status="error", error_message=message, updated_at=now, model_api_key_encrypted=None)
            .returning(debates.c.id)
        )
        return [str(session_id) for session_id in db.scalars(statement)]

    result: dict[str, list[str]] = {"swept_running": [], "swept_queued": []}
    try:
        with get_session() as db:
            result["swept_running"] = mark_stale(
                db,
                (
                    debates.c.status == "running",
                    or_(debates.c.updated_at < running_cutoff, debates.c.updated_at.is_(None)),
                    ~recent_round,
                ),
                f"Swept by zombie-session sweeper: no activity for over "
                f"{timeout_minutes} minutes (worker likely crashed).",
            )
            if queued_timeout_minutes is not None and queued_timeout_minutes > 0:
                queued_cutoff = now - timedelta(minutes=queued_timeout_minutes)
                result["swept_queued"] = mark_stale(
                    db,
                    (
                        debates.c.status == "queued",
                        or_(debates.c.created_at < queued_cutoff, debates.c.created_at.is_(None)),
                    ),
                    f"Swept by zombie-session sweeper: stuck in 'queued' for over "
                    f"{queued_timeout_minutes} minutes (no worker claimed this session).",
                )
    except Exception:
        logger.error("zombie_sweep_failed", exc_info=True)
        return {"swept_running": [], "swept_queued": []}

    if any(result.values()):
        logger.info(
            "zombie_sweep_complete",
            swept_running=len(result["swept_running"]),
            swept_queued=len(result["swept_queued"]),
        )
        from storage.workflow import close_recorded_workflow

        for debate_id in result["swept_running"] + result["swept_queued"]:
            close_recorded_workflow(debate_id)
    return result


def get_engine():
    """Return the SQLAlchemy engine (for testing/inspection)."""
    return _engine
