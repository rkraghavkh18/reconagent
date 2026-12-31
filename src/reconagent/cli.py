"""Command line: make demo data, run a deterministic diff, and score a job."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import engine
from .compare import causes_table, loads_table
from .customer_profile import results_text
from .jobs import Job
from .models import APPLIED_FROM_CLI, AmountPair, Bridge, ColumnPair, MappingSuggestion
from .money import Table, bridge_table, control_notes, control_table, unparsed_text
from .score import score
from .sql import one_line, reveal
from .synth import OPEN_ITEM_ROWS, Truth, write_dataset, write_open_items


def _demo(args: argparse.Namespace) -> None:
    if args.family == "open_items":
        out = Path(args.out or "examples/open_items")
        paths = write_open_items(out, args.rows or OPEN_ITEM_ROWS, args.seed)
        print(f"Wrote {', '.join(str(p) for p in paths)}")
        return
    out = Path(args.out or "examples/customers")
    source, target, truth = write_dataset(out, args.rows or 2000, args.seed, args.family)
    print(f"Wrote {source}, {target} and {truth}")


def _pair(text: str) -> ColumnPair:
    source, sep, target = text.partition("=")
    if not (sep and source and target):
        raise SystemExit(f"Expected SOURCE_COL=TARGET_COL, got {text!r}.")
    return ColumnPair(source=source, target=target)


def _amount(text: str, source: list[str], target: list[str]) -> AmountPair:
    """SRC=TGT[:CURSRC=CURTGT]. Column names may contain a colon themselves, so every reading
    is tried against the real columns."""
    splits: list[tuple[str, str | None]] = [(text, None)]
    splits += [(text[:i], text[i + 1 :]) for i, ch in enumerate(text) if ch == ":"]
    fits = []
    for pair, currency in splits:
        parts = [p.partition("=") for p in ([pair] if currency is None else [pair, currency])]
        if all(s in source and t in target for s, _, t in parts):
            fits.append((pair, currency))
    if len(fits) > 1:
        raise SystemExit(f"{text!r} can be read in more than one way. Use --profile instead.")
    if fits:
        pair, currency = fits[0]
    else:
        pair, colon, rest = text.partition(":")
        currency = rest if colon else None
    p = _pair(pair)
    return AmountPair(
        source=p.source,
        target=p.target,
        currency=None if currency is None else _pair(currency),
    )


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
        for note in control_notes(b):
            print(f"  {one_line(note)}")


def _run(args: argparse.Namespace) -> None:
    if args.profile and (args.key or args.amount):
        raise SystemExit("--profile already sets the key and the amounts. Leave out the others.")
    loaded = engine.load_profile(args.profile) if args.profile else None
    summary = engine.start(args.source, args.target, args.name)
    if loaded:
        applied = engine.apply_profile(summary.job_id, loaded, APPLIED_FROM_CLI)
        print(applied.text)
        print(f"Agreement: {applied.label}")
        keys = [ColumnPair(source=k.source, target=k.target) for k in loaded.profile.keys]
    elif args.key:
        keys = [_pair(k) for k in args.key]
    elif summary.suggestion.key_candidates:
        keys = summary.suggestion.key_candidates[0].columns
    else:
        raise SystemExit("No key found. Pass one with --key SOURCE_COL=TARGET_COL.")
    if not loaded:
        amounts = [
            _amount(a, summary.source.columns, summary.target.columns) for a in args.amount or []
        ]
        compare = _compare_with(summary.suggestion, keys, amounts) if amounts else None
        engine.set_mapping(summary.job_id, keys, compare, amounts=amounts)
    diff = engine.diff(summary.job_id)
    # Before anything is printed: if the bridge does not add up, no partial result is shown.
    view = engine.findings(summary.job_id)
    print(f"Job: {summary.job_id}")
    print(f"Key: {', '.join(f'{reveal(k.source)}={reveal(k.target)}' for k in keys)}")
    print(f"Unmatched source columns: {summary.suggestion.unmatched_source}")
    print(f"Unmatched target columns: {summary.suggestion.unmatched_target}")
    print(f"Mismatches: {diff.total_mismatches:,}")
    for kind, n in diff.by_kind.items():
        if n:
            print(f"  {kind}: {n:,}")
    for col in diff.columns:
        names = f"{reveal(col.source_column)} -> {reveal(col.target_column)}"
        print(f"  {names}: {col.mismatches:,} {col.hints}")
    if loaded:
        cov = view.coverage
        print(
            f"Agreed ({view.agreement}): {cov.agreed_mismatches:,} mismatches. "
            f"Not explained yet: {cov.unexplained:,}"
        )
        for line in results_text(view.agreed_rules):
            print(f"  {line}")
    if view.bridge:
        print_bridge(view.bridge)


def _export(args: argparse.Namespace) -> None:
    out = Path(args.out)
    try:
        engine.export_profile(args.job_id, out)
    except FileExistsError as exc:
        raise SystemExit(f"{out} already exists. Choose another name.") from exc
    print(f"Wrote {out}")


def _compare(args: argparse.Namespace) -> None:
    result = engine.compare_loads(args.job_ids)
    print_table(loads_table(result))
    for warning in result.warnings:
        print(f"NOTE: {one_line(warning)}")
    print("Causes:")
    print_table(causes_table(result))
    for i, load in enumerate(result.loads, start=1):
        if load.bridge:
            print(f"Load {i}:")
            print_bridge(load.bridge)
    print(f"Wrote {result.html} and {result.markdown}")


def _score(args: argparse.Namespace) -> None:
    truth = Truth.model_validate_json(Path(args.truth).read_text("utf-8"))
    result = score(Job(args.job_id), truth)
    print(json.dumps(result.model_dump(), indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(prog="reconagent")
    sub = parser.add_subparsers(required=True)

    demo = sub.add_parser("demo", help="Write a demo source/target pair with planted problems")
    demo.add_argument(
        "--out", help="Default: examples/customers, or examples/open_items for that family"
    )
    demo.add_argument("--rows", type=int, help="Default: 2000, or 300 per load for open_items")
    demo.add_argument("--seed", type=int, default=7)
    demo.add_argument(
        "--family", default="customers", choices=["customers", "orders", "open_items"]
    )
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
    run.add_argument("--profile", metavar="FILE", help="Customer profile (YAML) to apply")
    run.add_argument("--name", default="recon")
    run.set_defaults(func=_run)

    profile = sub.add_parser("profile", help="Customer profiles")
    actions = profile.add_subparsers(required=True)
    ex = actions.add_parser("export", help="Write a job's mapping and agreed rules as a profile")
    ex.add_argument("job_id")
    ex.add_argument("--out", required=True, metavar="FILE")
    ex.set_defaults(func=_export)

    cmp = sub.add_parser("compare", help="Compare 2 to 5 loads: fixed, open, back or new")
    cmp.add_argument("job_ids", nargs="+", metavar="JOB", help="Job ids, oldest load first")
    cmp.set_defaults(func=_compare)

    sc = sub.add_parser("score", help="Score a job's findings against a truth.json")
    sc.add_argument("job_id")
    sc.add_argument("truth")
    sc.set_defaults(func=_score)

    args = parser.parse_args()
    try:
        args.func(args)
    except (ValueError, OSError) as exc:
        # The text can hold names from a file. "from None": a traceback would print them raw.
        raise SystemExit(one_line(exc)) from None


if __name__ == "__main__":
    main()
