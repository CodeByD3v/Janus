"""GitHub-owner-verified provisioning and tenant account controls."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import quote, urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, select

from api.auth import require_admin_api_key, require_api_key
from backend.accounts.credentials import decrypt_secret, encrypt_secret
from backend.accounts.tenants import (
    digest,
    issue_key,
    limits,
    locked_account,
    public_rate_limit,
    require_active,
)
from backend.runtime.config import settings
from storage.db import get_session
from storage.models import (
    DebateEvent,
    DebateSession,
    GithubInstallation,
    GithubWebhookDelivery,
    OnboardingState,
    PatchPublication,
    Round,
    TenantCredential,
)

router = APIRouter(tags=["accounts"])
_COOKIE = "janus_onboarding"


def _enabled() -> None:
    if not settings.PUBLIC_ONBOARDING_ENABLED:
        raise HTTPException(404, "Public onboarding is disabled")


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"


@router.get("/onboarding")
def onboarding_info():
    _enabled()
    return {
        "install_url": f"https://github.com/apps/{quote(settings.GITHUB_APP_SLUG, safe='')}/installations/new",
        "privacy_url": settings.PUBLIC_PRIVACY_URL, "terms_url": settings.PUBLIC_TERMS_URL,
        "abuse_contact": settings.PUBLIC_ABUSE_CONTACT,
        "plans": {"free": {"monthly_reviews": settings.FREE_MONTHLY_REVIEWS,
                            "concurrent_reviews": settings.FREE_CONCURRENT_REVIEWS},
                  "pro": {"monthly_reviews": settings.PRO_MONTHLY_REVIEWS,
                           "concurrent_reviews": settings.PRO_CONCURRENT_REVIEWS}},
        "billing_available": bool(settings.STRIPE_SECRET_KEY and settings.STRIPE_PRO_PRICE_ID),
    }


class BeginOnboarding(BaseModel):
    installation_id: int = Field(gt=0, lt=2**31)
    accept_terms: bool


@router.post("/onboarding/github/start")
def begin_onboarding(body: BeginOnboarding, request: Request, response: Response):
    _enabled()
    if body.accept_terms is not True:
        raise HTTPException(422, "Accept the terms and privacy policy to continue")
    public_rate_limit("signup:" + (request.client.host if request.client else "unknown"))
    state, browser, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    now = datetime.now(UTC)
    with get_session() as db:
        db.execute(delete(OnboardingState).where(OnboardingState.expires_at < now))
        db.add(OnboardingState(
            state_hash=digest(state), browser_hash=digest(browser),
            verifier_encrypted=encrypt_secret(verifier), installation_id=body.installation_id,
            expires_at=now + timedelta(minutes=10),
        ))
    response.set_cookie(_COOKIE, browser, secure=True, httponly=True, samesite="lax",
                        max_age=600, path="/onboarding/github")
    _no_store(response)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return {"authorization_url": "https://github.com/login/oauth/authorize?" + urlencode({
        "client_id": settings.GITHUB_CLIENT_ID,
        "redirect_uri": settings.PUBLIC_BASE_URL.rstrip("/") + "/",
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
    })}


class CompleteOnboarding(BaseModel):
    code: str = Field(min_length=1, max_length=512)
    state: str = Field(min_length=20, max_length=128)


def _verify_owner(code: str, verifier: str, installation_id: int) -> dict:
    """A user must own the personal installation or administer its organization."""
    with httpx.Client(timeout=15.0) as client:
        response = client.post("https://github.com/login/oauth/access_token", headers={"Accept": "application/json"}, data={
            "client_id": settings.GITHUB_CLIENT_ID, "client_secret": settings.GITHUB_CLIENT_SECRET,
            "code": code, "code_verifier": verifier,
            "redirect_uri": settings.PUBLIC_BASE_URL.rstrip("/") + "/",
        })
        response.raise_for_status()
        token = response.json().get("access_token")
        if not isinstance(token, str) or not token:
            raise HTTPException(401, "GitHub authorization failed")
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        api = settings.GITHUB_API_URL.rstrip("/")
        user_response = client.get(f"{api}/user", headers=headers)
        user_response.raise_for_status()
        user = user_response.json()
        installation = None
        for page in range(1, 11):
            response = client.get(f"{api}/user/installations", headers=headers, params={"per_page": 100, "page": page})
            response.raise_for_status()
            rows = response.json().get("installations", [])
            installation = next((row for row in rows if row.get("id") == installation_id), None)
            if installation or len(rows) < 100:
                break
        if not installation or installation.get("suspended_at") or str(installation.get("app_id")) != settings.GITHUB_APP_ID:
            raise HTTPException(403, "GitHub installation is unavailable")
        account = installation.get("account") or {}
        if type(account.get("id")) is not int or account["id"] <= 0:
            raise HTTPException(403, "GitHub account identity is unavailable")
        if account.get("type") == "User" and account["id"] == user.get("id"):
            return account
        if account.get("type") == "Organization":
            response = client.get(f"{api}/user/memberships/orgs/{quote(account['login'], safe='')}", headers=headers)
            if response.status_code == 200:
                membership = response.json()
                if membership.get("state") == "active" and membership.get("role") == "admin":
                    return account
        raise HTTPException(403, "Only the account owner or an organization administrator can provision credentials")


@router.post("/onboarding/github/complete")
def complete_onboarding(body: CompleteOnboarding, request: Request, response: Response):
    _enabled()
    public_rate_limit("complete:" + (request.client.host if request.client else "unknown"))
    browser = request.cookies.get(_COOKIE, "")
    with get_session() as db:
        row = db.get(OnboardingState, digest(body.state))
        if row is None or not browser or not hmac.compare_digest(row.browser_hash, digest(browser)):
            raise HTTPException(401, "Onboarding session is invalid")
        # Conditional DELETE makes a code/state usable once across API instances.
        deleted = db.execute(delete(OnboardingState).where(
            OnboardingState.state_hash == row.state_hash,
            OnboardingState.expires_at > datetime.now(UTC),
        ).execution_options(synchronize_session=False)).rowcount
        if deleted != 1:
            raise HTTPException(401, "Onboarding session expired or was already used")
        verifier, installation_id = decrypt_secret(row.verifier_encrypted), row.installation_id
    try:
        owner = _verify_owner(body.code, verifier, installation_id)
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        raise HTTPException(502, "Could not verify GitHub ownership; start again") from None
    with get_session() as db:
        installation = db.query(GithubInstallation).filter_by(installation_id=installation_id).first()
        if installation is None:
            raise HTTPException(409, "Installation webhook has not arrived; retry after installation completes")
        if installation.account_id not in (None, str(owner["id"])):
            raise HTTPException(403, "Installation ownership changed")
        # Preserve operator-provisioned mappings. New public installs use immutable IDs.
        tenant_id = installation.tenant_id
        if not tenant_id:
            raise HTTPException(403, "Installation is disabled")
        if tenant_id not in {f"github:{owner['id']}", installation.account_login}:
            raise HTTPException(403, "Operator-managed installation mappings require operator provisioning")
        others = db.query(GithubInstallation).filter_by(tenant_id=tenant_id).all()
        if any(other.account_id not in (None, str(owner["id"]))
               or other.account_login != installation.account_login for other in others):
            raise HTTPException(403, "Shared operator tenants cannot be provisioned through self service")
        account = locked_account(db, tenant_id)
        require_active(account)
        account.self_serve = True
        account.terms_accepted_at = datetime.now(UTC)
        installation.account_id = str(owner["id"])
        api_key = issue_key(db, tenant_id)
    response.delete_cookie(_COOKIE, path="/onboarding/github", secure=True, httponly=True, samesite="lax")
    _no_store(response)
    return {"tenant_id": tenant_id, "api_key": api_key}


@router.get("/account")
def account_info(response: Response, tenant_id: str = Depends(require_api_key)):
    with get_session() as db:
        account = locked_account(db, tenant_id)
        monthly, concurrent = limits(account)
        month = datetime.now(UTC).strftime("%Y-%m")
        _no_store(response)
        return {"tenant_id": tenant_id, "tier": account.tier, "status": account.status,
                "usage_month": month, "reviews_used": account.reviews_used if account.usage_month == month else 0,
                "monthly_reviews": monthly, "concurrent_reviews": concurrent,
                "subscription_status": account.subscription_status}


@router.post("/account/keys/rotate")
def rotate_key(response: Response, tenant_id: str = Depends(require_api_key)):
    with get_session() as db:
        if not locked_account(db, tenant_id).self_serve:
            raise HTTPException(409, "Operator-provisioned keys must be rotated by the operator")
        key = issue_key(db, tenant_id)
    _no_store(response)
    return {"api_key": key}


class DeleteAccount(BaseModel):
    confirmation: str = Field(max_length=128)


@router.post("/account/delete")
def delete_account(body: DeleteAccount, tenant_id: str = Depends(require_api_key)):
    if body.confirmation != tenant_id:
        raise HTTPException(422, "Type the tenant ID to confirm deletion")
    with get_session() as db:
        account = locked_account(db, tenant_id)
        if not account.self_serve:
            raise HTTPException(409, "Operator-managed accounts must be removed by their operator")
        if account.subscription_status not in (None, "canceled", "incomplete_expired"):
            raise HTTPException(409, "Cancel the subscription in the billing portal before deletion")
        ids = select(DebateSession.__table__.c.id).where(DebateSession.__table__.c.tenant_id == tenant_id)
        if db.query(DebateSession).filter(DebateSession.__table__.c.tenant_id == tenant_id,
                                        DebateSession.__table__.c.status.in_(("queued", "running"))).first():
            raise HTTPException(409, "Wait for active reviews to finish before deletion")
        if db.query(PatchPublication).filter(PatchPublication.__table__.c.session_id.in_(ids),
                                            PatchPublication.__table__.c.status.in_(("publishing", "published", "unknown"))).first():
            raise HTTPException(409, "A patch publication needs reconciliation before deletion")
        from backend.accounts.billing import close_billing_before_deletion

        close_billing_before_deletion(account)
        for model, field in ((Round, "session_id"), (DebateEvent, "session_id"),
                             (PatchPublication, "session_id"), (GithubWebhookDelivery, "debate_id")):
            db.execute(delete(model).where(model.__table__.c[field].in_(ids)))
        db.execute(delete(DebateSession).where(DebateSession.__table__.c.tenant_id == tenant_id))
        db.execute(delete(TenantCredential).where(TenantCredential.tenant_id == tenant_id))
        db.query(GithubInstallation).filter_by(tenant_id=tenant_id).delete()
        account.status = "deleted"
        account.checkout_id = None
        account.terms_accepted_at = None
    return {"status": "deleted", "retained": "Minimal account, usage and billing identifiers for abuse prevention and accounting"}


class AccountStatus(BaseModel):
    suspended: bool


@router.post("/admin/accounts/{tenant_id}/status")
def set_account_status(tenant_id: str, body: AccountStatus, operator: str = Depends(require_admin_api_key)):
    if len(tenant_id) > 128:
        raise HTTPException(422, "Invalid tenant ID")
    with get_session() as db:
        account = locked_account(db, tenant_id)
        if account.status == "deleted":
            raise HTTPException(409, "Deleted accounts cannot be reactivated")
        account.status = "suspended" if body.suspended else "active"
    return {"status": account.status}


async def limited_body(request: Request, maximum: int = 1024 * 1024) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > maximum:
            raise HTTPException(413, "Request body is too large")
        body.extend(chunk)
    return bytes(body)
