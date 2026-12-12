"""
storage/models.py — ORM models for debate persistence.

Provides DebateSession and Round models that capture the full lifecycle
of an adversarial code review debate, including per-round retrieval metadata,
gate results, and cost tracking.

Uses SQLAlchemy 2.0-style declarative models. Supports both SQLite (dev)
and PostgreSQL (prod) via the DATABASE_URL config.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    """Base class for all ORM models.

    __allow_unmapped__ = True is SQLAlchemy's own documented escape hatch
    for exactly this file's style: legacy `Column()` assignments paired
    with plain type annotations (`str`, `Optional[str]`, `list[Round]`,
    etc.) instead of the newer `Mapped[...]` generic wrapper. Without
    this, SQLAlchemy 2.0's declarative scanner raises
    `MappedAnnotationError` on the `relationship()` fields below, since
    it expects `Mapped[]` to signal "this annotation is ORM-mapped."
    Setting this here means every field in this file keeps its current
    (legacy but valid) style rather than requiring every single
    annotation across both models to be rewritten as Mapped[...].
    """

    __allow_unmapped__ = True


class GithubInstallation(Base):
    __tablename__ = "github_installations"
    id: int = Column(Integer, primary_key=True, autoincrement=True)  # type: ignore[assignment]
    installation_id: int = Column(Integer, nullable=False, unique=True, index=True)  # type: ignore[assignment]
    account_login: str = Column(String(256), nullable=False)  # type: ignore[assignment]
    account_type: str = Column(String(32), nullable=False)  # type: ignore[assignment]  # 'User' or 'Organization'
    account_id: str | None = Column(String(32))  # type: ignore[assignment]
    tenant_id: str | None = Column(String(128), nullable=True)  # type: ignore[assignment]
    created_at: datetime = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))  # type: ignore[assignment]


class GithubWebhookDelivery(Base):
    """Committed in the same transaction as the delivery's side effect."""

    __tablename__ = "github_webhook_deliveries"
    payload_digest: str = Column(String(64), primary_key=True)  # type: ignore[assignment]
    delivery_id: str | None = Column(String(128), unique=True)  # type: ignore[assignment]
    debate_id: str | None = Column(String(36), index=True)  # type: ignore[assignment]
    auto_merge_allowed: bool = Column(Boolean, nullable=False, default=False)  # type: ignore[assignment]
    apply_patch_allowed: bool = Column(Boolean, nullable=False, default=False)  # type: ignore[assignment]
    patch_base_sha: str | None = Column(String(64))  # type: ignore[assignment]


class PatchPublication(Base):
    """Durable proposal and publication outcome, distinct from the debate gate."""

    __tablename__ = "patch_publications"
    session_id: str = Column(String(36), ForeignKey("debate_sessions.id", ondelete="CASCADE"), primary_key=True)  # type: ignore[assignment]
    files_json: str = Column(Text, nullable=False)  # type: ignore[assignment]
    status: str = Column(String(32), nullable=False, default="proposed")  # type: ignore[assignment]
    published_sha: str | None = Column(String(64))  # type: ignore[assignment]
    gate_json: str | None = Column(Text)  # type: ignore[assignment]
    error: str | None = Column(String(256))  # type: ignore[assignment]
    recovery_at: int | None = Column(BigInteger)  # type: ignore[assignment]
    recovery_attempts: int = Column(Integer, nullable=False, default=0, server_default="0")  # type: ignore[assignment]


class TenantAccount(Base):
    __tablename__ = "tenant_accounts"
    tenant_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    self_serve: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(24), default="active")
    tier: Mapped[str] = mapped_column(String(24), default="free")
    usage_month: Mapped[str] = mapped_column(String(7), default="")
    reviews_used: Mapped[int] = mapped_column(Integer, default=0)
    stripe_customer: Mapped[str | None] = mapped_column(String(128), unique=True)
    stripe_subscription: Mapped[str | None] = mapped_column(String(128), unique=True)
    subscription_status: Mapped[str | None] = mapped_column(String(32))
    checkout_id: Mapped[str | None] = mapped_column(String(128))
    terms_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TenantCredential(Base):
    __tablename__ = "tenant_credentials"
    key_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenant_accounts.tenant_id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)


