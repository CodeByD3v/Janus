"""Best-effort workflow recording for the orchestrator and worker."""

from __future__ import annotations

import asyncio
import re
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import monotonic
from typing import Any

from backend.runtime.config import settings
from backend.runtime.observability import get_logger, metrics
from storage.workflow import EVENT_WRITE_TIMEOUT, NodeEvent, parent, write_events

logger = get_logger(__name__)
_QUEUE_LIMIT = 256
_BATCH_SIZE = 32
_STANDARD_CHECKS = ("linter", "type_check", "tests", "security_scan")


@dataclass
class Step:
    recorder: WorkflowRecorder
    node_id: str
    kind: str
    label: str
    round: int | None
    parents: tuple[dict[str, str], ...]
    summary: dict[str, Any]
    detail: dict[str, Any]
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    _started_tick: float = field(default_factory=monotonic)
    status: str = "succeeded"

    def record(self, status: str) -> None:
        started = status == "running"
        self.recorder.emit(NodeEvent(
            self.node_id, self.kind, self.label, status, self.round, self.parents,
            self.summary.copy(), self.detail.copy(), self.started_at,
            None if started else datetime.now(UTC),
            None if started else round((monotonic() - self._started_tick) * 1000),
        ))


class WorkflowRecorder:
    """An ordered, bounded queue with a single background writer per debate."""

    def __init__(self, debate_id: str, *, enabled: bool | None = None) -> None:
        self.debate_id = debate_id
        enabled = settings.DEBATE_EVENTS_ENABLED if enabled is None else enabled
        self._loop = asyncio.get_running_loop() if enabled else None
        self._pending: deque[NodeEvent] = deque()
        self._writer: asyncio.Task[None] | None = None
        self._close = False
        self._sealed = False
        self._override: str | None = None
        self.last_stage = "trigger"

    @property
    def enabled(self) -> bool:
        return self._loop is not None

    def emit(self, event: NodeEvent) -> None:
        if self._loop is None:
            return
        if event.kind != "gate_check":
            self.last_stage = event.node_id
        try:
            self._loop.call_soon_threadsafe(self._enqueue, event)
        except RuntimeError:
            # The event loop may already have closed when a cancelled thread returns.
            metrics.debate_events_dropped.inc()

    def _enqueue(self, event: NodeEvent) -> None:
        if self._sealed:
            return
        if len(self._pending) >= _QUEUE_LIMIT:
            metrics.debate_events_dropped.inc()
            return
        self._pending.append(event)
        self._start_writer()

    def _start_writer(self) -> None:
        if self._writer is None or self._writer.done():
            self._writer = asyncio.create_task(self._drain())

    async def _drain(self) -> None:
        while self._pending or self._close:
            batch = [self._pending.popleft() for _ in range(min(len(self._pending), _BATCH_SIZE))]
            closing = self._close and not self._pending
            if closing:
                self._close = False
            try:
                await asyncio.to_thread(write_events, self.debate_id, batch, close=closing, override=self._override)
            except Exception as exc:
                metrics.debate_events_dropped.inc(len(batch) + int(closing))
                logger.warning("workflow_events_dropped", debate_id=self.debate_id, error_type=type(exc).__name__)

    async def finish(self, override: str | None = None) -> None:
        if not self.enabled or self._sealed:
            return
        # Let callbacks scheduled by a gate thread deliver their last updates.
        await asyncio.sleep(0)
        if self._sealed:
            return
        self._sealed = True
        self._close = True
        self._override = override
        self._start_writer()
        if self._writer is not None:
            with suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(self._writer), timeout=EVENT_WRITE_TIMEOUT * 2)

    @contextmanager
    def node(
        self, node_id: str, kind: str, label: str, *,
        round_num: int | None = None, parents: tuple[dict[str, str], ...] = (),
        summary: dict[str, Any] | None = None, detail: dict[str, Any] | None = None,
    ) -> Iterator[Step]:
        step = Step(self, node_id, kind, label, round_num, parents, summary or {}, detail or {})
        if self.enabled:
            step.record("running")
        try:
            yield step
        except asyncio.CancelledError:
            step.status = "cancelled"
            raise
        except TimeoutError:
            step.status = "timed_out"
            raise
        except BaseException as exc:
            step.status = "timed_out" if isinstance(exc.__cause__, TimeoutError) else "failed"
            raise
        finally:
            if self.enabled:
                step.record(step.status)

    def check_observer(
        self, gate_id: str, round_num: int | None
    ) -> Callable[[int, str, dict[str, Any] | None], None]:
        checks: dict[int, Step] = {}

        def observe(index: int, name: str, result: dict[str, Any] | None) -> None:
            if result is None:
                suffix = name if index < len(_STANDARD_CHECKS) and name == _STANDARD_CHECKS[index] else f"check_{index + 1}"
                label = re.sub(r"[_-]", " ", name)[:128].capitalize()
                step = Step(self, f"{gate_id}.{suffix}", "gate_check", label, round_num, (parent(gate_id),), {}, {})
                checks[index] = step
                step.record("running")
                return
            step = checks.pop(index)
            passed = bool(result.get("passed"))
            step.summary["result"] = "Passed" if passed else "Failed"
            step.detail["output"] = result.get("detail")
            status = "succeeded" if passed else "failed"
            if not passed and str(result.get("detail", "")).startswith("TIMEOUT"):
                status = "timed_out"
            step.record(status)

        return observe
