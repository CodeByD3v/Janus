"""Repository-context retrieval for the live sandbox under review.

Behavioral retrieval (``backend.knowledge.retrieval``) answers what a historical bug
resembles. This module answers what the current repository actually looks
like: nearby callers, prior fixes, and local test conventions. Every signal
is best-effort and read-only so a partially observable repository never stops
a debate.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
from pathlib import Path
from typing import Any

from backend.review.repo_config import load_repo_config
from backend.runtime.config import settings
from backend.runtime.observability import get_logger
from backend.sandbox.path_safety import looks_like_path_traversal

logger = get_logger(__name__)


_SYMBOL_PATTERNS = (
    re.compile(r"\b(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)"),
    re.compile(r"\b(?:class|interface|trait|struct|enum|type)\s+([A-Za-z_$][\w$]*)"),
    re.compile(r"\bfunc\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)"),
    re.compile(r"\b(?:def|fn)\s+([A-Za-z_]\w*)"),
    re.compile(r"\b(?:public|private|protected|static|async|final|override|inline|virtual|const|mut)\s+(?:[\w<>\[\],.?]+\s+)+([A-Za-z_]\w*)\s*\("),
)
_CALL_PATTERN = re.compile(r"\b([A-Za-z_$][\w$]*)\s*\(")


def _mask_non_python_source(code: str) -> str:
    """Blank comments and string literals while preserving source positions.

    Non-Python files still use lightweight regex extraction rather than a
    compiler-grade parser, but masking common comments and quoted literals
    prevents obvious false caller edges from documentation and examples.
    Newlines are preserved so regex behavior remains stable across lines.
    """
    chars = list(code)
    i = 0
    quote: str | None = None
    escaped = False
    line_comment = False
    block_comment = False
    while i < len(chars):
        current = chars[i]
        if line_comment:
            if current in "\r\n":
                line_comment = False
            else:
                chars[i] = " "
        elif block_comment:
            if current == "*" and i + 1 < len(chars) and chars[i + 1] == "/":
                chars[i] = chars[i + 1] = " "
                i += 1
                block_comment = False
            elif current not in "\r\n":
                chars[i] = " "
        elif quote is not None:
            if escaped:
                if current not in "\r\n":
                    chars[i] = " "
                escaped = False
            elif current == "\\\\":
                chars[i] = " "
                escaped = True
            elif current == quote:
                chars[i] = " "
                quote = None
            elif current not in "\r\n":
                chars[i] = " "
        elif current in "'\\\"`":
            chars[i] = " "
            quote = current
        elif current == "/" and i + 1 < len(chars) and chars[i + 1] == "/":
            chars[i] = chars[i + 1] = " "
            i += 1
            line_comment = True
        elif current == "/" and i + 1 < len(chars) and chars[i + 1] == "*":
            chars[i] = chars[i + 1] = " "
            i += 1
            block_comment = True
        elif current == "#":
            chars[i] = " "
            line_comment = True
        i += 1
    return "".join(chars)


def _non_python_symbol_usage(code: str) -> tuple[set[str], set[str]]:
    """Return conservative definitions and calls from masked source text."""
    masked = _mask_non_python_source(code)
    return set(_regex_symbols(masked)), set(_CALL_PATTERN.findall(masked))


def _run_git(args: list[str], cwd: Path, timeout: int | None = None) -> str:
    """Run a git command, returning empty output on any failure."""
    if timeout is None:
        timeout = settings.REPO_CONTEXT_GIT_TIMEOUT
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        logger.warning("git_command_failed", args=args, error=str(exc))
        return ""


def _source_files_for_target(
    repo_dir: Path,
    target_file: str,
    max_files_scanned: int,
) -> list[Path]:
    """Return bounded source files using the target's extension when known."""
    target_path = (repo_dir / target_file).resolve()
    suffix = target_path.suffix.lower()
    candidates: list[Path] = []
    if suffix:
        candidates = sorted(repo_dir.rglob(f"*{suffix}"))
    if not candidates:
        candidates = sorted(repo_dir.rglob("*"))
    return [
        path
        for path in candidates
        if path.is_file()
        and path.resolve().is_relative_to(repo_dir.resolve())
        and path.resolve() != target_path
        and ".git" not in path.parts
        and not any(part.startswith(".") for part in path.relative_to(repo_dir).parts)
    ][:max_files_scanned]


