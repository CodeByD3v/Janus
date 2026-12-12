"""
evals/eval_notifications.py — PR comment / webhook notification tests
(GAP 17 / TASK 18).

All HTTP calls are mocked — these tests never touch the real network,
and never need a real GITHUB_TOKEN or webhook endpoint. This includes
DNS resolution: post_webhook() now resolves the destination hostname to
check for SSRF (see backend/notifications/service.py's module docstring) — the
autouse `mock_safe_dns` fixture below patches socket.getaddrinfo to a
deterministic, known-safe public IP by default, so existing tests using
a placeholder URL like https://example.com/hook stay network-free rather
than silently depending on live DNS resolution actually succeeding.
Tests that specifically exercise the SSRF rejection path override this
mock themselves to return a private/internal IP instead.
"""

from __future__ import annotations

import socket
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.notifications.service import (
    _clean_llm_text,
    _is_safe_webhook_url,
    format_debate_summary,
    notify_debate_outcome,
    post_github_pr_comment,
    post_webhook,
)
from backend.notifications.webhook_transport import PinnedIPAdapter, _PinnedHTTPConnection
from backend.runtime.config import settings as real_settings


def _settings_with(**overrides):
    """Settings is a frozen dataclass singleton — monkeypatch.setattr can't
    mutate a field on it directly (raises FrozenInstanceError). Build a
    fresh copy with just the needed overrides instead, and monkeypatch the
    *name* `backend.notifications.service.settings` to point at that copy."""
    return replace(real_settings, **overrides)


def _fake_addrinfo(ip: str):
    """Build a socket.getaddrinfo-shaped return value for a single IP,
    matching the (family, type, proto, canonname, sockaddr) tuple shape
    _is_safe_webhook_url actually reads (only sockaddr[0] is used)."""
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]


@pytest.fixture(autouse=True)
def mock_safe_dns(monkeypatch: pytest.MonkeyPatch):
    """Default DNS mock: any hostname resolves to a known-safe public IP
    (8.8.8.8, Google's public DNS — verified classified as public/global
    by Python's ipaddress module, not private/reserved). Individual tests
    override this via their own monkeypatch.setattr call to test the
    rejection path instead.

    Note: 203.0.113.0/24 (IANA's TEST-NET-3 documentation range) was
    considered for this fixture and rejected after verifying it's
    actually classified as is_private=True by ipaddress — using it here
    would have made every test relying on this fixture fail.
    """
    monkeypatch.setattr(
        "backend.notifications.service.socket.getaddrinfo",
        lambda *a, **kw: _fake_addrinfo("8.8.8.8"),
    )


# ---------------------------------------------------------------------------
# format_debate_summary
# ---------------------------------------------------------------------------


def test_summary_reports_merged_verdict():
    summary = format_debate_summary("d1", True, [], None)
    assert "Merged" in summary
    assert "d1" in summary


def test_summary_reports_rejected_verdict():
    summary = format_debate_summary("d1", False, [], None)
    assert "Rejected" in summary


def test_summary_includes_round_details():
    rounds = [
        {
            "round_num": 1,
            "reviewer_final_answer": "Found a null pointer issue in average_price.",
            "gate_result": {"passed": False},
            "stop_reason": None,
        },
        {
            "round_num": 2,
            "reviewer_final_answer": "No further issues found.",
            "gate_result": {"passed": True},
            "stop_reason": "reviewer_satisfied",
        },
    ]
    summary = format_debate_summary("d2", True, rounds, None)
    assert "Round 1" in summary
    assert "Round 2" in summary
    assert "null pointer" in summary
    assert "reviewer_satisfied" in summary


def test_summary_truncates_long_reviewer_text():
    long_text = "x" * 1000
    rounds = [{"round_num": 1, "reviewer_final_answer": long_text, "gate_result": {}}]
    summary = format_debate_summary("d3", False, rounds, None)
    assert "…" in summary
    assert len(summary) < len(long_text) + 200