class OnboardingState(Base):
    __tablename__ = "onboarding_states"
    state_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    browser_hash: Mapped[str] = mapped_column(String(64))
    verifier_encrypted: Mapped[str] = mapped_column(Text)
    installation_id: Mapped[int] = mapped_column(Integer)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PublicRequestBucket(Base):
    __tablename__ = "public_request_buckets"
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    window: Mapped[int] = mapped_column(Integer)
    count: Mapped[int] = mapped_column(Integer, default=0)


class BillingEvent(Base):
    __tablename__ = "billing_events"
    event_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))


class DebateSession(Base):
    """A single adversarial code review debate."""

    __tablename__ = "debate_sessions"

    id: str = Column(String(36), primary_key=True)  # type: ignore[assignment]
    repo_ref: str = Column(String(512), nullable=False)  # type: ignore[assignment]
    target_file: str = Column(String(512), nullable=False)  # type: ignore[assignment]
    ticket: str = Column(Text, nullable=False)  # type: ignore[assignment]
    status: str = Column(  # type: ignore[assignment]
        String(32), nullable=False, default="queued", index=True
    )
    tenant_id: str | None = Column(String(128), nullable=True)  # type: ignore[assignment]
    merged: bool | None = Column(Boolean, nullable=True)  # type: ignore[assignment]
    final_gate_json: str | None = Column(Text, nullable=True)  # type: ignore[assignment]
    cost_json: str | None = Column(Text, nullable=True)  # type: ignore[assignment]
    error_message: str | None = Column(Text, nullable=True)  # type: ignore[assignment]
    sandbox_path: str | None = Column(String(512), nullable=True)  # type: ignore[assignment]
    # GAP 17 / TASK 18 — optional, all independent of each other and of
    # everything else here. A session with none of these set behaves
    # exactly as it did before this feature existed (see notifications.py).
    pr_repo: str | None = Column(String(256), nullable=True)  # type: ignore[assignment]
    pr_number: int | None = Column(Integer, nullable=True)  # type: ignore[assignment]
    commit_sha: str | None = Column(String(64), nullable=True)  # type: ignore[assignment]
    pr_branch: str | None = Column(String(256), nullable=True)  # type: ignore[assignment]
    pr_author: str | None = Column(String(256), nullable=True)  # type: ignore[assignment]
    github_installation_id: int | None = Column(Integer, nullable=True, index=True)  # type: ignore[assignment]
    webhook_url: str | None = Column(String(2048), nullable=True)  # type: ignore[assignment]
    # Janus 2.0 — Reviewer-first verdict tracking.
    # reviewer_verdict stores the final verdict from the last review round:
    # "PASS", "ISSUE_FOUND", or "INCONCLUSIVE".
    # needs_human_review is True when any round returned INCONCLUSIVE.
    reviewer_verdict: str | None = Column(String(32), nullable=True)  # type: ignore[assignment]
    needs_human_review: bool | None = Column(Boolean, nullable=True, default=False)  # type: ignore[assignment]
    # Janus 2.0 — model configuration used for this debate (Phase 5 BYOK)
    model_provider: str | None = Column(String(32), nullable=True)  # type: ignore[assignment]
    model_name: str | None = Column(String(128), nullable=True)  # type: ignore[assignment]
    model_api_key_encrypted: str | None = Column(Text, nullable=True)  # type: ignore[assignment]
    created_at: datetime = Column(
  # type: ignore[assignment]
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    updated_at: datetime = Column(  # type: ignore[assignment]
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    # No type annotation here on purpose: with __allow_unmapped__ = True,
    # a plain `list[Round]` annotation confuses SQLAlchemy's collection-
    # type detection for relationship() specifically (it silently forces
    # uselist=False even when uselist=True is passed explicitly) — this
    # was hit and verified during testing, not a hypothetical. Leaving
    # this unannotated and relying on `uselist=True` below is the
    # reliable way to get a real one-to-many collection here.
    rounds = relationship(  # type: ignore[assignment]
        "Round",
        back_populates="session",
        order_by="Round.round_num",
        uselist=True,
    )

    __table_args__ = (Index("ix_debate_sessions_status_created", "status", "created_at"),)

    @property
    def final_gate(self) -> dict[str, Any] | None:
        if self.final_gate_json:
            return json.loads(self.final_gate_json)  # type: ignore
        return None

    @final_gate.setter
    def final_gate(self, value: dict[str, Any] | None) -> None:
        self.final_gate_json = json.dumps(value) if value else None

    @property
    def cost(self) -> dict[str, Any] | None:
        if self.cost_json:
            return json.loads(self.cost_json)  # type: ignore
        return None

    @cost.setter
    def cost(self, value: dict[str, Any] | None) -> None:
        self.cost_json = json.dumps(value) if value else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "repo_ref": self.repo_ref,
            "target_file": self.target_file,
            "ticket": self.ticket,
            "status": self.status,
            "tenant_id": self.tenant_id,
            "merged": self.merged,
            "final_gate": self.final_gate,
            "cost": self.cost,
            "error_message": self.error_message,
            "pr_repo": self.pr_repo,
            "pr_number": self.pr_number,
            "commit_sha": self.commit_sha,
            "pr_branch": self.pr_branch,
            "pr_author": self.pr_author,
            "webhook_url": self.webhook_url,
            "reviewer_verdict": self.reviewer_verdict,
            "needs_human_review": self.needs_human_review,
            "model_provider": self.model_provider,
            "model_name": self.model_name,
            "rounds": [r.to_dict() for r in self.rounds],
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class DebateEvent(Base):
    """Append-only updates to a node in a debate's workflow."""

    __tablename__ = "debate_events"
    __table_args__ = (
        Index("ix_debate_events_session_id_seq", "session_id", "id"),
        {"sqlite_autoincrement": True},
    )

    id: int = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)  # type: ignore[assignment]
    session_id: str = Column(String(36), ForeignKey("debate_sessions.id", ondelete="CASCADE"), nullable=False)  # type: ignore[assignment]
    node_id: str = Column(String(128), nullable=False)  # type: ignore[assignment]
    kind: str = Column(String(32), nullable=False)  # type: ignore[assignment]
    status: str = Column(String(24), nullable=False)  # type: ignore[assignment]
    round_num: int | None = Column(Integer)  # type: ignore[assignment]
    label: str = Column(String(128), nullable=False)  # type: ignore[assignment]
    parents_json: str = Column(Text, nullable=False)  # type: ignore[assignment]
    started_at: datetime | None = Column(DateTime(timezone=True))  # type: ignore[assignment]
    finished_at: datetime | None = Column(DateTime(timezone=True))  # type: ignore[assignment]
    duration_ms: int | None = Column(Integer)  # type: ignore[assignment]
    summary_json: str = Column(Text, nullable=False)  # type: ignore[assignment]
    detail_json: str = Column(Text, nullable=False)  # type: ignore[assignment]
    created_at: datetime = Column(DateTime(timezone=True), nullable=False)  # type: ignore[assignment]


class Round(Base):
    """A single round within a debate session."""

    __tablename__ = "debate_rounds"

    id: int = Column(Integer, primary_key=True, autoincrement=True)  # type: ignore[assignment]
    session_id: str = Column(  # type: ignore[assignment]
        String(36), ForeignKey("debate_sessions.id"), nullable=False, index=True
    )
    round_num: int = Column(Integer, nullable=False)  # type: ignore[assignment]
    patch_text: str = Column(Text, nullable=False, default="")  # type: ignore[assignment]
    patch_diff: str | None = Column(Text, nullable=True)  # type: ignore[assignment]
    reviewer_text: str = Column(Text, nullable=False, default="")  # type: ignore[assignment]
    patch_final_answer: str | None = Column(Text)  # type: ignore[assignment]
    reviewer_final_answer: str | None = Column(Text)  # type: ignore[assignment]
    review_details_json: str | None = Column(Text)  # type: ignore[assignment]
    gate_result_json: str | None = Column(Text, nullable=True)  # type: ignore[assignment]
    retrieved_example_ids_json: str | None = Column(Text, nullable=True)  # type: ignore[assignment]
    repo_context_signals_json: str | None = Column(Text, nullable=True)  # type: ignore[assignment]
    stop_reason: str | None = Column(String(64), nullable=True)  # type: ignore[assignment]
    code_extraction_failed: bool = Column(  # type: ignore[assignment]
        Boolean, nullable=False, default=False
    )
    reviewer_skipped_counterexample: bool = Column(  # type: ignore[assignment]
        Boolean, nullable=False, default=False
    )
    # Janus 2.0 — the Reviewer's verdict for this round
    reviewer_verdict: str | None = Column(String(32), nullable=True)  # type: ignore[assignment]
    created_at: datetime = Column(  # type: ignore[assignment]
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    # See the matching note on DebateSession.rounds above — no annotation
    # here on purpose.
    session = relationship(  # type: ignore[assignment]
        "DebateSession", back_populates="rounds", uselist=False
    )

    @property
    def gate_result(self) -> dict[str, Any] | None:
        if self.gate_result_json:
            return json.loads(self.gate_result_json)  # type: ignore
        return None

    @gate_result.setter
    def gate_result(self, value: dict[str, Any] | None) -> None:
        self.gate_result_json = json.dumps(value) if value else None

    @property
    def retrieved_example_ids(self) -> list[str]:
        if self.retrieved_example_ids_json:
            return json.loads(self.retrieved_example_ids_json)  # type: ignore
        return []

    @retrieved_example_ids.setter
    def retrieved_example_ids(self, value: list[str]) -> None:
        self.retrieved_example_ids_json = json.dumps(value)

    @property
    def repo_context_signals(self) -> dict[str, Any]:
        if self.repo_context_signals_json:
            return json.loads(self.repo_context_signals_json)  # type: ignore
        return {}

    @repo_context_signals.setter
    def repo_context_signals(self, value: dict[str, Any]) -> None:
        self.repo_context_signals_json = json.dumps(value)

    def to_dict(self) -> dict[str, Any]:
        return {
            "round_num": self.round_num,
            "patch_text": self.patch_text,
            "patch_diff": self.patch_diff,
            "reviewer_text": self.reviewer_text,
            "patch_final_answer": self.patch_final_answer,
            "reviewer_final_answer": self.reviewer_final_answer,
            "review_details": json.loads(self.review_details_json) if self.review_details_json else None,
            "gate_result": self.gate_result,
            "retrieved_example_ids": self.retrieved_example_ids,
            "repo_context_signals": self.repo_context_signals,
            "stop_reason": self.stop_reason,
            "code_extraction_failed": self.code_extraction_failed,
            "reviewer_skipped_counterexample": self.reviewer_skipped_counterexample,
            "reviewer_verdict": self.reviewer_verdict,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class WorkerHeartbeat(Base):
    """Tracks active worker liveness, current debate, and heartbeat status."""

    __tablename__ = "worker_heartbeats"

    worker_id: str = Column(String(128), primary_key=True)  # type: ignore[assignment]
    hostname: str = Column(String(256), nullable=False)  # type: ignore[assignment]
    pid: int = Column(Integer, nullable=False)  # type: ignore[assignment]
    status: str = Column(String(32), nullable=False, default="idle")  # type: ignore[assignment]
    active_debate_id: str | None = Column(String(36), nullable=True)  # type: ignore[assignment]
    last_heartbeat: datetime = Column(  # type: ignore[assignment]
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "worker_id": self.worker_id,
            "hostname": self.hostname,
            "pid": self.pid,
            "status": self.status,
            "active_debate_id": self.active_debate_id,
            "last_heartbeat": self.last_heartbeat.isoformat() if self.last_heartbeat else None,
        }

