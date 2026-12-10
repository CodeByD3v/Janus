"""
worker.py — queue consumer that runs debates asynchronously.

Polls the database for queued DebateSession rows, claims them atomically
(no double-processing across parallel workers), runs the debate, and
writes results back.

Multiple worker processes can run in parallel safely — each uses
claim_queued_session() which does an atomic UPDATE with a lock to prevent
two workers from grabbing the same session.

Usage:
    python worker.py

Configuration via env vars (through config.py):
    WORKER_POLL_INTERVAL — seconds between poll cycles (default 5)
    WORKER_MAX_CONCURRENT — max concurrent debates per worker (default 4)
"""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import sys
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.config import ModelConfig, settings
from core.gate import _is_docker_available
from core.observability import get_logger
from storage.db import claim_queued_session, get_session, run_migrations, sweep_zombie_session_ids
from storage.models import DebateSession, WorkerHeartbeat
from storage.workflow import NodeEvent, parent

logger = get_logger(__name__)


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
    from storage.models import GithubWebhookDelivery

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


class Worker:
    """Database-polling worker that runs adversarial code review debates.

    Design:
    - Polls the DB for queued sessions at a configurable interval
    - Claims sessions atomically via claim_queued_session()
    - Runs up to WORKER_MAX_CONCURRENT debates concurrently
    - Handles SIGINT/SIGTERM for graceful shutdown
    - Each debate gets its own sandbox and agent instances
    """

    def __init__(self) -> None:
        self.worker_id = f"worker-{uuid.uuid4().hex[:8]}"
        self.running = True
        self._active_tasks: set[asyncio.Task[None]] = set()
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._semaphore = asyncio.Semaphore(settings.WORKER_MAX_CONCURRENT)
        self._last_sweep_at: datetime | None = None
        # Resolve heartbeat path: use the configured path, but on Windows
        # fall back to a tempdir-based path since /tmp doesn't exist.
        configured = settings.WORKER_HEARTBEAT_FILE
        if sys.platform == "win32" and configured.startswith("/tmp/"):
            configured = str(
                Path(tempfile.gettempdir()) / configured.split("/tmp/", 1)[1]
            )
        self._heartbeat_path = Path(configured)

    def _touch_heartbeat(self) -> None:
        """Touch the heartbeat file to prove the worker's poll loop is alive."""
        try:
            self._heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
            self._heartbeat_path.touch()
        except OSError:
            logger.warning("worker_heartbeat_touch_failed", path=str(self._heartbeat_path))

        if self._heartbeat_task is None or self._heartbeat_task.done():
            status = "busy" if self._active_tasks else "idle"
            self._heartbeat_task = asyncio.create_task(self._persist_heartbeat(status))

    async def _persist_heartbeat(self, status: str) -> None:
        try:
            await asyncio.to_thread(_update_worker_heartbeat, self.worker_id, status)
        except Exception:
            logger.warning("worker_heartbeat_database_write_failed", exc_info=True)

    async def start(self) -> None:
        """Main worker loop. Polls for queued sessions and dispatches debates."""
        settings.validate_for_worker()
        if settings.SANDBOX_WORK_ROOT:
            root = Path(settings.SANDBOX_WORK_ROOT)
            if not root.is_absolute() or not root.is_dir() or not os.access(root, os.W_OK | os.X_OK):
                raise RuntimeError("SANDBOX_WORK_ROOT must be an absolute, writable directory")
        if settings.USE_CONTAINERIZED_GATE and not await asyncio.to_thread(_is_docker_available):
            raise RuntimeError("Containerized gate requires an accessible Docker daemon")
        await asyncio.to_thread(run_migrations)
        from core.retrieval import initialize_store
        await asyncio.to_thread(initialize_store)

        logger.info(
            "worker_started",
            worker_id=self.worker_id,
            poll_interval=settings.WORKER_POLL_INTERVAL,
            max_concurrent=settings.WORKER_MAX_CONCURRENT,
            zombie_timeout_minutes=settings.ZOMBIE_SESSION_TIMEOUT_MINUTES,
            zombie_sweep_interval_seconds=settings.ZOMBIE_SWEEP_INTERVAL_SECONDS,
        )

        # Register signal handlers (on Windows, add_signal_handler is not implemented)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self._handle_shutdown)
            except NotImplementedError:
                logger.info("worker_signal_handlers_unavailable", platform="windows")
                break

        while self.running:
            try:
                await self._poll_cycle()
            except Exception:
                logger.error("worker_poll_error", exc_info=True)

            await self._maybe_sweep_zombies()

            # Clean up completed tasks
            done = {t for t in self._active_tasks if t.done()}
            for t in done:
                self._active_tasks.discard(t)
                if not t.cancelled() and t.exception():
                    logger.error(
                        "debate_task_failed",
                        error=str(t.exception()),
                    )

            # Touch heartbeat file to prove the poll loop is alive.
            self._touch_heartbeat()

            await asyncio.sleep(settings.WORKER_POLL_INTERVAL)

        # Wait for active debates to finish on shutdown
        if self._active_tasks:
            logger.info(
                "worker_draining",
                active_debates=len(self._active_tasks),
            )
            await asyncio.gather(*self._active_tasks, return_exceptions=True)

        if self._heartbeat_task is not None:
            await self._heartbeat_task

        logger.info("worker_stopped", worker_id=self.worker_id)

    async def _maybe_sweep_zombies(self) -> None:
        """Run the zombie-session sweep if ZOMBIE_SWEEP_INTERVAL_SECONDS
        has elapsed since the last sweep (or this is the first cycle —
        _last_sweep_at starts as None, so a worker that just restarted
        after a crash cleans up any zombies from the PREVIOUS crash
        immediately, rather than waiting a full interval first).

        """
        now = datetime.now(UTC)
        if (
            self._last_sweep_at is not None
            and (now - self._last_sweep_at).total_seconds()
            < settings.ZOMBIE_SWEEP_INTERVAL_SECONDS
        ):
            return

        try:
            result = await asyncio.to_thread(
                sweep_zombie_session_ids,
                settings.ZOMBIE_SESSION_TIMEOUT_MINUTES,
                queued_timeout_minutes=settings.QUEUED_SESSION_TIMEOUT_MINUTES,
            )
            swept_ids = result["swept_running"] + result["swept_queued"]
            if swept_ids:
                # Fire timeout notifications for swept sessions that
                # have GitHub PR metadata, so developers see "Janus
                # review timed out" instead of a perpetual 'pending'.
                await self._notify_swept_sessions(swept_ids)
        except Exception:
            logger.error("zombie_sweep_error", exc_info=True)
        finally:
            self._last_sweep_at = now

    async def _notify_swept_sessions(self, session_ids: list[str]) -> None:
        """Post timeout notifications for this sweep's PR sessions."""
        try:
            swept_sessions = await asyncio.to_thread(_load_swept_pr_sessions, session_ids)
            for s in swept_sessions:
                logger.info(
                    "notifying_swept_session",
                    debate_id=s["id"],
                    pr_repo=s["pr_repo"],
                    pr_number=s["pr_number"],
                )
                from core.notifications import post_github_pr_comment

                await asyncio.to_thread(
                    post_github_pr_comment,
                    pr_repo=s["pr_repo"],
                    pr_number=s["pr_number"],
                    body=(
                        "⏱️ **Janus review timed out.**\n\n"
                        f"Debate `{s['id']}` did not complete within the "
                        f"configured timeout. This is usually caused by a "
                        f"worker crash or an API rate limit.\n\n"
                        f"Please re-trigger the review with `@janus review` "
                        f"or `/janus review`."
                    ),
                    installation_id=s.get("github_installation_id"),
                    tenant_id=s.get("tenant_id"),
                )
                # Also update the commit status from 'pending' to 'error'
                if s.get("commit_sha"):
                    try:
                        from api.github_app import post_commit_status

                        await asyncio.to_thread(
                            post_commit_status,
                            pr_repo=s["pr_repo"],
                            commit_sha=s["commit_sha"],
                            state="error",
                            description="Janus review timed out",
                            installation_id=s.get("github_installation_id"),
                            tenant_id=s.get("tenant_id"),
                        )
                    except Exception as exc:
                        logger.warning(
                            "swept_session_status_update_failed",
                            debate_id=s["id"],
                            error=str(exc),
                        )
        except Exception:
            logger.warning("swept_session_notifications_failed", exc_info=True)

    async def _poll_cycle(self) -> None:
        """Try to claim and start one debate."""
        if len(self._active_tasks) >= settings.WORKER_MAX_CONCURRENT:
            return  # At max concurrency, skip this cycle

        session_id = await asyncio.to_thread(claim_queued_session, self.worker_id)
        if session_id is None:
            return  # No queued sessions

        logger.info(
            "debate_claimed",
            worker_id=self.worker_id,
            debate_id=session_id,
        )

        task = asyncio.create_task(self._run_debate(session_id))
        self._active_tasks.add(task)

    async def _run_debate(self, session_id: str) -> None:
        """Run a single debate, guarded by the concurrency semaphore."""
        async with self._semaphore:
            # Load immutable session details off the event loop.
            session_data = await asyncio.to_thread(_load_session_details, session_id)
            if session_data is None:
                logger.error("debate_session_not_found", debate_id=session_id)
                return

            repo_ref = session_data["repo_ref"]
            target_file = session_data["target_file"]
            ticket = session_data["ticket"]
            tenant_id = session_data["tenant_id"]
            if tenant_id:
                from core.tenants import account_enabled

                if not await asyncio.to_thread(account_enabled, tenant_id):
                    await asyncio.to_thread(_mark_session_error, session_id, "Tenant account is disabled")
                    return
            pr_repo = session_data["pr_repo"]
            pr_number = session_data["pr_number"]
            commit_sha = session_data["commit_sha"]
            github_installation_id = session_data["github_installation_id"]
            webhook_url = session_data["webhook_url"]
            model_provider = session_data["model_provider"]
            model_name = session_data["model_name"]
            model_api_key_encrypted = session_data["model_api_key_encrypted"]

            logger.info(
                "debate_running",
                debate_id=session_id,
                repo_ref=repo_ref,
                target_file=target_file,
            )

            materialized_repo: Path | None = None
            effective_repo_ref = repo_ref
            workflow = None
            graph_status = None
            try:
                from core.orchestrator.events import WorkflowRecorder

                workflow = WorkflowRecorder(session_id)
                entry = {"source": f"GitHub PR #{pr_number}" if pr_repo and pr_number else "API", "file": target_file}
                if pr_repo:
                    entry["repository"] = pr_repo
                workflow.emit(NodeEvent("trigger", "trigger", "Entry point", "succeeded", summary=entry))

                verified_pr, auto_merge_allowed = (
                    await asyncio.to_thread(_verified_pr_delivery, session_id)
                    if pr_repo and pr_number else (False, False)
                )
                # GitHub webhook rows carry a slug, not a local filesystem path.
                # Materialize the exact reviewed commit before sandbox_copy().
                if pr_repo and pr_number and (verified_pr or not Path(repo_ref).is_dir()):
                    if not settings.USE_CONTAINERIZED_GATE:
                        raise RuntimeError("GitHub reviews require the containerized validation gate")
                    if not commit_sha:
                        raise RuntimeError("GitHub review is missing a commit SHA")
                    from core.github_materializer import materialize_github_repo
                    materialized_repo = await asyncio.to_thread(
                        materialize_github_repo,
                        pr_repo,
                        commit_sha,
                        installation_id=github_installation_id,
                        tenant_id=tenant_id,
                    )
                    effective_repo_ref = str(materialized_repo)

                # Import here to avoid circular imports at module level
                from core.orchestrator import run_debate
                from core.repo_config import load_repo_config

                repo_config = await asyncio.to_thread(load_repo_config, effective_repo_ref)
                model_config = None
                if model_provider and model_name:
                    model_api_key = ""
                    if model_api_key_encrypted:
                        from core.credentials import decrypt_secret
                        model_api_key = decrypt_secret(model_api_key_encrypted)
                    model_config = ModelConfig(
                        provider=model_provider,
                        model=model_name,
                        api_key=model_api_key,
                    )
                else:
                    model_config = repo_config.to_model_config()

                result = await run_debate(
                    repo_dir=effective_repo_ref,
                    target_file=target_file,
                    ticket=ticket,
                    debate_id=session_id,
                    tenant_id=tenant_id,
                    model_config=model_config,
                    workflow=workflow,
                )

                logger.info(
                    "debate_completed_by_worker",
                    worker_id=self.worker_id,
                    debate_id=session_id,
                    merged=result.merged,
                    rounds=len(result.rounds),
                )

                # GAP 17 / TASK 18: optional side effects, fired only if a
                # PR reference and/or webhook was set on this session — a
                # no-op otherwise. Failures here are logged and swallowed
                # inside notify_debate_outcome(); they must never affect
                # the already-completed, already-persisted debate result.
                from dataclasses import asdict

                from core.notifications import notify_debate_outcome

                if not await asyncio.to_thread(_outcome_is_persisted, session_id, result.merged):
                    logger.warning("debate_outcome_not_persisted", debate_id=session_id)
                    await asyncio.to_thread(_mark_session_error, session_id, "Review outcome could not be persisted")
                    return

                merge_sha = commit_sha if len(result.rounds) == 1 else None
                notification_sha = commit_sha
                notification_passed = result.merged
                notification_gate = result.final_gate
                notification_needs_human_review = result.needs_human_review
                patch_published = False
                if getattr(result, "proposed_files", None):
                    from core.patch_publication import publication_summary, publish_and_validate

                    with workflow.node(
                        "patch.publish", "publish", "Apply patch and validate commit",
                        parents=(parent(workflow.last_stage),),
                    ) as patch_publish:
                        merge_sha = await asyncio.to_thread(publish_and_validate, session_id)
                        publication = await asyncio.to_thread(publication_summary, session_id)
                        patch_publish.status = "succeeded" if merge_sha else (
                            "skipped" if publication and publication["status"] == "proposed" else "failed"
                        )
                        patch_publish.summary["result"] = (publication or {}).get("status", "unavailable")
                        if publication:
                            published_sha = publication.get("published_sha")
                            patch_published = bool(published_sha)
                            notification_sha = published_sha or commit_sha
                            notification_gate = publication.get("gate") or {"passed": False, "checks": []}
                        notification_passed = merge_sha is not None
                        # A real failed gate calls for changes. A proposal that
                        # never reached its published gate needs human review.
                        if not notification_passed and not (publication and publication.get("gate")):
                            notification_needs_human_review = True

                if (pr_repo and (pr_number or commit_sha)) or webhook_url or settings.DEFAULT_WEBHOOK_URL:
                    with workflow.node(
                        "publish", "publish", "Publish results", parents=(parent(workflow.last_stage),),
                    ) as publish:
                        report = await asyncio.to_thread(
                            notify_debate_outcome,
                            debate_id=session_id,
                            merged=notification_passed,
                            rounds=[asdict(r) for r in result.rounds],
                            final_gate=notification_gate,
                            pr_repo=pr_repo,
                            pr_number=pr_number,
                            webhook_url=webhook_url,
                            installation_id=github_installation_id,
                            tenant_id=tenant_id,
                            commit_sha=notification_sha,
                            needs_human_review=notification_needs_human_review,
                            patch_published=patch_published,
                        )
                        delivered = report.get("delivered", False)
                        publish.summary["delivery"] = "Delivered" if delivered else "Delivery failed"
                        publish.detail.update(report)
                        publish.status = "succeeded" if delivered else "failed"

                # Phase 7: Auto-merge if all conditions are met.
                # Best-effort — a failed merge never retroactively fails
                # the debate. Only attempted when there's a PR to merge.
                if (pr_repo and pr_number and auto_merge_allowed and result.merged
                        and not result.needs_human_review and result.reviewer_verdict == "PASS"
                        and merge_sha):
                    try:
                        from core.auto_merge import execute_auto_merge

                        with workflow.node(
                            "merge", "merge", "Auto-merge", parents=(parent(workflow.last_stage),),
                        ) as merge:
                            merged = await asyncio.to_thread(
                                execute_auto_merge,
                                pr_repo=pr_repo,
                                pr_number=pr_number,
                                commit_sha=merge_sha,
                                installation_id=github_installation_id,
                                tenant_id=tenant_id,
                            )
                            merge.status = "succeeded" if merged else "failed"
                            merge.summary["result"] = "Merged on GitHub" if merged else "Merge did not complete"
                    except Exception as e:
                        logger.warning(
                            "auto_merge_error",
                            debate_id=session_id,
                            error=str(e),
                        )
                elif pr_repo and pr_number:
                    workflow.emit(NodeEvent(
                        "merge", "merge", "Auto-merge", "skipped", parents=(parent(workflow.last_stage),),
                        summary={"result": "Auto-merge requirements were not met"},
                    ))

            except asyncio.CancelledError:
                graph_status = "cancelled"
                raise
            except Exception as e:
                logger.error(
                    "debate_failed",
                    debate_id=session_id,
                    error=str(e),
                    exc_info=True,
                )
                # Mark session as errored without blocking the event loop.
                await asyncio.to_thread(_mark_session_error, session_id, "Review execution failed. See worker logs for details.")
            finally:
                if workflow is not None:
                    await workflow.finish(graph_status)
                if materialized_repo is not None:
                    from core.github_materializer import cleanup_materialized_repo
                    await asyncio.to_thread(cleanup_materialized_repo, materialized_repo)

    def _handle_shutdown(self) -> None:
        """Handle SIGINT/SIGTERM for graceful shutdown."""
        logger.info("worker_shutdown_requested", worker_id=self.worker_id)
        self.running = False


def main() -> None:
    """Entry point for the worker process."""
    worker = Worker()
    try:
        asyncio.run(worker.start())
    except KeyboardInterrupt:
        logger.info("worker_interrupted")


if __name__ == "__main__":
    main()
