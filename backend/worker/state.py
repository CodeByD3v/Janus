"""Synchronous database operations called from worker threads."""

from __future__ import annotations

import os
import socket
from datetime import UTC, datetime
from typing import Any

from storage.db import get_session
from storage.models import DebateSession, GithubWebhookDelivery, WorkerHeartbeat


def _load_session_details(session_id: str) -> dict[str, Any] | None:
    """Read immutable debate inputs in a worker thread."""
    with get_session() as db:
        session = db.query(DebateSession).filter_by(id=session_id).first()
        if session is None:
            return None
        return {
            "repo_ref": session.repo_ref,
            "target_file": session.target_file,
            "ticket": session.ticket,
            "tenant_id": session.tenant_id,
            "pr_repo": session.pr_repo,
            "pr_number": session.pr_number,
            "pr_branch": session.pr_branch,
            "pr_author": session.pr_author,
            "commit_sha": session.commit_sha,
            "github_installation_id": session.github_installation_id,
            "webhook_url": session.webhook_url,
            "model_provider": session.model_provider,
            "model_name": session.model_name,
            "model_api_key_encrypted": session.model_api_key_encrypted,
        }


def _mark_session_error(session_id: str, error_message: str) -> None:
    """Persist an execution error without running DB work on the event loop."""
    with get_session() as db:
        db.query(DebateSession).filter_by(id=session_id, status="running").update(
            {"status": "error", "error_message": error_message, "updated_at": datetime.now(UTC),
             "model_api_key_encrypted": None},
            synchronize_session=False,
        )


def _outcome_is_persisted(session_id: str, merged: bool) -> bool:
    with get_session() as db:
        session = db.query(DebateSession).filter_by(id=session_id).first()
        if session is None or session.merged != merged:
            return False
        return session.status in ("completed", "merged", "rejected", "error")


def _verified_pr_delivery(session_id: str) -> tuple[bool, bool]:
    with get_session() as db:
        delivery = db.query(GithubWebhookDelivery).filter_by(debate_id=session_id).first()
        return delivery is not None, bool(delivery and delivery.auto_merge_allowed)


def _load_swept_pr_sessions(session_ids: list[str]) -> list[dict[str, Any]]:
    """Load PR metadata for the rows changed by this worker's sweep."""
    results = []
    with get_session() as db:
        sessions = (
            db.query(DebateSession)
            .filter(
                DebateSession.__table__.c.id.in_(session_ids),
                DebateSession.status == "error",  # type: ignore
                DebateSession.pr_repo.isnot(None),  # type: ignore
                DebateSession.pr_number.isnot(None),  # type: ignore
                DebateSession.error_message.like("Swept by zombie%"),  # type: ignore
            )
            .all()
        )
        for s in sessions:
            results.append({
                "id": s.id,
                "pr_repo": s.pr_repo,
                "pr_number": s.pr_number,
                "commit_sha": s.commit_sha,
                "github_installation_id": s.github_installation_id,
                "tenant_id": s.tenant_id,
            })
    return results


def _update_worker_heartbeat(
    worker_id: str,
    status: str = "idle",
    active_debate_id: str | None = None,
) -> None:
    """Record DB-backed heartbeat for worker process liveness tracking."""
    with get_session() as db:
        hb = db.query(WorkerHeartbeat).filter_by(worker_id=worker_id).first()
        if hb is None:
            hb = WorkerHeartbeat(
                worker_id=worker_id,
                hostname=socket.gethostname(),
                pid=os.getpid(),
                status=status,
                active_debate_id=active_debate_id,
                last_heartbeat=datetime.now(UTC),
            )
            db.add(hb)
        else:
            hb.status = status
            hb.active_debate_id = active_debate_id
            hb.last_heartbeat = datetime.now(UTC)
