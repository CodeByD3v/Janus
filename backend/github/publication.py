"""Publish an opted-in proposal with a SHA compare-and-swap, then gate that commit.

Never retry an ambiguous publication. A crash after the network write leaves a
durable `publishing` record for an operator to reconcile, rather than committing
the patch twice. The original reviewed SHA remains unchanged on DebateSession.
"""

from __future__ import annotations

import base64
import json
import re
import shutil
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import update
from sqlalchemy.orm import Session

from backend.github.credentials import github_headers
from backend.github.materializer import cleanup_materialized_repo, materialize_github_repo
from backend.runtime.config import settings
from backend.sandbox.commands import immutable_workspace
from backend.sandbox.counterexamples import run_candidate_test
from backend.sandbox.gate import run_full_gate
from backend.sandbox.path_safety import looks_like_path_traversal
from backend.sandbox.workspace import sandbox_copy
from storage.db import get_session
from storage.models import DebateSession, GithubWebhookDelivery, PatchPublication

_SHA = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")
_MAX_BYTES = 2 * 1024 * 1024
_MAX_FILES = 50
_MUTATION = """mutation Publish($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) { commit { oid } }
}"""


def _safe_file(root: Path, name: str) -> Path:
    if looks_like_path_traversal(name) or "\\" in name or any(
        part.startswith(".") or part in {"__pycache__", "node_modules"}
        for part in name.split("/")
    ):
        raise ValueError("Patch contains an unsupported path")
    path = root / name
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("Patch path escapes the repository")
    if any(parent.is_symlink() for parent in (path, *path.parents)):
        raise ValueError("Patch contains a symbolic link")
    if not path.is_file() or path.stat().st_size > _MAX_BYTES:
        raise ValueError("Patch file is missing or exceeds the size limit")
    return path


def capture_proposal(original: Path, candidate: Path, target: str, confirmed_tests: set[str]) -> dict[str, str]:
    """Only publish the target source and newly written counterexample tests.

    Existing test edits, deleted files, caches, configs and unrelated sources
    never become publishable through this boundary. The resulting commit is
    checked again in isolation because the sandbox may contain other changes.
    """
    names = [target]
    tests = candidate / "tests"
    if tests.is_symlink():
        raise ValueError("Tests directory cannot be a symbolic link")
    for filename in confirmed_tests:
        name = f"tests/{filename}"
        if not filename.endswith(".py") or (original / name).exists():
            raise ValueError("Publication requires newly written Python counterexamples")
        names.append(name)
    files: dict[str, str] = {}
    total = 0
    for name in sorted(set(names)):
        data = _safe_file(candidate, name).read_bytes()
        old = original / name
        if old.is_file() and _safe_file(original, name).read_bytes() == data:
            continue
        total += len(data)
        if total > _MAX_BYTES or len(files) >= _MAX_FILES:
            raise ValueError("Patch exceeds publication limits")
        files[name] = base64.b64encode(data).decode("ascii")
    return files if target in files else {}


def store_proposal(session_id: str, files: dict[str, str]) -> None:
    with get_session() as db:
        if db.get(PatchPublication, session_id) is not None:
            raise RuntimeError("A proposal already exists for this debate")
        db.add(PatchPublication(session_id=session_id, files_json=json.dumps(files)))


def publication_summary(session_id: str, *, db: Session | None = None) -> dict[str, Any] | None:
    if db is None:
        with get_session() as session:
            return publication_summary(session_id, db=session)
    row = db.get(PatchPublication, session_id)
    if row is None:
        return None
    return {
        "status": row.status, "published_sha": row.published_sha,
        "files": sorted(json.loads(row.files_json)),
        "gate": json.loads(row.gate_json) if row.gate_json else None,
        "error": row.error,
    }


def _record(session_id: str, **values: Any) -> None:
    with get_session() as db:
        changed = db.execute(update(PatchPublication).where(
            PatchPublication.__table__.c.session_id == session_id,
        ).values(**values)).rowcount
        if changed != 1:
            raise RuntimeError("Publication record is unavailable")