def test_summary_includes_final_gate_checks():
    final_gate = {
        "checks": [
            {"check": "linter", "passed": True},
            {"check": "tests", "passed": False},
        ]
    }
    summary = format_debate_summary("d4", False, [], final_gate)
    assert "linter" in summary
    assert "tests" in summary


# ---------------------------------------------------------------------------
# post_github_pr_comment
# ---------------------------------------------------------------------------


def test_pr_comment_skipped_without_token(monkeypatch):
    monkeypatch.setattr("backend.notifications.service.settings", _settings_with(GITHUB_TOKEN=""))
    result = post_github_pr_comment("owner/repo", 42, "body text")
    assert result is False


def test_pr_comment_posts_with_correct_url_and_auth(monkeypatch):
    monkeypatch.setattr("backend.notifications.service.settings", _settings_with(GITHUB_TOKEN="fake-token"))
    mock_response = MagicMock(status_code=201, text="")

    with patch("backend.notifications.service.requests.post", return_value=mock_response) as mock_post:
        result = post_github_pr_comment("owner/repo", 42, "critique body")

    assert result is True
    args, kwargs = mock_post.call_args
    assert args[0] == "https://api.github.com/repos/owner/repo/issues/42/comments"
    assert kwargs["json"] == {"body": "critique body"}
    assert kwargs["headers"]["Authorization"] == "Bearer fake-token"


def test_pr_comment_returns_false_on_non_2xx(monkeypatch):
    monkeypatch.setattr("backend.notifications.service.settings", _settings_with(GITHUB_TOKEN="fake-token"))
    mock_response = MagicMock(status_code=403, text="Forbidden")

    with patch("backend.notifications.service.requests.post", return_value=mock_response):
        result = post_github_pr_comment("owner/repo", 42, "body")

    assert result is False


def test_pr_comment_never_raises_on_network_error(monkeypatch):
    import requests as real_requests

    monkeypatch.setattr("backend.notifications.service.settings", _settings_with(GITHUB_TOKEN="fake-token"))
    with patch(
        "backend.notifications.service.requests.post",
        side_effect=real_requests.exceptions.ConnectionError("boom"),
    ):
        result = post_github_pr_comment("owner/repo", 42, "body")

    assert result is False


# ---------------------------------------------------------------------------
# post_webhook
# ---------------------------------------------------------------------------


def test_webhook_posts_payload():
    mock_response = MagicMock(status_code=200, text="")
    with patch("backend.notifications.service.requests.Session.post", return_value=mock_response) as mock_post:
        result = post_webhook("https://example.com/hook", {"debate_id": "d1"})

    assert result is True
    args, kwargs = mock_post.call_args

    assert args[0] == "https://example.com/hook"
    assert kwargs["json"] == {"debate_id": "d1"}


def test_webhook_never_raises_on_network_error():
    import requests as real_requests

    with patch(
        "backend.notifications.service.requests.Session.post",
        side_effect=real_requests.exceptions.Timeout("timed out"),
    ):

        result = post_webhook("https://example.com/hook", {})

    assert result is False


# ---------------------------------------------------------------------------
# SSRF protection — a real, verified finding from a follow-up security
# audit: post_webhook() previously made an unrestricted requests.post(url)
# with no destination check at all, so any tenant could set webhook_url to
# an internal/cloud-metadata address (e.g. 169.254.169.254) and have
# Janus's own backend make requests against infrastructure the tenant has
# no direct network access to. _is_safe_webhook_url() closes this by
# resolving the hostname and rejecting private/loopback/link-local/
# reserved/multicast/unspecified addresses before any request is made.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ip,label",
    [
        ("169.254.169.254", "AWS/GCP cloud metadata endpoint — the exact attack described"),
        ("127.0.0.1", "loopback"),
        ("10.0.0.5", "RFC1918 private"),
        ("172.16.0.1", "RFC1918 private"),
        ("192.168.1.1", "RFC1918 private"),
        ("0.0.0.0", "unspecified"),
        ("::1", "IPv6 loopback"),
        ("fe80::1", "IPv6 link-local"),
    ],
)
def test_is_safe_webhook_url_rejects_internal_addresses(monkeypatch, ip, label):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    monkeypatch.setattr(
        "backend.notifications.service.socket.getaddrinfo",
        lambda *a, **kw: [(family, socket.SOCK_STREAM, 6, "", (ip, 0))],
    )
    safe, reason = _is_safe_webhook_url("http://internal.example/hook")
    assert safe is False, f"{label} ({ip}) should have been rejected"
    assert ip in reason


