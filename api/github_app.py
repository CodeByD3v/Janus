"""GitHub webhook integration for Janus reviews.

The webhook endpoint is deliberately conservative: signatures are verified
when configured, fork pull requests are rejected unless explicitly supported,
automatic reviews require ``janus.yaml`` opt-in, and missing GitHub metadata
fails closed instead of silently enqueueing an unverifiable review.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
import uuid
from typing import Any

import httpx
import yaml
from fastapi import APIRouter, Header, HTTPException, Request
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from core.auto_merge import should_auto_merge
from core.config import settings
from core.github_credentials import github_headers
from core.observability import get_logger
from core.path_safety import looks_like_path_traversal
from core.repo_config import RepoConfig
from storage.db import get_session, github_installation_tenant
from storage.models import DebateSession, GithubInstallation, GithubWebhookDelivery
from storage.workflow import record_queued_entry

logger = get_logger(__name__)

github_router = APIRouter(prefix="/github", tags=["github"])
_MAX_WEBHOOK_BYTES = 2 * 1024 * 1024
_MAX_REPO_CONFIG_BYTES = 64 * 1024
_COMMIT_SHA_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", re.IGNORECASE)
_REPO_NAME_RE = re.compile(r"[\w.-]+/[\w.-]+", re.ASCII)

_JANUS_TRIGGER_RE = re.compile(
    r"(?:^|\s)(?:/janus|@janus(?:-code-reviewer(?:-test)?)?)(?=\s|$)",
    re.IGNORECASE,
)

SUPPORTED_EXTENSIONS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".java", ".kt", ".rb",
    ".cs", ".cpp", ".c", ".h", ".rs", ".swift", ".php",
}


def _github_headers(
    installation_id: int | None = None,
    tenant_id: str | None = None,
) -> dict[str, str] | None:
    return github_headers(installation_id, tenant_id)


def _verify_webhook_signature(payload: bytes, signature: str, secret: str) -> bool:
    """Verify GitHub HMAC-SHA256 webhook signatures."""
    if not secret or not signature:
        return False
    expected = "sha256=" + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def _github_get(
    path: str,
    params: dict[str, str] | None = None,
    installation_id: int | None = None,
    tenant_id: str | None = None,
) -> Any | None:
    """Fetch a GitHub resource with installation-scoped credentials."""
    headers = _github_headers(installation_id, tenant_id)
    if headers is None:
        return None
    url = f"{settings.GITHUB_API_URL.rstrip('/')}/{path.lstrip('/')}"
    try:
        with httpx.Client(timeout=10.0) as client:
            response = client.get(url, headers=headers, params=params)
        if response.status_code >= 300:
            logger.warning(
                "github_api_error",
                path=path,
                status_code=response.status_code,
            )
            return None
        return response.json()
    except Exception as exc:
        logger.warning("github_api_exception", path=path, error=str(exc))
        return None


def _get_primary_target_file(
    pr_repo: str,
    pr_number: int,
    installation_id: int | None = None,
    tenant_id: str | None = None,
) -> str | None:
    """Choose the first supported, safe source file changed by the PR."""
    files = _github_get(
        f"/repos/{pr_repo}/pulls/{pr_number}/files",
        installation_id=installation_id,
        tenant_id=tenant_id,
    )
    if not isinstance(files, list):
        return None
    for item in files:
        if not isinstance(item, dict) or item.get("status") == "removed":
            continue
        filename = item.get("filename", "")
        if not isinstance(filename, str) or looks_like_path_traversal(filename):
            continue
        if any(filename.lower().endswith(ext) for ext in SUPPORTED_EXTENSIONS):
            return filename
    return None


def _repo_trigger_is_automatic(
    pr_repo: str,
    commit_sha: str | None,
    installation_id: int | None = None,
    tenant_id: str | None = None,
) -> bool:
    """Read janus.yaml at the reviewed ref and require trigger: automatic."""
    policy = _repo_config_for_ref(pr_repo, commit_sha, installation_id, tenant_id)
    return policy is not None and policy.trigger == "automatic"


def _repo_config_for_ref(
    pr_repo: str, commit_sha: str | None, installation_id: int | None, tenant_id: str | None
) -> RepoConfig | None:
    if not isinstance(commit_sha, str) or not _COMMIT_SHA_RE.fullmatch(commit_sha):
        return None
    resource = _github_get(
        f"/repos/{pr_repo}/contents/janus.yaml",
        params={"ref": commit_sha},
        installation_id=installation_id,
        tenant_id=tenant_id,
    )
    if not isinstance(resource, dict) or resource.get("encoding") != "base64":
        return None
    try:
        encoded = resource.get("content")
        if not isinstance(encoded, str) or len(encoded) > _MAX_REPO_CONFIG_BYTES * 2:
            return None
        content = base64.b64decode("".join(encoded.split()), validate=True)
        if len(content) > _MAX_REPO_CONFIG_BYTES:
            return None
        return RepoConfig.from_mapping(yaml.safe_load(content) or {})
    except (ValueError, UnicodeDecodeError, yaml.YAMLError) as exc:
        logger.warning("github_janus_config_invalid", repo=pr_repo, error=str(exc))
        return None


def _post_commit_status(
    pr_repo: str,
    commit_sha: str,
    state: str,
    description: str,
    context: str = "Janus",
    target_url: str | None = None,
    installation_id: int | None = None,
    tenant_id: str | None = None,
) -> bool:
    """Post a commit status via GitHub's Statuses API.

    Uses ``POST /repos/{owner}/{repo}/statuses/{sha}`` to set a status on
    the given commit.  ``state`` must be one of ``error``, ``failure``,
    ``pending``, or ``success``.

    Best-effort: failures are logged and swallowed — a broken status
    post must never block the webhook flow.
    """
    headers = _github_headers(installation_id, tenant_id)
    if headers is None or not commit_sha:
        return False
    url = (
        f"{settings.GITHUB_API_URL.rstrip('/')}/repos/{pr_repo}"
        f"/statuses/{commit_sha}"
    )
    body: dict[str, str] = {
        "state": state,
        "description": description[:140],  # GitHub caps at 140 chars
        "context": context,
    }
    if target_url:
        body["target_url"] = target_url
    try:
        with httpx.Client(timeout=10.0) as client:
            response = client.post(url, headers=headers, json=body)
        if response.status_code >= 300:
            logger.warning(
                "github_commit_status_failed",
                pr_repo=pr_repo,
                sha=commit_sha,
                status_code=response.status_code,
            )
            return False
        else:
            logger.info(
                "github_commit_status_posted",
                pr_repo=pr_repo,
                sha=commit_sha,
                state=state,
                context=context,
            )
            return True
    except Exception as exc:
        logger.warning("github_commit_status_exception", error=str(exc))
        return False


def post_commit_status(
    pr_repo: str,
    commit_sha: str,
    state: str,
    description: str,
    context: str = "Janus",
    target_url: str | None = None,
    installation_id: int | None = None,
    tenant_id: str | None = None,
) -> bool:
    """Post a commit status via GitHub's Statuses API."""
    return _post_commit_status(
        pr_repo=pr_repo,
        commit_sha=commit_sha,
        state=state,
        description=description,
        context=context,
        target_url=target_url,
        installation_id=installation_id,
        tenant_id=tenant_id,
    )


