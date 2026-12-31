# Architecture

## The idea in one line

SQL does the counting, the model does the reasoning, and a verifier checks the model.

## Pieces

```
Claude Code (the agent loop, runs on the user's own login, no API key)
  │  skill: the recon playbook       agents: investigator, reviewer       hook: guard
  │
  │  MCP over stdio (JSON-RPC)
  ▼
reconagent-mcp  (src/reconagent/server.py, 14 tools)
  │
  ▼
engine.py ── loader.py    load CSV/TSV/Parquet/JSON into DuckDB, every value as text
          ├─ mapping.py   suggest column pairs (name similarity + value overlap) and keys
          ├─ diff.py      build the mismatches table, compute hints
          ├─ sql.py       read-only sandbox for every query the agent writes
          ├─ money.py     money bridge: the exact effect of every mismatch on every total
          ├─ customer_profile.py  load a customer's profile, turn agreed rules into evidence
          ├─ verify.py    re-run evidence SQL, save verified findings, compute coverage
          ├─ review.py    QD rubric, review and decision rules
          ├─ report.py    report.html, report.md, checks.sql
          └─ compare.py   run every cause in every load: comparison.html, comparison.md

synth.py + score.py   demo data with planted problems, and set-based scoring
.reconagent/<job>/    job.duckdb (data, mismatches, effects) + job.json (mapping, findings, reviews)
```

## Agent workflow

```mermaid
sequenceDiagram
    actor U as You
    participant M as Main agent (recon skill)
    participant S as MCP server (DuckDB, no AI)
    participant I as Investigators (parallel)
    participant R as Reviewer (independent)
    U->>M: Reconcile source.csv against target.csv
    M->>S: start_recon
    S-->>M: suggested column pairs and keys
    M->>U: Confirm the mapping?
    U-->>M: Yes
    M->>S: set_mapping (or apply_profile, which the server confirms with you), run_diff
    S-->>M: mismatches, hints, cross-column hints
    par one per work item
        M->>I: job id, work item, hints
        I->>S: sample_mismatches, run_sql
        I->>S: submit_finding (evidence SQL)
        S-->>I: verified, or rejected with the reason
    end
    M->>R: finding ids only (no reasoning)
    R->>S: get_review_rubric, run_sql counter-checks
    R->>S: record_review
    M->>U: Findings table. Accept or reject?
    U-->>S: decision (prompted by the server when the client supports it)
    M->>S: write_report
    S-->>U: report.html, report.md, checks.sql
```

Who may do what is enforced by configuration, not by prompts:

| Actor | Can | Cannot |
|---|---|---|
| Investigator | read, query, `submit_finding` | review, decide, edit files |
| Reviewer | read, query, `record_review` | submit or change findings, decide |
| Main agent | run the workflow, relay decisions | edit job files (blocked by the guard hook) |
| Verifier (code) | accept or reject every finding | be argued with |

## Data flow

1. `start_recon` loads both files into `src` and `tgt` and suggests a mapping. Columns whose
   names and values both differ (ERDAT and created_on) are left for the agent and the user.
2. `set_mapping` stores what the user confirmed. `apply_profile` does the same from a customer's
   profile, after the server has shown the user its content.
3. `run_diff` builds `src_keyed`, `tgt_keyed`, `mismatches` and `amount_effects`, applies the
   profile's agreed rules, and returns counts, per-column hints and group hints.
4. The agent investigates with `sample_mismatches`, `profile_column` and `run_sql`.
5. `submit_finding` sends a cause with its evidence SQL. The verifier saves it only if:
   - the SQL is one SELECT that returns a `mismatch_id` column;
   - every id exists in `mismatches`, and none repeats;
   - the number of ids equals `claimed_count`.
6. A reviewer agent scores each finding against the QDs from `get_review_rubric` and saves the
   verdict with `record_review`.
7. The user accepts or rejects; `record_decision` stores it.
8. `write_report` writes the report and `checks.sql`. Checks are only written for real issues.
9. `compare_loads` runs the real causes of 2 to 5 jobs in all of them and writes the comparison.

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

## The money bridge

`run_diff` writes `amount_effects(amount_no, currency, mismatch_id, effect)`, which agent SQL
cannot read. Target total minus source total is exactly the sum of the effects:

| Record | Effect | Belongs to |
|---|---|---|
| Empty key | minus the source amount, or plus the target amount | `null_src:` or `null_tgt:` |
| Only in source, only in target | minus all source rows, plus all target rows | `missing:`, `extra:` |
| On both sides, duplicated on either | target rows minus source rows | `dup_tgt:`, else `dup_src:` |
| Once on each side, currency differs | the source amount leaves one currency and enters the other | `value:<key>:<currency column>` |
| Once on each side, amount differs | target minus source, in the target's currency | `value:<key>:<amount column>` |

