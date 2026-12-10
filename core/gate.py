"""
gate.py — the deterministic verification gate.

This is the non-negotiable part of the Adversarial Code Review system.
No matter what the Patcher and Reviewer agents say to each other in
natural language, a candidate patch only merges if it passes every
check here. These functions are plain, testable Python — they don't
call any LLM — and they are the same functions exposed to the agents
as MCP tools in mcp_server/server.py.

Each function returns a structured dict: {"passed": bool, "detail": str}
so the debate loop and the LLM agents can reason about failures without
parsing raw stdout.

Execution isolation (GAP 1 fix):
When USE_CONTAINERIZED_GATE is true, all tool commands execute inside a
fresh Docker container with:
  - --network none (no network access)
  - --memory limit (default 512m)
  - --cpus limit (default 1)
  - --pids-limit (default 128)
  - --read-only on everything except the mounted repo dir and /tmp
This prevents an adversarial or broken patch from escaping the sandbox.
When Docker is unavailable (dev/CI), falls back to direct subprocess
execution with only a wall-clock timeout.

repo_dir validation (found during audit, still open at the time it was
found — every function here is exposed directly as an MCP tool to the
Patcher/Reviewer agents, see mcp_server/server.py, so an agent's own
tool-call arguments reach these functions with NO validation from
orchestrator.py in between; orchestrator.py's own defense-in-depth check
via core.path_safety.validate_repo_ref only guards the ONE call it makes
into sandbox_copy() itself, not any call an agent makes directly):

- sandbox_copy(repo_dir): repo_dir here means an ORIGINAL SOURCE path —
  the same concept api/schemas.py and orchestrator.py already gate
  behind ALLOWED_REPO_ROOTS. Reuses that exact check (validate_repo_ref)
  for consistency, so there is only ever one definition of "an allowed
  source repo," not two that could silently drift apart.
- Every other function here (run_linter, run_type_check, run_tests,
  run_security_scan, run_full_gate, write_candidate_test,
  run_candidate_test): repo_dir here means a SANDBOX path — output of
  sandbox_copy(), already isolated. These use a looser but still real
  check: repo_dir must resolve under the configured sandbox root or OS temp directory. This is
  deliberately looser than requiring the exact "adv_review_sandbox_"
  prefix sandbox_copy() uses, so it doesn't reject legitimate ad hoc temp
  dirs (e.g. pytest's tmp_path fixture) while still fully closing the
  actual reported vulnerability: an agent passing repo_dir="/etc",
  "/home", or "C:\\Windows" directly to any of these tools, which none of
  them checked before, and which none of these paths can ever resolve
  under a temp directory.
"""

from __future__ import annotations

import csv
import io
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from time import monotonic
from typing import Any

from core.config import settings
from core.observability import get_logger
from core.path_safety import looks_like_path_traversal, validate_repo_ref

logger = get_logger(__name__)
_immutable_workspace: ContextVar[bool] = ContextVar("immutable_gate_workspace", default=False)


@contextmanager
def immutable_workspace() -> Iterator[None]:
    """Require container execution with the validated checkout mounted read-only."""
    token = _immutable_workspace.set(True)
    try:
        yield
    finally:
        _immutable_workspace.reset(token)


def _sandbox_root() -> Path:
    return Path(settings.SANDBOX_WORK_ROOT or tempfile.gettempdir()).resolve()


def _validate_sandbox_path(repo_dir: str) -> Path | None:
    """repo_dir must resolve under the sandbox root. Returns the
    resolved Path if valid, None otherwise.

    See this module's docstring for why this check (rather than
    validate_repo_ref's ALLOWED_REPO_ROOTS allowlist) is the right one
    for every function here except sandbox_copy — these operate on
    already-sandboxed paths, not original source repos.
    """
    try:
        candidate = Path(repo_dir).resolve()
    except (OSError, RuntimeError):
        return None
    root = _sandbox_root()
    if candidate == root or not candidate.is_relative_to(root):
        return None
    return candidate


