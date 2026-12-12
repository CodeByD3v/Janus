"""Shared database-backed credentials and transactional tenant admission."""

from __future__ import annotations

import hashlib
import secrets
import time
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from backend.runtime.config import settings
from storage.db import get_session
from storage.models import DebateSession, PublicRequestBucket, TenantAccount, TenantCredential


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def insert_once(db: Session, model, values: dict) -> None:
    dialect = db.get_bind().dialect.name
    if dialect not in {"sqlite", "postgresql"}:
        raise RuntimeError("Tenant controls require SQLite or PostgreSQL")
    insert = sqlite_insert if dialect == "sqlite" else pg_insert
    db.execute(insert(model).values(**values).on_conflict_do_nothing())


def locked_account(db: Session, tenant_id: str) -> TenantAccount:
    insert_once(db, TenantAccount, {"tenant_id": tenant_id})
    # A no-op UPDATE acquires a write lock on SQLite as well as PostgreSQL.
    # Every quota, credential and billing mutation takes this same lock.
    db.execute(update(TenantAccount).where(TenantAccount.tenant_id == tenant_id).values(tenant_id=tenant_id))
    return db.execute(select(TenantAccount).where(TenantAccount.tenant_id == tenant_id).execution_options(populate_existing=True)).scalar_one()


def require_active(account: TenantAccount) -> None:
    if account.status != "active":
        raise HTTPException(403, "Tenant account is disabled")


def limits(account: TenantAccount) -> tuple[int, int]:
    if account.tier == "pro":
        return settings.PRO_MONTHLY_REVIEWS, settings.PRO_CONCURRENT_REVIEWS
    return settings.FREE_MONTHLY_REVIEWS, settings.FREE_CONCURRENT_REVIEWS


def reserve_review(db: Session, tenant_id: str, *, direct_api: bool = False) -> None:
    """Reserve in the SAME transaction as queue insertion; rollback refunds it."""
    account = locked_account(db, tenant_id)
    require_active(account)
    if settings.PUBLIC_ONBOARDING_ENABLED and tenant_id.startswith("github:") and not account.self_serve:
        raise HTTPException(403, "Complete GitHub onboarding before requesting reviews")
    if direct_api and account.self_serve:
        raise HTTPException(403, "Self-serve accounts submit reviews through their GitHub installation")
    month = datetime.now(UTC).strftime("%Y-%m")
    if account.usage_month != month:
        account.usage_month, account.reviews_used = month, 0
    monthly, concurrent = limits(account)
    active = db.scalar(select(func.count()).select_from(DebateSession).where(
        DebateSession.__table__.c.tenant_id == tenant_id,
        DebateSession.__table__.c.status.in_(("queued", "running")),
    )) or 0
    if account.reviews_used >= monthly:
        raise HTTPException(429, "Monthly review quota exhausted")
    if active >= concurrent:
        raise HTTPException(429, "Concurrent review quota exhausted")
    account.reviews_used += 1


def issue_key(db: Session, tenant_id: str) -> str:
    account = locked_account(db, tenant_id)
    require_active(account)
    # Rotation revokes every prior self-serve credential atomically.
    db.execute(update(TenantCredential).where(TenantCredential.tenant_id == tenant_id).values(revoked=True))
    raw = "janus_" + secrets.token_urlsafe(48)
    db.add(TenantCredential(key_hash=digest(raw), tenant_id=tenant_id))
    return raw


def credential_tenant(raw: str) -> str | None:
    if not raw.startswith("janus_") or len(raw) > 1024:
        return None
    with get_session() as db:
        return db.scalar(select(TenantCredential.tenant_id).join(TenantAccount).where(
            TenantCredential.key_hash == digest(raw), TenantCredential.revoked.is_(False),
            TenantAccount.status == "active",
        ))


def account_enabled(tenant_id: str) -> bool:
    with get_session() as db:
        account = db.get(TenantAccount, tenant_id)
        return account is None or account.status == "active"


def public_rate_limit(identity: str, *, limit: int = 10, seconds: int = 600) -> None:
    """Shared fixed-window limiter; never trust caller-supplied forwarding headers."""
    window = int(time.time()) // seconds
    key = digest(identity)
    with get_session() as db:
        insert_once(db, PublicRequestBucket, {"key": key, "window": window, "count": 0})
        db.execute(update(PublicRequestBucket).where(PublicRequestBucket.key == key,
                   PublicRequestBucket.window != window).values(window=window, count=0))
        changed = db.execute(update(PublicRequestBucket).where(
            PublicRequestBucket.key == key, PublicRequestBucket.count < limit,
        ).values(count=PublicRequestBucket.count + 1)).rowcount
        if changed != 1:
            raise HTTPException(429, "Too many requests; try again later")
        # Keep public abuse bookkeeping bounded in persistent storage.
        db.query(PublicRequestBucket).filter(PublicRequestBucket.window < window - 2).delete()
