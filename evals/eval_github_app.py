"""Pure-logic tests for the GitHub webhook integration."""

from __future__ import annotations

import base64
import hashlib
import hmac
import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import github_app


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
    assert github_app._repo_trigger_is_automatic("owner/repo", "abc123") is True

    manual_resource = {
        "encoding": "base64",
        "content": base64.b64encode(b"trigger: manual\n").decode(),
    }
    monkeypatch.setattr(github_app, "_github_get", lambda *args, **kwargs: manual_resource)
    assert github_app._repo_trigger_is_automatic("owner/repo", "abc123") is False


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
