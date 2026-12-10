"""Corpus leakage, exact reproduction and human-labeled calibration checks."""

import json

import pytest

from training.dataset import ReviewExample
from training.quality import evaluate_predictions, split_corpus
from training.reproduce import _outcome


def example(index, repository):
    return ReviewExample.from_record({
        "id": str(index), "bug_pattern": "boundary", "code_snippet": f"return xs[{index}]",
        "review_comment": "Fails on an empty list", "fix_summary": "Guard the empty list",
        "provenance": {"repository": repository, "pull_request": str(index), "review_id": str(index),
                       "source_commit": "a" * 40, "fix_commit": "b" * 40},
        "executable_evidence": {"test_path": "tests/test_empty.py", "test_command": "pytest tests/test_empty.py",
                                "failure_before_fix": True, "passes_after_fix": True},
    }, index)


def test_repository_split_excludes_evaluation_from_retrieval(tmp_path):
    examples = [example(1, "owner/a"), example(2, "owner/a"), example(3, "owner/b"), example(4, "owner/c")]
    output = tmp_path / "split"
    report = split_corpus(examples, output)
    assert set(report["training_repositories"]).isdisjoint(report["evaluation_repositories"])
    training = [json.loads(line) for line in (output / "train.jsonl").read_text().splitlines()]
    holdout = [json.loads(line) for line in (output / "evaluation.jsonl").read_text().splitlines()]
    retrieval = [json.loads(line) for line in (output / "retrieval.train.jsonl").read_text().splitlines()]
    assert {row["id"] for row in retrieval} == {row["id"] for row in training}
    assert {row["id"] for row in retrieval}.isdisjoint(row["id"] for row in holdout)
    with pytest.raises(FileExistsError):
        split_corpus(examples, output)


def test_duplicate_code_cannot_leak_between_repositories(tmp_path):
    with pytest.raises(ValueError, match="Duplicate code"):
        split_corpus([example(1, "one/repo"), example(1, "two/repo")], tmp_path / "split")


def test_quality_report_counts_abstention_and_rejected_evidence():
    rows = [{"case_id": str(index), "repository": repo, "labeler": "auditor", "expected_issue": truth,
             "verdict": verdict, "evidence_accepted": evidence}
            for index, (repo, truth, verdict, evidence) in enumerate([
                ("one/repo", True, "ISSUE_FOUND", True),
                ("one/repo", True, "ISSUE_FOUND", False),
                ("two/repo", False, "ISSUE_FOUND", True),
                ("two/repo", False, "PASS", False),
            ])]
    report = evaluate_predictions(rows, minimum_samples=4, minimum_repositories=2)
    assert report["precision"] == 0.5
    assert report["recall_including_abstentions"] == 0.5
    assert report["coverage"] == 0.75
    assert report["sufficient_sample"] is True
    assert report["thresholds_changed"] is False
    assert report["precision_95_ci"][0] < 0.5 < report["precision_95_ci"][1]
    with pytest.raises(ValueError, match="Duplicate"):
        evaluate_predictions(rows + rows[:1])


@pytest.mark.parametrize("body", [
    '<testsuites><testsuite><testcase name="test_x"><skipped/></testcase></testsuite></testsuites>',
    '<testsuites><testsuite><testcase name="test_x"><error/></testcase></testsuite></testsuites>',
    '<testsuites><testsuite/></testsuites>',
])
def test_reproduction_rejects_skips_collection_errors_and_no_tests(tmp_path, body):
    report = tmp_path / "report.xml"
    report.write_text(body)
    with pytest.raises(ValueError):
        _outcome(report)


def test_reproduction_executes_identical_test_against_both_commits(tmp_path, monkeypatch):
    import training.reproduce as reproduce

    repo = tmp_path / "repo"
    repo.mkdir()
    test = tmp_path / "counterexample.py"
    test.write_text("def test_empty(): assert False")
    spec = {"record": {name: getattr(example(1, "owner/repo"), name) for name in (
        "id", "bug_pattern", "code_snippet", "review_comment", "fix_summary", "provenance",
    )}, "repository_path": "repo", "target_file": "a.py", "test_path": "tests/test_empty.py",
        "test_source": "counterexample.py", "audited_by": "reviewer", "license": "MIT", "permission_to_use": True}
    monkeypatch.setattr(reproduce, "_is_docker_available", lambda: True)
    monkeypatch.setattr(reproduce.subprocess, "run", lambda *a, **k: type("Result", (), {"returncode": 0})())

    def checkout(repo, sha, destination):
        destination.mkdir()
        (destination / "a.py").write_text("return xs[1]")

    monkeypatch.setattr(reproduce, "_checkout", checkout)
    calls = []

    def run(command, checkout, timeout):
        calls.append((command, (checkout / "tests/test_empty.py").read_bytes()))
        failure = "<failure/>" if checkout.name == "before" else ""
        (checkout / ".janus-evidence.xml").write_text(f'<testsuites><testsuite><testcase classname="tests.test_empty" name="test_empty">{failure}</testcase></testsuite></testsuites>')
        return (1 if failure else 0), "pytest output"

    monkeypatch.setattr(reproduce, "_run_containerized", run)
    result = reproduce.reproduce_record(spec, tmp_path)
    assert calls[0] == calls[1]
    assert result["executable_evidence"]["failure_before_fix"] is True
    assert result["executable_evidence"]["reproduction"]["before"]["failed"] == 1
    monkeypatch.setattr(reproduce, "_is_docker_available", lambda: False)
    with pytest.raises(ValueError, match="Docker is required"):
        reproduce.reproduce_record(spec, tmp_path)
