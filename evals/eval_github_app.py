"""Pure-logic tests for the GitHub webhook integration."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import storage.db
from api import github_app
from storage.models import DebateSession, GithubInstallation


def test_webhook_signature_verification():
    payload = b'{"action":"opened"}'
    secret = "test-secret"
    digest = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    assert github_app._verify_webhook_signature(payload, f"sha256={digest}", secret)
    assert not github_app._verify_webhook_signature(payload, "sha256=wrong", secret)
    assert not github_app._verify_webhook_signature(payload, "", secret)


def test_automatic_trigger_requires_janus_config(monkeypatch):
    config = "trigger: automatic\n"
    resource = {
        "encoding": "base64",
        "content": base64.b64encode(config.encode()).decode(),
    }
    monkeypatch.setattr(github_app, "_github_get", lambda *args, **kwargs: resource)
    assert github_app._repo_trigger_is_automatic("owner/repo", "a" * 40) is True

    manual_resource = {
        "encoding": "base64",
        "content": base64.b64encode(b"trigger: manual\n").decode(),
    }
    monkeypatch.setattr(github_app, "_github_get", lambda *args, **kwargs: manual_resource)
    assert github_app._repo_trigger_is_automatic("owner/repo", "a" * 40) is False


def test_primary_target_file_skips_traversal_and_unsupported_files(monkeypatch):
    files = [
        {"filename": "../../escape.py"},
        {"filename": "README.md"},
        {"filename": "src/review.ts"},
    ]
    monkeypatch.setattr(github_app, "_github_get", lambda *args, **kwargs: files)
    assert github_app._get_primary_target_file("owner/repo", 7) == "src/review.ts"


def test_janus_trigger_regex():
    """Verify the flexible trigger regex matches all expected patterns."""
    pat = github_app._JANUS_TRIGGER_RE
    # Must match
    assert pat.search("/janus review")
    assert pat.search("/janus")
    assert pat.search("@janus review")
    assert pat.search("@janus")
    assert pat.search("@Janus review")          # case-insensitive
    assert pat.search("@JANUS")
    assert pat.search("@janus-code-reviewer")   # bot usernames with hyphens
    assert pat.search("hey @janus review this")  # mid-sentence
    assert pat.search("please /janus review")
    # Must NOT match
    assert not pat.search("janus review")        # no prefix
    assert not pat.search("hello world")
    assert not pat.search("#janus")              # wrong prefix
    assert not pat.search("@janus-other-bot")

def test_ingress_rejects_bad_signatures_non_objects_and_oversized_bodies(monkeypatch):
    secret = "test-secret"
    monkeypatch.setattr(github_app, "settings", replace(github_app.settings, GITHUB_WEBHOOK_SECRET=secret))
    monkeypatch.setattr(github_app, "_MAX_WEBHOOK_BYTES", 16)
    app = FastAPI()
    app.include_router(github_app.github_router)
    client = TestClient(app)

    def send(body: bytes, signature: str | None = None):
        digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        return client.post(
            "/github/webhook", content=body,
            headers={"X-GitHub-Event": "ping", "X-Hub-Signature-256": signature or f"sha256={digest}"},
        )

    assert send(b"{}").json() == {"status": "ignored"}
    assert send(b"{}", "sha256=bad").status_code == 401
    assert send(b"[]").status_code == 400
    assert send(b" " * 17).status_code == 413


def test_signed_delivery_enqueues_once(tmp_path, monkeypatch):
    secret = "fixture-secret"
    engine = create_engine(f"sqlite:///{tmp_path / 'webhooks.db'}")
    monkeypatch.setattr(storage.db, "_engine", engine)
    monkeypatch.setattr(storage.db, "_SessionFactory", sessionmaker(bind=engine))
    storage.db.run_migrations()
    with storage.db.get_session() as db:
        db.add(GithubInstallation(installation_id=7, account_login="owner", account_type="User", tenant_id="tenant-a"))

    monkeypatch.setattr(github_app, "settings", replace(github_app.settings, GITHUB_WEBHOOK_SECRET=secret))
    monkeypatch.setattr(github_app, "_repo_trigger_is_automatic", lambda *_: True)
    monkeypatch.setattr(github_app, "_get_primary_target_file", lambda *_: "src/main.py")
    monkeypatch.setattr(github_app, "_repo_config_for_ref", lambda *_: None)
    acknowledgements = []
    monkeypatch.setattr(github_app, "_post_ack_comment", lambda *_: acknowledgements.append(True))
    monkeypatch.setattr(github_app, "_post_review_pending", lambda *_: None)
    app = FastAPI()
    app.include_router(github_app.github_router)
    sha = "a" * 40
    body = json.dumps({
        "action": "opened",
        "installation": {"id": 7},
        "repository": {"full_name": "owner/repo"},
        "pull_request": {
            "number": 42,
            "title": "Update greeting",
            "head": {"repo": {"full_name": "owner/repo"}, "sha": sha},
            "base": {"repo": {"full_name": "owner/repo"}, "sha": "b" * 40},
        },
    }).encode()
    headers = {
        "X-GitHub-Delivery": "sample-delivery",
        "X-GitHub-Event": "pull_request",
        "X-Hub-Signature-256": "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(),
    }
    with TestClient(app) as client:
        first = client.post("/github/webhook", content=body, headers=headers).json()
        second = client.post("/github/webhook", content=body, headers=headers).json()
    assert first["status"] == "review_queued"
    assert second == {"status": "duplicate_delivery", "debate_id": first["debate_id"]}
    assert acknowledgements == [True]
    with storage.db.get_session() as db:
        debate = db.query(DebateSession).one()
        assert debate.commit_sha == sha
        assert debate.tenant_id == "tenant-a"
    engine.dispose()
