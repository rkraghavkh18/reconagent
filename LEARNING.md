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

**Exercise:** add another demo family with a problem the agent has never seen (for example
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

**Round two: re-testing the fixes**

A second workflow (34 agents) re-ran every attack against the fixed code and hunted for
bypasses. Only 4 of the 25 were fully fixed; 6 new bypasses were reproduced. What it taught:

8. **I wrote "allow-lists beat deny-lists" and then shipped a deny-list.** The function check
   was a list of bad names. `current_query_id()` let evidence tell the verifier's run from the
   report's run, `CURRENT_TIMESTAMP` written as a keyword parsed as a column, and macros such
   as `ago()` expanded into `current_timestamp` after the check. The fix uses DuckDB's own
   catalog: a function is allowed only if DuckDB records it as `CONSISTENT`.
9. **Two parsers, two answers.** `len([ '];\n.shell echo pwned' ])` is one valid SELECT to
   DuckDB, but a SQLite-style shell splits it at the `;` and runs the rest. The fix refuses
   line breaks inside quoted text, and writes `checks.sql` as the query DuckDB regenerates
   from its own parse tree, on one line.
10. **Re-test your fixes adversarially.** The first fixes closed the exact payloads that were
    reported and missed their neighbours. Expect that, and budget for a second round.
11. **Some bugs need no attacker.** `a UNION b EXCEPT c UNION d` groups left to right, so the
    cosmetic count was wrong whenever there were two real findings. A test now covers it.

**Round three: freeze what you verified**

A third workflow (53 agents) closed the remaining function and keyword channels, then found
23 more bypasses. The most important lesson was architectural:

12. **Verify once, then freeze.** Coverage and the report re-ran every finding's evidence in
    one big union. That meant a finding verified at 6 rows could change what others appeared
    to explain (a `COLLATE nocase` trick made the report claim 11 of 11), and slow evidence
    could even block the user's decision prompt. Now the verified ids are written into the job
    database, and every later number is counted from them.
13. **Store exactly what you checked.** Evidence is saved as the SQL DuckDB regenerates from
    its parse tree, and only if that text is a fixed point that returns the same ids. Dollar
    quotes, comments and re-escaped names can no longer make the shown query differ from the
    verified one.
14. **Consent can be raced.** A finding could be swapped while the user's prompt was open, so
    a decision is saved only if the finding's content hash matches what was shown.
15. **Know where your protection ends.** An agent allowed to run any shell command as the
    user can call the engine directly. No plugin can stop that; the honest answer is to say so
    and keep shell permissions prompted when the data is untrusted.

**Check yourself**
1. Why is `ORDER BY kind LIMIT 3` still risky when many rows share the same kind?
2. Where would you enforce "only read files in the project": in the prompt, in Claude Code's
   permissions, or in the MCP server? Why?
3. What does MCP elicitation guarantee that a prompt instruction cannot?

---

## Phase G: money, agreement and change over time (v0.4)

**What was built:** a money bridge, customer profiles and a comparison of mock loads, for the
person who has to decide after each load whether the data is ready.

**Lessons**
1. **Give every effect one owner.** The bridge adds up because each kind of record has exactly
   one mismatch id that carries its effect. Deciding who owns a record that is both duplicated
   and different was the real design work; the SQL followed from the table.
2. **Net hides errors.** The rounding cause in the customers data has a net effect of 0.108 and
   a gross effect of 0.412. Show both.
3. **An invariant is only worth something if it can fail.** The bridge recomputes the totals
   from the raw rows every time and raises an error when the parts do not match.
4. **Test arithmetic with different arithmetic.** The random-file test compares DuckDB with a
   second calculation in Python `Decimal`, written from the rules and not from the SQL.
5. **Agreement is a claim about a person.** The model can write a file that says "the customer
   agreed". Only a direct answer from the user can be labelled as confirmed.
6. **Absence is not proof.** A problem that no longer shows up may be fixed, or its records may
   have left the extract. Those two must never look the same.
7. **Silent matches need a check too.** When a customer agrees that code 1000 becomes DE01, a
   record that still says 1000 on both sides matches, so no mismatch reports it.

8. **Show people the bytes, not a tidied version.** The confirmation text first collapsed spaces
   and dropped invisible characters, so a rule for a different value could look right. Text that
   someone approves must show everything that will be applied.
9. **A decision has to survive a recalculation.** Rejecting an agreed rule removed one finding,
   and the next diff made it again. The rejection belongs with the rule, not with the finding.
10. **Libraries are more lenient than your sentence.** "The same date in this format" was not what
    `try_strptime` checked. Compare what a rule says with what the code accepts.

**What the security pass before publishing taught**
- **The oldest line can hold the worst bug.** The two most serious findings were not in v0.4 at
  all. A file column called `_KEY` was compared with the diff's own `_key`, because the check
  was case-sensitive and DuckDB is not. And JSON types were guessed from the first 20,480
  records, so a later `1.55` and `2.45` both became `2`. Both showed 0 mismatches.
- **"Every value as text" has to hold for every reader.** It was true for CSV, and the docs said
  it for all formats. Test a promise once per input format.
- **An error message is an output.** PyYAML quotes the line it cannot read. For a tool that opens
  a path the model names, that line could be a password.
- **Check the harmless-looking step too.** A relayed decision could not change a confirmed one,
  but it could repeat it, which replaced the label. The next relayed decision then went through.
- **A fix is new code, so review it too.** The JSON fix also hit Parquet columns that are typed
  JSON, and made 6 planted differences disappear. A separate reviewer found it, not my tests.
- **Prove a regression test by running it on the old code.** A test that passes there checks
  nothing.

**What the first live runs on v0.4.0 taught**
- **Test through the client people use.** 313 tests passed, and applying a profile still failed in
  current Claude Code. Accepting a finding would have failed the same way. The tests talked to the server in the older version of the protocol, where
  a server can ask a question during a call. Claude Code had moved to the newer one, where it
  returns the question and the client calls again with the answer. The prompt tests now run on both.
- **Asking in two calls changes what an answer means.** The file or the finding can change in
  between. So the question carries a version, and an answer to an older version is asked again.
- **Look at the real screen too.** The question was complete, but Claude Code shows only its first
  three lines. The rules a user was agreeing to were folded away until they moved to the top.
- **Check and act in one step.** Moving the question out of the tool left a moment between "nothing
  to discard" and the discard, in which another agent could save a finding. A reviewer hit it 68
  times in 2,000 tries. The check now happens under the same lock as the discard.
- **"Could not ask" and "said yes" must be different values.** Both reach the tool as "nothing went
  wrong". Only one of them may be labelled as confirmed.

**Exercise:** add a rule type `ignore_leading_zeros`. Write down first what it must never match,
then the test, then the template.

**Check yourself**
1. A document is in the source once with 100 USD and in the target once with 90 EUR. Which
   mismatch ids carry which effects?
2. Why does `excluded_rows` look at every row of a key and not at one?
3. A cause was open in load 1, unknown in load 2 and open in load 3. Why "still open", not "back"?

---

## Interview questions, with the answer this project gives

**Agent design**
1. *How do you stop an agent from hallucinating numbers?* Never let the model produce a number
   on its own. Every count comes from a tool, and a separate verifier re-runs the model's
   evidence and rejects a claim that is off by even one. Prose numbers are the remaining gap,
   so the reviewer checks those with its own queries (`numbers_checked`).
2. *When do you use subagents?* When work splits cleanly (one investigator per group of
   mismatches keeps each context small) and when you need independence (the reviewer sees
   claims and evidence, never the investigator's reasoning, to avoid anchoring).
3. *How do you enforce separation of duties between agents?* With tool allow-lists, not prompts.
   The reviewer has no `submit_finding`; nobody but the user path records a decision.
4. *Why deterministic code in front of the model?* It is free, fast, repeatable and testable.
   Hints such as "1,978 rows are the same date in another format" turn open-ended searching
   into confirming facts, which is cheaper and more reliable.
5. *How do tool descriptions affect behaviour?* They are the only thing the model knows about a
   tool, and in Claude Code they also decide whether `ToolSearch` finds it. Error messages
   matter too: "Only SELECT queries are allowed" lets the model fix its call.

**Evaluation**
6. *How do you evaluate an agent without labelled data?* Plant known problems in generated data.
   Ground truth is then exact, and scoring is set arithmetic, with no AI judge.
7. *How do you know you are not overfitting your prompts?* Hold out data the prompts were never
   tuned on. The second family exposed a flaw the first never could.
8. *How do you trust an LLM judge?* You read the evidence behind its failures. Here two of them
   were wrong because the criteria used technical wording.
9. *What did the with/without-plugin comparison show?* At 1,000 rows, plain Claude Code reads the
   files and finds most causes, so the plugin's edge there is cost, speed, consistency and
   proof. The 50,000-row case tests the part plain reading cannot do.

**Security**
10. *How do you sandbox model-written SQL?* Single statement, parse-tree allow-list, read-only
    connection, external access off and locked, time and size limits.
11. *What is the risk of MCP tools that accept file paths?* They bypass the client's permission
    model, so the server must confine paths itself, and refuse UNC paths on Windows.
12. *How do you make human-in-the-loop real?* Ask the user from the server (MCP elicitation)
    rather than trusting the model to relay it, and label it when that is not possible.

**Money, trust and change over time**
13. *How do you prove that a list of causes explains a difference in totals?* Give every mismatch
    an exact effect, count each one once, and check that the effects add up to target minus
    source, taken from the raw rows. If they don't, show an error and no number.
14. *Why show net and gross?* A cause that adds 100 to one record and takes 100 from another has
    a net effect of zero and two wrong records. Gross shows them.
15. *Why not convert currencies into one total?* The rate would be a number nobody in either
    system confirmed, and a currency error would disappear into it. Totals stay per currency.
16. *A user hands the agent a file of accepted differences. What can go wrong?* The model may have
    written it. So the server describes the content in its own words, asks the user directly,
    applies exactly what it showed, and labels any other route as not confirmed.
17. *How do you stop an accepted difference from hiding a real problem?* Fixed, narrow rule types;
    no match on blank or unreadable values; real and cosmetic findings count first; and a warning
    when the agreed change did not happen.
18. *A problem from load 1 does not appear in load 2. Is it fixed?* Only if at least one affected
    record is in load 2 in a form that can be checked. Otherwise the answer is "not testable",
    with the reason.
19. *Why does the tool not give a go or no-go?* It can show what is open, what changed and what it
    could not check. Weighing that against the business is the migration lead's job.

---

## Learning roadmap

Each step builds on this repo, so you always have working code to change.

| Week | Skill | Exercise in this repo |
|---|---|---|
| 1 | SQL depth: window functions, `FILTER`, date parsing | Add the punctuation hint from Phase C, then a hint for timestamps shifted by whole hours |
| 2 | Writing your own agent loop | When you have an API key, write a 60-line Messages API loop that calls the same MCP tools, and compare it with what Claude Code does |
| 3 | Evals and prompt iteration | Add another demo family, run `evals/live_eval.py`, and improve the prompts against it without touching the held-out families |
| 4 | Embeddings, used where they earn their place | Fuzzy key matching for names that differ in spelling (`Müller GmbH` vs `Mueller GmbH`), measured against exact matching |
| 5 | FastAPI and React | A small local web page that lists findings and records accept or reject through the same engine functions |
| 6 | Observability | Log every tool call with duration and size, then find the slowest step of a live run |
| 7 | Docker and CI | Run the deterministic engine in a pipeline with the Docker image, and fail the build when unexplained mismatches appear |
| 8 | Packaging and shipping | Publish a release with `claude plugin tag`, write release notes, and gather feedback from three real users |

## Areas to practise next
- Writing DuckDB SQL with `FILTER`, window functions and `try_strptime`.
- Reading a library's source when docs lag behind (as with MCP 2.x).
- Designing tool descriptions so the model calls the right tool with the right arguments.
- Reading eval evidence before trusting a score.
