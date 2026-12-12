"""
observability.py — structured logging, metrics, and cost tracking.

Provides:
- A single JSON-structured logger used across all modules (replaces print())
- Counters and histograms for operational metrics
- A Prometheus-compatible /metrics endpoint (mounted by the API)
- Per-call token/cost tracking for LLM calls

Usage:
    from observability import get_logger, metrics
    logger = get_logger(__name__)
    logger.info("debate_started", debate_id=debate_id)
    metrics.debates_started.inc()
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
from collections.abc import MutableMapping
from dataclasses import asdict, dataclass, field
from typing import Any

from backend.runtime.sanitizer import sanitize_dict

# ---------------------------------------------------------------------------
# Structured JSON Logger
# ---------------------------------------------------------------------------


class StructuredFormatter(logging.Formatter):
    """Formats log records as single-line JSON objects for machine parsing."""

    def format(self, record: logging.LogRecord) -> str:
        log_entry: dict[str, Any] = {
            "timestamp": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        # Merge extra fields passed via logger.info("msg", extra={...})
        # or via the adapter's process() method
        if hasattr(record, "_extra"):
            log_entry.update(record._extra)  # type: ignore[attr-defined]
        if record.exc_info and record.exc_info[1]:
            log_entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(sanitize_dict(log_entry), default=str)


class StructuredLogger(logging.LoggerAdapter):
    """Logger adapter that accepts keyword arguments as structured fields."""

    def process(self, msg: Any, kwargs: MutableMapping[str, Any]) -> tuple[Any, MutableMapping[str, Any]]:
        extra = kwargs.get("extra", {})
        # Pull out any non-standard kwargs and stuff them into extra._extra
        structured_extra: dict[str, Any] = {}
        keys_to_pop = []
        for key, value in kwargs.items():
            if key not in ("exc_info", "stack_info", "stacklevel", "extra"):
                structured_extra[key] = value
                keys_to_pop.append(key)
        for key in keys_to_pop:
            kwargs.pop(key)
        if structured_extra:
            extra["_extra"] = structured_extra
            kwargs["extra"] = extra
        return msg, kwargs


def get_logger(name: str) -> StructuredLogger:
    """Create a structured logger for the given module name."""
    logger = logging.getLogger(name)
    if not logger.handlers:
        stream = sys.stderr if os.environ.get("JANUS_MCP_STDIO") == "1" else sys.stdout
        handler = logging.StreamHandler(stream)
        handler.setFormatter(StructuredFormatter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return StructuredLogger(logger, {})


# ---------------------------------------------------------------------------
# Metrics — lightweight counters and histograms
# ---------------------------------------------------------------------------


class Counter:
    """Thread-safe monotonic counter."""

    def __init__(self, name: str, help_text: str) -> None:
        self.name = name
        self.help_text = help_text
        self._value: float = 0.0
        self._lock = threading.Lock()

    def inc(self, amount: float = 1.0) -> None:
        with self._lock:
            self._value += amount

    @property
    def value(self) -> float:
        with self._lock:
            return self._value

    def prometheus_text(self) -> str:
        return (
            f"# HELP {self.name} {self.help_text}\n"
            f"# TYPE {self.name} counter\n"
            f"{self.name} {self.value}\n"
        )


class LabeledCounter:
    """Thread-safe counter with a single label dimension."""

    def __init__(self, name: str, help_text: str, label_name: str) -> None:
        self.name = name
        self.help_text = help_text
        self.label_name = label_name
        self._values: dict[str, float] = {}
        self._lock = threading.Lock()

    def inc(self, label_value: str, amount: float = 1.0) -> None:
        with self._lock:
            self._values[label_value] = self._values.get(label_value, 0.0) + amount

    def prometheus_text(self) -> str:
        lines = [
            f"# HELP {self.name} {self.help_text}",
            f"# TYPE {self.name} counter",
        ]
        with self._lock:
            for label, value in sorted(self._values.items()):
                lines.append(f'{self.name}{{{self.label_name}="{label}"}} {value}')
        return "\n".join(lines) + "\n"


class Histogram:
    """Simple histogram tracking sum and count (no bucket boundaries)."""

    def __init__(self, name: str, help_text: str) -> None:
        self.name = name
        self.help_text = help_text
        self._sum: float = 0.0
        self._count: int = 0
        self._lock = threading.Lock()

    def observe(self, value: float) -> None:
        with self._lock:
            self._sum += value
            self._count += 1

    @property
    def count(self) -> int:
        with self._lock:
            return self._count

    @property
    def total(self) -> float:
        with self._lock:
            return self._sum

    def prometheus_text(self) -> str:
        return (
            f"# HELP {self.name} {self.help_text}\n"
            f"# TYPE {self.name} summary\n"
            f"{self.name}_sum {self.total}\n"
            f"{self.name}_count {self.count}\n"
        )


@dataclass
class MetricsRegistry:
    """Central registry of all application metrics."""

    # Debate lifecycle
    debates_started: Counter = field(
        default_factory=lambda: Counter("acr_debates_started_total", "Total debates started")
    )
    debates_completed: Counter = field(
        default_factory=lambda: Counter("acr_debates_completed_total", "Total debates completed")
    )
    debates_merged: Counter = field(
        default_factory=lambda: Counter(
            "acr_debates_merged_total", "Total debates where patch merged"
        )
    )
    debates_rejected: Counter = field(
        default_factory=lambda: Counter(
            "acr_debates_rejected_total", "Total debates where patch was rejected"
        )
    )
    debate_events_dropped: Counter = field(
        default_factory=lambda: Counter("acr_debate_events_dropped_total", "Workflow events dropped before persistence")
    )

    # Rounds
    rounds_total: Counter = field(
        default_factory=lambda: Counter("acr_rounds_total", "Total debate rounds executed")
    )
    rounds_per_debate: Histogram = field(
        default_factory=lambda: Histogram("acr_rounds_per_debate", "Number of rounds per debate")
    )

    # Gate
    gate_checks: LabeledCounter = field(
        default_factory=lambda: LabeledCounter(
            "acr_gate_checks_total",
            "Gate check results by check type and outcome",
            "check_outcome",
        )
    )

    # Retries / circuit breaker
    llm_retries: Counter = field(
        default_factory=lambda: Counter("acr_llm_retries_total", "Total LLM call retry attempts")
    )
    circuit_breaker_opens: Counter = field(
        default_factory=lambda: Counter(
            "acr_circuit_breaker_opens_total",
            "Times circuit breaker transitioned to open",
        )
    )
    circuit_breaker_state: str = "closed"

    # Reviewer behavior
    retrieval_latency: Histogram = field(
        default_factory=lambda: Histogram("acr_retrieval_seconds", "Behavioral retrieval latency")
    )
    retrieval_failures: LabeledCounter = field(
        default_factory=lambda: LabeledCounter(
            "acr_retrieval_failures_total", "Behavioral retrieval failures", "operation"
        )
    )
    reviewer_skipped_counterexample: Counter = field(
        default_factory=lambda: Counter(
            "acr_reviewer_skipped_counterexample_total",
            "Times Reviewer gave prose critique without a test",
        )
    )
    reviewer_counterexamples_confirmed: Counter = field(
        default_factory=lambda: Counter(
            "acr_reviewer_counterexamples_confirmed_total",
            "Times Reviewer evidence executed and failed as required",
        )
    )
    reviewer_evidence_rejected: Counter = field(
        default_factory=lambda: Counter(
            "acr_reviewer_evidence_rejected_total",
            "Times Reviewer ISSUE_FOUND evidence was missing or invalid",
        )
    )
    reviewer_verdicts: LabeledCounter = field(
        default_factory=lambda: LabeledCounter(
            "acr_reviewer_verdicts_total",
            "Reviewer verdict distribution",
            "verdict",
        )
    )
    debates_max_rounds: Counter = field(
        default_factory=lambda: Counter(
            "acr_debates_max_rounds_total",
            "Debates stopped because the configured round cap was reached",
        )
    )
    repo_context_signals: LabeledCounter = field(
        default_factory=lambda: LabeledCounter(
            "acr_repo_context_signals_total",
            "Repository-context signal availability by signal type",
            "signal",
        )
    )
    code_extraction_failed: Counter = field(
        default_factory=lambda: Counter(
            "acr_code_extraction_failed_total",
            "Times Patcher response had no extractable code block",
        )
    )

    # Cost tracking
    llm_tokens_input: Counter = field(
        default_factory=lambda: Counter(
            "acr_llm_tokens_input_total", "Total input tokens sent to LLM"
        )
    )
    llm_tokens_output: Counter = field(
        default_factory=lambda: Counter(
            "acr_llm_tokens_output_total", "Total output tokens received from LLM"
        )
    )
    llm_cost_usd: Counter = field(
        default_factory=lambda: Counter(
            "acr_llm_cost_usd_total", "Estimated total LLM cost in USD"
        )
    )
    llm_call_duration: Histogram = field(
        default_factory=lambda: Histogram(
            "acr_llm_call_duration_seconds", "Duration of LLM API calls"
        )
    )

    def prometheus_text(self) -> str:
        """Render all metrics in Prometheus exposition format."""
        parts = []
        for attr_name in sorted(vars(self)):
            attr = getattr(self, attr_name)
            if hasattr(attr, "prometheus_text"):
                parts.append(attr.prometheus_text())
        return "\n".join(parts)


# Global metrics singleton
metrics = MetricsRegistry()


# ---------------------------------------------------------------------------
# Cost tracking helper
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProviderTokenUsage:
    """Token counts reported by a provider for one model response."""

    input_tokens: int
    output_tokens: int
    cached_input_tokens: int | None = None
    reasoning_tokens: int | None = None


@dataclass
class LLMCallStats:
    """Stats for a single LLM call, for per-debate cost aggregation."""

    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    duration_seconds: float = 0.0
    # Which pool key (by index, never the raw key — GAP 15) served this
    # call, so usage/cost skew across keys is visible per debate.
    key_index: int | None = None
    agent_role: str | None = None
    round_number: int | None = None
    provider_calls: tuple[ProviderTokenUsage, ...] = ()


class CostTracker:
    """Aggregates LLM call costs for a single debate session."""

    def __init__(self) -> None:
        self.calls: list[LLMCallStats] = []
        self._lock = threading.RLock()

    def record_call(self, stats: LLMCallStats) -> None:
        with self._lock:
            self.calls.append(stats)
            metrics.llm_tokens_input.inc(stats.input_tokens)
            metrics.llm_tokens_output.inc(stats.output_tokens)
            metrics.llm_cost_usd.inc(stats.estimated_cost_usd)
            metrics.llm_call_duration.observe(stats.duration_seconds)

    @property
    def total_input_tokens(self) -> int:
        with self._lock:
            return sum(c.input_tokens for c in self.calls)

    @property
    def total_output_tokens(self) -> int:
        with self._lock:
            return sum(c.output_tokens for c in self.calls)

    @property
    def total_cost_usd(self) -> float:
        with self._lock:
            return sum(c.estimated_cost_usd for c in self.calls)

    @property
    def calls_per_key(self) -> dict[str, dict[str, Any]]:
        """Per-key-index breakdown: call count, tokens, cost. Keys are
        stringified indices (or "unknown" if key_index wasn't set) so
        this serializes cleanly to JSON."""
        with self._lock:
            breakdown: dict[str, dict[str, Any]] = {}
            for c in self.calls:
                label = str(c.key_index) if c.key_index is not None else "unknown"
                entry = breakdown.setdefault(
                    label, {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}
                )
                entry["calls"] += 1
                entry["input_tokens"] += c.input_tokens
                entry["output_tokens"] += c.output_tokens
                entry["cost_usd"] += c.estimated_cost_usd
            return breakdown

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "total_calls": len(self.calls),
                "total_input_tokens": self.total_input_tokens,
                "total_output_tokens": self.total_output_tokens,
                "total_cost_usd": round(self.total_cost_usd, 6),
                "calls_per_key": self.calls_per_key,
                "peak_provider_prompt_tokens": max(
                    (call.input_tokens for turn in self.calls for call in turn.provider_calls),
                    default=None,
                ),
                "turn_usage": [
                    {
                        "agent": turn.agent_role,
                        "round": turn.round_number,
                        "input_tokens": turn.input_tokens,
                        "output_tokens": turn.output_tokens,
                        "source": "provider" if turn.provider_calls else "estimated",
                        "provider_calls": [asdict(call) for call in turn.provider_calls],
                    }
                    for turn in self.calls
                ],
            }
