"""Run validation commands on the host or in the configured Docker sandbox."""

from __future__ import annotations

import csv
import io
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from backend.runtime.config import settings
from backend.runtime.observability import get_logger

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
