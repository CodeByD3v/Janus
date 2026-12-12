# Reviewer training-data boundary

This package implements the safe, provider-neutral preparation boundary for a
future fine-tuned Reviewer. It validates human- or audit-supplied real-catch
JSONL records, rejects malformed and duplicate examples, and exports chat-style
JSONL. It does **not** invent examples, call a model provider, upload data, or
claim that fine-tuning has occurred.

The current repository contains a 25-example behavioral seed set for retrieval,
not a sufficient battle-tested fine-tuning corpus. Fine-tuning should begin
only after the retrieval store has grown substantially, repository-context
signals have been evaluated across a wider repository corpus, and the training
split is independently audited for real catches, leakage, and reviewer/patcher
disjointness.

## Prepare a dataset

The retrieval seed intentionally does **not** pass this boundary because it has
no repository, review, commit, or executable before/after evidence fields. Run
the CLI only on a separately collected and audited real-catch JSONL file:

```bash
python scripts/prepare_reviewer_dataset.py \
  path/to/audited_real_catches.jsonl \
  build/reviewer-sft.jsonl
```

The output is provider-neutral. A future training adapter must add provider-
specific authentication and job submission outside this package, with explicit
human approval and dataset lineage. The runtime Reviewer integration point
remains `backend/review/agents.py`; until a validated fine-tuned model exists, Janus uses
behavioral retrieval plus repository-context retrieval and requires executable
proof for `ISSUE_FOUND` verdicts.

## Collect reproduced cases

`scripts/reviewer_quality.py reproduce MANIFEST OUTPUT.jsonl` reads explicitly
supplied local Git repositories. It archives the immutable source and descendant
fix commits, injects the same new counterexample into each, and executes pytest in
network-disabled resource-capped Docker containers. It never falls back to host
execution. A report must contain actual failed test cases before the fix, the same
test identities passing afterward, and no collection errors or skips. The output
records transcript/test hashes, image, auditor, license and timestamp. This initial
collector supports Python/pytest; TypeScript/Go repository-context evaluation
continues to use `scripts/evaluate_repo_context_corpus.py`.

Supply JSON with a `candidates` array. Each entry has:

```json
{
  "repository_path": "../checked-out-repository",
  "target_file": "src/module.py",
  "test_path": "tests/test_janus_regression.py::test_regression",
  "test_source": "counterexamples/test_regression.py",
  "audited_by": "auditor identity",
  "license": "recorded license or permission reference",
  "permission_to_use": true,
  "record": {
    "id": "unique-real-catch-id",
    "bug_pattern": "audited-pattern",
    "code_snippet": "exact text from the source commit",
    "review_comment": "actual review comment",
    "fix_summary": "audited description of the fix",
    "provenance": {
      "repository": "owner/repository",
      "pull_request": "actual PR number",
      "review_id": "actual review/comment ID",
      "source_commit": "FULL_SOURCE_SHA",
      "fix_commit": "FULL_FIX_SHA"
    }
  }
}
```

This is a schema illustration, not an evidence record. Populate every field from
audited sources. PR/comment lineage and permission assertions still require human
audit; local commit replay cannot authenticate a remote review's identity. Supply
a prebuilt sandbox image with the repository's dependencies; the runner does not
download dependencies. It refuses existing counterexample paths and existing output
files. Rejected cases are listed in the JSON report and produce exit status 2.

## Keep evaluation out of training and retrieval

```bash
python scripts/reviewer_quality.py split audited.jsonl build/reviewer-split
python -m retrieval_pipeline.ingest build/reviewer-split/retrieval.train.jsonl
```

The splitter requires at least two repositories, holds out entire repositories,
rejects duplicate normalized snippets across repositories, and exports
`train.jsonl`, `evaluation.jsonl`, `retrieval.train.jsonl` and `split.json`. Ingest
only the training retrieval file. Audit fork/renamed repository identities and
near-duplicate bugs as well; exact snippet deduplication is not semantic leakage
detection. Historical contents already in a retrieval store also need an audit.
No files are ingested automatically and no training provider is contacted.

## Evaluate labeled replay or real traffic

Supply JSONL observations with `case_id`, `repository`, `labeler`, boolean
`expected_issue`, `verdict` (`PASS`, `ISSUE_FOUND`, `INCONCLUSIVE`) and boolean
`evidence_accepted`. Labels must be independent of the model verdict. Include clean
cases and known bugs; counterexample-only corpora cannot estimate false positives.

```bash
python scripts/reviewer_quality.py evaluate labeled-predictions.jsonl
python scripts/reviewer_calibration_report.py metrics.prom
```

The labeled report computes precision, recall including abstentions, false-positive
rate, coverage and Wilson 95% intervals. Unsupported `ISSUE_FOUND` evidence is
normalized to `INCONCLUSIVE`. The default minimum is 100 observations from five
repositories with both positive and clean cases; reaching it is not a claim of
representativeness. Prometheus summaries describe operational outcomes, not label
accuracy. Neither report modifies thresholds. The seed still contains 25 examples;
an audited corpus, real traffic calibration and a training run remain pending.