def _post_review_pending(
    pr_repo: str,
    commit_sha: str,
    installation_id: int | None = None,
    tenant_id: str | None = None,
) -> None:
    """Post a 'pending' commit status to signal review is in progress."""
    _post_commit_status(
        pr_repo=pr_repo,
        commit_sha=commit_sha,
        state="pending",
        description="Janus review in progress...",
        context="Janus",
        installation_id=installation_id,
        tenant_id=tenant_id,
    )


def _post_ack_comment(
    pr_repo: str,
    pr_number: int,
    installation_id: int | None = None,
    tenant_id: str | None = None,
) -> None:
    """Post a non-blocking acknowledgment comment on the pull request."""
    headers = _github_headers(installation_id, tenant_id)
    if headers is None:
        return
    url = f"{settings.GITHUB_API_URL.rstrip('/')}/repos/{pr_repo}/issues/{pr_number}/comments"
    try:
        with httpx.Client(timeout=10.0) as client:
            response = client.post(
                url,
                headers=headers,
                json={"body": "Janus started reviewing this pull request."},
            )
        if response.status_code >= 300:
            logger.warning("github_ack_comment_failed", status_code=response.status_code)
    except Exception as exc:
        logger.warning("github_api_exception_posting_comment", error=str(exc))


@github_router.post("/webhook")
async def github_webhook(
    request: Request,
    x_github_event: str = Header(default=""),
    x_hub_signature_256: str = Header(default=""),
    x_github_delivery: str = Header(default="", max_length=128),
):
    """Handle issue-comment and pull-request webhook events."""
    secret = settings.GITHUB_WEBHOOK_SECRET
    if settings.GITHUB_WEBHOOK_SECRET_REQUIRED and not secret:
        logger.error("github_webhook_secret_not_configured")
        raise HTTPException(status_code=503, detail="GitHub webhook integration is not configured")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_WEBHOOK_BYTES:
            raise HTTPException(status_code=413, detail="Webhook payload is too large")
        body.extend(chunk)

    if secret and not _verify_webhook_signature(bytes(body), x_hub_signature_256, secret):
        logger.warning("invalid_github_webhook_signature")
        raise HTTPException(status_code=401, detail="Invalid signature")

    try:
        data = json.loads(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="Webhook payload must be a JSON object")

    if x_github_event not in {"installation", "issue_comment", "pull_request"}:
        return {"status": "ignored"}
    if not secret:
        raise HTTPException(status_code=503, detail="GitHub webhook integration is not configured")

    payload_digest = hashlib.sha256(body).hexdigest()
    return await asyncio.to_thread(
        _process_delivery, data, x_github_event, x_github_delivery or None, payload_digest
    )


