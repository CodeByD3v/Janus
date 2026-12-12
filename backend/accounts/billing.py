"""Stripe subscriptions; provider state, never a client tier, grants entitlements."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import HTTPException
from sqlalchemy import select

from backend.accounts.tenants import digest, locked_account, require_active
from backend.runtime.config import settings
from storage.db import get_session
from storage.models import BillingEvent, TenantAccount


def stripe_request(method: str, path: str, data: dict | None = None, *, key: str | None = None) -> dict[str, Any]:
    if not settings.STRIPE_SECRET_KEY:
        raise HTTPException(503, "Billing is not configured")
    headers = {"Authorization": f"Bearer {settings.STRIPE_SECRET_KEY}",
               "Stripe-Version": settings.STRIPE_API_VERSION}
    if key:
        headers["Idempotency-Key"] = key
    try:
        with httpx.Client(timeout=15.0) as client:
            response = client.request(method, "https://api.stripe.com/v1/" + path, headers=headers,
                                      params=data if method == "GET" else None,
                                      data=data if method != "GET" else None)
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError("Unexpected Stripe response")
        return result
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, "Billing provider unavailable; retry later") from None


def _no_live_subscriptions(customer: str | None) -> None:
    if not customer:
        raise HTTPException(503, "Billing customer has not been created")
    subscriptions = stripe_request("GET", "subscriptions", {
        "customer": customer, "status": "all", "limit": 100,
    })
    if subscriptions.get("has_more") or any(
        sub.get("status") not in {"canceled", "incomplete_expired"}
        for sub in subscriptions["data"]
    ):
        raise HTTPException(409, "Manage the existing subscription in the billing portal")


def close_billing_before_deletion(account: TenantAccount) -> None:
    """Expire any payable checkout and ensure Stripe has no live subscription."""
    customer = account.stripe_customer
    if customer is None:
        return
    sessions = stripe_request("GET", "checkout/sessions", {"customer": customer, "status": "open", "limit": 100})
    if sessions.get("has_more"):
        raise HTTPException(503, "Checkout history requires operator reconciliation")
    for session in sessions["data"]:
        if session.get("mode") == "subscription":
            stripe_request("POST", f"checkout/sessions/{session['id']}/expire")
    # Expiration conflicts with a customer completing payment. Check current
    # subscriptions after expiration so an in-flight webhook cannot hide one.
    _no_live_subscriptions(customer)


def checkout(tenant_id: str) -> str:
    if not settings.STRIPE_PRO_PRICE_ID or not settings.PUBLIC_BASE_URL.startswith("https://"):
        raise HTTPException(503, "Subscription checkout is not configured")
    with get_session() as db:
        account = locked_account(db, tenant_id)
        require_active(account)
        if account.subscription_status not in (None, "canceled", "incomplete_expired"):
            raise HTTPException(409, "Manage the existing subscription in the billing portal")
        if not account.stripe_customer:
            customer = stripe_request("POST", "customers", {"metadata[janus_tenant]": tenant_id},
                                      key="janus-customer-" + digest(tenant_id))
            account.stripe_customer = customer["id"]
            db.flush()
    # Commit the customer association before creating a billable checkout.
    # A process crash must not lose the identity used to reconcile payment.
    with get_session() as db:
        account = locked_account(db, tenant_id)
        require_active(account)
        _no_live_subscriptions(account.stripe_customer)
        # Reconcile a checkout that may have succeeded before the worker lost
        # the HTTP response or committed its local checkout ID.
        sessions = stripe_request("GET", "checkout/sessions", {"customer": account.stripe_customer, "limit": 100})
        prior = [session for session in sessions["data"] if session.get("mode") == "subscription"]
        for existing in prior:
            if existing.get("status") == "open" and existing.get("url"):
                account.checkout_id = existing["id"]
                return str(existing["url"])
        if sessions.get("has_more"):
            raise HTTPException(503, "Checkout history requires operator reconciliation")
        last = prior[0]["id"] if prior else account.checkout_id or "first"
        key = digest(f"{tenant_id}:{last}:{settings.STRIPE_PRO_PRICE_ID}")
        session = stripe_request("POST", "checkout/sessions", {
            "customer": account.stripe_customer, "mode": "subscription",
            "line_items[0][price]": settings.STRIPE_PRO_PRICE_ID, "line_items[0][quantity]": "1",
            "client_reference_id": tenant_id,
            "success_url": settings.PUBLIC_BASE_URL.rstrip("/") + "/?account=billing",
            "cancel_url": settings.PUBLIC_BASE_URL.rstrip("/") + "/?account=billing",
        }, key="janus-checkout-" + key)
        account.checkout_id = session["id"]
        return str(session["url"])


def portal(tenant_id: str) -> str:
    with get_session() as db:
        account = locked_account(db, tenant_id)
        require_active(account)
        if not account.stripe_customer:
            raise HTTPException(409, "This account has no billing customer")
        session = stripe_request("POST", "billing_portal/sessions", {
            "customer": account.stripe_customer,
            "return_url": settings.PUBLIC_BASE_URL.rstrip("/") + "/?account=billing",
        })
        return str(session["url"])


def verify_event(body: bytes, signature: str) -> dict:
    secret = settings.STRIPE_WEBHOOK_SECRET
    if not secret:
        raise HTTPException(503, "Billing webhook is not configured")
    try:
        parts = [part.split("=", 1) for part in signature.split(",")]
        timestamps = [int(value) for name, value in parts if name == "t"]
        signatures = [value for name, value in parts if name == "v1"]
        if len(timestamps) != 1 or abs(time.time() - timestamps[0]) > 300:
            raise ValueError("Expired signature")
        signed = str(timestamps[0]).encode() + b"." + body
        expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
        if not any(hmac.compare_digest(expected, value) for value in signatures):
            raise ValueError("Invalid signature")
        event = json.loads(body)
        if not isinstance(event, dict) or not isinstance(event.get("id"), str) or len(event["id"]) > 128:
            raise ValueError("Invalid event")
        return event
    except (ValueError, TypeError):
        raise HTTPException(400, "Invalid billing webhook") from None


def process_event(event: dict) -> dict:
    if event.get("type") not in {"checkout.session.completed", "customer.subscription.created",
                                 "customer.subscription.updated", "customer.subscription.deleted"}:
        return {"status": "ignored"}
    obj = (event.get("data") or {}).get("object") or {}
    customer = obj.get("customer")
    if not isinstance(customer, str):
        raise HTTPException(400, "Billing event has no customer")
    with get_session() as db:
        tenant_id = db.scalar(select(TenantAccount.tenant_id).where(TenantAccount.stripe_customer == customer))
        if not tenant_id:
            return {"status": "unmanaged_customer"}
        account = locked_account(db, tenant_id)
        if db.get(BillingEvent, event["id"]):
            return {"status": "duplicate"}
        # Fetch AFTER taking the account lock: delayed/out-of-order webhooks and
        # parallel API instances cannot restore an old paid entitlement.
        current = stripe_request("GET", "subscriptions", {"customer": customer, "status": "all", "limit": 100})
        if current.get("has_more"):
            raise HTTPException(503, "Subscription history requires operator reconciliation")
        subscriptions = current.get("data")
        if not isinstance(subscriptions, list):
            raise HTTPException(502, "Billing provider returned an invalid subscription list")
        relevant = [sub for sub in subscriptions if sub.get("customer") == customer and any(
            (item.get("price") or {}).get("id") == settings.STRIPE_PRO_PRICE_ID
            for item in (sub.get("items") or {}).get("data", [])
        )]
        active = [sub for sub in relevant if sub.get("status") in {"active", "trialing"}]
        selected = (active or sorted(relevant, key=lambda sub: sub.get("created", 0), reverse=True) or [None])[0]
        account.tier = "pro" if active and account.status != "deleted" else "free"
        account.stripe_subscription = selected.get("id") if selected else None
        account.subscription_status = selected.get("status") if selected else None
        db.add(BillingEvent(event_id=event["id"]))
        db.query(BillingEvent).filter(BillingEvent.created_at < datetime.now(UTC) - timedelta(days=30)).delete()
    return {"status": "processed"}
