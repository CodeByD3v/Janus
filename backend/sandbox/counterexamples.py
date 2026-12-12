"""Write and run an exact Reviewer counterexample inside the workspace."""

from __future__ import annotations

import re
from pathlib import Path

from backend.runtime.observability import get_logger
from backend.sandbox.commands import _run
from backend.sandbox.path_safety import looks_like_path_traversal
from backend.sandbox.results import _command_detail, _pytest_failure_ids
from backend.sandbox.workspace import _validate_sandbox_path

logger = get_logger(__name__)


def _resolve_candidate_test_path(repo_dir: str, filename: str) -> Path | None:
    """Resolve where a Reviewer-written counterexample test lives, with
    path-traversal protection. Returns None unless the target is a file
    path within the sandbox's tests directory. Shared by both tools so
    both agree on the exact same path — they must never drift apart, or
    "run the file I just wrote" silently runs the wrong file.
    """
    if looks_like_path_traversal(filename):
        return None
    try:
        tests_dir = Path(repo_dir).resolve() / "tests"
        if tests_dir.is_symlink():
            return None
        target = (tests_dir / filename).resolve()
    except (OSError, RuntimeError):
        return None
    if target == tests_dir or not target.is_relative_to(tests_dir):
        return None
    return target


def write_candidate_test(repo_dir: str, filename: str, content: str) -> dict:
    """Let the Reviewer materialize an executable counterexample as a real
    test file in the sandbox, so a critique becomes a concrete pass/fail
    signal instead of prose.

    IMPORTANT: writing this file does NOT guarantee it will be picked up
    by run_tests()'s general `pytest -q` sweep. Many real repos configure
    an explicit `testpaths` (in pytest.ini, tox.ini, or pyproject.toml)
    that restricts discovery to a different directory — on such a repo,
    a file written here can be silently skipped by run_tests() even
    though it exists on disk. Use run_candidate_test() (below) to verify
    THIS specific file actually executes and fails, rather than relying
    on run_tests() to have swept it up. This was found and fixed after
    verifying against a real repo (pytest-dev/pluggy) whose tox.ini
    restricts testpaths to `testing/` — a file written to `tests/` there
    never ran under a bare `pytest -q`, silently.
    """
    if _validate_sandbox_path(repo_dir) is None:
        return {
            "error": (
                "repo_dir does not resolve under the OS temp directory — "
                "refusing to write. This must be a sandbox path returned "
                "by sandbox_copy(), not an arbitrary filesystem path."
            )
        }
    target = _resolve_candidate_test_path(repo_dir, filename)
    if target is None:
        return {"error": "Path traversal denied: target must be under the sandbox's tests directory"}

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    logger.info("candidate_test_written", target=str(target))
    return {"written": str(target)}


def run_candidate_test(repo_dir: str, filename: str, *, include_failure_ids: bool = False) -> dict:
    """Run ONE specific Reviewer-written counterexample test directly by
    exact file path, instead of relying on run_tests()'s repo-wide
    `pytest -q` sweep to happen to discover it.

    This matters because pytest only applies its own `testpaths` config
    (from pytest.ini / tox.ini / pyproject.toml) when invoked with NO
    explicit path arguments. Passing an exact file path on the command
    line — which this function does — always collects that file
    regardless of testpaths, sidestepping the exact failure mode
    documented in write_candidate_test()'s docstring above.

    filename must be the same value passed to write_candidate_test() —
    both resolve through the identical path helper, so "run the file I
    just wrote" can never silently target a different file.

    Returns the same {"check", "passed", "detail"} shape as the other
    run_* functions, so it slots into the same reasoning/logging
    conventions the Reviewer already uses for run_tests/run_linter/etc.
    """
    if _validate_sandbox_path(repo_dir) is None:
        return {
            "check": "candidate_test",
            "passed": False,
            "detail": (
                "repo_dir does not resolve under the OS temp directory — "
                "refusing to run. This must be a sandbox path returned by "
                "sandbox_copy(), not an arbitrary filesystem path."
            ),
        }
    target = _resolve_candidate_test_path(repo_dir, filename)
    if target is None:
        return {
            "check": "candidate_test",
            "passed": False,
            "detail": "Path traversal denied: target must be under the sandbox's tests directory",
        }
    if not target.exists():
        return {
            "check": "candidate_test",
            "passed": False,
            "detail": (
                f"No file at {filename} — call write_candidate_test() first, "
                "with this exact filename."
            ),
        }

    # Path relative to repo_dir, since _run's cwd is repo_dir — pytest
    # needs the file argument relative to (or resolvable from) that cwd.
    relative_path = target.relative_to(Path(repo_dir).resolve())
    code, out = _run(
        ["pytest", relative_path.as_posix(), "-o", "pythonpath=.", "-q"],
        cwd=Path(repo_dir),
    )
    result = {
        "check": "candidate_test",
        "passed": code == 0,
        "detail": _command_detail(code, out),
    }
    if include_failure_ids:
        prefix = relative_path.as_posix() + "::"
        result["failure_ids"] = [
            node_id for node_id in _pytest_failure_ids(out)
            if node_id.replace("\\", "/").startswith(prefix)
        ] if code == 1 else []
        result["executed"] = bool(result["failure_ids"]) or (code == 0 and bool(re.search(r"\b[1-9]\d* passed\b", out)))
    return result
