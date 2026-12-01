"""
notifications.py — post debate outcomes where the developer already is
(GAP 17 / TASK 18).

Two optional, independent side effects fired after a debate completes:

- A GitHub PR comment, if `pr_repo` + `pr_number` were provided when the
  debate was enqueued (see api/schemas.py's CreateDebateRequest).
- A webhook POST with a JSON summary, if a `webhook_url` was provided
  per-request, or DEFAULT_WEBHOOK_URL is configured server-side as a
  fallback.

Neither requires a new UI — both are side effects at the end of a debate
that has ALREADY completed and been persisted. A debate with no PR
reference and no webhook configured (either per-request or via
DEFAULT_WEBHOOK_URL) behaves exactly as it did before this module
existed — notify_debate_outcome() is simply a no-op in that case.

WHY THIS USES A PR COMMENT, NOT A CHECK RUN: GitHub's Check Runs API
gives richer pass/fail UI in the PR's checks tab, but requires a GitHub
App installation token — meaningfully more setup (registering a GitHub
App, handling installation tokens) than the Issues API's comment
endpoint, which works with a plain personal access token. A Check Run
integration is a reasonable future upgrade (documented in AGENTS.md) if
richer UI is worth that setup cost; the comment endpoint satisfies "post
where the developer already is" without it.

Every function here is best-effort: failures are logged and swallowed,
never raised. A broken webhook or an expired GitHub token must not make
an already-successful, already-persisted debate look like it failed.

SSRF protection (found in a security audit, fixed here): webhook_url is
attacker-controlled — any tenant can set it on their own debate requests
(see api/schemas.py). Before this fix, post_webhook() made an unrestricted
requests.post(url) with no destination check, so a malicious tenant could
supply an internal address (e.g. AWS/GCP's metadata endpoint,
169.254.169.254) or an internal service URL to have Janus's own backend
make requests against infrastructure the tenant has no direct network
access to. _is_safe_webhook_url() resolves the hostname and rejects any
URL whose resolved address is private/loopback/link-local/reserved/
multicast/unspecified, checking ALL resolved addresses (a hostname can
have multiple A/AAAA records) before allowing the request.

DNS rebinding is closed by resolving and validating the destination once,
then passing that exact public IP to a custom urllib3 transport adapter. The
adapter preserves the original hostname for the HTTP Host header and HTTPS
SNI/certificate verification, but opens the socket only to the validated IP.
Redirects and environment proxies are disabled so the request cannot escape
the validated destination through either mechanism.

"""

from __future__ import annotations

import ipaddress
import re
import socket
from typing import Any
from urllib.parse import urlparse

import requests

from core.config import settings
from core.github_credentials import github_headers
from core.observability import get_logger
from core.webhook_transport import PinnedIPAdapter

logger = get_logger(__name__)

_SUMMARY_SNIPPET_CHARS = 300


