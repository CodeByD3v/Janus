"""Materialize a GitHub repository commit into an isolated local directory."""

from __future__ import annotations

import shutil
import tarfile
import tempfile
from pathlib import Path

import httpx

from backend.github.credentials import github_headers
from backend.runtime.config import settings
from backend.runtime.observability import get_logger
from backend.sandbox.path_safety import looks_like_path_traversal

logger = get_logger(__name__)
_MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
_MAX_EXTRACTED_BYTES = 1024 * 1024 * 1024
_MAX_ARCHIVE_MEMBERS = 100_000


def _github_headers(
    installation_id: int | None = None,
    tenant_id: str | None = None,
) -> dict[str, str]:
    headers = github_headers(installation_id, tenant_id)
    if headers is None:
        raise RuntimeError("No GitHub credentials are configured")
    return headers


def _safe_member_path(root: Path, member_name: str) -> Path:
    if looks_like_path_traversal(member_name):
        raise ValueError("GitHub archive contains an invalid path")
    candidate = (root / member_name).resolve()
    if not candidate.is_relative_to(root.resolve()):
        raise ValueError("GitHub archive contains a path outside its extraction root")
    return candidate


def materialize_github_repo(
    repo_slug: str,
    commit_sha: str,
    installation_id: int | None = None,
    tenant_id: str | None = None,
) -> Path:
    """Download an exact GitHub commit archive and return its extracted root.

    Only regular files and directories are extracted. Symlinks and hardlinks
    are rejected to prevent archive entries from escaping the materialization
    root or redirecting later sandbox-copy operations.
    """
    if "/" not in repo_slug or not commit_sha:
        raise ValueError("A repository slug and commit SHA are required")

    cache_root = Path(settings.GITHUB_REPO_CACHE_DIR).resolve()
    cache_root.mkdir(parents=True, exist_ok=True)
    work_root = Path(tempfile.mkdtemp(prefix="janus-github-", dir=cache_root))
    archive_path = work_root / "repo.tar.gz"
    extract_root = work_root / "extracted"
    extract_root.mkdir()

    url = f"{settings.GITHUB_API_URL.rstrip('/')}/repos/{repo_slug}/tarball/{commit_sha}"
    try:
        with (
            httpx.Client(timeout=60.0, follow_redirects=True) as client,
            client.stream("GET", url, headers=_github_headers(installation_id, tenant_id)) as response,
            archive_path.open("wb") as download,
        ):
            if response.status_code >= 300:
                raise RuntimeError(f"GitHub archive download failed with status {response.status_code}")
            received = 0
            for chunk in response.iter_bytes():
                received += len(chunk)
                if received > _MAX_ARCHIVE_BYTES:
                    raise ValueError("GitHub archive exceeds the download size limit")
                download.write(chunk)

        with tarfile.open(archive_path, mode="r:gz") as archive:
            expanded_size = 0
            for index, member in enumerate(archive, start=1):
                expanded_size += member.size
                if index > _MAX_ARCHIVE_MEMBERS or expanded_size > _MAX_EXTRACTED_BYTES:
                    raise ValueError("GitHub archive exceeds the extraction limit")
                _safe_member_path(extract_root, member.name)
                if not (member.isdir() or member.isreg()):
                    raise ValueError("GitHub archive contains unsupported link or device entry")
                archive.extract(member, extract_root, filter="data", set_attrs=False)

        roots = [path for path in extract_root.iterdir() if path.is_dir()]
        if len(roots) != 1:
            raise ValueError("GitHub archive has an unexpected top-level layout")
        logger.info(
            "github_repo_materialized",
            repo=repo_slug,
            commit_sha=commit_sha,
            materialized_root=str(roots[0]),
        )
        return roots[0]
    except Exception:
        _remove_work_root(work_root)
        raise


def _remove_work_root(work_root: Path) -> None:
    try:
        shutil.rmtree(work_root)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("github_repo_cleanup_failed", error_type=type(exc).__name__)


def cleanup_materialized_repo(repo_path: Path) -> None:
    """Remove a materialized repository and its private temporary parent."""
    work_root = repo_path.resolve().parent.parent
    cache_root = Path(settings.GITHUB_REPO_CACHE_DIR).resolve()
    if work_root.is_relative_to(cache_root) and work_root != cache_root:
        _remove_work_root(work_root)
