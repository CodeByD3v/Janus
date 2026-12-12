"""Collect executable before/after evidence from explicitly supplied local repos.

Only Python/pytest evidence is supported here. Test execution always requires
Docker, even on a host configured for direct development gate execution.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from backend.runtime.config import settings
from backend.sandbox.commands import _is_docker_available, _run_containerized
from backend.sandbox.path_safety import looks_like_path_traversal
from training.dataset import ReviewExample, example_as_record

_COMMIT = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")


def _safe_path(root: Path, name: str) -> Path:
    if looks_like_path_traversal(name) or "\\" in name or ".git" in name.split("/"):
        raise ValueError("Invalid evidence path")
    path = root / name
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("Evidence path escapes the repository")
    return path


def _checkout(repo: Path, commit: str, destination: Path) -> None:
    """Read a local immutable commit without checkout hooks or working-tree writes."""
    if not _COMMIT.fullmatch(commit):
        raise ValueError("Evidence requires a full immutable commit SHA")
    archive_path = destination.parent / (destination.name + ".tar")
    subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", "--output", str(archive_path), commit],
                   check=True, timeout=60, capture_output=True)
    if archive_path.stat().st_size > 256 * 1024 * 1024:
        raise ValueError("Repository archive exceeds the evidence size limit")
    destination.mkdir()
    expanded = 0
    with tarfile.open(archive_path) as archive:
        for index, member in enumerate(archive):
            expanded += member.size
            _safe_path(destination, member.name)
            if index >= 100_000 or expanded > 512 * 1024 * 1024 or not (member.isfile() or member.isdir()):
                raise ValueError("Unsupported or oversized evidence archive")
            archive.extract(member, destination, filter="data", set_attrs=False)


def _outcome(path: Path) -> dict:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
        raise ValueError("Missing or oversized pytest execution report")
    content = path.read_bytes()
    if b"<!DOCTYPE" in content or b"<!ENTITY" in content:
        raise ValueError("Unsupported XML declaration in execution report")
    root = ET.fromstring(content)
    cases = list(root.iter("testcase"))
    if not cases or any(case.find("error") is not None or case.find("skipped") is not None for case in cases):
        raise ValueError("Evidence must execute tests without collection errors or skips")
    nodes = [f"{case.get('classname', '')}::{case.get('name', '')}" for case in cases]
    if len(nodes) != len(set(nodes)):
        raise ValueError("Duplicate test case identities")
    return {"nodes": sorted(nodes), "failed": sum(case.find("failure") is not None for case in cases)}


def reproduce_record(spec: dict[str, Any], manifest_dir: Path) -> dict:
    if not _is_docker_available():
        raise ValueError("Docker is required; evidence is never executed on the host")
    record = spec.get("record")
    if not isinstance(record, dict):
        raise ValueError("Each candidate requires a record with review provenance")
    # The input cannot pre-certify evidence. Outcomes below are computed here.
    record = dict(record)
    provenance = record.get("provenance") or {}
    if not isinstance(provenance, dict):
        raise ValueError("Review provenance must be an object")
    source, fixed = provenance.get("source_commit", ""), provenance.get("fix_commit", "")
    if not all(isinstance(sha, str) and _COMMIT.fullmatch(sha) for sha in (source, fixed)) or source == fixed:
        raise ValueError("Distinct full source/fix commit SHAs are required")
    for field in ("repository_path", "target_file", "test_path", "test_source", "audited_by", "license"):
        if not isinstance(spec.get(field), str) or not spec[field].strip():
            raise ValueError(f"Candidate requires {field}")
    if spec.get("permission_to_use") is not True:
        raise ValueError("Explicit permission_to_use is required")
    repo = (manifest_dir / spec["repository_path"]).resolve()
    if not repo.is_dir():
        raise ValueError("Local repository is unavailable")
    relation = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", source, fixed],
                              timeout=30, capture_output=True)
    if relation.returncode != 0:
        raise ValueError("Fix commit must descend from the reviewed source commit")
    test_node = spec["test_path"]
    test_path = test_node.split("::", 1)[0]
    if not test_path.startswith("tests/") or not test_path.endswith(".py"):
        raise ValueError("Counterexample must be a Python file under tests/")
    test_source = (manifest_dir / spec["test_source"]).resolve()
    if not test_source.is_file() or test_source.stat().st_size > 1024 * 1024:
        raise ValueError("Counterexample source is missing or too large")
    content = test_source.read_bytes()
    command = ["python", "-m", "pytest", "-q", test_node, "--junitxml=.janus-evidence.xml"]
    root = Path(tempfile.mkdtemp(prefix="janus-evidence-", dir=settings.SANDBOX_WORK_ROOT or None))
    try:
        outcomes = []
        for label, sha in (("before", source), ("after", fixed)):
            checkout = root / label
            _checkout(repo, sha, checkout)
            target = _safe_path(checkout, spec["target_file"])
            if label == "before" and record.get("code_snippet", "") not in target.read_text(encoding="utf-8"):
                raise ValueError("Review snippet is absent from the reviewed source commit")
            test = _safe_path(checkout, test_path)
            if test.exists():
                raise ValueError("Use a new counterexample path; existing repository tests cannot be overwritten")
            test.parent.mkdir(parents=True, exist_ok=True)
            test.write_bytes(content)
            report_path = checkout / ".janus-evidence.xml"
            report_path.unlink(missing_ok=True)
            code, output = _run_containerized(command, checkout, timeout=120)
            result = _outcome(report_path)
            result["exit_code"] = code
            result["output_sha256"] = hashlib.sha256(output.encode()).hexdigest()
            outcomes.append(result)
        before, after = outcomes
        if before["exit_code"] != 1 or before["failed"] < 1 or after["exit_code"] != 0 or after["failed"] != 0 or before["nodes"] != after["nodes"]:
            raise ValueError("Exact tests must fail before the fix and pass after it")
        record["executable_evidence"] = {
            "test_path": test_node, "test_command": " ".join(command),
            "failure_before_fix": True, "passes_after_fix": True,
            "reproduction": {"before": before, "after": after, "test_sha256": hashlib.sha256(content).hexdigest(),
                             "image": settings.SANDBOX_IMAGE, "recorded_at": datetime.now(UTC).isoformat(),
                             "audited_by": spec["audited_by"], "license": spec["license"], "permission_to_use": True},
        }
        return example_as_record(ReviewExample.from_record(record, 1))
    finally:
        shutil.rmtree(root)


def reproduce_manifest(manifest: Path, output: Path) -> dict:
    if output.exists():
        raise ValueError("Evidence output already exists; choose a new path")
    raw = json.loads(manifest.read_text(encoding="utf-8"))
    candidates = raw.get("candidates") if isinstance(raw, dict) else None
    if not isinstance(candidates, list) or not candidates or not all(isinstance(item, dict) for item in candidates):
        raise ValueError("Manifest requires a nonempty candidates list")
    if not _is_docker_available():
        raise ValueError("Docker is required; evidence is never executed on the host")
    accepted, rejected = [], []
    seen = set()
    for index, spec in enumerate(candidates):
        try:
            record = reproduce_record(spec, manifest.resolve().parent)
            if record["id"] in seen:
                raise ValueError("Duplicate example ID")
            seen.add(record["id"])
            accepted.append(record)
        except (ValueError, OSError, subprocess.SubprocessError, ET.ParseError) as exc:
            rejected.append({"candidate_index": index, "error": str(exc)})
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as handle:
        for record in accepted:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    return {"accepted": len(accepted), "rejected": rejected, "trained_model": False}
