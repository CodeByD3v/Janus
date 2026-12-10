"""Audited corpus splitting and labeled review-quality reports; no model training."""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from pathlib import Path
from typing import Any

from training.dataset import ReviewExample, export_sft_jsonl


def split_corpus(examples: list[ReviewExample], output: Path, *, holdout_fraction: float = 0.2) -> dict:
    """Keep entire repositories out of training AND the retrieval expansion."""
    if not 0 < holdout_fraction < 1:
        raise ValueError("Holdout fraction must be between zero and one")
    repos = sorted({ex.provenance["repository"].lower().removesuffix(".git").rstrip("/") for ex in examples})
    if len(repos) < 2:
        raise ValueError("At least two repositories are required for a disjoint split")
    # Near-identical snippets in different repositories can leak the answer.
    seen: dict[str, str] = {}
    for example in examples:
        repo = example.provenance["repository"].lower().removesuffix(".git").rstrip("/")
        fingerprint = hashlib.sha256(" ".join(example.code_snippet.split()).encode()).hexdigest()
        if fingerprint in seen and seen[fingerprint] != repo:
            raise ValueError("Duplicate code across repositories; audit and deduplicate before splitting")
        seen[fingerprint] = repo
    ordered = sorted(repos, key=lambda repo: hashlib.sha256(repo.encode()).hexdigest())
    held_out = set(ordered[:max(1, min(len(repos) - 1, math.ceil(len(repos) * holdout_fraction)))])
    train: list[ReviewExample] = []
    evaluation: list[ReviewExample] = []
    for example in examples:
        repo = example.provenance["repository"].lower().removesuffix(".git").rstrip("/")
        (evaluation if repo in held_out else train).append(example)
    output.mkdir(parents=True, exist_ok=False)
    export_sft_jsonl(train, output / "train.jsonl")
    export_sft_jsonl(evaluation, output / "evaluation.jsonl")
    # This is the ONLY corpus expansion file intended for retrieval ingestion.
    # Held-out examples and their fixes must not be put in the retrieval store.
    with (output / "retrieval.train.jsonl").open("w", encoding="utf-8") as handle:
        for example in train:
            handle.write(json.dumps({name: getattr(example, name) for name in (
                "id", "bug_pattern", "code_snippet", "review_comment", "fix_summary",
            )}, ensure_ascii=False) + "\n")
    report = {"training_examples": len(train), "evaluation_examples": len(evaluation),
              "training_repositories": sorted(set(repos) - held_out), "evaluation_repositories": sorted(held_out),
              "bug_patterns": dict(Counter(ex.bug_pattern for ex in examples)),
              "trained_model": False, "uploaded": False}
    (output / "split.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def _wilson(successes: int, total: int) -> list[float] | None:
    if total == 0:
        return None
    z = 1.959963984540054
    p = successes / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    return [max(0.0, centre - half), min(1.0, centre + half)]


def evaluate_predictions(records: list[dict], *, minimum_samples: int = 100, minimum_repositories: int = 5) -> dict[str, Any]:
    """Require independently labeled positive AND clean cases; abstentions count.

    The report accepts offline replay or opt-in human-labeled traffic exports.
    It never reads tenant code, contacts a provider, or changes thresholds.
    """
    if minimum_samples < 1 or minimum_repositories < 1 or not records:
        raise ValueError("Positive sample/repository limits and nonempty observations are required")
    seen = set()
    counts: Counter = Counter()
    repos: Counter = Counter()
    for row in records:
        if not isinstance(row, dict):
            raise ValueError("Each observation must be an object")
        for name in ("case_id", "repository", "labeler"):
            if not isinstance(row.get(name), str) or not row[name].strip():
                raise ValueError(f"Each observation needs {name}")
        if row["case_id"] in seen:
            raise ValueError("Duplicate evaluation case ID")
        seen.add(row["case_id"])
        if type(row.get("expected_issue")) is not bool or type(row.get("evidence_accepted")) is not bool:
            raise ValueError("expected_issue and evidence_accepted must be booleans")
        verdict = row.get("verdict")
        if verdict not in {"PASS", "ISSUE_FOUND", "INCONCLUSIVE"}:
            raise ValueError("Invalid Reviewer verdict")
        if verdict == "ISSUE_FOUND" and not row["evidence_accepted"]:
            verdict = "INCONCLUSIVE"
            counts["rejected_evidence"] += 1
        expected = row["expected_issue"]
        counts["positive" if expected else "clean"] += 1
        counts[verdict] += 1
        if verdict == "ISSUE_FOUND":
            counts["true_positive" if expected else "false_positive"] += 1
        elif verdict == "PASS":
            counts["false_negative" if expected else "true_negative"] += 1
        else:
            counts["abstained_positive" if expected else "abstained_clean"] += 1
        repos[row["repository"]] += 1
    tp, fp, positives, clean = (counts[key] for key in ("true_positive", "false_positive", "positive", "clean"))
    sufficient = len(records) >= minimum_samples and len(repos) >= minimum_repositories and positives > 0 and clean > 0
    return {
        "sample_size": len(records), "repositories": dict(sorted(repos.items())),
        "counts": dict(sorted(counts.items())), "sufficient_sample": sufficient,
        "precision": tp / (tp + fp) if tp + fp else None,
        "precision_95_ci": _wilson(tp, tp + fp),
        "recall_including_abstentions": tp / positives if positives else None,
        "recall_95_ci": _wilson(tp, positives),
        "false_positive_rate": fp / clean if clean else None,
        "coverage": (len(records) - counts["INCONCLUSIVE"]) / len(records),
        "thresholds_changed": False,
        "recommendation": "Review representative labels before tuning; this report does not establish deployment quality." if sufficient else "Collect more independent labels from representative repositories, including clean cases.",
    }
