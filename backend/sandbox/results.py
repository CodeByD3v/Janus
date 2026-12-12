"""Compare validation outcomes and report check timings."""

from __future__ import annotations

import re
from collections.abc import Callable
from time import monotonic
from typing import Any

from backend.runtime.observability import get_logger

logger = get_logger(__name__)


def _command_detail(exit_code: int, output: str) -> str:
    if output.strip():
        return output
    return "clean" if exit_code == 0 else f"Command exited with code {exit_code} without output."


_PYTEST_FAILURE_RE = re.compile(r"^FAILED\s+(.+?)(?:\s+-\s+.*)?$")


def _pytest_failure_ids(detail: str) -> list[str]:
    """Extract stable pytest node IDs from compact failure output."""
    ids = {
        match.group(1)
        for line in detail.splitlines()
        if (match := _PYTEST_FAILURE_RE.match(line.strip())) and "::" in match.group(1)
    }
    return sorted(ids)


def compare_test_results(
    baseline: dict,
    candidate: dict,
) -> dict:
    """Treat only newly failing pytest node IDs as gate failures.

    A non-passing baseline without parseable failure IDs is treated as an
    infrastructure/collection failure and remains fail-closed. This avoids
    mistaking a broken test environment for pre-existing test debt.
    """
    baseline_ids = baseline.get("failure_ids", [])
    candidate_ids = candidate.get("failure_ids", [])
    if any(
        type(result.get("passed")) is not bool
        or not isinstance(ids, list)
        or any(not isinstance(node_id, str) or not node_id for node_id in ids)
        for result, ids in ((baseline, baseline_ids), (candidate, candidate_ids))
    ):
        return {**candidate, "passed": False, "detail": "Invalid test result schema."}

    if baseline.get("passed"):
        return {
            **candidate,
            "baseline_passed": True,
            "new_failure_ids": candidate_ids,
        }
    if not baseline_ids:
        return {
            **candidate,
            "passed": False,
            "baseline_passed": False,
            "new_failure_ids": candidate_ids,
            "detail": (
                "Baseline test run failed without parseable test failure IDs; "
                "refusing to ignore it.\n"
                f"BASELINE:\n{baseline.get('detail', 'unknown failure')}\n"
                f"CANDIDATE:\n{candidate.get('detail', 'unknown failure')}"
            ),
        }

    if not candidate["passed"] and not candidate_ids:
        return {
            **candidate,
            "baseline_passed": False,
            "baseline_failure_ids": baseline_ids,
            "new_failure_ids": [],
        }

    new_failure_ids = sorted(set(candidate_ids) - set(baseline_ids))
    candidate_passed = bool(candidate.get("passed"))
    if candidate_passed or not new_failure_ids:
        return {
            **candidate,
            "passed": True,
            "baseline_passed": False,
            "baseline_failure_ids": baseline_ids,
            "new_failure_ids": new_failure_ids,
            "detail": (
                "Candidate introduced no new test failures; pre-existing "
                f"baseline failures ignored: {', '.join(baseline_ids)}"
            ),
        }

    return {
        **candidate,
        "passed": False,
        "baseline_passed": False,
        "baseline_failure_ids": baseline_ids,
        "new_failure_ids": new_failure_ids,
        "detail": (
            "Candidate introduced new test failures: "
            f"{', '.join(new_failure_ids)}\n{candidate.get('detail', '')}"
        ),
    }


GateCheckObserver = Callable[[int, str, dict[str, Any] | None], None]


def _timed_check(
    index: int, name: str, execute: Callable[[], dict[str, Any]], on_check: GateCheckObserver | None
) -> dict[str, Any]:
    def notify(result: dict[str, Any] | None) -> None:
        if on_check is not None:
            try:
                on_check(index, name, result)
            except Exception as exc:
                logger.warning("gate_check_observer_failed", error_type=type(exc).__name__)

    started = monotonic()
    notify(None)
    try:
        result = execute()
    except Exception:
        notify({"passed": False, "detail": "Validation check raised an error"})
        raise
    result["duration_ms"] = round((monotonic() - started) * 1000)
    notify(result)
    return result
