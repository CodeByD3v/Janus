"""Configuration and calibration-control regressions."""

from __future__ import annotations

import sys
from importlib import import_module
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.runtime.config import Settings
from backend.runtime.observability import MetricsRegistry


def test_debate_control_defaults_are_safe():
    settings = Settings()

    assert settings.MAX_ROUNDS >= 1
    assert settings.CIRCUIT_BREAKER_FAILURE_THRESHOLD >= 1
    assert settings.CIRCUIT_BREAKER_COOLDOWN_SECONDS >= 0


def test_default_backend_resources_resolve_from_the_project(monkeypatch):
    monkeypatch.delenv("MCP_SERVER_SCRIPT", raising=False)
    monkeypatch.delenv("SEED_DATA_PATH", raising=False)

    root = Path(__file__).resolve().parents[1]
    settings = Settings()

    assert Path(settings.MCP_SERVER_SCRIPT) == root / "mcp_server" / "server.py"
    assert Path(settings.SEED_DATA_PATH) == root / "data" / "real_catch_examples.seed.jsonl"


@pytest.mark.parametrize(("legacy", "current"), [
    ("core.config", "backend.runtime.config"),
    ("core.gate", "backend.sandbox.gate"),
    ("core.observability", "backend.runtime.observability"),
    ("core.orchestrator.models", "backend.review.orchestrator.models"),
    ("core.retrieval", "backend.knowledge.retrieval"),
    ("core.worker", "backend.worker.service"),
])
def test_legacy_modules_share_the_current_module_state(legacy, current):
    assert import_module(legacy) is import_module(current)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("MAX_ROUNDS", 0),
        ("CIRCUIT_BREAKER_FAILURE_THRESHOLD", 0),
        ("CIRCUIT_BREAKER_COOLDOWN_SECONDS", -1.0),
    ],
)
def test_unsafe_debate_controls_fail_closed(field, value):
    with pytest.raises(ValueError):
        Settings(**{field: value})


def test_calibration_metrics_are_exported():
    metrics = MetricsRegistry()
    metrics.reviewer_verdicts.inc("ISSUE_FOUND")
    metrics.reviewer_counterexamples_confirmed.inc()
    metrics.repo_context_signals.inc("callers_empty")

    output = metrics.prometheus_text()

    assert 'acr_reviewer_verdicts_total{verdict="ISSUE_FOUND"} 1.0' in output
    assert "acr_reviewer_counterexamples_confirmed_total 1.0" in output
    assert 'acr_repo_context_signals_total{signal="callers_empty"} 1.0' in output