def _existing_delivery(delivery_id: str | None, payload_digest: str) -> dict[str, Any] | None:
    with get_session() as db:
        query = db.query(GithubWebhookDelivery)
        columns = GithubWebhookDelivery.__table__.c
        match = columns.payload_digest == payload_digest
        if delivery_id:
            match = or_(match, columns.delivery_id == delivery_id)
        stored = query.filter(match).first()
        if stored is None:
            return None
        response = {"status": "duplicate_delivery"}
        if stored.debate_id:
            response["debate_id"] = stored.debate_id
        return response


def _process_delivery(
    data: dict[str, Any], event: str, delivery_id: str | None, payload_digest: str
) -> dict[str, Any]:
    duplicate = _existing_delivery(delivery_id, payload_digest)
    if duplicate:
        return duplicate

    delivery = GithubWebhookDelivery(payload_digest=payload_digest, delivery_id=delivery_id)
    try:
        return _handle_event(data, event, delivery)
    except IntegrityError:
        duplicate = _existing_delivery(delivery_id, payload_digest)
        if duplicate:
            return duplicate
        raise


def _handle_event(
    data: dict[str, Any], x_github_event: str, delivery: GithubWebhookDelivery
) -> dict[str, Any]:
    action = data.get("action")
    installation = data.get("installation") or {}
    if not isinstance(installation, dict):
        raise HTTPException(status_code=400, detail="Installation metadata must be an object")
    raw_installation_id = installation.get("id")
    installation_id = raw_installation_id if type(raw_installation_id) is int and 0 < raw_installation_id < 2**31 else None
    pr_repo: str | None = None
    pr_number: int | None = None
    commit_sha: str | None = None
    base_sha: str | None = None
    ticket_body = ""
    head_repo: str | None = None
    base_repo: str | None = None
    pr_branch: str | None = None
    pr_author: str | None = None
    manual_trigger = False

    if x_github_event in ("issue_comment", "pull_request") and installation_id is None:
        logger.warning("github_event_missing_installation", event=x_github_event)
        return {"status": "unverified_installation_ignored"}

    if x_github_event == "installation" and action in ("created", "deleted"):
        account = installation.get("account") or {}
        login = account.get("login") if isinstance(account, dict) else None
        if installation_id is None or not isinstance(login, str) or not (0 < len(login) <= 128):
            raise HTTPException(status_code=400, detail="Installation metadata is incomplete")
        account_type = str(account.get("type", "Unknown"))[:32]
        if settings.PUBLIC_ONBOARDING_ENABLED and type(account.get("id")) is not int:
            raise HTTPException(400, "Installation account ID is required")
        if action == "created":
            with get_session() as db:
                db.add(delivery)
                db.flush()
                existing = db.query(GithubInstallation).filter_by(
                    installation_id=installation_id
                ).first()
                if existing is None:
                    db.add(
                        GithubInstallation(
                            installation_id=installation_id,
                            account_login=login,
                            account_type=account_type,
                            account_id=str(account["id"]) if type(account.get("id")) is int else None,
                            tenant_id=f"github:{account['id']}" if settings.PUBLIC_ONBOARDING_ENABLED else login,
                        )
                    )
                else:
                    existing.account_login = login
                    existing.account_type = account_type
            return {"status": "installation_registered", "installation_id": installation_id}

        with get_session() as db:
            db.add(delivery)
            db.flush()
            db.query(GithubInstallation).filter_by(
                installation_id=installation_id
            ).delete(synchronize_session=False)
        return {"status": "installation_revoked", "installation_id": installation_id}

    if installation_id is None:
        return {"status": "ignored"}
    tenant_id = github_installation_tenant(installation_id)
    if not tenant_id:
        logger.warning("github_event_unregistered_installation", installation_id=installation_id)
        return {"status": "unverified_installation_ignored"}

    if x_github_event == "issue_comment" and action == "created":
        comment = data.get("comment") or {}
        if not isinstance(comment, dict) or comment.get("author_association") not in {"OWNER", "MEMBER", "COLLABORATOR"}:
            return {"status": "ignored"}
        comment_body = comment.get("body", "")
        if not isinstance(comment_body, str) or not _JANUS_TRIGGER_RE.search(comment_body):
            return {"status": "ignored"}
        issue = data.get("issue", {})
        if "pull_request" not in issue:
            return {"status": "ignored"}
        pr_repo = data.get("repository", {}).get("full_name")
        pr_number = issue.get("number")
        ticket_body = "Triggered by comment: " + comment_body
        manual_trigger = True
        pr_data = (
            _github_get(
                f"/repos/{pr_repo}/pulls/{pr_number}",
                installation_id=installation_id,
                tenant_id=tenant_id,
            )
            if isinstance(pr_repo, str) and _REPO_NAME_RE.fullmatch(pr_repo)
            and type(pr_number) is int and pr_number > 0
            else None
        )
        if isinstance(pr_data, dict):
            head = pr_data.get("head", {})
            base = pr_data.get("base", {})
            head_repo = (head.get("repo") or {}).get("full_name")
            base_repo = (base.get("repo") or {}).get("full_name")
            commit_sha = head.get("sha")
            base_sha = base.get("sha")
            pr_branch = head.get("ref")
            pr_author = (pr_data.get("user") or {}).get("login")

    elif x_github_event == "pull_request" and action in ("opened", "synchronize"):
        pr = data.get("pull_request", {})
        pr_repo = data.get("repository", {}).get("full_name")
        pr_number = pr.get("number")
        commit_sha = (pr.get("head") or {}).get("sha")
        base_sha = (pr.get("base") or {}).get("sha")
        ticket_body = (pr.get("title") or "") + "\n" + (pr.get("body") or "")
        head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
        base_repo = ((pr.get("base") or {}).get("repo") or {}).get("full_name")
        pr_branch = (pr.get("head") or {}).get("ref")
        pr_author = (pr.get("user") or {}).get("login")

    else:
        return {"status": "ignored"}

    if (
        not isinstance(pr_repo, str) or not _REPO_NAME_RE.fullmatch(pr_repo)
        or type(pr_number) is not int or pr_number <= 0
        or not isinstance(commit_sha, str) or not _COMMIT_SHA_RE.fullmatch(commit_sha)
    ):
        return {"status": "ignored"}

    # A missing pair means the event could not be verified. Never treat it as
    # an internal PR merely because the API token or payload is incomplete.
    if not head_repo or base_repo != pr_repo:
        logger.warning("github_pr_metadata_unverified", pr_repo=pr_repo, pr_number=pr_number)
        return {"status": "unverified_pr_ignored"}
    if head_repo != base_repo:
        logger.warning("fork_pr_ignored", pr_repo=pr_repo, pr_number=pr_number, head=head_repo)
        return {"status": "fork_pr_ignored"}

    if not manual_trigger and not _repo_trigger_is_automatic(
        pr_repo, commit_sha, installation_id, tenant_id
    ):
        logger.info("github_automatic_trigger_not_enabled", pr_repo=pr_repo, pr_number=pr_number)
        return {"status": "automatic_trigger_disabled"}

    target_file = _get_primary_target_file(
        pr_repo, pr_number, installation_id, tenant_id
    )
    if not target_file:
        return {"status": "no_supported_source_file"}

    base_policy = _repo_config_for_ref(pr_repo, base_sha, installation_id, tenant_id)
    if base_policy is not None:
        delivery.apply_patch_allowed = base_policy.apply_patch
        if delivery.apply_patch_allowed:
            delivery.patch_base_sha = base_sha
        delivery.auto_merge_allowed = should_auto_merge(
            base_policy, merged=True, needs_human_review=False, pr_branch=pr_branch, pr_author=pr_author
        )
    debate_id = str(uuid.uuid4())
    with get_session() as db:
        from core.tenants import reserve_review

        reserve_review(db, tenant_id)
        delivery.debate_id = debate_id
        db.add(delivery)
        db.flush()
        session = DebateSession(
            id=debate_id,
            repo_ref=pr_repo,
            target_file=target_file,
            ticket=ticket_body[:4096],
            status="queued",
            pr_repo=pr_repo,
            pr_number=pr_number,
            commit_sha=commit_sha,
            pr_branch=pr_branch,
            pr_author=pr_author,
            github_installation_id=installation_id,
            tenant_id=tenant_id,
        )
        db.add(session)
        record_queued_entry(db, session, f"GitHub PR #{pr_number}")

    logger.info(
        "github_webhook_debate_enqueued",
        debate_id=debate_id,
        pr_repo=pr_repo,
        pr_number=pr_number,
        target_file=target_file,
    )
    _post_ack_comment(pr_repo, pr_number, installation_id, tenant_id)
    if commit_sha:
        _post_review_pending(pr_repo, commit_sha, installation_id, tenant_id)
    return {"status": "review_queued", "debate_id": debate_id}
