"""
worker.py — queue consumer that runs debates asynchronously.

Polls the database for queued DebateSession rows, claims them atomically
(no double-processing across parallel workers), runs the debate, and
writes results back.

Multiple worker processes can run in parallel safely — each uses
claim_queued_session() which does an atomic UPDATE with a lock to prevent
two workers from grabbing the same session.

Usage:
    python -m backend.worker

Configuration via env vars (through config.py):
    WORKER_POLL_INTERVAL — seconds between poll cycles (default 5)
    WORKER_MAX_CONCURRENT — max concurrent debates per worker (default 4)
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

from backend.runtime.config import settings
from backend.runtime.observability import get_logger
from backend.sandbox.commands import _is_docker_available
from backend.worker.debates import execute_debate
from backend.worker.state import _load_swept_pr_sessions, _update_worker_heartbeat
from storage.db import claim_queued_session, run_migrations, sweep_zombie_session_ids

logger = get_logger(__name__)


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
        self._last_recovery_poll = float("-inf")
        self._recovery_task: asyncio.Task[None] | None = None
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
        from backend.knowledge.retrieval import initialize_store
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
                await self._poll_publication_recovery()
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
                from backend.notifications.service import post_github_pr_comment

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
                        from backend.github.statuses import post_commit_status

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

    async def _poll_publication_recovery(self) -> None:
        if (not settings.USE_CONTAINERIZED_GATE or len(self._active_tasks) >= settings.WORKER_MAX_CONCURRENT
                or (self._recovery_task is not None and not self._recovery_task.done())):
            return
        now = monotonic()
        if now - self._last_recovery_poll < 5:
            return
        self._last_recovery_poll = now
        from backend.github.publication import due_publication
        from backend.worker.publication_recovery import recover_and_report

        session_id = await asyncio.to_thread(due_publication)
        if session_id is None:
            return
        self._recovery_task = asyncio.create_task(asyncio.to_thread(recover_and_report, session_id))
        self._active_tasks.add(self._recovery_task)

    async def _run_debate(self, session_id: str) -> None:
        """Run a claimed debate within the worker's concurrency limit."""
        async with self._semaphore:
            await execute_debate(session_id, worker_id=self.worker_id)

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
