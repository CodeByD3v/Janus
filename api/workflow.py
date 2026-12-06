"""Tenant-scoped workflow snapshots, node details, and resumable SSE."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from time import monotonic
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from sqlalchemy.orm import Session
from starlette.responses import StreamingResponse

from api.auth import require_admin_api_key, require_api_key
from core.config import settings
from core.observability import get_logger
from storage.db import get_session
from storage.models import DebateEvent, DebateSession, Round
from storage.workflow import (
    DETAIL_BYTES,
    TERMINAL_DEBATE_STATES,
    NodeEvent,
    close_recorded_workflow,
    event_payload,
    latest_nodes,
    parent,
    row_payload,
    utc_time,
)

router = APIRouter(tags=["workflow"])
logger = get_logger(__name__)
_BATCH_SIZE = 100
_POLL_SECONDS = 0.75
_KEEP_ALIVE_SECONDS = 15
_MAX_CURSOR = 2**53 - 1
_STREAM_HEADERS = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
Cursor = Annotated[int, Query(ge=0, le=_MAX_CURSOR)]


def _session(db: Session, debate_id: str, tenant_id: str | None) -> DebateSession:
    query = db.query(DebateSession).filter_by(id=debate_id)
    if tenant_id is not None:
        query = query.filter_by(tenant_id=tenant_id)
    session = query.first()
    if session is None:
        raise HTTPException(status_code=404, detail="Debate not found")
    return session


def _authorize(debate_id: str, tenant_id: str | None) -> None:
    with get_session() as db:
        _session(db, debate_id, tenant_id)


def _needs_recovery(session: DebateSession, last_event: datetime) -> bool:
    if session.status not in TERMINAL_DEBATE_STATES:
        return False
    if session.error_message and session.error_message.startswith("Swept by zombie"):
        return True
    # The worker can still be publishing the persisted verdict to GitHub.
    updated_at = utc_time(session.updated_at)
    last_event = utc_time(last_event) or last_event
    last_progress = max(last_event, updated_at) if updated_at else last_event
    grace = max(120, settings.NOTIFICATION_TIMEOUT_SECONDS * 4 + 60)
    return (datetime.now(UTC) - last_progress).total_seconds() >= grace


def _legacy_nodes(session: DebateSession, rounds: list[Round]) -> list[NodeEvent]:
    """Ordered stage summaries for debates predating workflow events."""
    entry = {"source": f"GitHub PR #{session.pr_number}" if session.pr_number else "API", "file": session.target_file}
    if session.pr_repo:
        entry["repository"] = session.pr_repo
    events = [NodeEvent("trigger", "trigger", "Entry point", "succeeded", summary=entry)]

    def add(node_id: str, kind: str, label: str, status: str, *,
            round_num: int | None = None, summary: dict | None = None,
            detail: dict | None = None, branch: str | None = None) -> None:
        events.append(NodeEvent(
            node_id, kind, label, status, round_num,
            (parent(events[-1].node_id, branch),), summary or {}, detail or {},
        ))

    previous_verdict = None
    for item in rounds:
        number = item.round_num
        prefix = f"r{number}"
        if number and (item.patch_text or item.patch_diff is not None or item.code_extraction_failed):
            add(
                f"{prefix}.patcher", "patcher", "Patcher", "failed" if item.code_extraction_failed else "succeeded",
                round_num=number, summary={"file": session.target_file},
                detail={"patch_diff": item.patch_diff}, branch=previous_verdict,
            )
        gate = item.gate_result or {}
        if gate.get("checks"):
            add(f"{prefix}.gate", "gate", "Validation gate", "succeeded" if gate.get("passed") else "failed",
                round_num=number, detail={"checks": gate["checks"]})
        if item.reviewer_text or item.reviewer_verdict:
            add(f"{prefix}.reviewer", "reviewer", "Reviewer", "failed" if item.stop_reason == "reviewer_error" else "succeeded",
                round_num=number, summary={"verdict": item.reviewer_verdict}, detail={"output": item.reviewer_text})
        if item.reviewer_verdict and item.stop_reason != "reviewer_error":
            add(f"{prefix}.decision", "decision", "Conditional", "succeeded",
                round_num=number, summary={"verdict": item.reviewer_verdict})
            previous_verdict = item.reviewer_verdict.lower()
    final_gate = session.final_gate or {}
    if final_gate.get("checks"):
        add("final.gate", "gate", "Final gate", "succeeded" if final_gate.get("passed") else "failed",
            detail={"checks": final_gate["checks"]}, branch=previous_verdict)
    if session.status in TERMINAL_DEBATE_STATES:
        result = "Validation passed" if session.merged else "Needs human review" if session.needs_human_review else session.status.capitalize()
        add("outcome", "outcome", "Outcome", "succeeded" if session.merged else "failed", summary={"result": result})
    return events


def _snapshot(debate_id: str, tenant_id: str | None, *, repair: bool = True) -> dict[str, Any]:
    admin = tenant_id is None
    with get_session() as db:
        session = _session(db, debate_id, tenant_id)
        rows = latest_nodes(db, debate_id)
        has_outcome = any(row.kind == "outcome" for row in rows)
        recover = bool(rows and not has_outcome and _needs_recovery(session, rows[-1].created_at))
        last_seq = rows[-1].id if rows else 0
        reconstructed = False
        if not rows or (recover and not repair):
            columns = Round.__table__.c
            rounds = list(db.query(Round).filter_by(session_id=debate_id).order_by(columns.round_num, columns.id).all())
            reconstructed = bool(
                rounds or session.status in TERMINAL_DEBATE_STATES or not settings.DEBATE_EVENTS_ENABLED
            )
            events = _legacy_nodes(session, rounds) if reconstructed else []
            nodes = [event_payload(event, debate_id, seq, admin=admin) for seq, event in enumerate(events, 1)]
            if reconstructed:
                for node in nodes:
                    node["occurred_at"] = None
        else:
            nodes = [row_payload(row, admin=admin) for row in rows]
    if recover and repair:
        close_recorded_workflow(debate_id)
        return _snapshot(debate_id, tenant_id, repair=False)
    return {
        "nodes": nodes, "last_seq": last_seq, "reconstructed": reconstructed,
        "server_time": datetime.now(UTC).isoformat(), "max_rounds": settings.MAX_ROUNDS,
        "stalled_after_ms": max(60_000, int(settings.LLM_CALL_TIMEOUT_SECONDS * 1500)),
    }


def _detail(debate_id: str, node_id: str, tenant_id: str | None) -> dict[str, Any]:
    columns = DebateEvent.__table__.c
    with get_session() as db:
        _session(db, debate_id, tenant_id)
        row = (
            db.query(DebateEvent).filter_by(session_id=debate_id, node_id=node_id)
            .order_by(columns.id.desc()).first()
        )
        if row is None:
            raise HTTPException(status_code=404, detail="Workflow node not found")
        return row_payload(row, admin=tenant_id is None, detail_limit=DETAIL_BYTES)


def _load_batch(
    debate_id: str, tenant_id: str | None, cursor: int,
) -> tuple[list[dict[str, Any]], bool, bool]:
    columns = DebateEvent.__table__.c
    with get_session() as db:
        session = _session(db, debate_id, tenant_id)
        query = db.query(DebateEvent).filter_by(session_id=debate_id)
        rows = query.filter(columns.id > cursor).order_by(columns.id).limit(_BATCH_SIZE).all()
        events = [row_payload(row, admin=tenant_id is None) for row in rows]
        if rows:
            return events, rows[-1].kind == "outcome", False
        last = query.order_by(columns.id.desc()).first()
        if last is None:
            return [], session.status in TERMINAL_DEBATE_STATES or not settings.DEBATE_EVENTS_ENABLED, False
        if last.id > cursor:
            # A later commit became visible after the batch query. Poll again
            # before treating its outcome as delivered to the client.
            return [], False, False
        return [], last.kind == "outcome", last.kind != "outcome" and _needs_recovery(session, last.created_at)


def _cursor(after_seq: int, last_event_id: str | None) -> int:
    if last_event_id is None or last_event_id == "":
        return after_seq
    if len(last_event_id) > 16 or not last_event_id.isascii() or not last_event_id.isdecimal():
        raise HTTPException(status_code=422, detail="Invalid Last-Event-ID")
    value = int(last_event_id)
    if value > _MAX_CURSOR:
        raise HTTPException(status_code=422, detail="Invalid Last-Event-ID")
    return value


async def _stream(request: Request, debate_id: str, tenant_id: str | None, cursor: int):
    last_sent = monotonic()
    repaired = False
    while not await request.is_disconnected():
        try:
            events, ended, recover = await asyncio.to_thread(_load_batch, debate_id, tenant_id, cursor)
        except HTTPException:
            yield 'event: error\ndata: {"detail":"Debate not found"}\n\n'
            return
        except Exception as exc:
            logger.warning("workflow_stream_read_failed", debate_id=debate_id, error_type=type(exc).__name__)
            yield 'event: error\ndata: {"detail":"Workflow history is temporarily unavailable"}\n\n'
            return

        for event in events:
            cursor = event["seq"]
            yield f"id: {cursor}\nevent: node\ndata: {json.dumps(event, separators=(',', ':'))}\n\n"
        if ended:
            if not events and cursor == 0:
                yield 'event: reset\ndata: {}\n\n'
            return
        if recover:
            if repaired:
                yield 'event: reset\ndata: {}\n\n'
                return
            await asyncio.to_thread(close_recorded_workflow, debate_id)
            repaired = True
            continue
        if events:
            last_sent = monotonic()
            if len(events) == _BATCH_SIZE:
                continue
        elif monotonic() - last_sent >= _KEEP_ALIVE_SECONDS:
            yield ": keep-alive\n\n"
            last_sent = monotonic()
        await asyncio.sleep(_POLL_SECONDS)


async def _event_response(
    request: Request, debate_id: str, tenant_id: str | None, after_seq: int, last_event_id: str | None
) -> StreamingResponse:
    await asyncio.to_thread(_authorize, debate_id, tenant_id)
    return StreamingResponse(
        _stream(request, debate_id, tenant_id, _cursor(after_seq, last_event_id)),
        media_type="text/event-stream", headers=_STREAM_HEADERS,
    )


@router.get("/debates/{debate_id}/graph")
def customer_graph(debate_id: str, tenant_id: str = Depends(require_api_key)) -> dict[str, Any]:
    return _snapshot(debate_id, tenant_id)


@router.get("/admin/debates/{debate_id}/graph")
def admin_graph(debate_id: str, _: str = Depends(require_admin_api_key)) -> dict[str, Any]:
    return _snapshot(debate_id, None)


@router.get("/debates/{debate_id}/events")
async def customer_events(
    request: Request, debate_id: str, after_seq: Cursor = 0,
    last_event_id: str | None = Header(default=None), tenant_id: str = Depends(require_api_key),
) -> StreamingResponse:
    return await _event_response(request, debate_id, tenant_id, after_seq, last_event_id)


@router.get("/admin/debates/{debate_id}/events")
async def admin_events(
    request: Request, debate_id: str, after_seq: Cursor = 0,
    last_event_id: str | None = Header(default=None), _: str = Depends(require_admin_api_key),
) -> StreamingResponse:
    return await _event_response(request, debate_id, None, after_seq, last_event_id)


@router.get("/debates/{debate_id}/nodes/{node_id}")
def customer_node(
    debate_id: str, node_id: str, tenant_id: str = Depends(require_api_key),
) -> dict[str, Any]:
    return _detail(debate_id, node_id, tenant_id)


@router.get("/admin/debates/{debate_id}/nodes/{node_id}")
def admin_node(debate_id: str, node_id: str, _: str = Depends(require_admin_api_key)) -> dict[str, Any]:
    return _detail(debate_id, node_id, None)
