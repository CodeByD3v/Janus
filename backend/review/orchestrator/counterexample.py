"""Reviewer counterexample detection and validation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from backend.review.orchestrator.models import ReviewerVerdict
from backend.review.orchestrator.verdict import _parse_verdict
from backend.runtime.observability import get_logger, metrics
from backend.sandbox.counterexamples import run_candidate_test

logger = get_logger(__name__)


def _test_snapshot(sandbox: Path) -> set[str]:
    tests_dir = sandbox / "tests"
    return {
        path.relative_to(tests_dir).as_posix()
        for path in tests_dir.rglob("*")
        if path.is_file()
    }


def _check_reviewer_wrote_test(
    sandbox: Path, pre_existing_tests: set[str], reviewer_text: str, *, verdict: ReviewerVerdict | None = None
) -> bool:

    """Check if the Reviewer actually wrote a counterexample test file.

    Returns True if the Reviewer gave a non-empty critique but wrote no
    new test file — i.e. it skipped the counterexample requirement.
    """
    # Use the structured verdict to determine if a test is expected.
    # PASS and INCONCLUSIVE don't require a counterexample test.
    verdict = verdict or _parse_verdict(reviewer_text)
    if verdict in (ReviewerVerdict.PASS, ReviewerVerdict.INCONCLUSIVE):
        return False  # Reviewer is satisfied or inconclusive, no test expected

    # Check for new test files using recursive paths. Nested test suites and
    # duplicate basenames must not be confused with pre-existing top-level files.
    if _test_snapshot(sandbox) - pre_existing_tests:
        return False

    # Reviewer gave a critique but no test
    logger.warning(
        "reviewer_skipped_counterexample",
        reviewer_text_length=len(reviewer_text),
        detail="Reviewer gave a critique but did not write_candidate_test",
    )
    metrics.reviewer_skipped_counterexample.inc()
    return True


def _validate_reviewer_counterexample(
    sandbox: Path,
    pre_existing_tests: set[str],
    reviewer_text: str,
    *,
    evidence: dict[str, Any] | None = None,
    verdict: ReviewerVerdict | None = None,
) -> tuple[bool, str]:
    """Require an ISSUE_FOUND critique to produce an executed failing test.

    A newly created file is not sufficient evidence: it may be skipped by
    pytest, pass, fail during collection, or target the wrong path. The
    Reviewer contract is satisfied only when ``run_candidate_test`` executes
    the new file and pytest reports at least one failed test.
    """
    if (verdict or _parse_verdict(reviewer_text)) != ReviewerVerdict.ISSUE_FOUND:
        return True, "not_required"

    tests_dir = sandbox / "tests"
    if not tests_dir.exists():
        metrics.reviewer_evidence_rejected.inc()
        return False, "tests_directory_missing"

    new_files = sorted(_test_snapshot(sandbox) - pre_existing_tests)
    if not new_files:
        metrics.reviewer_evidence_rejected.inc()
        return False, "counterexample_not_written"

    for filename in new_files:
        result = run_candidate_test(str(sandbox), filename, include_failure_ids=True)
        if evidence is not None:
            evidence["written"] = True
            evidence["validation_attempted"] = True
            if result.get("executed") or "test_file" not in evidence:
                evidence["test_file"] = filename
                evidence["executed"] = bool(result.get("executed"))
        if result.get("failure_ids"):
            metrics.reviewer_counterexamples_confirmed.inc()
            return True, filename

    metrics.reviewer_evidence_rejected.inc()
    return False, "counterexample_did_not_execute_and_fail"
