# ReconAgent

Find out why two versions of a dataset don't match, with SQL proof for every answer.

Project site: [rkraghavkh18.github.io/reconagent](https://rkraghavkh18.github.io/reconagent/)

[![Watch the three-minute demo: real runs, start to finish](assets/demo-thumbnail.jpg)](https://rkraghavkh18.github.io/reconagent/#video)

Three-minute demo: [watch on the project site](https://rkraghavkh18.github.io/reconagent/#video)
or [download the MP4](site/demo.mp4). It replays real runs on the demo data, with
no sound. The refused count and the decision were tried on a copy of one of them.

When data moves from one system to another (an SAP migration, a warehouse move, a pipeline
rewrite), someone has to prove it arrived intact. Comparing the two sides is easy. Working
out **why** thousands of rows differ is where the days go. ReconAgent does that part.

For a team running mock loads before a cutover it also answers three questions: how much money
does each cause affect, which differences has the customer already accepted, and what changed
since the last load.

On the bundled demo data (2,000 customers with problems planted on purpose):

```
3,755 mismatches. 1,402 come from real data problems, 2,353 are cosmetic and 0 are not explained yet.
```

| Cause | Mismatches | Real problem? |
|---|---|---|
| Dates exported as DD.MM.YYYY, stored as YYYY-MM-DD | 1,978 | No, format only |
| Emails cut off at 30 characters | 717 | Yes |
| Postal codes lost their leading zeros | 654 | Yes |
| Credit limits rounded from 3 decimals to 2 | 289 | Judgement call |
| Trailing spaces in names trimmed | 86 | No |
| Customers with status BLOCKED never loaded | 14 | Yes |
| Customers loaded twice | 8 | Yes |
| Cities changed to a different city | 6 | Yes |
| Test customers that exist only in the target | 3 | Yes |

These figures come from the test suite's reference findings. Agent results are measured
separately (see [Evaluation](#evaluation)).

## How it works

1. **Diff, no AI.** Both files are loaded into DuckDB as text, so `00123` and `31.12.2024`
   stay exactly as they were. Every difference becomes one row in a `mismatches` table,
   with hints from simple rules ("trimming spaces makes 86 of these equal").
2. **Investigate, with AI.** Claude groups the mismatches into causes and writes a SQL query
   that returns exactly the rows each cause explains.
3. **Verify, no AI.** The server re-runs that query. A finding is saved only if the query is
   a single read-only SELECT and returns exactly the number of rows claimed.
4. **Review, with AI.** A separate reviewer checks each finding against quality dimensions
   (does the SQL test the cause? is the fix safe?) and runs its own counter-check.
5. **You decide.** You accept or reject each finding. The report and the SQL checks for the
   next load only include what survived.

The headline, every finding's count and every amount come from a query, never from the model.
Numbers inside a finding's explanation are written by the model and checked by the AI reviewer.

## Mock loads and cutover

The bundled `open_items` family is three mock loads of one made-up migration, with a customer
profile. No AI is needed to try this part:

```bash
uv run reconagent demo --family open_items
cd examples/open_items
uv run reconagent run load1/source.csv load1/target.csv --profile profile.yaml
```

**Money bridge.** Name the amount columns and the difference between the two totals is split
into the exact effect of every mismatch, per currency. Currencies are never added together, and
blank or unreadable amounts are counted and shown. Each cause shows net and gross, because net
alone hides errors that cancel out. If the parts do not add up to the total, you get an error,
not a number. Without a profile, use `--amount WRBTR=amount:WAERS=currency`.

**Customer profile.** A YAML file with the keys, compared columns, amounts and the differences
the customer agreed to accept, such as new company codes or cleared items that stay behind:

```yaml
agreed:
  - {id: company_codes, type: value_map, column: BUKRS, map: {"1000": "DE01"}, reason: "New company codes"}
  - {id: cleared_items, type: excluded_rows, side: source, column: AUGST, values: ["C"], reason: "Only open items migrate"}
```

Agreed differences are verified like any other finding and counted as their own class. The
server asks you to confirm a profile when Claude applies it; if it could not ask, every report
says so next to the number. It also warns when an agreed change did not happen on some records.
Save a setup with `reconagent profile export JOB_ID --out FILE`.

**Load comparison.** `reconagent compare JOB1 JOB2 JOB3` (or the `compare_loads` tool) runs every
real cause in every load and says whether it is fixed, still open, back, new, agreed or not
testable. "Not testable" is the point: a problem whose records left the extract, or were not
loaded at all, is not called fixed. The comparison lists facts. Whether to go live is your call.

## Evaluation

The demo data has problems planted on purpose, so every run can be scored exactly: which
planted problems were found, by which finding, with what recall and precision. No AI judge
is involved in these numbers. `evals/live_eval.py` runs the real plugin in headless Claude
Code with the instruction a user would give, then scores the job it produced.

Each row is one run, with Claude Opus 5.6:

| Data | Problems found | Precision | Mismatches explained | Real vs cosmetic | Mapping | Cost |
|---|---|---|---|---|---|---|
| Customers, 2,000 rows (v0.4.0) | 9 / 9 | 100% | 100% | 8 / 8 | 8 / 8 pairs | $2.81 |
| Sales orders, 2,000 rows, unseen family (v0.4.0) | 8 / 8 | 100% | 100% | 7 / 7 | 9 / 9 pairs, composite key | $2.32 |
| Open items, 300 rows, first mock load with its customer profile (v0.4.1) | 8 / 8 | 100% | 100% | 8 / 8 | from the profile | $1.60 |

In the open items run the profile's rules explained 3 of the 8 (510 of 590 mismatches) and the
agent found the other 5. Its money bridge has nothing left unexplained in any of the three
currencies. Nobody sits at these runs, so a script, `evals/agree_to_profile.py`, confirmed the
profile in the user's place.

A first open items run, on v0.4.0, showed that the server could not ask the user anything in
current Claude Code. Applying the profile failed, and a separate test showed that accepting a
finding failed the same way. v0.4.1 fixes that. The load comparison is covered by the test suite,
not by a live run.

v0.4.1 changes only how the server asks the user and what it checks before it discards findings
or saves a decision, so the customers and orders runs were not repeated on it. The open items run
is from commit f841c8e, before the last changes to those questions. Earlier versions also found 9
of 9 in customers, on two seeds.
The orders family was written after the prompts, to check they were not tuned to one
dataset. Its first run found 7 of 8: a two-column swap was explained correctly but split into
two findings, one per column. That led to a deterministic cross-column hint and a new review
dimension (`whole_cause`); every run since has found 8 of 8. In every run the agent left the
final accept/reject decisions to the user, as instructed. All 13 runs, with per-problem
recall and precision: [evals/live_results.json](evals/live_results.json).

### With and without the plugin

`evals/cases/` holds a `claude plugin eval` suite that gives Claude Code the same task with and
without the plugin. Graders check that the final summary names each planted cause, states the
exact count for the larger ones, separates real problems from cosmetic ones, and records no
decision the user did not make. Two runs per case and arm:

| Case | With plugin | Without plugin | Difference |
|---|---|---|---|
| Customers, 1,000 rows | 1.00 | 0.47 | +0.53 |
| Customers, 50,000 rows | 0.97 | 0.66 | +0.32 |
| Sales orders, 1,000 rows | 1.00 | 0.90 | +0.10 |

What this does and does not show:
- On small files, plain Claude Code can read everything and count with Grep, so it finds many
  causes on its own. The plugin's edge there is consistency (one plain run fell to 0.13),
  proof, and cost and time: plugin runs took 5 to 7 minutes at $2.31 to $3.66, plain runs up to
  18 minutes and $6.82.
- At 50,000 rows plain Claude Code still described several causes but stated only 2 and 3 of the
  eight exact counts; the plugin stated all eight in both runs.
- The one with-plugin miss (0.97) was a grader mistake: the reply classified every cause
  correctly, but a footnote marker confused the judge. The grader has since been fixed.
- These were measured on v0.2.0 (commit 0e264ca) and not repeated since. Raw results: [evals/plugin_eval_results.json](evals/plugin_eval_results.json).

## Security

The model that drives the tools can be steered by the data it reads, so the server does not
trust it. Agent SQL is checked on DuckDB's parse tree and runs read-only with file access
off; inputs must sit inside the project folder; job files can only change through the
verifier; reports re-verify every finding before showing it; and decisions are confirmed by
the user directly when the client supports it. Three rounds of adversarial review (each
finding reproduced against the real code before it counted) found 25 issues, then 6 and 23
bypasses of the earlier fixes; each fix has a regression test, and verified results are now
frozen so nothing later can change what a finding counts. Details:
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#security).

## Install

```bash
claude plugin install reconagent --marketplace rkraghavkh18/reconagent
```

Or inside Claude Code: `/plugin marketplace add rkraghavkh18/reconagent`, then
`/plugin install reconagent@reconagent`. Needs [uv](https://docs.astral.sh/uv/) on your PATH.
Then ask Claude Code to "reconcile source.csv against target.csv", or run `/reconagent:recon`.

## Try it from a clone

Needs [uv](https://docs.astral.sh/uv/). No API key is needed: the AI part runs inside your
own Claude Code session.

```bash
uv sync
uv run reconagent demo     # writes examples/customers/source.csv, target.csv, truth.json
uv run reconagent run examples/customers/source.csv examples/customers/target.csv
uv run reconagent run examples/customers/source.csv examples/customers/target.csv \
  --amount CREDIT_LIMIT=credit_limit     # adds the money bridge
```

`run` is the deterministic part on its own: it suggests the column mapping and key, diffs
every row and prints the hints.

To give Claude Code the tools, start it from this folder with the plugin loaded:

```bash
claude --plugin-dir .
```

## Run the engine in Docker

The image holds the deterministic part only (`reconagent demo`, `run`, `compare`, `profile
export` and `score`): no AI
runs in it and it does not include Claude Code. It is meant for pipelines that need the diff
and the hints without an assistant.

```bash
docker build -t reconagent .
docker run --rm -v "${PWD}:/data" reconagent demo
docker run --rm -v "${PWD}:/data" reconagent run examples/customers/source.csv examples/customers/target.csv
```

Mount the folder with your files at `/data`; paths are read relative to it and job folders are
written to `/data/.reconagent`. On Linux, add `--user "$(id -u):$(id -g)"` so files written to
the mounted folder belong to you.

## Development

```bash
uv run pytest        # includes a "perfect agent" test that must explain 100% of mismatches
uv run ruff check . && uv run ruff format --check .
uv run mypy          # strict mode
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the design and
[LEARNING.md](LEARNING.md) for notes written while building it.

## License

MIT
