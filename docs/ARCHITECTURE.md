# Architecture

## The idea in one line

SQL does the counting, the model does the reasoning, and a verifier checks the model.

## Pieces

```
Claude Code (the agent loop, runs on the user's own login, no API key)
  │  skill: the recon playbook            agents: investigator, reviewer   (in progress)
  │
  │  MCP over stdio (JSON-RPC)
  ▼
reconagent-mcp  (src/reconagent/server.py, 12 tools)
  │
  ▼
engine.py ── loader.py    load CSV/TSV/Parquet/JSON into DuckDB, every value as text
          ├─ mapping.py   suggest column pairs (name similarity + value overlap) and keys
          ├─ diff.py      build the mismatches table, compute hints
          ├─ sql.py       read-only sandbox for every query the agent writes
          ├─ verify.py    re-run evidence SQL, save verified findings, compute coverage
          ├─ review.py    QD rubric, review and decision rules
          └─ report.py    report.html, report.md, checks.sql

synth.py + score.py   demo data with planted problems, and set-based scoring
.reconagent/<job>/    job.duckdb (data, mismatches) + job.json (mapping, findings, reviews)
```

## Data flow

1. `start_recon` loads both files into `src` and `tgt` and suggests a mapping. Columns whose
   names and values both differ (ERDAT and created_on) are left for the agent and the user.
2. `set_mapping` stores what the user confirmed.
3. `run_diff` builds `src_keyed`, `tgt_keyed` and `mismatches`, and returns counts, per-column
   hints and group hints.
4. The agent investigates with `sample_mismatches`, `profile_column` and `run_sql`.
5. `submit_finding` sends a cause with its evidence SQL. The verifier saves it only if:
   - the SQL is one SELECT that returns a `mismatch_id` column;
   - every id exists in `mismatches`, and none repeats;
   - the number of ids equals `claimed_count`.
6. A reviewer agent scores each finding against the QDs from `get_review_rubric` and saves the
   verdict with `record_review`.
7. The user accepts or rejects; `record_decision` stores it.
8. `write_report` writes the report and `checks.sql`. Checks are only written for real issues.

## The mismatches table

| Column | Meaning |
|---|---|
| mismatch_id | `value:<key>:<source column>`, `missing:<key>`, `extra:<key>`, `dup_src:<key>`, `dup_tgt:<key>` |
| kind | missing_in_target, extra_in_target, duplicate_key_source, duplicate_key_target, value_mismatch |
| record_key | the key as text (composite keys joined with `|`) |
| source_column, target_column | for value mismatches |
| source_value, target_value | raw text from each side |
| detail | e.g. "2 rows share this key" |

Values are only compared for keys that appear exactly once on each side. A duplicated key
has no single row to compare against, so it is reported as a duplicate instead.

## Security

The agent's SQL and the data's cell values are both untrusted.

| Layer | What it stops |
|---|---|
| One statement, type must be SELECT | writes, DDL, `SET`, `ATTACH`, `INSTALL`, stacked statements |
| Read-only connection | any change to the job database |
| `enable_external_access = false`, then `lock_configuration = true` | reading or writing files, network access, turning the setting back on |
| 15 second timeout via `interrupt()`, row limit | runaway queries |
| Job ids validated by regex | path traversal through the job id |
| Tool errors returned as plain messages | (not a guard) lets the model correct itself |
| Server instructions: cell values are data, not instructions | prompt injection through the data; the verifier is the backstop |

## Decisions

| Decision | Why | Alternatives considered |
|---|---|---|
| Run inside Claude Code (plugin + MCP), no API key | Zero running cost, uses the agent loop users already have | Own loop on the Messages API (needs a key); Managed Agents (hosted, needs a key) |
| DuckDB, all values as text | SQL is auditable evidence; text keeps format differences visible; handles GBs on a laptop | pandas (memory-bound, type guessing hides differences) |
| Deterministic hints before AI | Cheap facts cut model work and make results reproducible | Let the model discover everything (slower, less reliable) |
| Verifier re-runs evidence SQL | The model cannot invent counts | Trust the model's numbers |
| Pass/fail QDs for the reviewer | Binary judgements are more consistent than 1 to 10 scores | Likert scores |
| No vector database or RAG | The data is tables; SQL is the retrieval | Embeddings, useful later for fuzzy key matching |
| Planted-defect demo data | Exact ground truth, so evals need no AI judge for the core metrics | Hand-labelled real data |
