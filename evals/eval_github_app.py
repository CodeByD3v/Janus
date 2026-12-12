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

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import storage.db
from api import github_app
from backend.review.repo_config import RepoConfig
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
    assert github_app._repo_config_for_ref("owner/repo", "a" * 40, None, None).trigger == "automatic"

    manual_resource = {
        "encoding": "base64",
        "content": base64.b64encode(b"trigger: manual\n").decode(),
    }
    monkeypatch.setattr(github_app, "_github_get", lambda *args, **kwargs: manual_resource)
    assert github_app._repo_config_for_ref("owner/repo", "a" * 40, None, None).trigger == "manual"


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


@pytest.mark.parametrize(("action", "draft", "base_mode", "generated", "expected"), [
    ("opened", False, "automatic", False, "review_queued"),
    ("comment", False, "manual", False, "review_queued"),
    ("synchronize", False, "automatic", False, "review_queued"),
    ("reopened", False, "automatic", False, "review_queued"),
    ("ready_for_review", False, "automatic", False, "review_queued"),
    ("opened", True, "automatic", False, "draft_ignored"),
    ("opened", False, "manual", False, "automatic_trigger_disabled"),
    ("synchronize", False, "automatic", True, "janus_publication_ignored"),
])
def test_signed_delivery_enqueues_once(tmp_path, monkeypatch, action, draft, base_mode, generated, expected):
    secret = "fixture-secret"
    engine = create_engine(f"sqlite:///{tmp_path / 'webhooks.db'}")
    monkeypatch.setattr(storage.db, "_engine", engine)
    monkeypatch.setattr(storage.db, "_SessionFactory", sessionmaker(bind=engine))
    storage.db.run_migrations()
    with storage.db.get_session() as db:
        db.add(GithubInstallation(installation_id=7, account_login="owner", account_type="User", tenant_id="tenant-a"))

    monkeypatch.setattr(github_app, "settings", replace(github_app.settings, GITHUB_WEBHOOK_SECRET=secret))
    monkeypatch.setattr(github_app, "_get_primary_target_file", lambda *_: "src/main.py")
    def policy(_repo, revision, *_args):
        assert revision == "b" * 40
        return RepoConfig(trigger=base_mode)

    monkeypatch.setattr(github_app, "_repo_config_for_ref", policy)
    if generated:
        monkeypatch.setattr(
            github_app, "settings", replace(github_app.settings, GITHUB_APP_SLUG="janus-test"),
        )
    statuses = []
    monkeypatch.setattr(github_app, "_post_review_pending", lambda *_: statuses.append(True))
    app = FastAPI()
    app.include_router(github_app.github_router)
    sha = "a" * 40
    pr = {
        "number": 42,
        "title": "Update greeting",
        "draft": draft,
        "head": {"repo": {"full_name": "owner/repo"}, "sha": sha},
        "base": {"repo": {"full_name": "owner/repo"}, "sha": "b" * 40},
    }
    event = "issue_comment" if action == "comment" else "pull_request"
    payload = {
        "action": "created" if event == "issue_comment" else action,
        "sender": {"login": "janus-test[bot]" if generated else "alice"},
        "installation": {"id": 7},
        "repository": {"full_name": "owner/repo"},
    }
    if event == "issue_comment":
        payload["issue"] = {"number": 42, "pull_request": {}}
        payload["comment"] = {"body": "/janus review", "author_association": "OWNER"}
        monkeypatch.setattr(github_app, "_github_get", lambda *_args, **_kwargs: pr)
    else:
        payload["pull_request"] = pr
    body = json.dumps(payload).encode()
    headers = {
        "X-GitHub-Delivery": "sample-delivery",
        "X-GitHub-Event": event,
        "X-Hub-Signature-256": "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(),
    }
    with TestClient(app) as client:
        first = client.post("/github/webhook", content=body, headers=headers).json()
        second = client.post("/github/webhook", content=body, headers=headers).json()
    assert first["status"] == expected
    if expected == "review_queued":
        assert second == {"status": "duplicate_delivery", "debate_id": first["debate_id"]}
        assert statuses == [True]
        with storage.db.get_session() as db:
            debate = db.query(DebateSession).one()
            assert debate.commit_sha == sha
            assert debate.tenant_id == "tenant-a"
    else:
        assert second == first
        assert statuses == []
        with storage.db.get_session() as db:
            assert db.query(DebateSession).count() == 0
    engine.dispose()
