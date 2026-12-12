"""Persist and read workflow telemetry independently of debate state."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from time import monotonic
from typing import Any

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from backend.runtime.config import settings
from backend.runtime.observability import get_logger, metrics
from backend.runtime.sanitizer import clean_llm_text
from storage.db import get_session, session_write_deadline
from storage.models import DebateEvent, DebateSession

logger = get_logger(__name__)
OPEN_NODE_STATES = {"pending", "running"}
TERMINAL_DEBATE_STATES = {"completed", "merged", "rejected", "error"}
EVENT_WRITE_TIMEOUT = 0.5
PREVIEW_BYTES = 16 * 1024
DETAIL_BYTES = 64 * 1024
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_PRIVATE = re.compile(r"prompt|instruction|reasoning|thought|thinking|authorization|password|secret|credential|api.?key|(?:^|_)token(?:_|$)|arguments", re.I)
_OPERATOR = re.compile(r"worker|hostname|retrieval_distance|example_ids?", re.I)


@dataclass(frozen=True)
class NodeEvent:
    node_id: str
    kind: str
    label: str
    status: str
    round: int | None = None
    parents: tuple[dict[str, str], ...] = ()
    summary: dict[str, Any] = field(default_factory=dict)
    detail: dict[str, Any] = field(default_factory=dict)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_ms: int | None = None
    occurred_at: datetime = field(default_factory=lambda: datetime.now(UTC))


def parent(node_id: str, branch: str | None = None) -> dict[str, str]:
    return {"node_id": node_id, **({"branch": branch} if branch else {})}


def utc_time(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


def _iso(value: datetime | None) -> str | None:
    value = utc_time(value)
    return value.isoformat() if value is not None else None


def _clean(value: Any, *, admin: bool, depth: int = 0) -> Any:
    if depth > 8:
        return None
    if isinstance(value, str):
        if len(value) > DETAIL_BYTES * 2:
            return "[Output exceeded recording limit]"
        return clean_llm_text(_ANSI.sub("", value))
    if isinstance(value, dict):
        if isinstance(value.get("name"), str) and "arguments" in value:
            return "[Tool trace removed]"
        return {
            clean_llm_text(_ANSI.sub("", key))[:128]: _clean(item, admin=admin, depth=depth + 1)
            for key, item in value.items()
            if isinstance(key, str) and not _PRIVATE.search(key) and (admin or not _OPERATOR.search(key))
        }
    if isinstance(value, tuple | list):
        return [_clean(item, admin=admin, depth=depth + 1) for item in value[:100]]
    return value


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def _limited_fields(value: dict[str, Any], limit: int) -> dict[str, Any]:
    """Fit whole fields where possible, preserving a useful text prefix."""
    if len(_json(value)) <= limit:
        return value
    result: dict[str, Any] = {"truncated": True}
    for key, item in value.items():
        candidate = {**result, key: item}
        if len(_json(candidate)) <= limit:
            result[key] = item
        elif isinstance(item, str):
            low, high = 0, min(len(item), limit)
            while low < high:
                mid = (low + high + 1) // 2
                if len(_json({**result, key: item[:mid]})) <= limit:
                    low = mid
                else:
                    high = mid - 1
            if low:
                result[key] = item[:low]
    return result


def _public_node_detail(event: NodeEvent) -> dict[str, Any]:
    if event.kind not in {"reviewer", "patcher"}:
        return event.detail
    # Earlier workers recorded their entire visible response under output.
    fields = ("input", "final_answer", "patch_diff", "example_ids", "truncated")
    return {key: event.detail[key] for key in fields if key in event.detail}


def _event_row(debate_id: str, event: NodeEvent) -> DebateEvent:
    return DebateEvent(
        session_id=debate_id,
        node_id=event.node_id,
        kind=event.kind,
        label=_clean(event.label, admin=True)[:128],
        status=event.status,
        round_num=event.round,
        parents_json=_json(event.parents),
        summary_json=_json(_limited_fields(_clean(event.summary, admin=True), 2048)),
        detail_json=_json(_limited_fields(_clean(_public_node_detail(event), admin=True), DETAIL_BYTES)),
        started_at=event.started_at,
        finished_at=event.finished_at,
        duration_ms=event.duration_ms,
        created_at=event.occurred_at,
    )


def record_queued_entry(db: Session, session: DebateSession, source: str) -> None:
    """Record admission without letting a telemetry error undo the enqueue."""
    if not settings.DEBATE_EVENTS_ENABLED:
        return
    db.flush()
    summary = {"source": source, "file": session.target_file}
    if session.pr_repo:
        summary["repository"] = session.pr_repo
    try:
        with db.begin_nested():
            event = NodeEvent("trigger", "trigger", "Entry point", "succeeded", summary=summary)
            db.add(_event_row(session.id, event))
    except Exception as exc:
        metrics.debate_events_dropped.inc()
        logger.warning("workflow_entry_dropped", debate_id=session.id, error_type=type(exc).__name__)


def _from_row(row: DebateEvent) -> NodeEvent:
    return NodeEvent(
        node_id=row.node_id, kind=row.kind, label=row.label, status=row.status, round=row.round_num,
        parents=tuple(json.loads(row.parents_json)), summary=json.loads(row.summary_json),
        detail=json.loads(row.detail_json), started_at=utc_time(row.started_at),
        finished_at=utc_time(row.finished_at), duration_ms=row.duration_ms,
        occurred_at=utc_time(row.created_at) or row.created_at,
    )


def event_payload(
    event: NodeEvent, debate_id: str, seq: int, *, admin: bool, detail_limit: int = PREVIEW_BYTES
) -> dict[str, Any]:
    return {
        "seq": seq, "debate_id": debate_id, "node_id": event.node_id,
        "kind": event.kind, "label": _clean(event.label, admin=admin), "status": event.status,
        "round": event.round, "parents": list(event.parents),
        "started_at": _iso(event.started_at), "finished_at": _iso(event.finished_at),
        "duration_ms": event.duration_ms, "occurred_at": _iso(event.occurred_at),
        "server_time": _iso(datetime.now(UTC)),
        "summary": _limited_fields(_clean(event.summary, admin=admin), 2048),
        "detail": _limited_fields(_clean(_public_node_detail(event), admin=admin), detail_limit),
    }


def row_payload(row: DebateEvent, *, admin: bool, detail_limit: int = PREVIEW_BYTES) -> dict[str, Any]:
    return event_payload(_from_row(row), row.session_id, row.id, admin=admin, detail_limit=detail_limit)


def latest_nodes(db: Session, debate_id: str) -> list[DebateEvent]:
    columns = DebateEvent.__table__.c
    # MAX(id) per node and the hydration share one SQL snapshot, so an update
    # cannot arrive between reading nodes and selecting the resume cursor.
    latest = db.query(func.max(columns.id)).filter(columns.session_id == debate_id).group_by(columns.node_id)
    return list(db.query(DebateEvent).filter(columns.id.in_(latest)).order_by(columns.id).all())


def _outcome(session: DebateSession, events: list[NodeEvent], override: str | None) -> list[NodeEvent]:
    now = datetime.now(UTC)
    swept = bool(session.error_message and session.error_message.startswith("Swept by zombie"))
    if override:
        status, result = override, "Cancelled" if override == "cancelled" else "Review failed"
    elif swept:
        status, result = "timed_out", "Timed out"
    elif session.status == "error":
        status, result = "failed", "Review failed"
    elif session.merged:
        status, result = "succeeded", "Validation passed"
    elif session.needs_human_review:
        status, result = "failed", "Needs human review"
    else:
        status, result = "failed", "Rejected"

    closed = [
        replace(
            step, status="timed_out" if swept else "cancelled", finished_at=now,
            duration_ms=max(0, round((now - step.started_at).total_seconds() * 1000)) if step.started_at else None,
            occurred_at=now,
        )
        for step in events if step.status in OPEN_NODE_STATES
    ]
    last_stage = next((step for step in reversed(events) if step.kind != "gate_check"), None)
    parents: tuple[dict[str, str], ...] = ()
    if last_stage is not None:
        branch = str(last_stage.summary.get("verdict", "")).lower() if last_stage.kind == "decision" else None
        parents = (parent(last_stage.node_id, branch),)
    return [*closed, NodeEvent(
        "outcome", "outcome", "Outcome", status, parents=parents,
        summary={"result": result}, finished_at=now, occurred_at=now,
    )]


def write_events(
    debate_id: str, events: list[NodeEvent], *, close: bool = False,
    override: str | None = None, recorded_only: bool = False,
) -> None:
    """Write a batch in committed order for a single debate.

    A PostgreSQL transaction lock serializes writers for the debate without
    locking its state row. SQLite serializes write transactions before reading
    existing events. This prevents a faster write from advancing a cursor past
    a lower sequence that has yet to commit.
    """
    deadline = session_write_deadline.set(monotonic() + EVENT_WRITE_TIMEOUT)
    try:
        with get_session() as db:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:debate_id, 0))"), {"debate_id": debate_id})
            else:
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")

            session = db.get(DebateSession, debate_id)
            if session is None:
                return
            if db.query(DebateEvent).filter_by(session_id=debate_id, node_id="outcome").first() is not None:
                return

            if any(step.node_id == "trigger" for step in events) and (
                db.query(DebateEvent).filter_by(session_id=debate_id, node_id="trigger").first() is not None
            ):
                events = [step for step in events if step.node_id != "trigger"]
            swept = bool(session.error_message and session.error_message.startswith("Swept by zombie"))
            if swept:
                events = []
            if close and (session.status in TERMINAL_DEBATE_STATES or override):
                latest = {row.node_id: _from_row(row) for row in latest_nodes(db, debate_id)}
                if not latest and recorded_only:
                    return
                # Keep insertion order by the most recent transition.
                for step in events:
                    latest.pop(step.node_id, None)
                    latest[step.node_id] = step
                events = [*events, *_outcome(session, list(latest.values()), override)]
            db.add_all(_event_row(debate_id, step) for step in events)
    finally:
        session_write_deadline.reset(deadline)


def close_recorded_workflow(debate_id: str) -> None:
    """Repair a terminal graph after a worker disappears, leaving old runs alone."""
    try:
        write_events(debate_id, [], close=True, recorded_only=True)
    except Exception as exc:
        metrics.debate_events_dropped.inc()
        logger.warning("workflow_close_failed", debate_id=debate_id, error_type=type(exc).__name__)
