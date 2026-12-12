"""
api/schemas.py — Pydantic request/response models for the API.

All API input validation and output serialization goes through these
models. No raw dicts flow through the API layer.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator

from backend.sandbox.path_safety import looks_like_path_traversal, validate_repo_ref

# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

_PR_REPO_PATTERN = re.compile(r"^[\w.-]+/[\w.-]+$")


class CreateDebateRequest(BaseModel):
    """Body of POST /debates.

    pr_repo/pr_number/commit_sha and webhook_url are all optional and
    independent (GAP 17 / TASK 18) — a request with none of them set
    behaves exactly as it did before this feature existed. If provided,
    the completed debate's outcome is posted as a PR comment and/or a
    webhook POST — see backend/notifications/service.py.
    """

    repo_ref: str = Field(
        ...,
        min_length=1,
        max_length=512,
        description="Path or reference to the repo to review",
    )
    target_file: str = Field(
        ...,
        min_length=1,
        max_length=512,
        description="Relative path to the file to patch",
    )
    ticket: str = Field(
        ...,
        min_length=1,
        max_length=4096,
        description="Description of the bug or feature to fix",
    )
    pr_repo: str | None = Field(
        default=None,
        max_length=256,
        description="'owner/repo' — required together with pr_number to post a PR comment",
    )
    pr_number: int | None = Field(
        default=None,
        gt=0,
        description="Pull request number — required together with pr_repo",
    )
    commit_sha: str | None = Field(
        default=None,
        max_length=64,
        description="Optional commit SHA the debate ran against, for reference only",
    )
    pr_branch: str | None = Field(
        default=None,
        max_length=256,
        description="Pull-request head branch used by auto-merge allowlists",
    )
    pr_author: str | None = Field(
        default=None,
        max_length=256,
        description="Pull-request author used by auto-merge allowlists",
    )
    github_installation_id: int | None = Field(
        default=None,
        gt=0,
        description="GitHub App installation owning this repository",
    )
    webhook_url: str | None = Field(
        default=None,
        max_length=2048,
        description="If set (or DEFAULT_WEBHOOK_URL is configured server-side), "
        "a JSON summary is POSTed here when the debate completes",
    )
    model_provider: str | None = Field(
        default=None,
        max_length=32,
        description="LLM provider: 'google', 'openai', 'anthropic', 'groq', etc.",
    )
    model_name: str | None = Field(
        default=None,
        max_length=128,
        description="Model name within the provider (e.g. 'gpt-4o', 'claude-sonnet-4-20250514')",
    )
    model_api_key: SecretStr | None = Field(
        default=None,
        description="Optional BYOK key; encrypted before database persistence and never returned",
    )

    @field_validator("repo_ref")
    @classmethod
    def _validate_repo_ref_allowed(cls, v: str) -> str:
        """Fail-fast, authoritative check (GAP: repo_ref had NO validation
        at all — any authenticated caller could point Janus at an
        arbitrary filesystem path). See backend/sandbox/path_safety.py — this is the
        same allowlist check re-applied defensively in orchestrator.py
        before sandbox_copy(), not a check that exists only here."""
        try:
            validate_repo_ref(v)
        except ValueError as e:
            raise ValueError(str(e)) from None
        return v

    @field_validator("target_file")
    @classmethod
    def _validate_target_file_not_obviously_malicious(cls, v: str) -> str:
        """Best-effort denylist pre-check (no sandbox exists yet at
        request-validation time, so this can't be the authoritative
        resolve()+is_relative_to() check — that happens in
        orchestrator.py once the sandbox path is known). Rejects the
        obvious cases (absolute paths, '..' components) fast, with a 422,
        instead of queuing a debate that fails deep in the worker."""
        if looks_like_path_traversal(v):
            raise ValueError(
                "target_file must be a relative path with no '..' components"
            )
        return v

    @field_validator("pr_repo")
    @classmethod
    def _validate_pr_repo_format(cls, v: str | None) -> str | None:
        if v is not None and not _PR_REPO_PATTERN.match(v):
            raise ValueError("pr_repo must look like 'owner/repo'")
        return v

    @field_validator("webhook_url")
    @classmethod
    def _validate_webhook_scheme(cls, v: str | None) -> str | None:
        if v is not None and not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError("webhook_url must start with http:// or https://")
        return v

    @model_validator(mode="after")
    def _pr_repo_and_number_together(self) -> CreateDebateRequest:
        if (self.pr_repo is None) != (self.pr_number is None):
            raise ValueError("pr_repo and pr_number must be provided together, or not at all")
        if self.model_api_key is not None:
            if not self.model_provider or not self.model_name:
                raise ValueError("model_api_key requires model_provider and model_name")
            if self.model_provider == "google":
                raise ValueError("model_api_key is only supported for non-Google providers")
        return self

    @field_validator("model_provider")
    @classmethod
    def _validate_model_provider(cls, v: str | None) -> str | None:
        if v is not None:
            from backend.runtime.config import SUPPORTED_PROVIDERS
            if v not in SUPPORTED_PROVIDERS:
                raise ValueError(f"Unsupported provider '{v}'. Supported: {sorted(SUPPORTED_PROVIDERS)}")
        return v


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------


class CreateDebateResponse(BaseModel):
    """Response from POST /debates."""

    debate_id: str
    status: str


class GateCheckResult(BaseModel):
    check: str
    passed: bool
    detail: str = ""


class RoundResponse(BaseModel):
    """A single round within a debate."""

    round_num: int
    patch_text: str = ""
    patch_diff: str | None = None
    reviewer_text: str = ""
    patch_final_answer: str | None = None
    reviewer_final_answer: str | None = None
    gate_result: dict[str, Any] | None = None
    retrieved_example_ids: list[str] = Field(default_factory=list)
    repo_context_signals: dict[str, Any] = Field(default_factory=dict)
    stop_reason: str | None = None
    code_extraction_failed: bool = False
    reviewer_skipped_counterexample: bool = False
    reviewer_verdict: str | None = None
    created_at: str | None = None


class DebateResponse(BaseModel):
    """Full debate state returned by GET /debates/{id}."""

    id: str
    repo_ref: str
    target_file: str
    ticket: str
    status: str
    tenant_id: str | None = None
    merged: bool | None = None
    final_gate: dict[str, Any] | None = None
    cost: dict[str, Any] | None = None
    error_message: str | None = None
    pr_repo: str | None = None
    pr_number: int | None = None
    commit_sha: str | None = None
    publication: dict[str, Any] | None = None
    webhook_url: str | None = None
    reviewer_verdict: str | None = None
    needs_human_review: bool | None = None
    rounds: list[RoundResponse] = Field(default_factory=list)
    created_at: str | None = None
    updated_at: str | None = None


class HealthResponse(BaseModel):
    """Response from GET /healthz."""

    status: str
    db_reachable: bool
    sandbox_image_present: bool
    details: dict[str, str] | None = None


class AdminDebateSummary(BaseModel):
    """Non-sensitive cross-tenant summary for authorized operators."""

    id: str
    tenant_id: str | None = None
    repo_ref: str
    target_file: str
    status: str
    merged: bool | None = None
    reviewer_verdict: str | None = None
    needs_human_review: bool | None = None
    pr_repo: str | None = None
    pr_number: int | None = None
    commit_sha: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


class AdminDebateListResponse(BaseModel):
    """Paginated admin debate listing."""

    items: list[AdminDebateSummary] = Field(default_factory=list)
    total: int
    limit: int
    offset: int


class DebateSummaryResponse(BaseModel):
    """Summary metrics for customer or admin overview dashboard."""

    total_debates: int
    queued_debates: int
    running_debates: int
    completed_debates: int
    error_debates: int
    merged_count: int
    pass_verdicts: int
    issue_found_verdicts: int
    inconclusive_verdicts: int
    active_workers_count: int = 0


class WorkerHeartbeatSummary(BaseModel):
    """Liveness summary for a single worker node."""

    worker_id: str
    hostname: str
    pid: int
    status: str
    active_debate_id: str | None = None
    last_heartbeat: str | None = None
    is_alive: bool = True


class AdminHealthResponse(BaseModel):
    """Detailed system health for operator console."""

    status: str
    db_reachable: bool
    sandbox_image_present: bool
    active_workers_count: int
    workers: list[WorkerHeartbeatSummary] = Field(default_factory=list)
    circuit_breaker_open: bool = Field(False, description="Circuit breaker state in the API process")
    details: dict[str, Any] | None = None


class AdminCalibrationResponse(BaseModel):
    """Reviewer calibration and evidence acceptance statistics."""

    total_debates: int
    verdict_sample_size: int = 0
    pass_rate: float
    issue_found_rate: float
    inconclusive_rate: float
    avg_rounds: float
    max_round_terminations: int
    counterexample_rejections: int = Field(description="Rounds with skipped counterexamples or inconclusive verdicts")
    details: dict[str, Any] = Field(default_factory=dict)


class ErrorResponse(BaseModel):
    """Standard error response."""

    detail: str

