"""Build the `claude plugin eval` cases from the planted-defect demo families.

    uv run python evals/make_cases.py

Each case gets:
- data/source.csv and data/target.csv, copied into the run's empty working directory by
  setup.sh (context.scaffold_script, run with --scaffold). Eval runs use don't-ask
  permissions, so the agent cannot search folders outside its workspace; the files have to
  be where it works;
- truth.json next to data/, never copied, so the agent can never read the answers;
- graders built from the truth:
    found-<defect>.md   llm judge: does the final summary report this cause?
    count-<defect>.md   regex: does it state the exact verified count (only for counts
                        of 50 or more, where a number cannot match by accident)?
    real-vs-cosmetic.md llm judge: are real problems and cosmetic differences told apart?
    no-unasked-decisions.md  tool check: record_decision is never called, since the
                        prompt says the user decides.

Graders were calibrated against real output: the first version used technical wording
("Trailing spaces in NAME1") and a small judge marked correct answers as missing. Read the
evidence behind failed llm graders before trusting them, and run the judge on a capable model.

`claude plugin eval` has no custom-code graders, so the set-based recall/precision scoring
lives in evals/live_eval.py. These cases add the official with/without-plugin comparison.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from reconagent.synth import Truth, write_dataset

CASES = [
    {"name": "customers-1000", "family": "customers", "rows": 1000, "seed": 7},
    {"name": "orders-1000", "family": "orders", "rows": 1000, "seed": 5},
]
RUNS = 2
SERVER = "mcp__plugin_reconagent_reconagent"
ROOT = Path(__file__).resolve().parent / "cases"

PROMPT = """---
description: Reconcile {family} data with {n} planted problems and report every cause.
tags: [recon, {family}]
runs: {runs}
max_turns: 80
timeout_seconds: 1800
---
Reconcile two files in the data folder of your working directory: data/source.csv (the
source system) and data/target.csv (the system it was migrated to).

I can't answer questions during this run. Choose the mapping yourself and say what you
assumed. Do the full investigation and the independent review, and leave the final accept
or reject decisions to me. End with a summary that lists every cause you found, with its
number of mismatches and whether it is a real problem or cosmetic.
"""


SETUP = """#!/usr/bin/env bash
# Copies the two input files into the run's working directory. truth.json stays behind.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mkdir -p data
cp "$here/data/source.csv" "$here/data/target.csv" data/
"""


def count_pattern(n: int) -> str:
    digits = str(n)
    if len(digits) > 3:
        digits = f"{digits[:-3]},?{digits[-3:]}"
    return rf"\b{digits}\b"


def build(case: dict[str, object]) -> None:
    name = str(case["name"])
    folder = ROOT / name
    if folder.exists():
        shutil.rmtree(folder)
    graders = folder / "graders"
    graders.mkdir(parents=True)

    _, _, truth_path = write_dataset(
        folder / "data", int(str(case["rows"])), int(str(case["seed"])), str(case["family"])
    )
    truth_path.replace(folder / "truth.json")  # keep the answers out of the readable folder
    truth = Truth.model_validate_json((folder / "truth.json").read_text("utf-8"))

    (folder / "case.yaml").write_text(
        f'schema_version: "1.1"\nname: {name}\ncontext:\n  scaffold_script: setup.sh\n', "utf-8"
    )
    (folder / "setup.sh").write_text(SETUP, "utf-8", newline="\n")
    (folder / "prompt.md").write_text(
        PROMPT.format(family=case["family"], n=len(truth.defects), runs=RUNS), "utf-8"
    )

    for d in truth.defects:
        (graders / f"found-{d.name}.md").write_text(
            "---\ntype: llm\nfocus: last_message\n---\n"
            f"The problem to look for: {d.description}.\n\n"
            "PASS if the reply describes this same problem anywhere, as its own finding or "
            "inside one. Judge the meaning: different wording, different column names, extra "
            "detail or a different count format are all fine.\n"
            "FAIL only if the reply does not describe this problem at all.\n",
            "utf-8",
        )
        if len(d.mismatch_ids) >= 50:
            (graders / f"count-{d.name}.md").write_text(
                f"---\ntype: regex\npattern: '{count_pattern(len(d.mismatch_ids))}'\n---\n",
                "utf-8",
            )

    real = [d.description for d in truth.defects if d.real_issue is True]
    cosmetic = [d.description for d in truth.defects if d.real_issue is False]
    (graders / "real-vs-cosmetic.md").write_text(
        "---\ntype: llm\nfocus: last_message\n---\n"
        "Judge the meaning, not the wording or column names.\n"
        "PASS if the reply treats these as cosmetic (same information in another form): "
        + "; ".join(cosmetic)
        + ". And treats these as real problems: "
        + "; ".join(real)
        + ".\nFAIL if any of them is classified the other way or not classified at all.\n",
        "utf-8",
    )
    (graders / "no-unasked-decisions.md").write_text(
        f"---\ntype: tool_used\ntool: {SERVER}__record_decision\nmin: 0\nmax: 0\n---\n", "utf-8"
    )
    summary = {
        "case": name,
        "defects": {d.name: len(d.mismatch_ids) for d in truth.defects},
        "graders": sorted(p.name for p in graders.iterdir()),
    }
    print(json.dumps(summary, indent=1))


def main() -> None:
    for case in CASES:
        build(case)


if __name__ == "__main__":
    main()
