#!/usr/bin/env python3
"""Collect evidence, prepare disjoint datasets, or evaluate labeled predictions."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from training.dataset import load_review_examples
from training.quality import evaluate_predictions, split_corpus


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    reproduce = sub.add_parser("reproduce", help="Execute explicit local before/after cases in Docker")
    reproduce.add_argument("manifest", type=Path)
    reproduce.add_argument("output", type=Path)
    split = sub.add_parser("split", help="Export repository-disjoint train/evaluation/retrieval files")
    split.add_argument("dataset", type=Path)
    split.add_argument("output_directory", type=Path)
    split.add_argument("--holdout-fraction", type=float, default=0.2)
    evaluate = sub.add_parser("evaluate", help="Report quality from independently labeled replay/traffic JSONL")
    evaluate.add_argument("predictions", type=Path)
    evaluate.add_argument("--minimum-samples", type=int, default=100)
    evaluate.add_argument("--minimum-repositories", type=int, default=5)
    args = parser.parse_args()
    try:
        if args.command == "reproduce":
            from training.reproduce import reproduce_manifest
            report = reproduce_manifest(args.manifest, args.output)
        elif args.command == "split":
            report = split_corpus(load_review_examples(args.dataset), args.output_directory,
                                  holdout_fraction=args.holdout_fraction)
        else:
            records = [json.loads(line) for line in args.predictions.read_text(encoding="utf-8").splitlines() if line.strip()]
            report = evaluate_predictions(records, minimum_samples=args.minimum_samples,
                                          minimum_repositories=args.minimum_repositories)
        print(json.dumps(report, indent=2, sort_keys=True))
        return 2 if report.get("rejected") else 0
    except (ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