def publish_and_validate(session_id: str) -> str | None:
    """Return a merge-eligible SHA only after gating the exact published commit."""
    if not settings.USE_CONTAINERIZED_GATE:
        return None
    with get_session() as db:
        session = db.get(DebateSession, session_id)
        delivery = db.query(GithubWebhookDelivery).filter_by(debate_id=session_id).first()
        row = db.get(PatchPublication, session_id)
        if (
            session is None or delivery is None or not delivery.apply_patch_allowed
            or row is None or row.status != "proposed" or session.merged is not True
            or session.needs_human_review or session.reviewer_verdict != "PASS"
            or not session.final_gate or session.final_gate.get("passed") is not True
            or not session.pr_repo or not session.pr_number or not session.pr_branch
            or not session.commit_sha or not _SHA.fullmatch(session.commit_sha)
            or not session.github_installation_id or not session.tenant_id
            or not delivery.patch_base_sha or not _SHA.fullmatch(delivery.patch_base_sha)
        ):
            return None
        # This UPDATE is also the concurrency guard for independent workers.
        claimed = db.query(PatchPublication).filter_by(
            session_id=session_id, status="proposed",
        ).update({"status": "publishing"})
        if claimed != 1:
            return None
        repo, number, branch, expected = (
            session.pr_repo, session.pr_number, session.pr_branch, session.commit_sha,
        )
        installation, tenant = session.github_installation_id, session.tenant_id
        base_sha = delivery.patch_base_sha
        target_file = session.target_file
        files = json.loads(row.files_json)

    materialized = None
    validation_copy = None
    published_sha = None
    try:
        headers = github_headers(installation, tenant)
        if not headers:
            raise ValueError("GitHub credentials unavailable")
        api = settings.GITHUB_API_URL.rstrip("/")
        graphql = f"{api}/graphql" if not api.endswith("/api/v3") else api[:-7] + "/api/graphql"
        with httpx.Client(timeout=30.0) as client:
            response = client.get(f"{api}/repos/{repo}/pulls/{number}", headers=headers)
            response.raise_for_status()
            pr = response.json()
            head = pr.get("head") or {}
            base = pr.get("base") or {}
            if (
                pr.get("state") != "open" or pr.get("draft") is True
                or head.get("sha") != expected or head.get("ref") != branch
                or (head.get("repo") or {}).get("full_name") != repo
                or (base.get("repo") or {}).get("full_name") != repo or base.get("sha") != base_sha
                or head.get("ref") == base.get("ref")
            ):
                _record(session_id, status="blocked", error="PR head, base, or eligibility changed")
                return None

            # A PR can change janus.yaml, but it cannot choose the checks that
            # qualify its own generated commit for autonomous publication.
            policy_url = f"{api}/repos/{repo}/contents/janus.yaml"
            policy_blobs = []
            for revision in (base_sha, expected):
                response = client.get(policy_url, headers=headers, params={"ref": revision})
                if response.status_code == 404:
                    break
                response.raise_for_status()
                policy_blobs.append(response.json().get("sha"))
            if len(policy_blobs) != 2 or not policy_blobs[0] or policy_blobs[0] != policy_blobs[1]:
                _record(session_id, status="blocked", error="PR validation policy differs from its base")
                return None
            response = client.post(graphql, headers=headers, json={
                "query": _MUTATION,
                "variables": {"input": {
                    "branch": {"repositoryNameWithOwner": repo, "branchName": branch},
                    "expectedHeadOid": expected,
                    "message": {"headline": f"[Janus] Apply validated fix ({session_id})"},
                    "fileChanges": {"additions": [
                        {"path": path, "contents": content} for path, content in files.items()
                    ]},
                }},
            })
            response.raise_for_status()
            payload = response.json()
            if payload.get("errors"):
                _record(session_id, status="blocked", error="GitHub rejected publication")
                return None
            published_sha = payload["data"]["createCommitOnBranch"]["commit"]["oid"]
            if not isinstance(published_sha, str) or not _SHA.fullmatch(published_sha):
                raise ValueError("GitHub did not return a commit SHA")
        _record(session_id, status="published", published_sha=published_sha)
        materialized = materialize_github_repo(repo, published_sha, installation, tenant)
        # Docker on the host only sees the configured sandbox bind mount; the
        # repository cache belongs to the worker container's separate volume.
        validation_copy = sandbox_copy(str(materialized))
        for name, content in files.items():
            if _safe_file(validation_copy, name).read_bytes() != base64.b64decode(content, validate=True):
                raise ValueError("Published files differ from the proposal")
        with immutable_workspace():
            gate = run_full_gate(str(validation_copy))
            for name in files:
                if name == target_file:
                    continue
                evidence = run_candidate_test(str(validation_copy), name.removeprefix("tests/"), include_failure_ids=True)
                passed = evidence.get("passed") is True and evidence.get("executed") is True
                gate["checks"].append({"check": f"counterexample:{name}", "passed": passed,
                                       "detail": evidence.get("detail", "")})
                gate["passed"] = gate["passed"] is True and passed
        # A test command must not rewrite a file and then approve those new bytes.
        unchanged = all(
            _safe_file(validation_copy, name).read_bytes() == base64.b64decode(content, validate=True)
            for name, content in files.items()
        )
        if not unchanged:
            gate = {"passed": False, "checks": [{"check": "published_files", "passed": False,
                                                  "detail": "Validation modified proposed files"}]}
        passed = gate.get("passed") is True
        _record(session_id, status="validated" if passed else "validation_failed", gate_json=json.dumps(gate))
        return published_sha if passed else None
    except Exception:
        # No raw exception text: HTTP failures can contain sensitive URLs.
        _record(session_id, status="validation_failed" if published_sha else "unknown",
                error="Publication or validation failed; inspect before retrying")
        return None
    finally:
        if validation_copy is not None:
            shutil.rmtree(validation_copy, ignore_errors=True)
        if materialized is not None:
            cleanup_materialized_repo(materialized)