def _regex_symbols(code: str) -> list[str]:
    names: set[str] = set()
    for pattern in _SYMBOL_PATTERNS:
        names.update(pattern.findall(code))
    return sorted(names)


def _ast_terminal_name(node: ast.AST) -> str | None:
    """Return the called symbol name for ``name(...)`` or ``obj.name(...)``."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _python_symbol_usage(code: str) -> tuple[set[str], set[str]]:
    """Return symbols defined and directly called in valid Python source."""
    tree = ast.parse(code)
    defined = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
    }
    called = {
        name
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (name := _ast_terminal_name(node.func)) is not None
    }
    return defined, called


def _find_call_graph_neighbors(
    repo_dir: Path,
    target_file: str,
    current_code: str,
    max_files_scanned: int | None = None,
) -> dict[str, list[str]]:
    """Find one-hop definitions, calls, and files that reference definitions.

    Valid Python is analyzed with the AST for both the target and candidate
    callers, so comments, strings, and unrelated identifiers do not create
    false caller edges. Other languages use conservative regular-expression
    extraction over files with the same extension. This remains a lightweight
    graph rather than compiler-grade cross-language resolution.
    """
    if max_files_scanned is None:
        max_files_scanned = settings.REPO_CONTEXT_MAX_FILES_SCANNED

    defined_here: set[str] = set()
    called_names: set[str] = set()
    target_is_python = Path(target_file).suffix.lower() == ".py"
    try:
        if target_is_python:
            defined_here, called_names = _python_symbol_usage(current_code)
        else:
            raise SyntaxError("non-Python target uses regex extraction")
    except (SyntaxError, ValueError, TypeError) as exc:
        logger.info("call_graph_ast_fallback", file=target_file, error=str(exc))
        # Malformed Python is intentionally fail-soft: guessed symbols would
        # be worse than an empty signal while the patch is invalid. Non-Python
        # targets use the conservative regex extractor.
        if not target_is_python:
            defined_here, called_names = _non_python_symbol_usage(current_code)

    callers: set[str] = set()
    if defined_here:
        for path in _source_files_for_target(repo_dir, target_file, max_files_scanned):
            try:
                with path.open(encoding="utf-8") as source:
                    text = source.read(256_001)
                if len(text) > 256_000:
                    continue
            except (UnicodeDecodeError, OSError):
                continue
            if path.suffix.lower() == ".py":
                try:
                    _, candidate_calls = _python_symbol_usage(text)
                except (SyntaxError, ValueError, TypeError):
                    # Do not turn malformed Python comments or strings into
                    # caller edges.
                    continue
                is_caller = bool(candidate_calls & defined_here)
            else:
                masked_text = _mask_non_python_source(text)
                is_caller = any(
                    re.search(rf"\b{re.escape(name)}\s*\(", masked_text)
                    for name in defined_here
                )
            if is_caller:
                callers.add(str(path.relative_to(repo_dir)))

    return {
        "defined_here": sorted(defined_here),
        "called_elsewhere": sorted(name for name in called_names if name not in defined_here),
        "callers": sorted(callers),
    }


def _find_prior_fixes(
    repo_dir: Path,
    target_file: str,
    max_entries: int | None = None,
) -> list[dict[str, str]]:
    """Return recent fix-like commits touching ``target_file``."""
    if looks_like_path_traversal(target_file) or not (repo_dir / target_file).resolve().is_relative_to(repo_dir.resolve()):
        return []
    if max_entries is None:
        max_entries = settings.REPO_CONTEXT_MAX_PRIOR_FIXES
    keywords = [
        item.strip().lower()
        for item in settings.REPO_CONTEXT_FIX_KEYWORDS.split(",")
        if item.strip()
    ]
    log_output = _run_git(
        ["--literal-pathspecs", "log", f"-{max_entries * 4}", "--pretty=format:%H|%s", "--", target_file],
        cwd=repo_dir,
    )
    entries: list[dict[str, str]] = []
    for line in log_output.splitlines():
        if "|" not in line:
            continue
        sha, message = line.split("|", 1)
        if any(keyword in message.lower() for keyword in keywords):
            entries.append({"sha": sha[:10], "message": message.strip()})
        if len(entries) >= max_entries:
            break
    return entries


def _test_file_candidates(tests_dir: Path) -> list[Path]:
    """Find common test naming styles for Python and non-Python projects."""
    patterns = ("test_*", "*_test.*", "*.test.*", "*.spec.*", "spec_*")
    found: set[Path] = set()
    for pattern in patterns:
        found.update(path for path in tests_dir.rglob(pattern) if path.is_file())
    return sorted(found)


def _find_test_conventions(
    repo_dir: Path,
    target_file: str,
    max_samples: int | None = None,
    snippet_chars: int | None = None,
    test_patterns: list[str] | None = None,
) -> list[str]:
    """Sample local tests while excluding tests named after the target file."""
    if max_samples is None:
        max_samples = settings.REPO_CONTEXT_MAX_TEST_SAMPLES
    if snippet_chars is None:
        snippet_chars = settings.REPO_CONTEXT_SNIPPET_CHARS
    if test_patterns is None:
        test_patterns = [
            item.strip()
            for item in settings.REPO_CONTEXT_TEST_DIR_NAMES.split(",")
            if item.strip()
        ]

    root = repo_dir.resolve()
    tests_dir = next((
        candidate for name in test_patterns if not looks_like_path_traversal(name)
        and (candidate := (root / name).resolve()).is_relative_to(root) and candidate.is_dir()
    ), None)
    if tests_dir is None:
        return []

    stem = Path(target_file).stem.lower()
    samples: list[str] = []
    for path in _test_file_candidates(tests_dir):
        if (stem and stem in path.stem.lower()) or not path.resolve().is_relative_to(tests_dir):
            continue
        try:
            with path.open(encoding="utf-8") as source:
                text = source.read(snippet_chars)
        except (UnicodeDecodeError, OSError):
            continue
        relative_name = str(path.relative_to(tests_dir))
        samples.append(f"{relative_name}:\n{text}")
        if len(samples) >= max_samples:
            break
    return samples


def retrieve_repo_context(
    repo_dir: str,
    target_file: str,
    current_code: str,
    history_repo_dir: str | None = None,
) -> dict[str, Any]:
    """Gather fresh structural facts from the repository under review.

    ``repo_dir`` is normally the mutable candidate sandbox. When the sandbox
    came from an archive or intentionally omits ``.git``, ``history_repo_dir``
    can point to the validated original repository so prior-fix retrieval does
    not silently lose useful history. Only commit IDs and subjects are exposed.
    """
    repo_path = Path(repo_dir)
    history_path = Path(history_repo_dir) if history_repo_dir else repo_path
    config = load_repo_config(repo_dir)
    call_graph = _find_call_graph_neighbors(repo_path, target_file, current_code)
    prior_fixes = _find_prior_fixes(history_path, target_file)
    test_conventions = _find_test_conventions(
        repo_path,
        target_file,
        test_patterns=config.test_patterns or None,
    )
    logger.info(
        "retrieve_repo_context",
        target_file=target_file,
        history_repo_dir=str(history_path) if history_repo_dir else None,
        callers=len(call_graph.get("callers", [])),
        prior_fixes=len(prior_fixes),
        test_samples=len(test_conventions),
    )
    return {
        "call_graph": call_graph,
        "prior_fixes": prior_fixes,
        "test_conventions": test_conventions,
    }


def format_repo_context_for_prompt(context: dict[str, Any]) -> str:
    """Render repository-context signals as a distinct prompt block."""
    if not context:
        return "No repository context available."
    parts: list[str] = []
    call_graph = context.get("call_graph", {})
    callers = call_graph.get("callers", [])
    called_elsewhere = call_graph.get("called_elsewhere", [])
    if callers:
        parts.append("Other files referencing functions/classes defined here: " + json.dumps(callers[:40]))
    if called_elsewhere:
        parts.append("This file calls names defined elsewhere in the repo: " + json.dumps(called_elsewhere[:40]))
    prior_fixes = context.get("prior_fixes", [])
    if prior_fixes:
        parts.append("Prior bug-fix commits touching this file:")
        parts.extend(f"  - {fix['sha']}: {json.dumps(fix['message'][:512])}" for fix in prior_fixes[:10])
    test_conventions = context.get("test_conventions", [])
    if test_conventions:
        parts.append("Existing test conventions elsewhere in this repo:")
        parts.extend(json.dumps(sample[:2048]) for sample in test_conventions[:10])
    return "\n".join(parts) if parts else "No repository context available."
