"""Public account, billing and shared-quota regressions. No live provider calls."""

from __future__ import annotations

import hashlib
import hmac
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import api.onboarding as onboarding
import backend.accounts.billing as billing
import backend.accounts.tenants as tenants
import storage.db as database
from api.app import app
from backend.runtime.config import settings
from storage.models import Base, DebateSession, GithubInstallation, TenantAccount, TenantCredential


@pytest.fixture
def platform_db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'accounts.db'}", connect_args={"check_same_thread": False, "timeout": 15})
    Base.metadata.create_all(engine)
    monkeypatch.setattr(database, "_engine", engine)
    monkeypatch.setattr(database, "_SessionFactory", sessionmaker(bind=engine, expire_on_commit=False))
    yield
    engine.dispose()


def test_quota_is_atomic_across_connections_and_rolls_back(platform_db, monkeypatch):
    monkeypatch.setattr(tenants, "settings", replace(settings, FREE_CONCURRENT_REVIEWS=100, FREE_MONTHLY_REVIEWS=3))

    def enqueue(index):
        try:
            with database.get_session() as db:
                tenants.reserve_review(db, "tenant")
                db.add(DebateSession(id=str(index), repo_ref="repo", target_file="a.py", ticket="fix", tenant_id="tenant"))
            return True
        except HTTPException as exc:
            assert exc.status_code == 429
            return False

    with ThreadPoolExecutor(max_workers=6) as pool:
        assert sum(pool.map(enqueue, range(12))) == 3
    with database.get_session() as db:
        assert db.get(TenantAccount, "tenant").reviews_used == 3
        assert db.query(DebateSession).count() == 3
    with pytest.raises(RuntimeError), database.get_session() as db:
        tenants.reserve_review(db, "rollback")
        raise RuntimeError("queue insert failed")
    with database.get_session() as db:
        assert db.get(TenantAccount, "rollback") is None


def test_rotation_revokes_previous_key_and_suspension_blocks_new_key(platform_db):
    with database.get_session() as db:
        first = tenants.issue_key(db, "one")
    with database.get_session() as db:
        second = tenants.issue_key(db, "one")
        assert first not in repr([row.key_hash for row in db.query(TenantCredential)])
    assert tenants.credential_tenant(first) is None
    assert tenants.credential_tenant(second) == "one"
    with database.get_session() as db:
        db.get(TenantAccount, "one").status = "suspended"
    assert tenants.credential_tenant(second) is None


def test_public_accounts_cannot_read_local_repositories_via_enqueue(platform_db):
    with database.get_session() as db:
        tenants.locked_account(db, "public").self_serve = True
    with pytest.raises(HTTPException) as exc, database.get_session() as db:
        tenants.reserve_review(db, "public", direct_api=True)
    assert exc.value.status_code == 403


def test_onboarding_requires_browser_state_and_consumes_it_once(platform_db, monkeypatch):
    import backend.accounts.credentials as credentials

    configured = replace(settings, PUBLIC_ONBOARDING_ENABLED=True, PUBLIC_BASE_URL="https://janus.test",
                         GITHUB_CLIENT_ID="client", BYOK_ENCRYPTION_KEY=Fernet.generate_key().decode())
    monkeypatch.setattr(onboarding, "settings", configured)
    monkeypatch.setattr(credentials, "settings", configured)
    monkeypatch.setattr(onboarding, "_verify_owner", lambda *args: {"id": 123, "login": "owner", "type": "User"})
    with database.get_session() as db:
        db.add(GithubInstallation(installation_id=42, account_login="owner", account_type="User", account_id="123", tenant_id="owner"))
    client = TestClient(app, base_url="https://janus.test")
    response = client.post("/onboarding/github/start", json={"installation_id": 42, "accept_terms": True})
    assert response.status_code == 200
    from urllib.parse import parse_qs, urlsplit

    query = parse_qs(urlsplit(response.json()["authorization_url"]).query)
    assert query["code_challenge_method"] == ["S256"]
    payload = {"code": "code", "state": query["state"][0]}
    stranger = TestClient(app, base_url="https://janus.test")
    assert stranger.post("/onboarding/github/complete", json=payload).status_code == 401
    response = client.post("/onboarding/github/complete", json=payload)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert tenants.credential_tenant(response.json()["api_key"]) == "owner"
    assert client.post("/onboarding/github/complete", json=payload).status_code == 401


def test_stripe_rejects_tampering_and_expired_signatures(monkeypatch):
    monkeypatch.setattr(billing, "settings", replace(settings, STRIPE_WEBHOOK_SECRET="test-signing-secret"))
    body = b'{"id":"evt_1","type":"test"}'

    def signature(timestamp):
        signed = str(timestamp).encode() + b"." + body
        return f"t={timestamp},v1=" + hmac.new(b"test-signing-secret", signed, hashlib.sha256).hexdigest()

    assert billing.verify_event(body, signature(int(time.time())))["id"] == "evt_1"
    for data, header in ((body + b" ", signature(int(time.time()))), (body, signature(int(time.time()) - 600))):
        with pytest.raises(HTTPException) as exc:
            billing.verify_event(data, header)
        assert exc.value.status_code == 400