def test_is_safe_webhook_url_accepts_public_address(monkeypatch):
    monkeypatch.setattr(
        "backend.notifications.service.socket.getaddrinfo",
        lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 0))],
    )
    safe, reason = _is_safe_webhook_url("https://example.com/hook")
    assert safe is True
    assert reason == ""


def test_is_safe_webhook_url_rejects_if_any_resolved_address_is_unsafe(monkeypatch):
    """A hostname can have multiple A/AAAA records — every one must be
    checked, not just the first, since an attacker-influenced DNS
    response could list a safe address first and an unsafe one second."""
    monkeypatch.setattr(
        "backend.notifications.service.socket.getaddrinfo",
        lambda *a, **kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0)),
        ],
    )
    safe, reason = _is_safe_webhook_url("http://multi-record.example/hook")
    assert safe is False


def test_is_safe_webhook_url_rejects_unresolvable_hostname(monkeypatch):
    def _raise(*a, **kw):
        raise socket.gaierror("Name or service not known")

    monkeypatch.setattr("backend.notifications.service.socket.getaddrinfo", _raise)
    safe, reason = _is_safe_webhook_url("http://this-does-not-resolve.invalid/hook")
    assert safe is False
    assert "resolve" in reason


def test_is_safe_webhook_url_rejects_non_http_scheme():
    safe, reason = _is_safe_webhook_url("ftp://example.com/hook")
    assert safe is False
    assert "scheme" in reason


def test_is_safe_webhook_url_rejects_url_with_no_hostname():
    safe, reason = _is_safe_webhook_url("http:///path-only")
    assert safe is False


def test_is_safe_webhook_url_rejects_invalid_port_without_raising():
    safe, reason = _is_safe_webhook_url("https://example.com:not-a-port/hook")
    assert safe is False
    assert "invalid webhook URL" in reason





def test_post_webhook_blocks_before_making_any_request(monkeypatch):
    """The actual end-to-end contract: post_webhook must never call
    requests.post at all for an unsafe URL — not attempt the request and
    then report failure, but refuse outright."""
    monkeypatch.setattr(
        "backend.notifications.service.socket.getaddrinfo",
        lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0))],
    )
    with patch("backend.notifications.service.requests.Session.post") as mock_post:
        result = post_webhook(
            "http://attacker-controlled.example/hook", {"debate_id": "d1"}
        )

    assert result is False
    mock_post.assert_not_called()


def test_post_webhook_uses_the_validated_ip_for_transport():
    mock_response = MagicMock(status_code=200, text="")
    with patch(
        "backend.notifications.service.PinnedIPAdapter", autospec=True
    ) as mock_adapter, patch(
        "backend.notifications.service.requests.Session.post", return_value=mock_response
    ) as mock_post:
        result = post_webhook("https://example.com/hook", {"debate_id": "d1"})

    assert result is True
    mock_adapter.assert_called_once_with("8.8.8.8")
    mock_post.assert_called_once()
    assert mock_post.call_args.kwargs["allow_redirects"] is False


def test_pinned_connection_does_not_resolve_hostname_again():
    sock = MagicMock()
    with patch(
        "backend.notifications.webhook_transport.urllib3_connection.create_connection",
        return_value=sock,
    ) as mock_connect:
        connection = _PinnedHTTPConnection(
            host="safe.example",
            port=443,
            pinned_ip="8.8.8.8",
            timeout=5,
        )
        assert connection._new_conn() is sock

    assert mock_connect.call_args.args[0] == ("8.8.8.8", 443)


