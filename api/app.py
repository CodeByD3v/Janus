"""
api/app.py — FastAPI application for the Adversarial Code Review service.

Endpoints:
- POST /debates — enqueue a new debate (non-blocking)
- GET /debates/{debate_id} — get current debate state
- GET /healthz — liveness/readiness check
- GET /metrics — Prometheus-compatible metrics

All endpoints require a valid, rate-limited API key via the X-API-Key
header. The health endpoint is public and metrics require operator credentials.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import subprocess
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from time import monotonic

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import case, desc, func, or_, text
from sqlalchemy.orm import Query as ORMQuery
from sqlalchemy.orm import Session
from starlette.responses import StreamingResponse

from api.auth import key_store, require_admin_api_key, require_api_key
from api.schemas import (
    AdminCalibrationResponse,
    AdminDebateListResponse,
    AdminDebateSummary,
    AdminHealthResponse,
    CreateDebateRequest,
    CreateDebateResponse,
    DebateResponse,
    DebateSummaryResponse,
    ErrorResponse,
    HealthResponse,
    RoundResponse,
    WorkerHeartbeatSummary,
)
from api.workflow import router as workflow_router
from backend.runtime.config import settings
from backend.runtime.observability import get_logger, metrics
from backend.runtime.sanitizer import clean_llm_text, redact_paths, sanitize_dict, sanitize_text
from storage.db import get_session, github_installation_tenant, run_migrations
from storage.models import DebateSession, Round, WorkerHeartbeat
from storage.workflow import record_queued_entry

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings.validate_for_api()
    await asyncio.to_thread(run_migrations)
    key_store.load_from_env()
    logger.info("api_started", host=settings.API_HOST, port=settings.API_PORT)
    yield


app = FastAPI(
    title="Adversarial Code Review API",
    description=(
        "Production API for adversarial code-review debates. "
        "A Patcher agent proposes fixes, a Reviewer agent critiques them "
        "with executable counterexamples, and a deterministic gate has "
        "sole merge authority."
    ),
    version="1.0.0",
    lifespan=lifespan,
)


@app.exception_handler(RequestValidationError)
async def _request_validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": [
        {"loc": error["loc"], "msg": error["msg"], "type": error["type"]}
        for error in exc.errors()
    ]})


# CORS: opt-in via CORS_ALLOWED_ORIGINS, disabled by default. Safe to set
# to "*" specifically because auth here is header-based (X-API-Key), never
# cookies — allow_credentials is always False, so a wildcard origin has
# nothing to ride on. See backend/runtime/config.py's CORS_ALLOWED_ORIGINS docstring.
_cors_origins = settings.cors_origins()
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["X-API-Key", "Content-Type", "Last-Event-ID"],
    )

from api.billing import router as billing_router  # noqa: E402
from api.github_app import github_router  # noqa: E402
from api.onboarding import router as onboarding_router  # noqa: E402

app.include_router(github_router)
app.include_router(workflow_router)
app.include_router(onboarding_router)
app.include_router(billing_router)


_ADMIN_DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Janus Admin Dashboard</title>
  <style>
    :root { color-scheme: light dark; font-family: system-ui, sans-serif; }
    body { margin: 0; padding: 2rem; background: #101827; color: #e5e7eb; }
    main { max-width: 1180px; margin: auto; }
    h1 { margin-top: 0; }
    form { display: flex; flex-wrap: wrap; gap: .75rem; margin: 1.5rem 0; }
    input, button { border: 1px solid #475569; border-radius: .4rem; padding: .65rem .8rem; font: inherit; }
    input { background: #1e293b; color: inherit; }
    button { background: #2563eb; color: white; cursor: pointer; }
    button:hover { background: #1d4ed8; }
    table { width: 100%; border-collapse: collapse; background: #172033; }
    th, td { text-align: left; padding: .7rem; border-bottom: 1px solid #334155; vertical-align: top; }
    th { color: #93c5fd; }
    .status { margin: .75rem 0; min-height: 1.4rem; }
    .error { color: #fca5a5; }
    .muted { color: #94a3b8; }
    @media (max-width: 800px) { body { padding: 1rem; } table { display: block; overflow-x: auto; white-space: nowrap; } }
  </style>
</head>
<body>
<main>
  <h1>Janus Admin Dashboard</h1>
  <p class="muted">Cross-tenant debate summaries. The key is kept in memory and sent only as <code>X-API-Key</code>.</p>
  <form id="filters">
    <input id="key" type="password" autocomplete="off" placeholder="Admin API key" required>
    <input id="tenant" maxlength="128" placeholder="Tenant filter (optional)">
    <select id="status"><option value="">All statuses</option><option>queued</option><option>running</option><option>completed</option><option>error</option></select>
    <button type="submit">Refresh</button>
  </form>
  <div id="statusMessage" class="status"></div>
  <table>
    <thead><tr><th>ID</th><th>Tenant</th><th>Status</th><th>Repository</th><th>PR</th><th>Verdict</th><th>Created</th></tr></thead>
    <tbody id="rows"><tr><td colspan="7" class="muted">Authenticate to load debates.</td></tr></tbody>
  </table>
</main>
<script>
const form = document.getElementById('filters');
const message = document.getElementById('statusMessage');
const rows = document.getElementById('rows');
form.addEventListener('submit', async (event) => {
  event.preventDefault();
  message.className = 'status'; message.textContent = 'Loading…';
  const params = new URLSearchParams({limit: '100'});
  if (document.getElementById('tenant').value) params.set('tenant_id', document.getElementById('tenant').value);
  if (document.getElementById('status').value) params.set('status', document.getElementById('status').value);
  try {
    const response = await fetch('/admin/debates?' + params, {
      headers: {'X-API-Key': document.getElementById('key').value},
      credentials: 'same-origin'
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || 'Request failed');
    rows.replaceChildren();
    for (const item of data.items) {
      const row = document.createElement('tr');
      for (const value of [item.id, item.tenant_id || '—', item.status, item.repo_ref + ' :: ' + item.target_file,
                           item.pr_repo ? item.pr_repo + ' #' + item.pr_number : '—', item.reviewer_verdict || '—', item.created_at || '—']) {
        const cell = document.createElement('td'); cell.textContent = value; row.appendChild(cell);
      }
      rows.appendChild(row);
    }
    if (!data.items.length) rows.innerHTML = '<tr><td colspan="7" class="muted">No debates found.</td></tr>';
    message.textContent = `${data.total} debate(s)`;
  } catch (error) {
    message.className = 'status error'; message.textContent = error.message;
  }
});
</script>
</body>
</html>"""


