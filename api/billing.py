"""Authenticated Checkout/Portal endpoints and a signed Stripe webhook."""

import asyncio

from fastapi import APIRouter, Depends, Header, Request, Response

from api.auth import require_api_key
from api.onboarding import limited_body
from backend.accounts.billing import checkout, portal, process_event, verify_event
from backend.accounts.tenants import public_rate_limit

router = APIRouter(tags=["billing"])


@router.post("/account/billing/checkout")
def create_checkout(response: Response, tenant_id: str = Depends(require_api_key)):
    public_rate_limit("checkout:" + tenant_id)
    response.headers["Cache-Control"] = "no-store"
    return {"url": checkout(tenant_id)}


@router.post("/account/billing/portal")
def create_portal(response: Response, tenant_id: str = Depends(require_api_key)):
    public_rate_limit("portal:" + tenant_id)
    response.headers["Cache-Control"] = "no-store"
    return {"url": portal(tenant_id)}


@router.post("/billing/webhook")
async def billing_webhook(request: Request, stripe_signature: str = Header(default="", max_length=4096)):
    event = verify_event(await limited_body(request), stripe_signature)
    return await asyncio.to_thread(process_event, event)
