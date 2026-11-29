"""Command line: make demo data, run a deterministic diff, and score a job."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import engine
from .jobs import Job
from .models import ColumnPair
from .score import score
from .synth import Truth, write_dataset


def _demo(args: argparse.Namespace) -> None:
    source, target, truth = write_dataset(Path(args.out), args.rows, args.seed, args.family)
    print(f"Wrote {source}, {target} and {truth}")


def _run(args: argparse.Namespace) -> None:
    summary = engine.start(args.source, args.target, args.name)
    if args.key:
        keys = [ColumnPair(source=s, target=t) for s, t in (k.split("=", 1) for k in args.key)]
    elif summary.suggestion.key_candidates:
        keys = summary.suggestion.key_candidates[0].columns
    else:
        raise SystemExit("No key found. Pass one with --key SOURCE_COL=TARGET_COL.")
    engine.set_mapping(summary.job_id, keys)
    diff = engine.diff(summary.job_id)
    print(f"Job: {summary.job_id}")
    print(f"Key: {', '.join(f'{k.source}={k.target}' for k in keys)}")
    print(f"Unmatched source columns: {summary.suggestion.unmatched_source}")
    print(f"Unmatched target columns: {summary.suggestion.unmatched_target}")
    print(f"Mismatches: {diff.total_mismatches:,}")
    for kind, n in diff.by_kind.items():
        if n:
            print(f"  {kind}: {n:,}")
    for col in diff.columns:
        print(f"  {col.source_column} -> {col.target_column}: {col.mismatches:,} {col.hints}")


def _score(args: argparse.Namespace) -> None:
    truth = Truth.model_validate_json(Path(args.truth).read_text("utf-8"))
    result = score(Job(args.job_id), truth)
    print(json.dumps(result.model_dump(), indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(prog="reconagent")
    sub = parser.add_subparsers(required=True)

    demo = sub.add_parser("demo", help="Write a demo source/target pair with planted problems")
    demo.add_argument("--out", default="examples/customers")
    demo.add_argument("--rows", type=int, default=2000)
    demo.add_argument("--seed", type=int, default=7)
    demo.add_argument("--family", default="customers", choices=["customers", "orders"])
    demo.set_defaults(func=_demo)

    run = sub.add_parser("run", help="Load two files and run the diff, no AI involved")
    run.add_argument("source")
    run.add_argument("target")
    run.add_argument("--key", action="append", help="SOURCE_COL=TARGET_COL, repeatable")
    run.add_argument("--name", default="recon")
    run.set_defaults(func=_run)

    sc = sub.add_parser("score", help="Score a job's findings against a truth.json")
    sc.add_argument("job_id")
    sc.add_argument("truth")
    sc.set_defaults(func=_score)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