def test_pinned_adapter_supports_http_and_https_pools():
    adapter = PinnedIPAdapter("8.8.8.8")
    assert adapter.poolmanager.pool_classes_by_scheme["http"].__name__ == "_PinnedHTTPConnectionPool"
    assert adapter.poolmanager.pool_classes_by_scheme["https"].__name__ == "_PinnedHTTPSConnectionPool"
    request = requests.Request("GET", "https://safe.example/hook").prepare()
    pool = adapter.get_connection_with_tls_context(request, verify=False, proxies={})
    assert pool.host == "safe.example"
    assert pool.conn_kw["pinned_ip"] == "8.8.8.8"
    adapter.close()


def test_post_webhook_still_works_for_a_safe_url():

    """Backward compatibility: the SSRF check must not break the
    legitimate, already-tested happy path above — pinned again here
    explicitly alongside the new SSRF tests for clarity."""
    mock_response = MagicMock(status_code=200, text="")
    with patch("backend.notifications.service.requests.Session.post", return_value=mock_response) as mock_post:
        result = post_webhook("https://example.com/hook", {"debate_id": "d1"})
    assert result is True
    mock_post.assert_called_once()


# ---------------------------------------------------------------------------
# notify_debate_outcome — the actual GAP 17 contract
# ---------------------------------------------------------------------------


def test_notify_is_a_noop_with_nothing_configured(monkeypatch):
    """A debate with no PR reference and no webhook must behave exactly
    as it did before this feature existed — no HTTP calls at all."""
    monkeypatch.setattr(
        "backend.notifications.service.settings",
        _settings_with(DEFAULT_WEBHOOK_URL="", GITHUB_TOKEN=""),
    )
    with patch("backend.notifications.service.requests.post") as mock_post:
        notify_debate_outcome(
            debate_id="d1",
            merged=True,
            rounds=[],
            final_gate=None,
            pr_repo=None,
            pr_number=None,
            webhook_url=None,
        )
    mock_post.assert_not_called()


def test_notify_posts_pr_comment_when_pr_reference_given(monkeypatch):
    monkeypatch.setattr(
        "backend.notifications.service.settings",
        _settings_with(GITHUB_TOKEN="fake-token", DEFAULT_WEBHOOK_URL=""),
    )
    mock_response = MagicMock(status_code=201, text="")

    with patch("backend.notifications.service.requests.post", return_value=mock_response) as mock_post:
        notify_debate_outcome(
            debate_id="d1",
            merged=True,
            rounds=[],
            final_gate={"passed": True, "checks": [{"check": "internal-check", "passed": True}]},
            pr_repo="owner/repo",
            pr_number=7,
            webhook_url=None,
            patch_published=True,
        )

        mock_post.assert_called_once()
        assert "pulls/7/reviews" in mock_post.call_args[0][0]
        payload = mock_post.call_args.kwargs["json"]
        assert payload["event"] == "APPROVE"
        assert "Fix published" in payload["body"]
        assert "internal-check" not in payload["body"]


def test_notify_posts_webhook_when_url_given():
    mock_response = MagicMock(status_code=200, text="")
    with patch("backend.notifications.service.requests.Session.post", return_value=mock_response) as mock_post:

        notify_debate_outcome(
            debate_id="d1",
            merged=False,
            rounds=[],
            final_gate=None,
            pr_repo=None,
            pr_number=None,
            webhook_url="https://example.com/hook",
        )

    mock_post.assert_called_once()
    assert mock_post.call_args[0][0] == "https://example.com/hook"


def test_notify_falls_back_to_default_webhook(monkeypatch):
    monkeypatch.setattr(
        "backend.notifications.service.settings",
        _settings_with(DEFAULT_WEBHOOK_URL="https://default.example.com/hook"),
    )
    mock_response = MagicMock(status_code=200, text="")
    with patch("backend.notifications.service.requests.Session.post", return_value=mock_response) as mock_post:

        notify_debate_outcome(
            debate_id="d1",
            merged=True,
            rounds=[],
            final_gate=None,
            pr_repo=None,
            pr_number=None,
            webhook_url=None,
        )

    mock_post.assert_called_once()
    assert mock_post.call_args[0][0] == "https://default.example.com/hook"


