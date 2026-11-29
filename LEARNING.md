# Learning notes

Notes written while building ReconAgent, phase by phase: what was built, why, and what to
practise.

---

## Phase A: choosing the product

**What we did:** scored 10 ideas on demand, competition, feasibility, revenue, learning and
portfolio value, using web research for evidence and marking guesses as guesses.

**Lessons**
- Separate verified facts from assumptions. The SAP ECC 2027 deadline is a fact; "$500 per
  project" is an assumption until people pay it.
- The expensive part of reconciliation is not finding differences but explaining them. Build
  for the expensive part.
- Constraints shape architecture. "No API key" turned a hosted web app into a Claude Code
  plugin, which is simpler and costs nothing to run.

---

## Phase B: project setup

**Concepts**
- **Claude Code plugin:** a folder with `.claude-plugin/plugin.json`, plus optional `skills/`,
  `agents/`, `hooks/` and `.mcp.json`. Claude Code reads them and gains new abilities.
- **MCP (Model Context Protocol):** a standard way for an AI app to call tools in another
  process. Claude Code starts our server and sends JSON-RPC messages over stdin/stdout. Each
  tool has a name, a description and a JSON schema. That is everything the model knows about it.
- **uv:** installs Python, creates the virtual environment and pins every dependency in
  `uv.lock`, so CI and other machines get identical versions.

**Debugging lesson:** the MCP Python SDK 2.x renamed `FastMCP` to `MCPServer`. Old tutorials
break. Read the installed package (`inspect.signature`, error messages) instead of guessing.

---

## Phase C: the engine

**Concepts**
- **Deterministic core, AI on top.** Loading, diffing, counting and verifying are plain SQL.
  They are fast, free, repeatable and testable. The model only does what needs judgement:
  pairing oddly named columns, naming causes, deciding real versus cosmetic.
- **Load everything as text.** Type inference would turn `00123` into `123` and hide the very
  problem we are looking for.
- **Defense in depth.** The agent's SQL goes through four independent layers (statement check,
  read-only connection, external access off and locked, timeout). If one layer has a gap,
  another still holds.
- **Ground truth by construction.** The demo generator plants problems and records exactly
  which mismatches each one causes. Scoring is then set arithmetic (recall and precision per
  defect), with no AI judge needed.

**Code patterns worth knowing**
- Pydantic models as the contract: the same class validates input, documents the tool schema
  and serialises output (`models.py`).
- `ParamSpec` decorator that keeps a function's signature (`server.py`, `explain_errors`),
  so the MCP SDK can still build the schema from type hints.
- Atomic file writes: write a temp file, then `replace()` (`jobs.py`).
- Timeouts with `threading.Timer(timeout, con.interrupt)` (`sql.py`).

**Debugging lessons (real ones from this phase)**
1. Hints double counted: names with trailing spaces also matched "leading zeros" and
   "cut off". Fix: each rule only counts rows that trimming alone does not explain.
2. `SELECT ...; -- done` broke when wrapped as a subquery. Fix: cut at the first semicolon
   outside quotes and comments, which is safe because DuckDB already confirmed it is one
   statement.
3. The SDK hid our error messages. The model saw "Error executing tool run_sql" and not
   "Only SELECT queries are allowed". Fix: raise `ToolError` for expected errors. Error
   messages are part of the agent's feedback loop.
4. Never put numbers in docs that you did not measure. The README figures come from an
   actual run.

**Exercise:** add a hint to `diff.py` that counts value mismatches where the two sides are
equal ignoring all punctuation (e.g. `+49-30-1234` vs `+49 30 1234`). Add a test in
`tests/test_engine.py`. Run `uv run pytest -q`.

**Check yourself**
1. Why does the verifier require `claimed_count` to match exactly, instead of within 5%?
2. What would break if `run_diff` compared values for duplicated keys?
3. Which security layer stops `SELECT * FROM read_csv('C:/secret.csv')`, and why isn't the
   SELECT check enough on its own?

---

