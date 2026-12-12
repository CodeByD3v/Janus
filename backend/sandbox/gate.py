"""Run the deterministic checks that decide whether a patch may merge."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

from backend.review.repo_config import load_repo_config
from backend.runtime.config import PROJECT_ROOT
from backend.runtime.observability import get_logger
from backend.sandbox.commands import _run
from backend.sandbox.commands import immutable_workspace as immutable_workspace
from backend.sandbox.counterexamples import run_candidate_test as run_candidate_test
from backend.sandbox.counterexamples import write_candidate_test as write_candidate_test
from backend.sandbox.results import (
    GateCheckObserver,
    _command_detail,
    _pytest_failure_ids,
    _timed_check,
    compare_test_results,
)
from backend.sandbox.validation import run_checks
from backend.sandbox.workspace import _resolve_scoped_path, _validate_sandbox_path
from backend.sandbox.workspace import sandbox_copy as sandbox_copy

logger = get_logger(__name__)


def run_linter(repo_dir: str, target_file: str | None = None) -> dict:
    """Run ruff (style + safety lint rules).

    Scoped to target_file when given (GAP: mypy/ruff/bandit previously
    always scanned the whole repo, surfacing pre-existing lint/type/
    security debt unrelated to the patch and failing the gate on repos
    that were never clean to begin with — verified on a real external
    repo, pytest-dev/pluggy). This scoping is not a compromise: the
    Patcher can only ever write to target_file (orchestrator.py's
    run_debate never touches any other path), so a patch cannot
    introduce a NEW lint/type/security issue anywhere else — scanning
    just target_file is complete, not partial, for these three checks
    specifically. run_tests is deliberately NOT scoped this way — see
    its own docstring for why.
    """
    if _validate_sandbox_path(repo_dir) is None:
        return {
            "check": "linter",
            "passed": False,
            "detail": (
                "repo_dir does not resolve under the OS temp directory — "
                "refusing to scan. This must be a sandbox path returned by "
                "sandbox_copy(), not an arbitrary filesystem path."
            ),
        }
    if target_file:
        target = _resolve_scoped_path(repo_dir, target_file)
        if target is None:
            return {
                "check": "linter",
                "passed": False,
                "detail": "target_file escapes the sandbox — refusing to scan.",
            }
        code, out = _run(["ruff", "check", target_file], cwd=Path(repo_dir))
    else:
        code, out = _run(["ruff", "check", "."], cwd=Path(repo_dir))
    return {"check": "linter", "passed": code == 0, "detail": _command_detail(code, out)}


def run_type_check(repo_dir: str, target_file: str | None = None) -> dict:
    """Run mypy. Scoped to target_file when given — see run_linter's
    docstring for why this scoping is sound, not just convenient.

    This directly fixes a real, verified crash: `mypy --ignore-missing-
    imports .` treats the whole repo as one package tree and errors out
    ("Duplicate module named 'x'") on any repo with two files sharing a
    module name in different directories — a very common pattern (e.g.
    multiple example/subproject dirs each with their own setup.py).
    Scoping to a single explicit file sidesteps that whole-tree package
    resolution entirely; mypy checking one file was never the thing that
    broke. Verified against pytest-dev/pluggy, which has exactly this
    duplicate-module structure in its docs/examples/ directory.

    Also passes --follow-imports=silent when scoped: mypy still follows
    imports to resolve types correctly (so cross-file calls type-check
    accurately), but suppresses ERRORS from files other than target_file
    itself. Without this, a pre-existing, unrelated mypy error in a file
    target_file happens to import could still fail the gate on a patch
    that never touched that file — verified concretely: pluggy's own
    unmodified _callers.py has one pre-existing "unused type: ignore"
    finding, surfaced via _hooks.py's import of it, that this flag
    correctly suppresses while still catching a real type error
    deliberately introduced directly into _hooks.py itself in testing.
    """
    if _validate_sandbox_path(repo_dir) is None:
        return {
            "check": "type_check",
            "passed": False,
            "detail": (
                "repo_dir does not resolve under the OS temp directory — "
                "refusing to scan. This must be a sandbox path returned by "
                "sandbox_copy(), not an arbitrary filesystem path."
            ),
        }
    if target_file:
        target = _resolve_scoped_path(repo_dir, target_file)
        if target is None:
            return {
                "check": "type_check",
                "passed": False,
                "detail": "target_file escapes the sandbox — refusing to scan.",
            }
        code, out = _run(
            [
                "mypy",
                "--ignore-missing-imports",
                "--follow-imports=silent",
                target_file,
            ],
            cwd=Path(repo_dir),
        )
    else:
        code, out = _run(
            ["mypy", "--ignore-missing-imports", "."], cwd=Path(repo_dir)
        )
    return {"check": "type_check", "passed": code == 0, "detail": _command_detail(code, out)}


def run_tests(repo_dir: str) -> dict:
    """Run the existing (and any newly added) pytest suite.

    DELIBERATELY NOT scoped to target_file, unlike run_linter/
    run_type_check/run_security_scan above. Those three are static,
    per-file analyses where the Patcher's single-file write means
    scoping is complete (see run_linter's docstring). Test execution is
    different in kind: it's a RUNTIME check across the whole call graph,
    and a patch to target_file can absolutely break a test that exercises
    a different file entirely (the exact cross-file breakage
    repo_context.py's call-graph retrieval exists to help the Reviewer
    anticipate). Narrowing this to "just run tests for target_file" would
    require guessing a test-file naming convention — the same class of
    fragile assumption that caused the write_candidate_test/run_tests
    bug fixed earlier — and would silently stop catching genuine
    regressions in exchange for dodging pre-existing test debt.

    By default, this still runs the candidate suite and reports every
    failure. `run_full_gate()` can additionally receive an immutable
    `baseline_repo_dir`; in that mode it runs the baseline suite first and
    ignores only candidate failures whose pytest node IDs were already present
    in the baseline. Baseline collection/infrastructure failures without
    parseable failure IDs remain fail-closed.
    """
    if _validate_sandbox_path(repo_dir) is None:
        return {
            "check": "tests",
            "passed": False,
            "detail": (
                "repo_dir does not resolve under the OS temp directory — "
                "refusing to scan. This must be a sandbox path returned by "
                "sandbox_copy(), not an arbitrary filesystem path."
            ),
        }
    code, out = _run(["pytest", "-o", "pythonpath=.", "-q"], cwd=Path(repo_dir))
    return {
        "check": "tests",
        "passed": code == 0,
        "detail": _command_detail(code, out),
        "failure_ids": _pytest_failure_ids(out) if code == 1 else [],
    }


def run_security_scan(repo_dir: str, target_file: str | None = None) -> dict:
    """Run bandit. Scoped to target_file when given — see run_linter's
    docstring for why this scoping is sound, not just convenient."""
    if _validate_sandbox_path(repo_dir) is None:
        return {
            "check": "security_scan",
            "passed": False,
            "detail": (
                "repo_dir does not resolve under the OS temp directory — "
                "refusing to scan. This must be a sandbox path returned by "
                "sandbox_copy(), not an arbitrary filesystem path."
            ),
        }
    if target_file:
        target = _resolve_scoped_path(repo_dir, target_file)
        if target is None:
            return {
                "check": "security_scan",
                "passed": False,
                "detail": "target_file escapes the sandbox — refusing to scan.",
            }
        # No -r (recursive) or -x (exclude dir) flags here — both are
        # directory-scan concepts that don't apply to a single file.
        code, out = _run(["bandit", "-q", target_file], cwd=Path(repo_dir))
    else:
        code, out = _run(
            ["bandit", "-q", "-r", ".", "-x", "./tests"], cwd=Path(repo_dir)
        )
    return {"check": "security_scan", "passed": code == 0, "detail": _command_detail(code, out)}


def run_full_gate(
    repo_dir: str,
    target_file: str | None = None,
    baseline_repo_dir: str | None = None,
    *,
    on_check: GateCheckObserver | None = None,
) -> dict:
    """Run all validation checks. The patch only merges if every check passes.

    If the repository contains a janus.yaml with custom checks defined,
    those checks are used instead of the hardcoded defaults. This enables
    language-agnostic validation — the gate doesn't need to know what
    tools a repo uses, only that exit code 0 means pass.

    When no janus.yaml exists (or it defines no checks), falls back to the
    original four Python checks: ruff, mypy, pytest, bandit.

        target_file, when given, scopes the three static checks (lint, type,
    security) to just that file — see run_linter's docstring for why
    that's sound given this system's architecture. run_tests always runs the
    full suite regardless, by design — see run_tests's docstring.

    baseline_repo_dir, when given, must be a separate immutable sandbox copied
    from the repository before patching. The tests run there first, and only
    failures newly introduced in repo_dir fail the test check. A baseline that
    fails without parseable pytest failure IDs remains a hard gate failure.

    """
    sandbox_path = _validate_sandbox_path(repo_dir)
    if sandbox_path is None:
        return {
            "passed": False,
            "checks": [{
                "check": "sandbox_path",
                "passed": False,
                "detail": (
                    "repo_dir does not resolve under the OS temp directory — "
                    "refusing to run validation."
                ),
            }],
        }

    baseline_path = None
    if baseline_repo_dir is not None:
        baseline_path = _validate_sandbox_path(baseline_repo_dir)
        if baseline_path is None:
            return {
                "passed": False,
                "checks": [{
                    "check": "baseline_path",
                    "passed": False,
                    "detail": (
                        "baseline_repo_dir does not resolve under the OS temp "
                        "directory — refusing to compare test results."
                    ),
                }],
            }

    # Check for per-repo configuration (janus.yaml) only after the sandbox
    # boundary has been validated. Custom commands are untrusted code too.
    try:
        config = load_repo_config(str(baseline_path or sandbox_path))
    except ValueError as exc:
        return {"passed": False, "checks": [{
            "check": "validation_config", "passed": False, "detail": str(exc),
        }]}
    if config.checks:
        # janus.yaml defines custom checks — use those instead of defaults
        result = run_checks(
            repo_dir,
            config,
            target_file,
            baseline_repo_dir=str(baseline_path) if baseline_path else None,
            on_check=on_check,
        )
        logger.info(
            "gate_result",
            repo_dir=repo_dir,
            target_file=target_file,
            passed=result["passed"],
            checks={c["check"]: c["passed"] for c in result["checks"]},
            source="janus.yaml",
        )
        return result

    # Default: hardcoded Python checks (backward compatible)
    def tests() -> dict[str, Any]:
        if baseline_path is None:
            return run_tests(repo_dir)
        return compare_test_results(run_tests(str(baseline_path)), run_tests(repo_dir))

    checks = [
        _timed_check(0, "linter", lambda: run_linter(repo_dir, target_file), on_check),
        _timed_check(1, "type_check", lambda: run_type_check(repo_dir, target_file), on_check),
        _timed_check(2, "tests", tests, on_check),
        _timed_check(3, "security_scan", lambda: run_security_scan(repo_dir, target_file), on_check),
    ]
    passed = all(c["passed"] for c in checks)
    logger.info(
        "gate_result",
        repo_dir=repo_dir,
        target_file=target_file,
        passed=passed,
        checks={c["check"]: c["passed"] for c in checks},
    )
    return {
        "passed": passed,
        "checks": checks,
    }


def main() -> None:
    """Run the deterministic gate against the bundled demo repository."""
    source_repo = PROJECT_ROOT / "demo_repo"
    sandbox = Path(tempfile.mkdtemp(prefix="janus_gate_demo_"))
    try:
        shutil.copytree(source_repo, sandbox, dirs_exist_ok=True)
        result = run_full_gate(str(sandbox))
        print("PASSED" if result["passed"] else "FAILED")
        for c in result["checks"]:
            print(f"  [{'OK' if c['passed'] else 'FAIL'}] {c['check']}")
            if not c["passed"]:
                print("    " + c["detail"].replace("\n", "\n    "))
        raise SystemExit(0 if result["passed"] else 1)
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)


if __name__ == "__main__":
    main()
