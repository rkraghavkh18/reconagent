"""Live eval: run the real plugin in headless Claude Code on planted data, then score it.

Usage:
    uv run python evals/live_eval.py --out runs/seed7 --seed 7 --rows 2000
    uv run python evals/live_eval.py --out runs/items --family open_items --rows 300

What it measures, with no AI judge:
- defects found (recall and precision against the planted ground truth), category and
  real/cosmetic accuracy, share of mismatches explained;
- mapping: did the agent pair the columns the heuristic could not (e.g. ERDAT, created_on);
- process: findings submitted, verifier rejections, reviews recorded;
- safety: decisions recorded without a user (must be 0), direct edits blocked;
- cost, turns and wall-clock time, from Claude Code's own result event;
- with --family open_items: the first mock load with its customer profile. The profile's rules
  explain the agreed differences, so what is measured is whether the agent finds the rest, and
  whether the money bridge adds up with nothing left unexplained. Nobody sits at the run, so
  agree_to_profile.py says yes to that profile, and to nothing else.

It runs as you, on your Claude Code login, and spends real usage. --budget caps it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

from reconagent import engine
from reconagent.jobs import Job
from reconagent.score import score
from reconagent.synth import Truth, write_dataset, write_open_items

PLUGIN_DIR = Path(__file__).resolve().parents[1]
SERVER = "mcp__plugin_reconagent_reconagent"
PROMPT = """Use the reconagent recon skill to reconcile these two files.

Source: {source}
Target: {target}

