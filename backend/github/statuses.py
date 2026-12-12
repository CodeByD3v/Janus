"""Publish commit statuses using installation-scoped GitHub credentials."""

from __future__ import annotations

import httpx

from backend.github.credentials import github_headers
from backend.runtime.config import settings
from backend.runtime.observability import get_logger

logger = get_logger(__name__)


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
    """Post a commit status via GitHub's Statuses API.

    Uses ``POST /repos/{owner}/{repo}/statuses/{sha}`` to set a status on
    the given commit.  ``state`` must be one of ``error``, ``failure``,
    ``pending``, or ``success``.

    Best-effort: failures are logged and swallowed — a broken status
    post must never block the webhook flow.
    """
    headers = github_headers(installation_id, tenant_id)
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
