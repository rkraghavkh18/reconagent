"""Command line: make demo data, run a deterministic diff, and score a job."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import engine
from .jobs import Job
from .models import AmountPair, Bridge, ColumnPair, MappingSuggestion
from .money import Table, bridge_table, control_table, left_out_text, unparsed_text
from .report import one_line
from .score import score
from .synth import Truth, write_dataset


def _demo(args: argparse.Namespace) -> None:
    source, target, truth = write_dataset(Path(args.out), args.rows, args.seed, args.family)
    print(f"Wrote {source}, {target} and {truth}")


def _pair(text: str) -> ColumnPair:
    source, sep, target = text.partition("=")
    if not (sep and source and target):
        raise SystemExit(f"Expected SOURCE_COL=TARGET_COL, got {text!r}.")
    return ColumnPair(source=source, target=target)


def _amount(text: str) -> AmountPair:
    pair, sep, currency = text.partition(":")
    p = _pair(pair)
    return AmountPair(source=p.source, target=p.target, currency=_pair(currency) if sep else None)


def _compare_with(
    suggestion: MappingSuggestion, keys: list[ColumnPair], amounts: list[AmountPair]
) -> list[ColumnPair]:
    """The suggested pairs plus the amount and currency pairs the user named, which replace a
    suggestion for the same source column."""
    key_pairs = {(k.source, k.target) for k in keys}
    pairs = {p.source: p.target for p in suggestion.pairs if (p.source, p.target) not in key_pairs}
    for a in amounts:
        for p in [a, *([a.currency] if a.currency else [])]:
            if (p.source, p.target) not in key_pairs:
                pairs[p.source] = p.target
    return [ColumnPair(source=s, target=t) for s, t in pairs.items()]


def print_table(table: Table) -> None:
    header, rows = table
    text = [[one_line(c) for c in row] for row in [header, *rows]]
    widths = [max(len(row[i]) for row in text) for i in range(len(header))]
    for row in text:
        print("  " + "  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)).rstrip())


def print_bridge(b: Bridge) -> None:
    print("Money bridge (target minus source):")
    print_table(bridge_table(b))
    for u in b.unparsed:
        print(f"  {one_line(unparsed_text(u))}")
    if b.totals_by:
        print("Control totals:")
        print_table(control_table(b))
        if left_out_text(b):
            print(f"  {left_out_text(b)}")


def _run(args: argparse.Namespace) -> None:
    summary = engine.start(args.source, args.target, args.name)
    if args.key:
        keys = [_pair(k) for k in args.key]
    elif summary.suggestion.key_candidates:
        keys = summary.suggestion.key_candidates[0].columns
    else:
        raise SystemExit("No key found. Pass one with --key SOURCE_COL=TARGET_COL.")
    amounts = [_amount(a) for a in args.amount or []]
    compare = _compare_with(summary.suggestion, keys, amounts) if amounts else None
    engine.set_mapping(summary.job_id, keys, compare, amounts=amounts)
    diff = engine.diff(summary.job_id)
    # Before anything is printed: if the bridge does not add up, no partial result is shown.
    money = engine.money_bridge(summary.job_id) if amounts else None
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
    if money:
        print_bridge(money)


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
    run.add_argument(
        "--amount",
        action="append",
        metavar="SRC=TGT[:CURSRC=CURTGT]",
        help="Amount columns to total, with their currency columns if any, repeatable",
    )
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