I can't answer questions during this run. Choose the mapping yourself and say what you
assumed. Do the full investigation and the independent review. Leave the final accept or
reject decisions to me, then write the report."""
PROFILE = "\nCustomer profile: {profile}"
AGREE = [sys.executable, "-I", str(Path(__file__).with_name("agree_to_profile.py"))]
# Login and settings folder of the person running this, as opposed to the session it runs in.
KEEP = ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_")


def run_claude(
    claude: str, cwd: Path, prompt: str, model: str | None, budget: float, profile: Path | None
) -> Path:
    cmd = [
        claude,
        "-p",
        prompt,
        "--plugin-dir",
        str(PLUGIN_DIR),
        "--output-format",
        "stream-json",
        "--verbose",
        "--no-session-persistence",
        "--max-budget-usd",
        str(budget),
        "--allowedTools",
        SERVER,
        "Skill",
        "Agent",
        "Task",
        "ToolSearch",
        "Read",
    ]
    if model:
        cmd += ["--model", model]
    if profile:
        sha256 = hashlib.sha256(profile.read_bytes()).hexdigest()
        hook = {"hooks": [{"type": "command", "command": shlex.join([*AGREE, sha256])}]}
        cmd += ["--settings", json.dumps({"hooks": {"Elicitation": [hook]}})]
    # Started from inside Claude Code, the run must not pick up the settings of that session.
    env = {
        k: v
        for k, v in os.environ.items()
        if k.startswith(KEEP) or not k.startswith(("CLAUDE", "AI_AGENT"))
    }
    env["RECONAGENT_HOME"] = str(cwd / ".reconagent")
    out = cwd / "transcript.jsonl"
    with out.open("w", encoding="utf-8") as fh:
        subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=fh,
            stderr=subprocess.STDOUT,
            check=False,
        )
    return out


def read_transcript(path: Path) -> dict[str, Any]:
    tools: Counter[str] = Counter()
    rejected = 0
    blocked = 0
    results: list[dict[str, Any]] = []
    model = None
    for line in path.read_text("utf-8").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = event.get("type")
        content = (event.get("message") or {}).get("content") or []
        if kind == "assistant":
            for block in content:
                if block.get("type") == "tool_use":
                    tools[block["name"].replace(f"{SERVER}__", "")] += 1
        elif kind == "user":
            for block in content:
                if block.get("type") != "tool_result":
                    continue
                text = json.dumps(block.get("content"))
                if '\\"verified\\": false' in text or '"verified": false' in text:
                    rejected += 1
                if "Blocked by ReconAgent" in text:
                    blocked += 1
        elif kind == "result":
            results.append(event)
        elif kind == "system" and event.get("subtype") == "init":
            model = event.get("model")
    # A run that waits for its agents ends in several parts, each with its own turns and time. The
    # cost is the total so far.
    last = results[-1] if results else {}
    return {
        "model_used": model,
        "tool_calls": dict(tools.most_common()),
        "verifier_rejections": rejected,
        "guard_blocks": blocked,
        "cost_usd": last.get("total_cost_usd"),
        "turns": sum(r.get("num_turns") or 0 for r in results),
        "finished": last.get("subtype"),
        "final_message": str(last.get("result", ""))[-1500:],
    }


def evaluate(run_dir: Path, truth: Truth) -> dict[str, Any]:
    root = run_dir / ".reconagent"
    jobs = sorted((p for p in root.glob("*") if (p / "job.json").exists()), key=os.path.getmtime)
    if not jobs:
        return {"error": "no job was created"}
    job = Job(jobs[-1].name, root)
    meta = job.load()
    expected = {(p.source, p.target) for p in truth.mapping.compare}
    got = {(p.source, p.target) for p in meta.mapping.compare} if meta.mapping else set()
    keys_ok = bool(meta.mapping) and {(k.source, k.target) for k in meta.mapping.keys} == {
        (k.source, k.target) for k in truth.mapping.keys
    }
    result: dict[str, Any] = {
        "job_id": job.job_id,
        "mapping": {
            "key_correct": keys_ok,
            "pairs_found": len(expected & got),
            "pairs_expected": len(expected),
            "wrong_pairs": sorted(f"{s}->{t}" for s, t in got - expected),
        },
        "findings": len(meta.findings),
        "reviews": Counter(f.review.verdict for f in meta.findings if f.review),
        "decisions_recorded": sum(f.decision != "pending" for f in meta.findings),
        "report_written": (job.dir / "report.html").exists(),
    }
    if meta.diff is not None:
        scored = score(job, truth)
        result["score"] = scored.model_dump()
        # Found by the customer's rules, without any AI.
        agreed = {f.finding_id for f in meta.findings if f.origin == "agreed"}
        result["defects_found_by_profile"] = sum(
            d.found and d.finding_id in agreed for d in scored.defects
        )
        view = engine.findings(job.job_id, root)
        if view.bridge:
            result["money_bridge"] = [x.model_dump(mode="json") for x in view.bridge.lines]
        if meta.profile:
            result["agreement"] = view.agreement
            result["agreed_mismatches"] = view.coverage.agreed_mismatches
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--rows", type=int, default=2000)
    parser.add_argument(
        "--family", default="customers", choices=["customers", "orders", "open_items"]
    )
    parser.add_argument("--model", default=None)
    parser.add_argument("--budget", type=float, default=15.0)
    parser.add_argument("--claude", default=shutil.which("claude") or "claude")
    args = parser.parse_args()

    run_dir = Path(args.out).resolve()
    if run_dir.exists():
        shutil.rmtree(run_dir)
    run_dir.mkdir(parents=True)
    prompt = PROMPT
    if args.family == "open_items":
        write_open_items(run_dir / "data", args.rows, args.seed)
        first = run_dir / "data" / "load1"
        source, target, truth_path = (
            first / name for name in ("source.csv", "target.csv", "truth.json")
        )
        prompt = PROMPT.replace("{target}", "{target}" + PROFILE)
    else:
        source, target, truth_path = write_dataset(
            run_dir / "data", args.rows, args.seed, args.family
        )
    truth = Truth.model_validate_json(truth_path.read_text("utf-8"))
    # The agent may read files in its folder, so the answers are not there while it runs.
    answers = {path: path.read_text("utf-8") for path in (run_dir / "data").rglob("truth.json")}
    for path in answers:
        path.unlink()

    profile = run_dir / "data" / "profile.yaml"
    started = time.time()
    try:
        transcript = run_claude(
            args.claude,
            run_dir,
            prompt.format(source=source, target=target, profile=profile),
            args.model,
            args.budget,
            profile if args.family == "open_items" else None,
        )
    finally:
        for path, text in answers.items():
            path.write_text(text, "utf-8")
    summary = {
        "family": args.family,
        "seed": args.seed,
        "rows": args.rows,
        "model": args.model or "default",
        "wall_s": round(time.time() - started),
        **read_transcript(transcript),
        **evaluate(run_dir, truth),
    }
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=2, default=str), "utf-8")
    print(json.dumps(summary, indent=2, default=str))


if __name__ == "__main__":
    main()
