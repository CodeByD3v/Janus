"""validation.py — generic validation runner.

Executes argument vectors from janus.yaml checks with the same
container isolation and path safety that gate.py already provides.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from backend.review.repo_config import CheckConfig, RepoConfig, load_repo_config
from backend.sandbox.commands import _run
from backend.sandbox.results import (
    GateCheckObserver,
    _command_detail,
    _pytest_failure_ids,
    _timed_check,
    compare_test_results,
)
from backend.sandbox.workspace import _validate_sandbox_path


@dataclass
class CheckResult:
    check: str
    passed: bool
    detail: str
    exit_code: int


def run_check(check: CheckConfig, repo_dir: Path) -> CheckResult:
    """Run a single validation check."""
    try:
        cmd = shlex.split(check.command) if isinstance(check.command, str) else check.command
        if not cmd or any(not isinstance(arg, str) or "\x00" in arg for arg in cmd) or not cmd[0]:
            raise ValueError("Invalid arguments")
    except ValueError:
        return CheckResult(check.name, False, "Invalid validation command arguments.", 2)
    returncode, output = _run(cmd, cwd=repo_dir, timeout=check.timeout)
    return CheckResult(
        check=check.name,
        passed=(returncode == 0),
        detail=_command_detail(returncode, output),
        exit_code=returncode,
    )

def run_checks(
    repo_dir: str,
    config: RepoConfig | None = None,
    target_file: str | None = None,
    baseline_repo_dir: str | None = None,
    *,
    on_check: GateCheckObserver | None = None,
) -> dict[str, Any]:
    """Run all validation checks. Returns the same contract as run_full_gate."""
    if config is None:
        config = load_repo_config(repo_dir)

    if _validate_sandbox_path(repo_dir) is None:
        return {
            "passed": False,
            "checks": [{
                "check": "sandbox_path",
                "passed": False,
                "detail": "repo_dir is not a validated temporary sandbox path",
            }],
        }

    if baseline_repo_dir is not None and _validate_sandbox_path(baseline_repo_dir) is None:
        return {"passed": False, "checks": [{
            "check": "baseline_path", "passed": False, "detail": "Invalid baseline sandbox path.",
        }]}
    if not config.checks:
        return {"passed": False, "checks": [{
            "check": "validation_config", "passed": False, "detail": "No validation checks configured.",
        }]}

    def check_with_baseline(check_config: CheckConfig) -> dict[str, Any]:
        candidate = run_check(check_config, Path(repo_dir))
        candidate_dict: dict[str, Any] = {
            "check": candidate.check,
            "passed": candidate.passed,
            "detail": candidate.detail,
        }
        command_text = check_config.command if isinstance(check_config.command, str) else " ".join(check_config.command)
        is_test_check = check_config.name.lower() in {"test", "tests", "pytest"} or "pytest" in command_text.lower()
        if is_test_check:
            candidate_dict["failure_ids"] = _pytest_failure_ids(candidate.detail) if candidate.exit_code == 1 else []

        if baseline_repo_dir is not None and is_test_check:
            baseline = run_check(check_config, Path(baseline_repo_dir))
            baseline_dict: dict[str, Any] = {
                "check": baseline.check,
                "passed": baseline.passed,
                "detail": baseline.detail,
                "failure_ids": _pytest_failure_ids(baseline.detail) if baseline.exit_code == 1 else [],
            }
            candidate_dict = compare_test_results(baseline_dict, candidate_dict)

        return candidate_dict

    results = [
        _timed_check(index, check.name, partial(check_with_baseline, check), on_check)
        for index, check in enumerate(config.checks)
    ]
    all_passed = all(r["passed"] for r in results)
    return {"passed": all_passed, "checks": results}