- Amounts are `DECIMAL(38,6)`, never `DOUBLE`: plain numbers with a dot, at most 18 digits before
  it and 6 after, minus in front or behind. Anything else counts as 0 and is counted as blank or
  unreadable, for each side.
- A finding's net and gross are sums over its frozen ids. For the job, each mismatch counts once,
  in its highest class: real, then cosmetic, then agreed. `coverage()` uses the same order.
- Every time the bridge is shown, the totals are taken from the raw rows again and compared with
  the parts. If they differ, the call fails. No partial result is shown.
- Control totals per `totals_by` value are plain sums and are not attributed to causes. When an
  agreed `value_map` translates the source codes first, a note under the table lists the codes and
  who agreed.
- Next to the bridge the report names the currency columns each amount used, because a wrong
  choice would add different currencies under one label.

## Customer profiles

A profile holds a mapping, amounts and agreed rules of six fixed types. It holds no SQL. After
the diff, each rule becomes evidence from a template in `customer_profile.py` and goes through
`verify_and_save`, so it is verified, frozen and re-checked like any finding.

Agreed is a third class next to real and cosmetic, stored as `Finding.origin`. That field is not
on `FindingInput`, so the model cannot claim it. Rules are kept narrow: a tolerance never matches
blank or unreadable values, and excluded rows cover a key only when every one of its rows has an
excluded value. Records where an agreed change did not happen match on both sides and would never
show up as mismatches, so they are counted separately and shown as warnings. Dates must also
have the shape the user was shown, because `try_strptime` reads `31.12.24` as the year 24.

A rule the user rejects is remembered with the profile, so a new diff does not bring it back. Only
applying a profile again does.

## Load comparison

Each active real finding that passes the report's integrity check is run in every load. Two
findings are one cause when, in the load where the later one was found, their ids overlap by at
least 90% both ways.

| State in a load | When |
|---|---|
| open | the SQL returns rows |
| clear | no rows, and at least one affected record can be checked |
| unknown | no rows and nothing can be checked, or the SQL does not run there |

Affected records are those from the latest earlier load where the cause was open. A value can be
checked when its key appears once on each side, a missing record when it is still in the source, a
duplicate when it is on both sides, and an extra or empty key always, because disappearing is the
fix. The status in the latest load (fixed, still open, back, new, agreed, not testable) follows
from the states, and skips unknown loads. Only source columns that every load compared are used.

The SQL behind a cause was written by the model, so the comparison also looks at the mismatches
themselves. When a cause is clear but its records still differ in the same place, it says so. It
also warns when a source column was compared with different target columns, when the profile or
its rejected rules differ between loads, and when rows with an empty key cannot be followed.

## Security

The agent's SQL, the data's cell values, column names and file names are all untrusted: the
model that calls the tools can be steered by what it reads. An adversarial review (5 attack
lenses, every finding reproduced against the real code) found 25 issues; all were fixed with a
regression test each, then re-tested by a second review that also hunted for bypasses.

**Agent SQL.** Two policies, both checked on DuckDB's parse tree. A second review showed
that a deny-list of function names leaks (`current_query_id()`, `CURRENT_TIMESTAMP` written
as a keyword, macros such as `ago()`, `first()`), so functions are now allowed only from
DuckDB's own catalog, using the stability DuckDB records for each function.

| Layer | Applies to | What it stops |
|---|---|---|
| One statement, DuckDB must classify it as SELECT | every query | writes, DDL, `SET`, `ATTACH`, `INSTALL`, stacked statements |
| Only the job's five tables; CTE names may not shadow any table or view (tested by binding) | every query | system views (`pg_tables`, `information_schema`), other databases |
| No table functions, `SHOW` or macros (except a reviewed list of deterministic ones); functions must be catalog scalar, aggregate or window functions | every query | `read_csv`, `query()`, `duckdb_databases()`, `ago()`, `pg_sleep()` |
| Environment functions and their keyword forms refused | every query | `current_setting`, `current_query_id`, `getenv`, `CURRENT_USER` |
| Only `CONSISTENT` functions; no order-dependent aggregates, window functions, `LIMIT`/`OFFSET` or sampling; no control or invisible characters anywhere | evidence | answers that change between runs, evidence that detects which run it is in, text that a shell would split differently or that displays deceptively |
| Single-threaded, insertion-ordered, UTC execution; evidence fingerprinted twice at submit | evidence | anything order- or clock-sensitive the rules miss |
| Read-only connection, external access off and settings locked, extension autoload off | every query | any change to the job database, file and network access |
| 15 second timeout, row limit, value size cap | every query | runaway queries, flooding the model's context |

**Files and paths**

