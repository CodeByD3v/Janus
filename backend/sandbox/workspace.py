"""Create isolated workspaces and resolve paths within them."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from backend.runtime.config import settings
from backend.runtime.observability import get_logger
from backend.sandbox.path_safety import validate_repo_ref

logger = get_logger(__name__)


def _sandbox_root() -> Path:
    return Path(settings.SANDBOX_WORK_ROOT or tempfile.gettempdir()).resolve()


def _validate_sandbox_path(repo_dir: str) -> Path | None:
    """repo_dir must resolve under the sandbox root. Returns the
    resolved Path if valid, None otherwise.

    Repository checks operate on copies under the sandbox root.
    The source repository allowlist applies when sandbox_copy creates a copy.
    """
    try:
        candidate = Path(repo_dir).resolve()
    except (OSError, RuntimeError):
        return None
    root = _sandbox_root()
    if candidate == root or not candidate.is_relative_to(root):
        return None
    return candidate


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
