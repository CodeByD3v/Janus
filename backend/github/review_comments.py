"""Format author-facing reviews and validate line comments against a PR diff."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import Any

import requests

from backend.runtime.sanitizer import clean_llm_text
from backend.sandbox.path_safety import looks_like_path_traversal

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_MD = re.compile(r"([\\\[\]*_~|!])")


@dataclass(frozen=True)
class InlineComment:
    path: str
    line: int
    body: str


def _text(value: Any, limit: int = 1000) -> str:
    if not isinstance(value, str):
        return ""
    plain = " ".join(clean_llm_text(value).split())[:limit]
    return _MD.sub(r"\\\1", html.escape(plain, quote=False)).replace("@", "&#64;")


def format_review(
    description: str,
    rounds: list[dict[str, Any]],
    *,
    target_file: str | None,
    approved: bool,
    patch_published: bool,
    allow_inline: bool,
) -> tuple[str, InlineComment | None]:
    lines = [f"### {description}"]
    initial = rounds[0] if rounds else {}
    latest = rounds[-1] if rounds else {}
    if target_file and not looks_like_path_traversal(target_file):
        lines.append(f"**Code reviewed** · {_text(target_file, 500)}")
    details = initial.get("review_details") or latest.get("review_details") or {}
    summary = _text(details.get("summary"), 700)
    if summary:
        lines.append(f"**What changed**\n\n{summary}")
    finding_round = latest if latest.get("reviewer_verdict") == "ISSUE_FOUND" else initial
    comment = None
    if finding_round.get("reviewer_verdict") == "ISSUE_FOUND":
        finding = (finding_round.get("review_details") or {}).get("finding") or {}
        title = _text(finding.get("title"), 180)
        impact = _text(finding.get("impact"))
        suggestion = _text(finding.get("suggested_change"), 600)
        if title and impact and suggestion:
            body = f"**{title}**\n\n{impact}\n\n**Suggested change**\n\n{suggestion}"
            lines.append(("**Finding in the original change**" if approved or patch_published
                          else "**Review finding**") + f"\n\n{body}")
            line = finding.get("line")
            if (allow_inline and not approved and not patch_published and target_file
                    and not looks_like_path_traversal(target_file) and finding_round is initial
                    and type(line) is int and line > 0):
                comment = InlineComment(target_file, line, body)
        else:
            finding_text = _text(finding_round.get("reviewer_final_answer"))
            if finding_text:
                lines.append(f"**Review finding**\n\n{finding_text}")
    elif not approved:
        finding_text = _text(latest.get("reviewer_final_answer"))
        if finding_text and latest.get("reviewer_verdict") != "PASS":
            lines.append(f"**Needs a closer look**\n\n{finding_text}")
    elif not summary:
        lines.append(_text(latest.get("reviewer_final_answer")) or "No blocking issues found in the selected code.")

    if patch_published:
        patch = next((_text(round_.get("patch_final_answer")) for round_ in reversed(rounds)
                      if round_.get("patch_final_answer")), "")
        lines.append("**Fix published**" + (f"\n\n{patch}" if patch else " to this pull request."))
    return "\n\n".join(lines), comment


def _is_added_line(patch: str, line: int) -> bool:
    current = None
    for entry in patch.splitlines():
        hunk = _HUNK.match(entry)
        if hunk:
            current = int(hunk[1])
        elif current is not None and entry.startswith(("+", " ")):
            if entry.startswith("+") and current == line:
                return True
            current += 1
    return False


def inline_payload(
    pull_url: str,
    headers: dict[str, str],
    reviewed_sha: str,
    comment: InlineComment,
    timeout: float,
) -> dict[str, Any] | None:
    """Only attach a comment to a changed line of the current, reviewed SHA."""

    def current_head() -> str | None:
        response = requests.get(pull_url, headers=headers, timeout=timeout)
        response.raise_for_status()
        head = (response.json().get("head") or {}).get("sha")
        return head if isinstance(head, str) else None

    try:
        if current_head() != reviewed_sha:
            return None
        response = requests.get(f"{pull_url}/files", headers=headers,
                                params={"per_page": 100}, timeout=timeout)
        response.raise_for_status()
        for file in response.json():
            patch = file.get("patch")
            if (file.get("filename") == comment.path and isinstance(patch, str)
                    and _is_added_line(patch, comment.line) and current_head() == reviewed_sha):
                return {"path": comment.path, "line": comment.line, "side": "RIGHT", "body": comment.body}
    except (requests.RequestException, ValueError, AttributeError, TypeError):
        # The main review still includes the finding if GitHub cannot place it inline.
        return None
    return None
