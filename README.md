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

## Status

| Part | State |
|---|---|
| Diff engine, hints, verifier, coverage, report | Done, tested |
| MCP server (12 tools) | Done, tested over stdio |
| Demo data with planted problems, and a scorer | Done |
| Claude Code skill, investigator and reviewer agents | In progress |
| Evals with `claude plugin eval` | Planned |

## Try it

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
