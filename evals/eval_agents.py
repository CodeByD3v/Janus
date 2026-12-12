"""Prompt-rendering regressions for ADK agent construction."""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from backend.review import agents
from backend.review.agents import _escape_adk_template_literals


def test_retrieved_code_braces_are_literal_adk_template_text() -> None:
    rendered = _escape_adk_template_literals("f\"SELECT * FROM users WHERE name = '{username}'\"")

    assert rendered == "f\"SELECT * FROM users WHERE name = '{\u200busername\u200b}'\""

def test_gate_stdio_preserves_sandbox_settings_without_credentials(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(agents, "settings", replace(
        agents.settings, ALLOWED_REPO_ROOTS="/fixture/repos",
        USE_CONTAINERIZED_GATE=True, SANDBOX_WORK_ROOT="/fixture/sandboxes",
        SANDBOX_IMAGE="fixture:sandbox", GOOGLE_API_KEY="fixture-credential",
    ))
    env = agents._gate_server_env()
    assert env["USE_CONTAINERIZED_GATE"] == "true"
    assert env["ALLOWED_REPO_ROOTS"] == "/fixture/repos"
    assert env["SANDBOX_WORK_ROOT"] == "/fixture/sandboxes"
    assert env["SANDBOX_IMAGE"] == "fixture:sandbox"
    assert "GOOGLE_API_KEY" not in env