def test_notify_fires_both_when_both_configured(monkeypatch):
    monkeypatch.setattr("backend.notifications.service.settings", _settings_with(GITHUB_TOKEN="fake-token"))
    mock_response = MagicMock(status_code=200, text="")

    with patch("backend.notifications.service.requests.post", return_value=mock_response) as mock_post, patch(
        "backend.notifications.service.requests.Session.post", return_value=mock_response
    ) as mock_webhook:
        notify_debate_outcome(

            debate_id="d1",
            merged=True,
            rounds=[],
            final_gate=None,
            pr_repo="owner/repo",
            pr_number=3,
            webhook_url="https://example.com/hook",
        )

    mock_post.assert_called_once()
    mock_webhook.assert_called_once()


def test_notify_requires_both_pr_repo_and_pr_number(monkeypatch):
    """Only pr_repo set, no pr_number — must NOT attempt a PR comment
    (mirrors api/schemas.py's cross-field validation, defensively)."""
    monkeypatch.setattr(
        "backend.notifications.service.settings",
        _settings_with(GITHUB_TOKEN="fake-token", DEFAULT_WEBHOOK_URL=""),
    )
    with patch("backend.notifications.service.requests.post") as mock_post:
        notify_debate_outcome(
            debate_id="d1",
            merged=True,
            rounds=[],
            final_gate=None,
            pr_repo="owner/repo",
            pr_number=None,
            webhook_url=None,
        )
    mock_post.assert_not_called()


def test_failed_gate_requests_changes_and_reports_failed_commit_status(monkeypatch):
    monkeypatch.setattr("backend.notifications.service.settings", _settings_with(DEFAULT_WEBHOOK_URL=""))
    with (
        patch("backend.notifications.service.submit_github_pr_review", return_value=False) as review,
        patch("backend.notifications.service.post_github_pr_comment") as comment,
        patch("backend.github.statuses.post_commit_status") as commit_status,
    ):
        notify_debate_outcome(
            "fixture", False, [], {"passed": False},
            pr_repo="owner/repo", pr_number=7, commit_sha="f" * 40,
        )
    assert review.call_args.kwargs["event"] == "REQUEST_CHANGES"
    comment.assert_called_once()
    assert commit_status.call_args.kwargs["state"] == "failure"


def test_commit_status_without_pr_number_does_not_require_a_review(monkeypatch):
    monkeypatch.setattr("backend.notifications.service.settings", _settings_with(DEFAULT_WEBHOOK_URL=""))
    with (
        patch("backend.notifications.service.submit_github_pr_review") as review,
        patch("backend.github.statuses.post_commit_status") as commit_status,
    ):
        notify_debate_outcome(
            "fixture", False, [], {"passed": False},
            pr_repo="owner/repo", commit_sha="f" * 40,
        )
    review.assert_not_called()
    commit_status.assert_called_once()
    assert commit_status.call_args.kwargs["state"] == "failure"


# ── _clean_llm_text: raw tool-call / sandbox-path leak regression ──────────
#
# Added after a live GitHub App test produced a real PR comment containing
# raw tool-call JSON, a fenced ```json``` tool-call block, and an absolute
# Windows sandbox temp path (C:\Users\<name>\AppData\...\adv_review_sandbox_
# ...). The original _clean_llm_text() only stripped single-line JSON via
# an exact-prefix string match and had no test coverage at all -- these
# tests pin down the actual leak patterns observed in production so this
# can't silently regress.