| Layer | What it stops |
|---|---|
| Inputs confined to the project folder, or folders in `RECONAGENT_DATA_DIRS` | the model loading SSH keys, `.env` files or anything else the user never named (MCP tools otherwise bypass Claude Code's own file permissions) |
| UNC and device paths refused before resolving | SMB requests that leak the Windows login hash |
| Glob characters in file names refused, size limit | DuckDB reading a different file or several; memory exhaustion |
| Job ids validated by regex | path traversal through the job id |
| Workspace writes its own `.gitignore` | committing full copies of the data |

**Verified results are frozen.** A third review showed that re-running evidence to count
coverage let one query's quirks (for example `COLLATE nocase`) change what other findings
appeared to explain, and let slow evidence block the user's decision prompt. Now:

| Layer | What it stops |
|---|---|
| At submit, the evidence is stored as DuckDB's canonical SQL, which must be a fixed point of the round trip and return the same ids | the stored or displayed query differing from what was verified (dollar quotes, comments, re-escaped names) |
| The verified ids are frozen in `job.duckdb` (table `evidence`) with a count and hash | coverage, overlaps, scores and the report depending on anything but what was verified |
| The report re-runs each query and requires stored fingerprint = frozen ids = fresh run | tampered evidence or ids counting towards the headline |
| `checks.sql` pins the verifying session (UTC, gregorian calendar, one thread, insertion order) | a check that passes on the user's machine only because of their time zone or thread count |
| A key that more than half the rows share is refused; the headline counts rows under duplicated keys | a degenerate key hiding almost every difference |

**Job state and decisions**

| Layer | What it stops |
|---|---|
| Guard hook (run with `python -I`) blocks edits to job files from Write, Edit, Bash and PowerShell | skipping the verifier by writing `job.json` directly; modules planted in the project replacing the guard |
| Report re-verifies every finding | a hand-edited `job.json` putting an unverified finding in front of the user |
| User decision wins over reviewer verdicts; decided findings cannot be re-reviewed or replaced | a later model action quietly undoing what the user decided |
| `record_decision` asks the user through MCP elicitation, or labels the decision "relayed by the assistant" | decisions that came from the model alone looking like the user's |
| Every question names the version of what it is about, and an answer counts only for that exact question | a finding, a profile or a set of findings changing between the question and the answer |
| `discard_findings=true` required to re-map or re-diff, and the findings are compared with what the user was asked about under the same lock as the discard | silently wiping findings and decisions, or one that another agent saved a moment ago |
| Repeating a confirmed decision as a relayed one changes nothing; the assistant's own note is never saved with a confirmed decision | the user's confirmation being downgraded first and overturned next; words put in the user's mouth |
| Per-job lock across threads and processes | lost findings from parallel subagents or two sessions |
| Output files are written as new files and moved into place | a link planted in a job folder sending a report over another file |

**Money, profiles and comparisons (v0.4)**

| Layer | What it stops |
|---|---|
| Effects are written by `run_diff` into a table agent SQL cannot read, and checked against the raw rows whenever they are shown | an amount that came from the model, or a bridge that quietly leaves something out |
| `apply_profile` shows text written by the server, with the file's SHA-256, and applies only what that text describes; if the file changed since, the user is asked again (older clients: the version that was shown is used) | a profile swapped while the prompt is open, or one that describes itself as something else |
| Hidden characters, unusual spaces and outer or repeated spaces are written as escapes in the confirmation | a rule or column that looks like another one |
| Rejected rules are stored with the profile, and only the user confirming the profile again, or `discard_findings=true`, drops them | a rejected rule coming back as agreed after the next diff, or after a new mapping |
| The agreement is labelled "confirmed by you", "relayed by the assistant" or "applied from the command line, not confirmed", and anything but the first is printed next to the agreed count | a profile the model wrote looking like the customer's agreement |
| Real beats cosmetic and cosmetic beats agreed; agreed findings cannot be replaced or reviewed, only rejected by the user | a broad rule hiding a problem someone found |
| Profile loading: confined path, 64 KB, `safe_load`, no YAML aliases or tags, limited nesting, no unknown fields, text values only; only `.yaml` and `.yml`, and errors give a line number, not the line | files outside the project, expansion attacks, `0100` or `NO` changing meaning, a password file read back through an error |
| Currency and group labels are capped at 200 characters; column names in sentences are quoted | one huge cell flooding the model's context; a column name posing as a sentence of the report |
| Comparison: a cause is clear only when affected records could be checked; "fixed" also says how many of them still differ | "fixed" because records vanished, or because the evidence only fitted its own load |
| Several jobs are always locked in the same order | two comparisons blocking each other |

**Output files**

| Layer | What it stops |
|---|---|
| Titles cannot contain control, format or separator characters; one-line rendering everywhere | a newline ending a SQL comment in `checks.sql` and adding a statement |
| `checks.sql` holds the query as DuckDB regenerates it from the parse tree (no comments, one line), re-checked to return the same rows | a multi-line string that a sqlite-style shell would split into extra statements or dot-commands |
| `checks.sql` starts with external access off and settings locked | `COPY`, `ATTACH` or file reads if anything slips into the file |
| Rejected findings listed with who rejected them; uncompared columns named in the headline | findings or gaps disappearing without a trace |
| HTML escaped, Markdown escaped, code fences longer than any backtick run | script or Markdown injection from column names and model text |
| Terminal output shows control characters in names as escapes, also in errors | a column name moving the cursor and rewriting the mismatch count |

**Supply chain:** `uv run --frozen --no-dev` (no silent re-locking); the package builds with
uv's bundled `uv_build` backend, so nothing is downloaded and run from PyPI at install time
(verified with `UV_OFFLINE=1`); `mcp` pinned to 2.x; CI token read-only; GitHub Actions
pinned to commit SHAs; Docker base images pinned by digest.

**Inputs:** besides confinement to the project folder, hidden files and hidden folders inside
it (`.env`, `.claude`, `.git`, `.mcp.json`) are never loaded; row counts (checked from
Parquet metadata before loading) and value lengths are capped; composite keys escape `|`
and `\` so records from the two files cannot collide; a column called `_key` in any case is
refused, because the diff uses that name; JSON values are read as written, never typed from a
sample, so a late decimal is not rounded and date-like text is not rewritten;
an error about a file that cannot be loaded gives the reason, never the line; discarding findings asks the user when
the client supports it and always keeps a backup.

**Threat model boundary.** ReconAgent protects against a model that is steered by the data
it reads, acting through the plugin's own tools. It cannot protect against an agent that may
run arbitrary shell commands as you: such an agent can do anything you can, including
calling ReconAgent's Python functions directly or editing files outside the guard's view. The
guard hook is a guardrail against casual or accidental edits, not a sandbox. When the data
is untrusted, keep Claude Code's default permission prompts for Bash and PowerShell rather
than allowing them freely.

**Known limits:**
- An agreed rule is only as narrow as the customer made it. The server describes every rule in full
  and counts what it covered, but cannot know whether the customer really agreed.
- Letters that look alike in different alphabets (a Latin and a Cyrillic "a") are not marked in
  the confirmation text. The list of columns that are not compared can give such a pair away.
- JSON and Parquet files can store amounts as binary floating point. Digits past about the 15th
  are then lost in the file itself. The bridge says when an amount column was stored that way.
- A comparison trusts the order the jobs are listed in. It warns when they were not created in
  that order.
- A single very large value can still use a lot of memory before the timeout fires (DuckDB
  cannot interrupt every operation). Running agent SQL in a child process with an OS memory
  cap would close this.
- When the client cannot ask the user directly, a decision is only as trustworthy as the
  assistant relaying it. The report labels such decisions, a relayed decision cannot
  overturn one the user confirmed, and every decision is kept in a history.
- Claude Code shows only the first three lines of a question. For a profile they give the number of
  rules, their names and types, how many columns are not compared, and the file. Read that file
  before you agree.
- Headless Claude Code (`claude -p`) cancels every question, so a decision or a profile cannot be
  saved there unless you set up an `Elicitation` hook that answers. Its answers count as yours.
- The guard hook fails open if `uv` is missing or the hook cannot run. The report's
  re-verification is the backstop for findings; it cannot protect review or decision labels.
- uv versions outside 0.13.x download the `uv_build` backend once from PyPI.

## Decisions

| Decision | Why | Alternatives considered |
|---|---|---|
| Run inside Claude Code (plugin + MCP), no API key | Zero running cost, uses the agent loop users already have | Own loop on the Messages API (needs a key); Managed Agents (hosted, needs a key) |
| DuckDB, all values as text | SQL is auditable evidence; text keeps format differences visible; handles GBs on a laptop | pandas (memory-bound, type guessing hides differences) |
| Deterministic hints before AI | Cheap facts cut model work and make results reproducible | Let the model discover everything (slower, less reliable) |
| Verifier re-runs evidence SQL | The model cannot invent counts | Trust the model's numbers |
| Pass/fail QDs for the reviewer | Binary judgements are more consistent than 1 to 10 scores | Likert scores |
| No vector database or RAG | The data is tables; SQL is the retrieval | Embeddings, useful later for fuzzy key matching |
| Exact DECIMAL effects per mismatch, stored at diff time | The bridge adds up to the cent and each cause's share is a plain sum | DOUBLE totals with a tolerance (hides small errors) |
| Fixed rule types in profiles | A customer can read them, and none can hide more than it says | SQL or expressions in the profile |
| "Not testable" as its own status | Absence of a mismatch is not proof of a fix | Compare counts between loads |
| Planted-defect demo data | Exact ground truth, so evals need no AI judge for the core metrics | Hand-labelled real data |