def test_billing_delayed_events_refresh_current_state_and_deduplicate(platform_db, monkeypatch):
    monkeypatch.setattr(billing, "settings", replace(settings, STRIPE_PRO_PRICE_ID="price_pro"))
    with database.get_session() as db:
        tenants.locked_account(db, "one").stripe_customer = "cus_one"
        tenants.locked_account(db, "two").stripe_customer = "cus_two"
    calls = []
    current = {"data": [{"id": "sub_one", "customer": "cus_one", "status": "active", "created": 1,
                          "items": {"data": [{"price": {"id": "price_pro"}}]}}]}

    def stripe(*args, **kwargs):
        calls.append(args)
        return current

    monkeypatch.setattr(billing, "stripe_request", stripe)
    event = {"id": "evt_1", "type": "customer.subscription.updated", "data": {"object": {"customer": "cus_one"}}}
    assert billing.process_event(event)["status"] == "processed"
    assert billing.process_event(event)["status"] == "duplicate"
    assert len(calls) == 1
    with database.get_session() as db:
        assert db.get(TenantAccount, "one").tier == "pro"
        assert db.get(TenantAccount, "two").tier == "free"
    current["data"][0]["status"] = "canceled"
    event["id"] = "evt_older_delivered_late"
    billing.process_event(event)
    with database.get_session() as db:
        assert db.get(TenantAccount, "one").tier == "free"


def test_billing_wrong_price_never_grants_pro(platform_db, monkeypatch):
    with database.get_session() as db:
        tenants.locked_account(db, "one").stripe_customer = "cus_one"
    monkeypatch.setattr(billing, "settings", replace(settings, STRIPE_PRO_PRICE_ID="price_pro"))
    monkeypatch.setattr(billing, "stripe_request", lambda *a, **k: {"data": [{
        "id": "sub_one", "customer": "cus_one", "status": "active",
        "items": {"data": [{"price": {"id": "price_other"}}]},
    }]})
    billing.process_event({"id": "evt_wrong", "type": "checkout.session.completed",
                           "data": {"object": {"customer": "cus_one", "metadata": {"tier": "pro"}}}})
    with database.get_session() as db:
        assert db.get(TenantAccount, "one").tier == "free"


def test_delete_removes_private_content_but_retains_tombstone(platform_db):
    with database.get_session() as db:
        key = tenants.issue_key(db, "one")
        tenants.locked_account(db, "one").self_serve = True
        db.add(DebateSession(id="debate", repo_ref="private", target_file="a.py", ticket="private", tenant_id="one", status="completed"))
    client = TestClient(app)
    response = client.post("/account/delete", headers={"X-API-Key": key}, json={"confirmation": "one"})
    assert response.status_code == 200, response.text
    with database.get_session() as db:
        assert db.query(DebateSession).count() == 0
        assert db.query(TenantCredential).count() == 0
        assert db.get(TenantAccount, "one").status == "deleted"


def test_checkout_recovers_an_unrecorded_open_provider_session(platform_db, monkeypatch):
    monkeypatch.setattr(billing, "settings", replace(settings, STRIPE_PRO_PRICE_ID="price_pro", PUBLIC_BASE_URL="https://janus.test"))
    with database.get_session() as db:
        tenants.locked_account(db, "one").stripe_customer = "cus_one"
    calls = []

    def provider(method, path, data=None, **kwargs):
        calls.append((method, path))
        assert method == "GET", "Recover the existing checkout instead of creating another"
        if path == "subscriptions":
            return {"data": []}
        return {"data": [{"id": "cs_recovered", "status": "open", "mode": "subscription", "url": "https://checkout.stripe.com/recovered"}]}

    monkeypatch.setattr(billing, "stripe_request", provider)
    assert billing.checkout("one") == "https://checkout.stripe.com/recovered"
    assert len(calls) == 2
    with database.get_session() as db:
        assert db.get(TenantAccount, "one").checkout_id == "cs_recovered"


def test_account_deletion_expires_payable_checkout_before_checking_subscriptions(monkeypatch):
    calls = []

    def provider(method, path, data=None, **kwargs):
        calls.append((method, path))
        if path == "checkout/sessions":
            return {"data": [{"id": "cs_open", "mode": "subscription"}]}
        if path == "subscriptions":
            return {"data": [{"id": "sub_paid", "status": "active"}]}
        return {"status": "expired"}

    monkeypatch.setattr(billing, "stripe_request", provider)
    with pytest.raises(HTTPException) as exc:
        billing.close_billing_before_deletion(TenantAccount(tenant_id="one", stripe_customer="cus_one"))
    assert exc.value.status_code == 409
    assert calls == [("GET", "checkout/sessions"), ("POST", "checkout/sessions/cs_open/expire"), ("GET", "subscriptions")]


@pytest.mark.parametrize("kind,role,allowed", [("User", "owner", True), ("User", "collaborator", False),
                                               ("Organization", "admin", True), ("Organization", "member", False)])
def test_github_provisioning_requires_account_ownership(monkeypatch, kind, role, allowed):
    import httpx

    monkeypatch.setattr(onboarding, "settings", replace(settings, GITHUB_APP_ID="8", PUBLIC_BASE_URL="https://janus.test"))

    def respond(request):
        if request.url.path.endswith("access_token"):
            return httpx.Response(200, json={"access_token": "ephemeral-user-token"})
        if request.url.path == "/user":
            return httpx.Response(200, json={"id": 123 if role == "owner" else 999})
        if request.url.path == "/user/installations":
            return httpx.Response(200, json={"installations": [{"id": 42, "app_id": 8,
                "account": {"id": 123, "login": "owner", "type": kind}}]})
        return httpx.Response(200, json={"state": "active", "role": role})

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(onboarding.httpx, "Client", lambda **kwargs: client)
    if allowed:
        assert onboarding._verify_owner("code", "verifier", 42)["id"] == 123
    else:
        with pytest.raises(HTTPException) as exc:
            onboarding._verify_owner("code", "verifier", 42)
        assert exc.value.status_code == 403