def test_clean_llm_text_strips_bare_json_tool_call():
    raw = (
        'Round 0 findings:\n'
        '{"name": "write_candidate_test", "arguments":{"content": '
        '"import pytest\\ndef test_x(): pass"}}\n'
        'That confirms the bug.'
    )
    cleaned = _clean_llm_text(raw)
    assert '"name"' not in cleaned
    assert '"arguments"' not in cleaned
    assert "Round 0 findings:" in cleaned
    assert "That confirms the bug." in cleaned


def test_clean_llm_text_strips_multiline_nested_json_tool_call():
    # Nested braces/quotes inside "arguments" -- the exact shape that broke
    # the old single-line-prefix heuristic, since the JSON here spans many
    # lines and contains its own braces inside the patch source.
    raw = (
        "Here is the fix.\n"
        "{\n"
        '  "name": "write_candidate_test",\n'
        '  "arguments": {\n'
        '    "content": "def f(x):\\n    if x is None:\\n        return {}\\n'
        '    return x"\n'
        "  }\n"
        "}\n"
        "Verdict: PASS"
    )
    cleaned = _clean_llm_text(raw)
    assert '"name"' not in cleaned
    assert "write_candidate_test" not in cleaned
    assert "Here is the fix." in cleaned
    assert "Verdict: PASS" in cleaned


def test_clean_llm_text_strips_fenced_json_tool_call_block():
    raw = (
        "Reasoning: the fix updates the type hint.\n"
        "```json\n"
        '{"name": "write_candidate_test", "arguments": {"content": "x = 1"}}\n'
        "```\n"
        "Final answer above."
    )
    cleaned = _clean_llm_text(raw)
    assert "```" not in cleaned
    assert "write_candidate_test" not in cleaned
    assert "Reasoning: the fix updates the type hint." in cleaned
    assert "Final answer above." in cleaned


def test_clean_llm_text_preserves_legitimate_fenced_code():
    # A fenced block that is NOT a tool call (no "arguments" key) must
    # survive untouched -- e.g. an actual code example in the review.
    raw = "```python\ndef normalize_name(name):\n    return name.lower()\n```"
    cleaned = _clean_llm_text(raw)
    assert "def normalize_name" in cleaned
    assert "```" in cleaned


def test_clean_llm_text_redacts_windows_sandbox_path():
    raw = (
        '{"name": "run_candidate_test", "arguments":{"filename": '
        '"test_none_input.py", "repo_dir": '
        '"C:\\\\Users\\\\LENOVO\\\\AppData\\\\Local\\\\Temp\\\\'
        'adv_review_sandbox_itdlph61"}}'
    )
    assert _clean_llm_text(raw) == ""
    # The whole tool call is a JSON blob and gets dropped entirely, so the
    # path never reaches this stage in practice -- but confirm the path
    # redaction is independently correct against prose that leaks a path
    # outside of a JSON blob too (e.g. free-text mentioning the sandbox dir).
    prose_leak = (
        "The test ran in "
        "C:\\Users\\LENOVO\\AppData\\Local\\Temp\\adv_review_sandbox_itdlph61 "
        "and passed."
    )
    cleaned_prose = _clean_llm_text(prose_leak)
    assert "LENOVO" not in cleaned_prose
    assert "adv_review_sandbox_itdlph61" not in cleaned_prose
    assert "[sandbox path redacted]" in cleaned_prose
    assert "and passed." in cleaned_prose


def test_clean_llm_text_redacts_unix_sandbox_path():
    raw = "Sandbox at /tmp/adv_review_sandbox_ab12cd/repo failed to import."
    cleaned = _clean_llm_text(raw)
    assert "adv_review_sandbox_ab12cd" not in cleaned
    assert "[sandbox path redacted]" in cleaned
    assert "failed to import." in cleaned


def test_clean_llm_text_does_not_redact_unrelated_paths():
    # Must not be so broad that it eats every path-looking string --
    # only our own sandbox temp dirs are redacted.
    raw = "See /home/dev/projects/janus/backend/sandbox/gate.py for the source."
    cleaned = _clean_llm_text(raw)
    assert cleaned == raw