@app.get("/admin", response_class=HTMLResponse, include_in_schema=False)
def admin_dashboard() -> HTMLResponse:
    """Serve the operator UI; debate data still requires an admin key."""
    return HTMLResponse(_ADMIN_DASHBOARD_HTML)


_COMPLETED_DEBATE_STATUSES = ("completed", "merged", "rejected")
_DEBATE_STREAM_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def _public_debate_status(status: str) -> str:
    return "completed" if status in _COMPLETED_DEBATE_STATUSES else status


def _filter_debate_status(query: ORMQuery[DebateSession], status: str) -> ORMQuery[DebateSession]:
    if status == "completed":
        return query.filter(DebateSession.__table__.c.status.in_(_COMPLETED_DEBATE_STATUSES))
    return query.filter_by(status=status)


@app.get(
    "/admin/debates",
    response_model=AdminDebateListResponse,
    responses={401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}, 429: {"model": ErrorResponse}},
)
def list_admin_debates(
    operator_id: str = Depends(require_admin_api_key),
    tenant_filter: str | None = Query(default=None, alias="tenant_id", max_length=128),
    status: str | None = Query(default=None, max_length=32),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> AdminDebateListResponse:
    """List non-sensitive debate summaries across tenants for operators."""
    del operator_id  # authorization and rate limiting are handled by the dependency
    with get_session() as db:
        query = db.query(DebateSession)
        if tenant_filter is not None:
            query = query.filter(DebateSession.tenant_id == tenant_filter)  # type: ignore
        if status is not None:
            query = _filter_debate_status(query, status)
        total = query.count()
        sessions = (
            query.order_by(desc("created_at"))  # type: ignore
            .offset(offset)
            .limit(limit)
            .all()
        )
        return AdminDebateListResponse(
            items=[
                AdminDebateSummary(
                    id=session.id,
                    tenant_id=session.tenant_id,
                    repo_ref=session.repo_ref,
                    target_file=session.target_file,
                    status=_public_debate_status(session.status),
                    merged=session.merged,
                    reviewer_verdict=session.reviewer_verdict,
                    needs_human_review=session.needs_human_review,
                    pr_repo=session.pr_repo,
                    pr_number=session.pr_number,
                    commit_sha=session.commit_sha,
                    created_at=session.created_at.isoformat() if session.created_at else None,
                    updated_at=session.updated_at.isoformat() if session.updated_at else None,
                )
                for session in sessions
            ],
            total=total,
            limit=limit,
            offset=offset,
        )


def _build_round_response(round_: Round) -> RoundResponse:
    patch_answer = None if round_.patch_final_answer is None else clean_llm_text(round_.patch_final_answer)
    review_answer = None if round_.reviewer_final_answer is None else clean_llm_text(round_.reviewer_final_answer)
    return RoundResponse(
        round_num=round_.round_num,
        patch_text=patch_answer or "",
        patch_diff=round_.patch_diff,
        reviewer_text=review_answer or "",
        patch_final_answer=patch_answer,
        reviewer_final_answer=review_answer,
        gate_result=sanitize_dict(round_.gate_result),
        retrieved_example_ids=round_.retrieved_example_ids,
        repo_context_signals=round_.repo_context_signals,
        stop_reason=round_.stop_reason,
        code_extraction_failed=round_.code_extraction_failed,
        reviewer_skipped_counterexample=round_.reviewer_skipped_counterexample,
        reviewer_verdict=round_.reviewer_verdict,
        created_at=round_.created_at.isoformat() if round_.created_at else None,
    )


def _build_debate_response(session: DebateSession, db: Session) -> DebateResponse:
    """Convert a persisted debate and its rounds to the API schema."""
    from backend.github.publication import publication_summary

    cost = session.cost
    publication = publication_summary(session.id, db=db)
    if cost is not None:
        cost.pop("calls_per_key", None)
    return DebateResponse(
        id=session.id,
        repo_ref=session.repo_ref,
        target_file=session.target_file,
        ticket=session.ticket,
        status=_public_debate_status(session.status),
        tenant_id=session.tenant_id,
        merged=session.merged,
        final_gate=sanitize_dict(session.final_gate) if session.final_gate is not None else None,
        cost=cost,
        error_message=redact_paths(sanitize_text(session.error_message)) if session.error_message else None,
        pr_repo=session.pr_repo,
        pr_number=session.pr_number,
        commit_sha=session.commit_sha,
        publication=sanitize_dict(publication) if publication is not None else None,
        webhook_url=session.webhook_url,
        reviewer_verdict=session.reviewer_verdict,
        needs_human_review=session.needs_human_review,
        rounds=[_build_round_response(round_) for round_ in session.rounds],
        created_at=(session.created_at.isoformat() if session.created_at else None),
        updated_at=(session.updated_at.isoformat() if session.updated_at else None),
    )


def _get_debates_summary(tenant_id: str | None = None) -> DebateSummaryResponse:
    with get_session() as db:
        columns = DebateSession.__table__.c
        query = db.query(
            func.count(),
            func.count(case((columns.status == "queued", 1))),
            func.count(case((columns.status == "running", 1))),
            func.count(case((columns.status.in_(_COMPLETED_DEBATE_STATUSES), 1))),
            func.count(case((columns.status == "error", 1))),
            func.count(case((columns.merged.is_(True), 1))),
            func.count(case((columns.reviewer_verdict == "PASS", 1))),
            func.count(case((columns.reviewer_verdict == "ISSUE_FOUND", 1))),
            func.count(case((columns.reviewer_verdict == "INCONCLUSIVE", 1))),
        )
        if tenant_id is not None:
            query = query.filter(columns.tenant_id == tenant_id)

        total, queued, running, completed, error, merged, pass_verdicts, issue_found, inconclusive = query.one()

        cutoff = datetime.now(UTC) - timedelta(seconds=60)
        active_workers = (
            db.query(WorkerHeartbeat)
            .filter(WorkerHeartbeat.__table__.c.last_heartbeat >= cutoff)
            .count()
        )

        return DebateSummaryResponse(
            total_debates=total,
            queued_debates=queued,
            running_debates=running,
            completed_debates=completed,
            error_debates=error,
            merged_count=merged,
            pass_verdicts=pass_verdicts,
            issue_found_verdicts=issue_found,
            inconclusive_verdicts=inconclusive,
            active_workers_count=active_workers,
        )


def _load_debate_events(
    debate_id: str, tenant_id: str | None, sent_rounds_count: int
) -> tuple[list[RoundResponse], dict | None]:
    with get_session() as db:
        query = db.query(DebateSession).filter_by(id=debate_id)
        if tenant_id is not None:
            query = query.filter_by(tenant_id=tenant_id)
        session = query.first()
        if session is None:
            return [], {"detail": "Debate not found"}

        columns = Round.__table__.c
        new_rounds = (
            db.query(Round)
            .filter_by(session_id=debate_id)
            .order_by(columns.round_num, columns.id)
            .offset(sent_rounds_count)
        )
        rounds = [_build_round_response(round_) for round_ in new_rounds]
        status = _public_debate_status(session.status)
        if status not in ("completed", "error"):
            return rounds, None

        return rounds, {
            "id": session.id,
            "status": status,
            "merged": session.merged,
            "reviewer_verdict": session.reviewer_verdict,
            "error_message": redact_paths(sanitize_text(session.error_message)),
            "final_gate": sanitize_dict(session.final_gate) if session.final_gate is not None else None,
            "updated_at": session.updated_at.isoformat() if session.updated_at else None,
        }


async def _stream_debate_events(debate_id: str, tenant_id: str | None = None):
    """Read each poll off the event loop and close its DB session before sending."""
    sent_rounds_count = 0
    last_event = monotonic()
    while True:
        rounds, terminal = await asyncio.to_thread(
            _load_debate_events, debate_id, tenant_id, sent_rounds_count
        )
        sent_rounds_count += len(rounds)
        for round_ in rounds:
            yield f"event: round\ndata: {round_.model_dump_json()}\n\n"

        if terminal is not None:
            event = "error" if "detail" in terminal else "session_complete"
            yield f"event: {event}\ndata: {json.dumps(terminal)}\n\n"
            return

        now = monotonic()
        if rounds:
            last_event = now
        elif now - last_event >= 15:
            yield ": keep-alive\n\n"
            last_event = now

        await asyncio.sleep(1.5)


@app.get(
    "/debates",
    response_model=AdminDebateListResponse,
    responses={401: {"model": ErrorResponse}, 429: {"model": ErrorResponse}},
)
def list_customer_debates(
    tenant_id: str = Depends(require_api_key),
    status: str | None = Query(default=None, max_length=32),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> AdminDebateListResponse:
    """List customer's own debates."""
    with get_session() as db:
        query = db.query(DebateSession).filter_by(tenant_id=tenant_id)
        if status is not None:
            query = _filter_debate_status(query, status)
        total = query.count()
        sessions = (
            query.order_by(desc("created_at"))
            .offset(offset)
            .limit(limit)
            .all()
        )
        return AdminDebateListResponse(
            items=[
                AdminDebateSummary(
                    id=session.id,
                    tenant_id=session.tenant_id,
                    repo_ref=session.repo_ref,
                    target_file=session.target_file,
                    status=_public_debate_status(session.status),
                    merged=session.merged,
                    reviewer_verdict=session.reviewer_verdict,
                    needs_human_review=session.needs_human_review,
                    pr_repo=session.pr_repo,
                    pr_number=session.pr_number,
                    commit_sha=session.commit_sha,
                    created_at=session.created_at.isoformat() if session.created_at else None,
                    updated_at=session.updated_at.isoformat() if session.updated_at else None,
                )
                for session in sessions
            ],
            total=total,
            limit=limit,
            offset=offset,
        )


@app.get(
    "/debates/summary",
    response_model=DebateSummaryResponse,
    responses={401: {"model": ErrorResponse}},
)
def get_customer_summary(
    tenant_id: str = Depends(require_api_key),
) -> DebateSummaryResponse:
    """Summary metrics scoped to the authenticated customer tenant."""
    return _get_debates_summary(tenant_id=tenant_id)


@app.get(
    "/debates/{debate_id}/stream",
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
async def stream_customer_debate(
    debate_id: str,
    tenant_id: str = Depends(require_api_key),
) -> StreamingResponse:
    """SSE stream for watching a customer debate live."""
    return StreamingResponse(
        _stream_debate_events(debate_id=debate_id, tenant_id=tenant_id),
        media_type="text/event-stream",
        headers=_DEBATE_STREAM_HEADERS,
    )


@app.get(
    "/admin/summary",
    response_model=DebateSummaryResponse,
    responses={401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}},
)
def get_admin_summary(
    operator_id: str = Depends(require_admin_api_key),
) -> DebateSummaryResponse:
    """Cross-tenant operator summary metrics."""
    del operator_id
    return _get_debates_summary(tenant_id=None)


@app.get(
    "/admin/debates/{debate_id}",
    response_model=DebateResponse,
    responses={401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
def get_admin_debate(
    debate_id: str,
    operator_id: str = Depends(require_admin_api_key),
) -> DebateResponse:
    """Get any debate session state across tenants for authorized operators."""
    del operator_id
    with get_session() as db:
        session = db.query(DebateSession).filter_by(id=debate_id).first()
        if session is None:
            raise HTTPException(status_code=404, detail="Debate not found")
        return _build_debate_response(session, db)


@app.get(
    "/admin/debates/{debate_id}/stream",
    responses={401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}},
)
async def stream_admin_debate(
    debate_id: str,
    operator_id: str = Depends(require_admin_api_key),
) -> StreamingResponse:
    """SSE stream for operators watching any debate live."""
    del operator_id
    return StreamingResponse(
        _stream_debate_events(debate_id=debate_id, tenant_id=None),
        media_type="text/event-stream",
        headers=_DEBATE_STREAM_HEADERS,
    )


@app.get(
    "/admin/health",
    response_model=AdminHealthResponse,
    responses={401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}},
)
def get_admin_health_details(
    operator_id: str = Depends(require_admin_api_key),
) -> AdminHealthResponse:
    """Detailed worker, sandbox, and circuit-breaker telemetry for operators."""
    del operator_id
    db_ok = False
    db_detail = ""
    workers_list = []
    cutoff = datetime.now(UTC) - timedelta(seconds=60)
    try:
        with get_session() as db:
            for heartbeat in db.query(WorkerHeartbeat).order_by(WorkerHeartbeat.worker_id):
                last_seen = heartbeat.last_heartbeat
                # SQLite returns naive timestamps even for timezone-aware columns.
                if last_seen is not None and last_seen.tzinfo is None:
                    last_seen = last_seen.replace(tzinfo=UTC)
                workers_list.append(
                    WorkerHeartbeatSummary(
                        worker_id=heartbeat.worker_id,
                        hostname=heartbeat.hostname,
                        pid=heartbeat.pid,
                        status=heartbeat.status,
                        active_debate_id=heartbeat.active_debate_id,
                        last_heartbeat=last_seen.isoformat() if last_seen else None,
                        is_alive=last_seen is not None and last_seen >= cutoff,
                    )
                )
        db_ok = True
    except Exception as exc:
        workers_list = []
        db_detail = str(exc)

    sandbox_ok = True
    if settings.USE_CONTAINERIZED_GATE:
        try:
            result = subprocess.run(
                ["docker", "image", "inspect", settings.SANDBOX_IMAGE],
                capture_output=True,
                text=True,
                timeout=5,
            )
            sandbox_ok = result.returncode == 0
        except (FileNotFoundError, subprocess.TimeoutExpired):
            sandbox_ok = False

    overall = "healthy" if (db_ok and sandbox_ok) else "unhealthy"
    details = {}
    if db_detail:
        details["db_error"] = db_detail
    if not sandbox_ok:
        details["sandbox_error"] = f"Image {settings.SANDBOX_IMAGE} not found"

    return AdminHealthResponse(
        status=overall,
        db_reachable=db_ok,
        sandbox_image_present=sandbox_ok,
        active_workers_count=len([w for w in workers_list if w.is_alive]),
        workers=workers_list,
        circuit_breaker_open=metrics.circuit_breaker_state == "open",
        details=details or None,
    )


@app.get(
    "/admin/calibration",
    response_model=AdminCalibrationResponse,
    responses={401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}},
)
def get_admin_calibration(
    operator_id: str = Depends(require_admin_api_key),
) -> AdminCalibrationResponse:
    """Reviewer calibration and evidence metrics snapshot."""
    del operator_id
    with get_session() as db:
        verdict_column = DebateSession.__table__.c.reviewer_verdict
        verdict_counts = dict(
            db.query(verdict_column, func.count())
            .group_by(verdict_column)
            .all()
        )
        total_rounds, max_round_terms, rejections = db.query(
            func.count(),
            func.sum(case((Round.__table__.c.stop_reason.in_(("max_rounds", "max_rounds_reached")), 1), else_=0)),
            func.sum(case((or_(
                Round.__table__.c.reviewer_skipped_counterexample.is_(True),
                Round.__table__.c.reviewer_verdict == "INCONCLUSIVE",
            ), 1), else_=0)),
        ).one()

    total = sum(verdict_counts.values())
    verdict_sample = sum(verdict_counts.get(verdict, 0) for verdict in ("PASS", "ISSUE_FOUND", "INCONCLUSIVE"))
    return AdminCalibrationResponse(
        total_debates=total,
        verdict_sample_size=verdict_sample,
        pass_rate=round(verdict_counts.get("PASS", 0) / verdict_sample, 3) if verdict_sample else 0.0,
        issue_found_rate=round(verdict_counts.get("ISSUE_FOUND", 0) / verdict_sample, 3) if verdict_sample else 0.0,
        inconclusive_rate=round(verdict_counts.get("INCONCLUSIVE", 0) / verdict_sample, 3) if verdict_sample else 0.0,
        avg_rounds=round(total_rounds / total, 2) if total else 0.0,
        max_round_terminations=max_round_terms or 0,
        counterexample_rejections=rejections or 0,
    )



# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@app.post(
    "/debates",
    response_model=CreateDebateResponse,
    status_code=202,
    responses={401: {"model": ErrorResponse}, 429: {"model": ErrorResponse}},
)
def create_debate(
    body: CreateDebateRequest,
    tenant_id: str = Depends(require_api_key),
) -> CreateDebateResponse:
    """Enqueue a new adversarial code review debate.

    Returns immediately with a debate_id and 'queued' status.
    The debate runs asynchronously via the worker process.

    Defined as `def`, not `async def`, on purpose: get_session() is a
    synchronous SQLAlchemy session (psycopg2-binary has no async driver
    in requirements.txt). A blocking DB call inside an `async def`
    endpoint runs directly on FastAPI's single event loop thread and
    stalls every other in-flight request for its duration. A plain `def`
    endpoint is automatically dispatched to Starlette's threadpool
    instead, so a slow query here can never freeze the whole server.
    """
    debate_id = str(uuid.uuid4())
    if body.github_installation_id is not None and (
        github_installation_tenant(body.github_installation_id) != tenant_id
    ):
        raise HTTPException(status_code=403, detail="GitHub installation is unavailable to this tenant")
    encrypted_model_api_key = None
    if body.model_api_key is not None:
        from backend.accounts.credentials import encrypt_secret
        try:
            encrypted_model_api_key = encrypt_secret(body.model_api_key.get_secret_value())
        except RuntimeError:
            logger.error("debate_model_key_encryption_unavailable", debate_id=debate_id)
            raise HTTPException(status_code=503, detail="Model credential storage is unavailable") from None

    with get_session() as db:
        from backend.accounts.tenants import reserve_review

        reserve_review(db, tenant_id, direct_api=True)
        session = DebateSession(
            id=debate_id,
            repo_ref=body.repo_ref,
            target_file=body.target_file,
            ticket=body.ticket,
            status="queued",
            tenant_id=tenant_id,
            pr_repo=body.pr_repo,
            pr_number=body.pr_number,
            commit_sha=body.commit_sha,
            pr_branch=body.pr_branch,
            pr_author=body.pr_author,
            github_installation_id=body.github_installation_id,
            webhook_url=body.webhook_url,
            model_provider=body.model_provider,
            model_name=body.model_name,
            model_api_key_encrypted=encrypted_model_api_key,
        )
        db.add(session)
        record_queued_entry(db, session, "API")

    logger.info(
        "debate_enqueued",
        debate_id=debate_id,
        tenant_id=tenant_id,
        repo_ref=body.repo_ref,
        target_file=body.target_file,
        pr_repo=body.pr_repo,
        pr_number=body.pr_number,
        has_webhook=bool(body.webhook_url),
    )

    return CreateDebateResponse(debate_id=debate_id, status="queued")