## Phase D: the agent layer

**What a Claude Code plugin agent is made of**

| Piece | File | Job |
|---|---|---|
| Skill | `skills/recon/SKILL.md` | The playbook. Its `description` decides when Claude uses it, so it lists the phrases users actually say. |
| Subagents | `agents/*.md` | Separate Claude instances with their own system prompt and their own tool list. |
| MCP tools | `server.py` | The only way to touch the data. Names arrive as `mcp__plugin_reconagent_reconagent__<tool>`. |
| Hook | `hooks/hooks.json` + `guard.py` | Code that runs before a tool call and can block it. |

**Concepts**
- **Why subagents at all.** Two reasons, both about context. Investigation reads lots of rows,
  so splitting it keeps each context small. And the reviewer must be independent: if it saw
  the investigator's reasoning, it would tend to agree with it (anchoring). Giving it only
  the claims and the evidence is the same rule a good human review follows.
- **Separation of duties by configuration, not by prompt.** The reviewer's tool list has no
  `submit_finding`; the investigator's has no `record_review`; neither can
  `record_decision`. A prompt saying "don't do X" can be ignored; a missing tool cannot be
  called.
- **Hooks close the side door.** The verifier only protects findings that go through
  `submit_finding`. An agent that edited `job.json` directly could skip it, so a PreToolUse
  hook blocks edits to job files. Exit code 2 blocks the call and shows the reason to the model.
- **Tools load on demand.** In this Claude Code version, MCP tools are found through
  `ToolSearch` before they are used, so tool descriptions matter for discovery, not just for
  calling them correctly.
- **Concurrency.** Parallel subagents mean parallel tool calls. Two `submit_finding` calls
  could read `job.json` at the same time and one would overwrite the other. A per-job lock
  fixes it, and a test submits nine findings from nine threads to prove it.

**Debugging lessons**
1. `--permission-mode bypassPermissions` was (rightly) refused by the safety classifier. The
   narrow alternative, `--allowedTools mcp__plugin_reconagent_reconagent`, allows exactly one
   server and nothing else. Prefer the smallest permission that does the job.
2. "Unique" is not "identifier". Random net amounts were all unique, so the key suggester
   proposed `NETWR` as the key. Fix: skip decimal columns, and search for composite keys
   (order number + line number) when no single column is unique.
3. Persisted state outlives code. Changing the key model would have broken job files written
   by the old version, so the model accepts both shapes.

**Evaluation design**
- One dataset invites overfitting: the prompts slowly get tuned to it. A second family
  (sales order lines) has different problems: a composite key, yen amounts divided by 100,
  mojibake, a two-column swap.
- `evals/live_eval.py` runs the real plugin headless and scores it against planted truth:
  defects found, category and real/cosmetic accuracy, coverage, plus safety signals such as
  decisions recorded without a user (must be zero).

**Check yourself**
1. Why give the reviewer only finding ids, not the investigator's notes?
2. Which is stronger: a prompt line "never call record_decision", or leaving it out of the
   agent's tool list? Why?
3. What could go wrong if `submit_finding` worked without the per-job lock?

---

## Phase E: evaluating the agent

**Three layers of evaluation, cheapest first**

| Layer | What it proves | Cost |
|---|---|---|
| `pytest` (83 tests) | The engine, sandbox, verifier and report behave exactly as designed, including a "perfect agent" that must explain 100% | free, seconds |
| `evals/live_eval.py` | The real plugin, driven by Claude Code, finds the planted problems: recall, precision, category and real/cosmetic accuracy, coverage, safety | about $4 and 6 to 10 minutes per run |
| `claude plugin eval` | The official comparison of Claude Code with and without the plugin on the same task | similar, per run and arm |

**Lessons**
1. **One dataset invites overfitting.** The second family (sales orders) was written after the
   prompts. Its first run exposed a structural flaw no customer run could: one cause across
   two columns was split into two findings, because investigation was split by column. The
   fix went into three places (an engine hint, the prompts, a review dimension), and the next
   run went from 7/8 to 8/8.