def test_format_debate_summary_end_to_end_leak_regression():
    """Publish only display answers, including when historical prose is present."""
    rounds = [
        {
            "round_num": 0,
            "reviewer_text": (
                '{"name": "write_candidate_test", "arguments":{"content": '
                '"import pytest\\nfrom text_utils import normalize_name"}}'
            ),
            "patch_text": "",
            "stop_reason": None,
            "gate_result": {"passed": False},
        },
        {
            "round_num": 1,
            "reviewer_text": "normalize_name(None) crashes with AttributeError.",
            "reviewer_final_answer": "Missing names need an explicit default.",
            "patch_text": (
                '{"name": "run_candidate_test", "arguments":{"filename": '
                '"test_none_input.py", "repo_dir": "C:\\\\Users\\\\LENOVO\\\\'
                'AppData\\\\Local\\\\Temp\\\\adv_review_sandbox_itdlph61"}}\n'
                "Wait, I am the Patcher, not the Reviewer. Fixed the type hint."
            ),
            "patch_final_answer": "Return an empty string for missing names.",
            "stop_reason": None,
            "gate_result": {"passed": True},
        },
    ]
    summary = format_debate_summary(
        debate_id="d1", merged=True, rounds=rounds, final_gate=None
    )
    assert "LENOVO" not in summary
    assert '"arguments"' not in summary
    assert "write_candidate_test" not in summary
    assert "Wait, I am the Patcher" not in summary
    assert "Fixed the type hint." not in summary
    assert "AttributeError" not in summary
    assert "Missing names need an explicit default." in summary
    assert "Return an empty string for missing names." in summary


@pytest.mark.parametrize("line,head,reject_inline,expect_inline", [
    (2, "a", False, True), (1, "a", False, False),
    (2, "b", False, False), (2, "a", True, True),
])
def test_pr_review_shows_code_finding_and_only_anchors_added_lines(
    monkeypatch, line, head, reject_inline, expect_inline,
):
    monkeypatch.setattr("backend.notifications.service.settings", _settings_with(GITHUB_TOKEN="fake-token"))
    sha = "a" * 40
    finding = {
        "summary": "The helper returns the request limit.",
        "finding": {"title": "Preserve the requested limit", "impact": "A limit of 5 returns 0.",
                    "suggested_change": "Return the supplied limit.", "line": line},
    }
    rounds = [{"round_num": 0, "reviewer_verdict": "ISSUE_FOUND", "review_details": finding}]
    head_response = MagicMock()
    head_response.json.return_value = {"head": {"sha": head * 40}}
    files_response = MagicMock()
    files_response.json.return_value = [
        {"filename": "src/limits.py", "patch": "@@ -1,2 +1,2 @@\n def limit(value):\n-    return value\n+    return 0"},
    ]
    with (
        patch("backend.github.review_comments.requests.get",
              side_effect=lambda url, **_: files_response if url.endswith("/files") else head_response),
        patch("backend.notifications.service.requests.post") as post,
        patch("backend.github.statuses.post_commit_status", return_value=True),
    ):
        post.side_effect = [MagicMock(status_code=422), MagicMock(status_code=200)] if reject_inline else None
        post.return_value = MagicMock(status_code=200)
        result = notify_debate_outcome(
            "demo", False, rounds, {"checks": [{"name": "internal gate"}]},
            pr_repo="owner/repo", pr_number=7, commit_sha=sha, target_file="src/limits.py",
        )
    assert result["review_posted"]
    payload = post.call_args_list[0].kwargs["json"]
    assert payload["commit_id"] == sha and payload["event"] == "REQUEST_CHANGES"
    assert "What changed" in payload["body"] and "A limit of 5 returns 0." in payload["body"]
    assert "Suggested change" in payload["body"] and "internal gate" not in payload["body"]
    assert ("comments" in payload) is expect_inline
    if expect_inline:
        assert payload["comments"][0]["line"] == 2 and payload["comments"][0]["side"] == "RIGHT"
    if reject_inline:
        assert post.call_count == 2 and "comments" not in post.call_args.kwargs["json"]