@app.get(
    "/debates/{debate_id}",
    response_model=DebateResponse,
    responses={
        401: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        429: {"model": ErrorResponse},
    },
)
def get_debate(
    debate_id: str,
    tenant_id: str = Depends(require_api_key),
) -> DebateResponse:
    """Get the current state of a debate, including rounds and gate results.

    Also `def`, not `async def` — same reasoning as create_debate above.
    """
    with get_session() as db:
        session = db.query(DebateSession).filter_by(id=debate_id, tenant_id=tenant_id).first()
        if session is None:
            raise HTTPException(status_code=404, detail="Debate not found")
        return _build_debate_response(session, db)


@app.get("/livez", status_code=204, include_in_schema=False)
async def livez() -> Response:
    """Check that the API event loop can answer requests."""
    return Response(status_code=204)


@app.get("/healthz", response_model=HealthResponse, responses={503: {"model": HealthResponse}})
def healthz(response: Response) -> HealthResponse:
    """Liveness and readiness check.

    Checks:
    - Database is reachable
    - Sandbox container image is present (if containerized gate is enabled)

    Also `def`, not `async def` — this one blocks on BOTH a DB round-trip
    and a `docker image inspect` subprocess call (up to a 5s timeout). As
    an `async def`, a slow Docker daemon would stall the entire API for
    up to 5 seconds on every single health check — exactly the failure
    mode a liveness probe exists to catch, not cause.
    """
    db_ok = False
    db_detail = ""
    try:
        with get_session() as db:
            db.execute(text("SELECT 1"))
            db_ok = True
    except Exception:
        db_detail = "Database unavailable"
        logger.warning("healthz_database_unavailable")

    sandbox_ok = True
    if settings.USE_CONTAINERIZED_GATE:
        try:
            result = subprocess.run(
                ["docker", "image", "inspect", settings.SANDBOX_IMAGE],
                capture_output=True,
                text=True,
                timeout=5,
            )
            sandbox_ok = result.returncode == 0
        except (FileNotFoundError, subprocess.TimeoutExpired):
            sandbox_ok = False

    overall = "healthy" if (db_ok and sandbox_ok) else "unhealthy"
    if overall == "unhealthy":
        response.status_code = 503
    details = {}
    if db_detail:
        details["db_error"] = db_detail
    if not sandbox_ok:
        details["sandbox_error"] = f"Image {settings.SANDBOX_IMAGE} not found"

    return HealthResponse(
        status=overall,
        db_reachable=db_ok,
        sandbox_image_present=sandbox_ok,
        details=details or None,
    )


@app.get("/metrics")
async def metrics_endpoint(
    request: Request,
    authorization: str = Header(default=""),
    x_api_key: str = Header(default=""),
) -> Response:
    """Prometheus-compatible metrics endpoint."""
    prefix, _, bearer = authorization.partition(" ")
    if not (
        settings.METRICS_BEARER_TOKEN and prefix.casefold() == "bearer"
        and hmac.compare_digest(settings.METRICS_BEARER_TOKEN.encode(), bearer.encode())
    ):
        await require_admin_api_key(request, x_api_key)
    return Response(
        content=metrics.prometheus_text(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


# ---------------------------------------------------------------------------
# Serve Web Frontend SPA if built
# ---------------------------------------------------------------------------
_web_dist_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "web", "dist")
if os.path.isdir(_web_dist_dir):
    app.mount("/assets", StaticFiles(directory=os.path.join(_web_dist_dir, "assets")), name="assets")

    @app.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def serve_spa():
        index_file = os.path.join(_web_dist_dir, "index.html")
        if os.path.exists(index_file):
            with open(index_file, encoding="utf-8") as f:
                return HTMLResponse(content=f.read())
        return HTMLResponse("<h1>Janus Web Dashboard build not found</h1>", status_code=404)