def _is_docker_available() -> bool:
    """Check if Docker is available on this host."""
    try:
        proc = subprocess.run(
            ["docker", "info"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return proc.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def _resolve_tool_cmd(cmd: list[str]) -> list[str]:
    """Resolve command binary from system PATH or the active virtual environment.

    On Windows, when running from a venv, binaries like ruff.exe, pytest.exe,
    mypy.exe live in sys.prefix/Scripts. If the parent environment did not
    inherit PATH, searching sys.prefix ensures tools are found without failing.
    """
    if not cmd:
        return cmd
    tool = cmd[0]

    # On Windows with strict AppLocker/WDAC policies, executing .exe wrappers
    # (like pytest.exe, ruff.exe) via subprocess can result in WinError 4551.
    # To bypass this, we run them as Python modules if they are known python tools.
    python_tools = {"pytest", "mypy", "ruff", "bandit"}
    if tool in python_tools:
        return [sys.executable, "-m", tool] + cmd[1:]

    if shutil.which(tool):
        return cmd
    scripts_dir = Path(sys.prefix) / ("Scripts" if sys.platform == "win32" else "bin")
    candidate = scripts_dir / (tool + (".exe" if sys.platform == "win32" else ""))
    if candidate.exists():
        return [str(candidate)] + cmd[1:]
    return cmd


def _run_direct(cmd: list[str], cwd: Path, timeout: int = 60) -> tuple[int, str]:
    """Execute a command directly via subprocess (fallback mode)."""
    resolved_cmd = _resolve_tool_cmd(cmd)
    try:
        proc = subprocess.run(
            resolved_cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
        output = (proc.stdout or "") + (proc.stderr or "")
        return proc.returncode, output.strip()
    except subprocess.TimeoutExpired:
        return 1, f"TIMEOUT after {timeout}s running: {' '.join(resolved_cmd)}"
    except FileNotFoundError as e:
        return 1, f"TOOL NOT FOUND: {e}"


def _run_containerized(
    cmd: list[str], repo_dir: Path, timeout: int | None = None
) -> tuple[int, str]:
    """Execute a command inside a locked-down Docker container.

    The container:
    - Mounts repo_dir as /workspace (read-write)
    - Has no network access (--network none)
    - Has CPU, memory, and PID limits
    - Is read-only except /workspace and /tmp
    - Is automatically removed after execution
    """
    effective_timeout = timeout or settings.SANDBOX_TIMEOUT
    mount_fields = io.StringIO(newline="")
    fields = [
        "type=bind", f"source={repo_dir.resolve()}", "target=/workspace",
    ]
    writable_cache: list[str] = []
    if _immutable_workspace.get():
        fields.append("readonly")
        writable_cache = [
            "--env", "RUFF_NO_CACHE=1", "--env", "MYPY_CACHE_DIR=/tmp/mypy-cache",
            "--env", "PYTHONDONTWRITEBYTECODE=1",
        ]
    csv.writer(mount_fields, lineterminator="\r\n").writerow(fields)
    mount = mount_fields.getvalue().removesuffix("\r\n")
    docker_cmd = ["docker", "run", "--rm", "--network", "none", "--memory", settings.SANDBOX_MEMORY_LIMIT, "--cpus", settings.SANDBOX_CPU_LIMIT, "--pids-limit", str(settings.SANDBOX_PID_LIMIT), "--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m", "--mount", mount, *writable_cache, "-w", "/workspace", settings.SANDBOX_IMAGE, *cmd]

    try:
        proc = subprocess.run(
            docker_cmd,
            capture_output=True,
            text=True,
            timeout=effective_timeout,
        )
        output = (proc.stdout or "") + (proc.stderr or "")
        return proc.returncode, output.strip()
    except subprocess.TimeoutExpired:
        return 1, f"TIMEOUT after {effective_timeout}s running containerized: {' '.join(cmd)}"
    except FileNotFoundError:
        logger.error("docker_binary_not_found_but_containerized_gate_enabled")
        return 1, "GATE ERROR: Docker is required but not found. Failing securely."


def _run(cmd: list[str], cwd: Path, timeout: int = 60) -> tuple[int, str]:
    """Execute a gate command, using containerized execution if configured."""
    if settings.USE_CONTAINERIZED_GATE:
        if not _is_docker_available():
            logger.error("docker_unavailable_but_containerized_gate_enabled")
            return 1, "GATE ERROR: Docker is required but unavailable. Failing securely."
        return _run_containerized(cmd, cwd, timeout)
    if _immutable_workspace.get():
        return 1, "GATE ERROR: Immutable commit validation requires Docker."
    return _run_direct(cmd, cwd, timeout)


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


def sandbox_copy(repo_dir: str) -> Path:
    """Copy the repo into an isolated temp dir so agent-proposed edits
    never touch the real working tree until they pass the gate.

    Validates repo_dir against ALLOWED_REPO_ROOTS (same check
    orchestrator.py and api/schemas.py already apply) before touching the
    filesystem — this function is exposed directly as an MCP tool an
    agent can call with an arbitrary argument, independent of whatever
    orchestrator.py validated on its own call path. Raises ValueError on
    an invalid repo_dir, matching validate_repo_ref's own contract.
    """
    validate_repo_ref(repo_dir)
    source_root = Path(repo_dir).resolve()
    tmp = Path(tempfile.mkdtemp(prefix="adv_review_sandbox_", dir=_sandbox_root()))

    def external_links(directory: str, names: list[str]) -> list[str]:
        ignored = []
        for name in names:
            entry = Path(directory) / name
            if entry.is_symlink():
                try:
                    if entry.readlink().is_absolute() or not entry.resolve().is_relative_to(source_root):
                        ignored.append(name)
                except (OSError, RuntimeError):
                    ignored.append(name)
        return ignored

    try:
        shutil.copytree(source_root, tmp, dirs_exist_ok=True, symlinks=True, ignore=external_links)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    logger.info("sandbox_created", source=repo_dir, sandbox=str(tmp))
    return tmp


def _resolve_scoped_path(repo_dir: str, target_file: str) -> Path | None:
    """Resolve target_file against repo_dir with traversal protection.
    Returns None if it would escape repo_dir.

    Needed because run_linter/run_type_check/run_security_scan are
    exposed directly as MCP tools to both the Patcher and Reviewer (see
    agents.py's tool_filters) — an agent could call these with an
    arbitrary target_file argument independent of whatever validation
    orchestrator.py already does upstream. Same defense-in-depth
    reasoning as _resolve_candidate_test_path, generalized (no hardcoded
    "tests" subdirectory this time, since these checks scope to whatever
    file the caller names, not always a test file).
    """
    repo_path = Path(repo_dir).resolve()
    target = (repo_path / target_file).resolve()
    if not target.is_relative_to(repo_path):
        return None
    return target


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
    from core.repo_config import load_repo_config
    from core.validation import run_checks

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


if __name__ == "__main__":
    import sys

    source_repo = Path(__file__).resolve().parent.parent / "demo_repo"
    sandbox = Path(tempfile.mkdtemp(prefix="janus_gate_demo_"))
    try:
        shutil.copytree(source_repo, sandbox, dirs_exist_ok=True)
        result = run_full_gate(str(sandbox))
        print("PASSED" if result["passed"] else "FAILED")
        for c in result["checks"]:
            print(f"  [{'OK' if c['passed'] else 'FAIL'}] {c['check']}")
            if not c["passed"]:
                print("    " + c["detail"].replace("\n", "\n    "))
        sys.exit(0 if result["passed"] else 1)
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)