def _resolve_safe_webhook_ip(url: str) -> tuple[str | None, str]:
    """Resolve, validate, and return the exact public IP to use for a request.

    The returned IP is passed directly to the transport. This makes the
    validation and connection use the same DNS result, so a later DNS answer
    cannot redirect the request to an internal address.
    """
    try:
        parsed = urlparse(url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as e:
        return None, f"invalid webhook URL: {e}"

    if parsed.scheme not in ("http", "https"):
        return None, f"unsupported scheme: {parsed.scheme!r}"

    hostname = parsed.hostname
    if not hostname:
        return None, "no hostname in URL"

    try:
        addr_infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as e:
        return None, f"could not resolve hostname: {e}"

    safe_ips: list[str] = []
    for _family, _type, _proto, _canonname, sockaddr in addr_infos:
        ip_str = sockaddr[0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return None, f"resolved to an unparseable address: {ip_str}"

        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            return None, (
                f"resolves to a private/internal address ({ip_str}) — "
                "refusing to send a webhook request to it"
            )
        safe_ips.append(ip_str)

    if not safe_ips:
        return None, "hostname resolved without any usable address"
    return safe_ips[0], ""


def _is_safe_webhook_url(url: str) -> tuple[bool, str]:
    """Return whether a webhook URL resolves only to public addresses."""
    pinned_ip, reason = _resolve_safe_webhook_ip(url)
    return pinned_ip is not None, reason


# Matches an absolute filesystem path likely to reveal local machine
# details if rendered in a public PR comment: a Windows drive-letter path
# (C:\Users\...), or a *nix path through one of our own sandbox temp dirs
# (sandbox_copy() in core/gate.py always prefixes these with
# "adv_review_sandbox_", so that prefix is what we key on rather than
# redacting every /tmp path on the system, which would be over-broad).
_ABS_PATH_PATTERN = re.compile(
    r"[A-Za-z]:\\(?:[^\s\\\"']+\\)*[^\s\\\"']*"
    r"|/(?:[^\s\"']*/)*adv_review_sandbox[^\s\"']*"
)


def _redact_paths(text: str) -> str:
    """Redact absolute sandbox filesystem paths from user-facing text."""
    return _ABS_PATH_PATTERN.sub("[sandbox path redacted]", text)


def _strip_fenced_tool_call_blocks(text: str) -> str:
    """Remove ```json ... ``` fenced blocks whose content is a tool call.

    Models sometimes wrap a raw tool-call JSON blob in a markdown code
    fence rather than emitting it as bare text. A fence is only stripped
    if its contents actually look like a tool call (has both "name" and
    "arguments" keys) -- a legitimate fenced JSON example in a review
    comment should survive untouched.
    """

    def _maybe_strip(match: re.Match[str]) -> str:
        body = match.group(1)
        if '"name":' in body and '"arguments":' in body:
            return ""
        return match.group(0)

    return re.sub(r"```(?:json)?\n(.*?)```", _maybe_strip, text, flags=re.DOTALL)


def _strip_balanced_json_tool_calls(text: str) -> str:
    """Remove {"name": ..., "arguments": {...}} blobs from anywhere in
    the text, including ones that span multiple lines.

    A brace-balancing scan is used instead of a regex because tool-call
    arguments can themselves contain nested braces, quotes, and escaped
    characters (e.g. a patch's own source code as a JSON string value)
    that a naive regex cannot safely match without either under- or
    over-matching.
    """
    # Allow whitespace between the opening brace and "name": pretty-printed
    # JSON (e.g. '{\n  "name": ...') is common enough in real model output
    # that an exact '{"name":' prefix match misses it.
    _name_key = re.compile(r'\{\s*"name"\s*:')

    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        head_match = _name_key.match(text, i)
        if text[i] == "{" and head_match:
            depth = 0
            in_string = False
            escape = False
            j = i
            while j < n:
                ch = text[j]
                if in_string:
                    if escape:
                        escape = False
                    elif ch == "\\":
                        escape = True
                    elif ch == '"':
                        in_string = False
                else:
                    if ch == '"':
                        in_string = True
                    elif ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
                        if depth == 0:
                            j += 1
                            break
                j += 1
            candidate = text[i:j]
            # Only treat it as a tool call -- and thus drop it -- if it
            # actually has an "arguments" key. A legitimate code snippet
            # that happens to start with the literal text {"name": should
            # not be silently eaten.
            if '"arguments":' in candidate and depth == 0:
                i = j
                continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _clean_llm_text(text: str) -> str:
    """Remove raw JSON tool calls, fenced tool-call blocks, and sandbox
    filesystem paths from LLM output before it's rendered to a public
    PR comment.

    This does NOT attempt to strip free-form internal monologue prose
    (e.g. "Wait, I am the Patcher, not the Reviewer..."). That's a
    different problem: it isn't structurally distinguishable from
    legitimate reviewer/patcher commentary by pattern-matching alone,
    and a heuristic aggressive enough to catch it would risk eating real
    review content. Eliminating it needs a structural fix upstream (the
    agent's reasoning and its final answer kept in separate fields, with
    only the final answer ever reaching notifications), not a text
    filter here.
    """
    if not text:
        return text
    text = _strip_fenced_tool_call_blocks(text)
    text = _strip_balanced_json_tool_calls(text)
    text = _redact_paths(text)

    lines = [
        line
        for line in text.splitlines()
        if not line.strip().startswith("Function call:")
    ]
    cleaned = "\n".join(lines)
    # Collapse blank-line runs left behind by removals.
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()

def format_debate_summary(
    debate_id: str,
    merged: bool,
    rounds: list[dict[str, Any]],
    final_gate: dict[str, Any] | None,
) -> str:
    """Render a human-readable Markdown summary of a completed debate.

    `rounds` is a list of round dicts — either RoundLog converted via
    dataclasses.asdict(), or Round.to_dict() — both use the same key
    names, so this works with either the in-memory orchestrator result
    or a row reloaded from the database.
    """
    verdict = "Merged" if merged else "Rejected"
    lines: list[str] = [
        f"### Janus adversarial review — {verdict}",
        "",
        f"Debate `{debate_id}` ran {len(rounds)} round(s).",
        "",
    ]

    for r in rounds:
        round_num = r.get("round_num")
        reviewer_text = _clean_llm_text((r.get("reviewer_text") or "").strip())
        stop_reason = r.get("stop_reason")
        gate_result = r.get("gate_result") or {}
        gate_passed = gate_result.get("passed")
        gate_label = "pass" if gate_passed else "fail"

        header = f"**Round {round_num}** — gate: {gate_label}"
        if stop_reason:
            header += f" ({stop_reason})"
        lines.append(header)

        if reviewer_text:
            snippet = reviewer_text[:_SUMMARY_SNIPPET_CHARS]
            if len(reviewer_text) > _SUMMARY_SNIPPET_CHARS:
                snippet += "…"
            # Replace newlines with spaces so the blockquote doesn't break
            snippet = snippet.replace('\n', ' ')
            lines.append(f"> {snippet}")

        patch_text = _clean_llm_text((r.get("patch_text") or "").strip())
        if patch_text:
            lines.append("")
            lines.append("<details>")
            lines.append(f"<summary>View Patcher Fix (Round {round_num})</summary>")
            lines.append("")
            lines.append(f"{patch_text}")
            lines.append("")
            lines.append("</details>")

        lines.append("")

    if final_gate:
        checks = final_gate.get("checks", [])
        if checks:
            lines.append("**Final gate:**")
            for c in checks:
                mark = "pass" if c.get("passed") else "FAIL"
                lines.append(f"- [{mark}] {c.get('check')}")

    return "\n".join(lines)

def submit_github_pr_review(
    pr_repo: str,
    pr_number: int,
    body: str,
    event: str,
    installation_id: int | None = None,
    tenant_id: str | None = None,
) -> bool:
    """Submit a formal Pull Request Review via GitHub's Reviews API.

    Uses ``POST /repos/{owner}/{repo}/pulls/{number}/reviews`` so that
    the GitHub App appears in the **Reviewers** sidebar of the PR with
    the appropriate approval icon.

    ``event`` must be one of ``"APPROVE"``, ``"REQUEST_CHANGES"``, or
    ``"COMMENT"``.

    Never raises. Returns True on success, False on any failure.
    """
    try:
        headers = github_headers(
            installation_id,
            tenant_id,
            legacy_token=getattr(settings, "GITHUB_TOKEN", None),
        )
    except Exception:
        logger.warning(
            "github_review_credential_error",
            pr_repo=pr_repo,
            pr_number=pr_number,
            exc_info=True,
        )
        return False
    if headers is None:
        logger.warning(
            "github_review_skipped_no_credentials",
            pr_repo=pr_repo,
            pr_number=pr_number,
        )
        return False

    url = f"{settings.GITHUB_API_URL}/repos/{pr_repo}/pulls/{pr_number}/reviews"

    try:
        resp = requests.post(
            url,
            json={"body": body, "event": event},
            headers=headers,
            timeout=settings.NOTIFICATION_TIMEOUT_SECONDS,
        )
        if resp.status_code >= 300:
            logger.warning(
                "github_pr_review_failed",
                pr_repo=pr_repo,
                pr_number=pr_number,
                status_code=resp.status_code,
                response=resp.text[:500],
            )
            return False

        logger.info(
            "github_pr_review_submitted",
            pr_repo=pr_repo,
            pr_number=pr_number,
            event=event,
        )
        return True

    except requests.RequestException as e:
        logger.warning(
            "github_pr_review_error",
            pr_repo=pr_repo,
            pr_number=pr_number,
            error=str(e),
        )
        return False


def post_github_pr_comment(
    pr_repo: str,
    pr_number: int,
    body: str,
    installation_id: int | None = None,
    tenant_id: str | None = None,
) -> bool:

    """Post `body` as a comment on the given PR.

    Uses GitHub's Issues API (``/issues/{number}/comments``), which works
    for both issues and PRs.  This serves as a fallback when the formal
    Pull Request Reviews API is not available or not desired.

    Never raises. Returns True on success, False on any failure
    (missing token, network error, non-2xx response) — the caller does
    not need to handle exceptions from this function.
    """
    try:
        headers = github_headers(
            installation_id,
            tenant_id,
            legacy_token=getattr(settings, "GITHUB_TOKEN", None),
        )
    except Exception:
        logger.warning(
            "github_notification_credential_error",
            pr_repo=pr_repo,
            pr_number=pr_number,
            exc_info=True,
        )
        return False
    if headers is None:
        logger.warning(
            "github_notification_skipped_no_credentials",
            pr_repo=pr_repo,
            pr_number=pr_number,
        )
        return False

    url = f"{settings.GITHUB_API_URL}/repos/{pr_repo}/issues/{pr_number}/comments"

    try:
        resp = requests.post(
            url,
            json={"body": body},
            headers=headers,
            timeout=settings.NOTIFICATION_TIMEOUT_SECONDS,
        )
        if resp.status_code >= 300:
            logger.warning(
                "github_pr_comment_failed",
                pr_repo=pr_repo,
                pr_number=pr_number,
                status_code=resp.status_code,
                response=resp.text[:500],
            )
            return False

        logger.info("github_pr_comment_posted", pr_repo=pr_repo, pr_number=pr_number)
        return True

    except requests.RequestException as e:
        logger.warning(
            "github_pr_comment_error",
            pr_repo=pr_repo,
            pr_number=pr_number,
            error=str(e),
        )
        return False


def post_webhook(url: str, payload: dict[str, Any]) -> bool:
    """POST a JSON summary payload to a configured webhook URL.

    Never raises. Returns True on success, False on any failure —
    including a URL that resolves to a private/internal address, which
    is rejected before any request is made. The validated address is pinned
    for the actual socket connection, closing the DNS-rebinding gap.
    """

    pinned_ip, reason = _resolve_safe_webhook_ip(url)
    if pinned_ip is None:
        logger.warning("webhook_notification_blocked_ssrf", url=url, reason=reason)
        return False

    session = requests.Session()
    session.trust_env = False
    adapter = PinnedIPAdapter(pinned_ip)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    try:
        resp = session.post(
            url,
            json=payload,
            timeout=settings.NOTIFICATION_TIMEOUT_SECONDS,
            allow_redirects=False,
        )

        if resp.status_code >= 300:
            logger.warning(
                "webhook_notification_failed",
                url=url,
                status_code=resp.status_code,
            )
            return False

        logger.info("webhook_notification_sent", url=url)
        return True

    except requests.RequestException as e:
        logger.warning("webhook_notification_error", url=url, error=str(e))
        return False
    finally:
        session.close()


def notify_debate_outcome(

    debate_id: str,
    merged: bool,
    rounds: list[dict[str, Any]],
    final_gate: dict[str, Any] | None,
    pr_repo: str | None = None,
    pr_number: int | None = None,
    webhook_url: str | None = None,
    installation_id: int | None = None,
    tenant_id: str | None = None,
    commit_sha: str | None = None,
    needs_human_review: bool = False,
) -> None:

    """Fire optional notification side effects for a completed debate.

    Side effects (all independently optional):
    - Submits a formal Pull Request Review via the Reviews API so Janus
      appears in the Reviewers sidebar (APPROVE / REQUEST_CHANGES / COMMENT).
      Falls back to an issue comment if the review submission fails.
    - Updates the commit status check if pr_repo and commit_sha are set.
    - Posts a webhook if webhook_url was passed or DEFAULT_WEBHOOK_URL
      is configured.

    With no PR reference, commit reference, or webhook, this is a no-op.
    """
    if not (pr_repo and (pr_number or commit_sha)) and not (webhook_url or settings.DEFAULT_WEBHOOK_URL):
        return

    summary = format_debate_summary(debate_id, merged, rounds, final_gate)

    if pr_repo and pr_number:
        # Determine the review verdict for the Reviews API.
        if merged:
            review_event = "APPROVE"
        elif needs_human_review:
            review_event = "COMMENT"
        else:
            review_event = "REQUEST_CHANGES"

        # Try formal PR review first; fall back to plain comment.
        review_posted = submit_github_pr_review(
            pr_repo,
            pr_number,
            summary,
            event=review_event,
            installation_id=installation_id,
            tenant_id=tenant_id,
        )
        if not review_posted:
            post_github_pr_comment(
                pr_repo,
                pr_number,
                summary,
                installation_id=installation_id,
                tenant_id=tenant_id,
            )

    if pr_repo and commit_sha:
        try:
            from api.github_app import post_commit_status

            state = "success" if merged else "failure"
            description = "Janus review passed" if merged else "Janus review found issues"
            post_commit_status(
                pr_repo=pr_repo,
                commit_sha=commit_sha,
                state=state,
                description=description,
                installation_id=installation_id,
                tenant_id=tenant_id,
            )
        except Exception as exc:
            logger.warning("github_commit_status_outcome_failed", error=str(exc))

    effective_webhook = webhook_url or settings.DEFAULT_WEBHOOK_URL
    if effective_webhook:
        post_webhook(
            effective_webhook,
            {
                "debate_id": debate_id,
                "merged": merged,
                "round_count": len(rounds),
                "summary": summary,
            },
        )