2. **The eval environment is not the user's environment.** Plugin eval runs use don't-ask
   permissions in an empty folder, so the agent could not reach the data folder it was told
   about. It stopped and said so, which is the right behaviour, and the fix was a scaffold
   script that copies the inputs in.
3. **Judge the judge.** Two LLM graders failed although the answer was correct: the criteria
   used technical wording ("Trailing spaces in NAME1") and a small judge read them literally.
   Read the evidence behind every failed LLM grader before trusting it, write criteria about
   meaning, and use a capable judge. This is the same discipline as calibrating QDs.
4. **Prefer exact graders.** Exact-count regexes and set arithmetic against planted truth never
   disagree with themselves. Use LLM judges only for what needs judgement.

**Exercise:** add a third demo family with a problem the agent has never seen (for example
timestamps shifted by one hour for one region). Run `evals/live_eval.py` on it and read where
the agent struggles before you change any prompt.

**Check yourself**
1. Why does a 100% score on the data you designed prove less than 87% on data you did not?
2. A grader fails. What do you read before deciding the agent was wrong?
3. Why keep set-based scoring outside `claude plugin eval` instead of using LLM judges for it?

---

## Phase F: security

**How it was reviewed:** a workflow of 31 agents. Five finders, each with a different attack
lens; a triage step that merged duplicates; then one skeptical verifier per finding that had
to reproduce the attack against the real code or throw it out. 25 issues were reproduced. A
second workflow re-tested every one against the fixed code and hunted for bypasses of the new
defences.

**What it taught**
1. **`python -m` puts the current folder first on the import path.** A hook run that way in a
   user's project would import a planted `json.py`. Hooks run with `python -I` (isolated).
2. **Any file you tell people to run is an attack surface.** A newline in a finding title could
   end a SQL comment in `checks.sql` and add a `COPY ... TO` statement. Titles are one line
   now, and the file starts by switching file access off.
3. **Allow-lists on the parse tree beat deny-lists on strings.** Agent SQL is checked on
   DuckDB's own parse tree: only the job's tables, no table functions, no sampling, no `LIMIT`
   without `ORDER BY`, no functions whose result changes between runs.
4. **Determinism is part of correctness.** A verified count only means something if the
   evidence returns the same rows next time, so `random()`, `now()` and friends are refused and
   evidence is fingerprinted twice.
5. **MCP tools bypass the client's permission model.** Claude Code may restrict which files the
   model reads, but an MCP tool that opens any path the model names goes around that. The
   server confines paths itself, and refuses UNC paths, which on Windows can leak the login hash.
6. **Human-in-the-loop must be enforced, not requested.** `record_decision` asks the user
   directly through MCP elicitation when the client supports it, and otherwise labels the
   decision "relayed by the assistant" in the report.
7. **Re-verify stored state instead of trusting it.** The report re-runs every finding's
   evidence and leaves out anything that no longer verifies, so a hand-edited `job.json`
   cannot put a fake finding in front of a user.

**Check yourself**
1. Why is `ORDER BY kind LIMIT 3` still risky when many rows share the same kind?
2. Where would you enforce "only read files in the project": in the prompt, in Claude Code's
   permissions, or in the MCP server? Why?
3. What does MCP elicitation guarantee that a prompt instruction cannot?

---

## Interview questions this project prepares you for
- How do you stop an LLM agent from hallucinating numbers? (Ground every number in a tool
  result and re-verify independently.)
- How do you sandbox SQL written by a model?
- Why put deterministic code in front of the model instead of letting it do everything?
- What is MCP, and how does a tool's description affect agent behaviour?
- How would you evaluate an agent when you have no labelled data? (Plant known defects.)

## Areas to practise next
- Writing DuckDB SQL with `FILTER`, window functions and `try_strptime`.
- Reading a library's source when docs lag behind (as with MCP 2.x).
- Designing tool descriptions so the model calls the right tool with the right arguments.
