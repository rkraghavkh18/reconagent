# ReconAgent

Find out why two versions of a dataset don't match, with SQL proof for every answer.

When data moves from one system to another (an SAP migration, a warehouse move, a pipeline
rewrite), someone has to prove it arrived intact. Comparing the two sides is easy. Working
out **why** thousands of rows differ is where the days go. ReconAgent does that part.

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
separately (see Status).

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

The model never produces a number on its own. Every count in the report comes from a query.

## Evaluation

The demo data has problems planted on purpose, so every run can be scored exactly: which
planted problems were found, by which finding, with what recall and precision. No AI judge
is involved in these numbers. `evals/live_eval.py` runs the real plugin in headless Claude
Code with the instruction a user would give, then scores the job it produced.

On the current code (after both rounds of security fixes):

| Data | Problems found | Precision | Mismatches explained | Real vs cosmetic | Mapping | Cost |
|---|---|---|---|---|---|---|
| Customers, 2,000 rows | 9 / 9 | 100% | 100% | 8 / 8 | 8 / 8 pairs | $5.03 |
| Sales orders, 2,000 rows (unseen family) | 8 / 8 | 100% | 100% | 7 / 7 | 9 / 9 pairs, composite key | $3.81 |

Earlier versions scored the same on these datasets and on a second customers seed (9 of 9).
The orders family was written after the prompts, to check they were not tuned to one
dataset. Its first run found 7 of 8: a two-column swap was explained correctly but split into
two findings, one per column. That led to a deterministic cross-column hint and a new review
dimension (`whole_cause`); every run since has found 8 of 8. In every run the agent left the
final accept/reject decisions to the user, as instructed. All seven runs, with per-problem
recall and precision: [evals/live_results.json](evals/live_results.json).

`evals/cases/` also holds a `claude plugin eval` suite that compares Claude Code with and
without the plugin on the same task.

## Security

The model that drives the tools can be steered by the data it reads, so the server does not
trust it. Agent SQL is checked on DuckDB's parse tree and runs read-only with file access
off; inputs must sit inside the project folder; job files can only change through the
verifier; reports re-verify every finding before showing it; and decisions are confirmed by
the user directly when the client supports it. Two rounds of adversarial review (each
finding reproduced against the real code before it counted) found 25 issues and then 6
bypasses of the first fixes; each fix has a regression test. Details:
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
```

`run` is the deterministic part on its own: it suggests the column mapping and key, diffs
every row and prints the hints.

To give Claude Code the tools, start it from this folder with the plugin loaded:

```bash
claude --plugin-dir .
```

## Run the engine in Docker

The image holds the deterministic part only (`reconagent demo`, `run` and `score`): no AI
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
