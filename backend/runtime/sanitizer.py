"""
backend/runtime/sanitizer.py — Redaction and sanitization utilities for agent text and API responses.

Ensures LLM prompts, API keys, credentials, and raw system instructions
are scrubbed before persisting or returning agent outputs to frontend callers.
"""

import re
from typing import Any

_SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    # Google API Keys
    re.compile(r"AIzaSy[A-Za-z0-9_-]{33}"),
    # OpenAI API Keys
    re.compile(r"sk-[A-Za-z0-9_-]{32,}"),
    # Anthropic API Keys
    re.compile(r"sk-ant-api[0-9]{2}-[A-Za-z0-9_-]{32,}"),
    # Generic Bearer Tokens
    re.compile(r"Bearer\s+[A-Za-z0-9._~+/-]+=*", re.IGNORECASE),
    # Generic Password / Key parameters in query strings or config
    re.compile(r"(api_key|apikey|secret|password|token)\s*=\s*['\"][^'\"]+['\"]", re.IGNORECASE),
]


def sanitize_text(text: str | None) -> str:
    """Sanitize agent output text by redacting secrets and sensitive credentials."""
    if not text:
        return ""

    sanitized = text
    for pattern in _SECRET_PATTERNS:
        sanitized = pattern.sub("[REDACTED_SECRET]", sanitized)

    return sanitized


def sanitize_dict(data: dict[str, Any] | None) -> dict[str, Any]:
    """Recursively sanitize string values inside a dictionary structure."""
    if not data:
        return {}

    result: dict[str, Any] = {}
    for key, value in data.items():
        if isinstance(value, str):
            result[key] = sanitize_text(value)
        elif isinstance(value, dict):
            result[key] = sanitize_dict(value)
        elif isinstance(value, list):
            result[key] = [
                sanitize_text(v) if isinstance(v, str)
                else sanitize_dict(v) if isinstance(v, dict)
                else v
                for v in value
            ]
        else:
            result[key] = value

    return result


# Matches an absolute filesystem path likely to reveal local machine
# details if rendered in a public PR comment: a Windows drive-letter path
# (C:\Users\...), or a *nix path through one of our own sandbox temp dirs
# (sandbox_copy() in backend/sandbox/gate.py always prefixes these with
# "adv_review_sandbox_", so that prefix is what we key on rather than
# redacting every /tmp path on the system, which would be over-broad).
_ABS_PATH_PATTERN = re.compile(
    r"(?<![\w/])[A-Za-z]:[\\/]+[^\s\"']*"
    r"|/(?:[^\s\"']*/)*adv_review_sandbox[^\s\"']*"
)


def redact_paths(text: str) -> str:
    """Redact absolute sandbox filesystem paths from user-facing text."""
    return _ABS_PATH_PATTERN.sub("[sandbox path redacted]", text)


def strip_fenced_tool_call_blocks(text: str) -> str:
    """Remove ```json ... ``` fenced blocks whose content is a tool call.

    Models sometimes wrap a raw tool-call JSON blob in a markdown code
    fence rather than emitting it as bare text. A fence is only stripped
    if its contents actually look like a tool call (has both "name" and
    "arguments" keys) -- a legitimate fenced JSON example in a review
    comment should survive untouched.
    """

    def _maybe_strip(match: re.Match[str]) -> str:
        body = match.group(1)
        if body.strip() and not _strip_balanced_json_tool_calls(body).strip():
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
    _tool_key = re.compile(r'\{\s*"(?:name|arguments)"\s*:')

    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        head_match = _tool_key.match(text, i)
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
            if depth == 0 and all(re.search(rf'"{key}"\s*:', candidate) for key in ("name", "arguments")):
                i = j
                continue
        out.append(text[i])
        i += 1
    return "".join(out)


def clean_llm_text(text: str | None) -> str:
    """Remove tool traces, local paths, and credentials from displayed agent text."""
    if not text:
        return ""
    text = strip_fenced_tool_call_blocks(text)
    text = _strip_balanced_json_tool_calls(text)
    text = redact_paths(text)

    lines = [
        line
        for line in text.splitlines()
        if not line.strip().startswith("Function call:")
    ]
    cleaned = "\n".join(lines)
    # Collapse blank-line runs left behind by removals.
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return sanitize_text(cleaned).strip()
