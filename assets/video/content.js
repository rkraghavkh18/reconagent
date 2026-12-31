// Everything the video shows. Numbers and quotes are copied from real runs, some shortened:
//   customers    v0.4.0, evals/live_eval.py --family customers --seed 7 --rows 2000
//   open items   v0.4.1, evals/live_eval.py --family open_items --seed 7 --rows 300 (load 1)
//   comparison   v0.4.1, reconagent compare on the three loads in examples/open_items
//   scores       evals/live_results.json
const $ = (id) => document.getElementById(id);

// One customer, before and after
const before = [["KUNNR", "0000101088"], ["NAME1", "Ivory Electronics SA"], ["ORT01, LAND1", "Dresden, DE"], ["PSTLZ", "01067"],
  ["CREDIT_LIMIT", "13842.105"], ["ERDAT", "23.09.2012"], ["SMTP_ADDR", "accounts.payable@ivoryelectronics.com"]];
const after = [["customer_id", "0000101088"], ["customer_name", "Ivory Electronics SA"], ["city, country", "Dresden, DE"], ["postal_code", "1067", 2.8],
  ["credit_limit", "13842.11", 3.4], ["created_on", "2012-09-23", 4], ["email", "accounts.payable@ivoryelectron", 4.6]];
const side = (title, rows) => `<div><div class="head">${title}</div>${rows.map(([k, v, at]) =>
  `<div class="row">${at ? `<i data-at="${at}"></i>` : ""}<span class="k mono">${k}</span><span class="v mono">${v}</span></div>`).join("")}</div>`;
$("pair").innerHTML = side("SAP export · source.csv", before) + side("Warehouse · target.csv", after);

// The diff
const bars = [["ERDAT → created_on", 1978, "same date, other format"], ["SMTP_ADDR → email", 717, "cut off at 30 characters"],
  ["PSTLZ → postal_code", 654, "same without leading zeros"], ["CREDIT_LIMIT → credit_limit", 289, "numbers within 0.005"],
  ["NAME1 → customer_name", 86, "same after trimming spaces"], ["missing in target", 14, "all 14 have STATUS = BLOCKED"],
  ["key twice in target", 8, "8 customer ids appear twice", 1], ["ORT01 → city", 6, "no rule explains these", 1], ["extra in target", 3, "all 3 in Berlin, DE"]];
$("bars").innerHTML = bars.map(([name, n, hint, dim], i) => {
  const at = (1.2 + i * 0.22).toFixed(2);
  return `<span class="mono" data-at="${at}">${name}</span><span data-at="${at}"><span class="track"><u data-width="${(100 * n) / 1978}" data-from="${at}"></u></span></span>
    <span class="n" data-at="${at}">${num0(n)}</span><span class="${dim ? "dim" : "ok"}" style="font-size:27px" data-at="${(3.8 + i * 0.22).toFixed(2)}">${hint}</span>`;
}).join("");
function num0(n) { return n.toLocaleString("en-US"); }

// Customer profile
$("yaml").innerHTML = `<span class="kw">agreed</span>:
  - <span class="kw">id</span>: dates
    <span class="kw">type</span>: same_date
  - <span class="kw">id</span>: company_codes
    <span class="kw">type</span>: value_map
    <span class="kw">map</span>: {<span class="st">"1000"</span>: <span class="st">"DE01"</span>, <span class="st">"1100"</span>: <span class="st">"FR01"</span>, <span class="st">"1200"</span>: <span class="st">"US01"</span>}
  - <span class="kw">id</span>: cleared_items
    <span class="kw">type</span>: excluded_rows
    <span class="kw">values</span>: [<span class="st">"C"</span>]`;

// Money bridge, load 1
const money = [["EUR", "−14,284.93", "+55,237.28", "−69,522.21"], ["JPY", "−11,999,223.72", "−11,999,223.72", "0.00"], ["USD", "−35,096.77", "+30,589.61", "−65,686.38"]];
$("bridge").innerHTML = `<tr data-at="1.2"><th>Currency</th><th class="n">Target minus source</th><th></th><th class="n">Real problems</th><th></th><th class="n">Agreed</th><th></th><th class="n">Not explained</th></tr>` +
  money.map(([c, d, r, a], i) => {
    const at = 1.6 + i * 0.5;
    const cell = (v, t, cls = "") => `<td class="n mono ${v === "0.00" ? "dim" : cls}"><span data-at="${t}">${v}</span></td>`;
    const op = (s, t) => `<td class="dim" style="width:52px;text-align:center"><span data-at="${t}">${s}</span></td>`;
    return `<tr data-at="${at}"><td><b>${c}</b></td>${cell(d, at)}${op("=", 3.4)}${cell(r, 3.6 + i * 0.3, "bad")}${op("+", 5)}${cell(a, 5.2 + i * 0.3, "warn")}${op("+", 6.6)}${cell("0.00", 6.8)}</tr>`;
  }).join("");
$("bridge-note").innerHTML = `EUR looks only 14,284.93 off. The real problems behind it add up to 55,237.28, and to <b>135,720.22 if you ignore the signs</b>, because errors in both directions cancel out.`;

// Three loads
const S = (text) => ({ open: "bad", clear: "ok", unknown: "dim" })[text.split(" ")[0]];
const causes = [["Yen amounts divided by 100", "open 25", "clear", "clear", "fixed", "green", "25 of 25 affected records checked"],
  ["Items loaded twice", "open 5", "open 5", "open 5", "still open", "red", ""],
  ["Credit memos lost their sign", "open 20", "clear", "open 20", "back", "red", "fixed once, then broken again"],
  ["Company 1200 not loaded", "open 25", "unknown", "unknown", "not testable", "amber", "0 of 25 affected records could be checked"],
  ["Test documents in the target", "open 5", "clear", "clear", "fixed", "green", "5 of 5 affected records checked"],
  ["US dollar items loaded as euro", "unknown", "unknown", "open 5", "new", "violet", "first seen in load 3"]];
$("compare").innerHTML = `<tr data-at="1.2"><th>Cause</th><th>Load 1</th><th>Load 2</th><th>Load 3</th><th>Status</th><th></th></tr>` +
  causes.map(([name, a, b, c, status, colour, detail], i) => `<tr data-at="${1.6 + i * 0.25}"><td>${name}</td>` +
    [a, b, c].map((x, n) => `<td class="${S(x)}"><span data-at="${3.4 + n * 0.8}">${x}</span></td>`).join("") +
    `<td><span data-at="${6.2 + i * 0.45}" class="pill ${colour}">${status}</span></td><td class="dim" style="font-size:25px"><span data-at="${6.2 + i * 0.45}">${detail}</span></td></tr>`).join("");

// What you type, and what Claude does
const call = (at, name, text) => `<span data-at="${at}"><span class="ok">●</span> <b>${name}</b> <span class="dim">${text}</span></span>\n`;
const say = (at, text) => `<span data-at="${at}">  ${text}</span>\n`;
$("term").innerHTML = `<span class="blue">&gt;</span> <span data-type="Use the reconagent recon skill to reconcile source.csv with target.csv" data-from="0.6" data-secs="2.6"></span>\n\n` +
  call(3.7, "start_recon", "2,000 source rows, 1,997 target rows, key KUNNR = customer_id") +
  call(5.2, "profile_column", "ERDAT, created_on") +
  say(5.9, "Both are 100% dates and share top values, so I'm pairing them.") +
  call(7, "set_mapping", "the key and 8 column pairs") +
  call(7.8, "run_diff", "3,755 mismatches") + "\n" +
  say(9, "I'm splitting the work items across three investigators.");

// Investigators and what they found
$("inv-title").textContent = "Three AI investigators split the work.";
$("inv").innerHTML = [["Dates, missing and extra rows, duplicates", 15], ["Postal codes and emails", 18], ["Credit limits, names, cities", 22]].map(([what, n], i) =>
  `<div class="card inv" data-at="${0.8 + i * 0.4}"><small>INVESTIGATOR ${i + 1}</small><strong>${what}</strong><div class="dim" style="font-size:24px">${n} SQL queries</div></div>`).join("");
const found = [["F1", "Dates written in another format", 1978], ["F2", "All BLOCKED customers missing", 14, 1], ["F3", "Leading zero lost from postal codes", 654, 1],
  ["F4", "Test customers in the target", 3, 1], ["F5", "Emails cut off at 30 characters", 717, 1], ["F6", "Customers twice in the target", 8, 1],
  ["F7", "Trailing spaces removed from names", 86], ["F8", "Credit limits rounded to 2 decimals", 289], ["F9", "City replaced by another city", 6, 1]];
$("find").innerHTML = found.map(([id, what, n, real], i) => `<tr data-at="${(2.6 + i * 0.6).toFixed(1)}"><td>${id}</td><td>${what}</td><td class="n"><b>${num0(n)}</b></td>
  <td><span class="pill ${real ? "red" : ""}">${real ? "real problem" : "cosmetic"}</span></td></tr>`).join("");
$("inv-foot").innerHTML = `Together: <b>1,402</b> mismatches from real problems, <b>2,353</b> cosmetic, <b>0</b> unexplained.`;

// Proof
$("sql-label").textContent = "Proof for F3: 654 postal codes lost their leading zero";
$("sql").innerHTML = `<span class="kw">SELECT</span> mismatch_id <span class="kw">FROM</span> mismatches
<span class="kw">WHERE</span> kind = <span class="st">'value_mismatch'</span>
  <span class="kw">AND</span> source_column = <span class="st">'PSTLZ'</span>
  <span class="kw">AND</span> source_value ~~ <span class="st">'0%'</span>
  <span class="kw">AND</span> <span class="fn">regexp_full_match</span>(source_value, <span class="st">'[0-9]{5}'</span>)
  <span class="kw">AND</span> target_value = <span class="fn">ltrim</span>(source_value, <span class="st">'0'</span>)`;
$("v-ok").innerHTML = `<h3>✓ Saved as F3</h3>Claimed 654. The query returns 654.`;
$("v-no").innerHTML = `<h3>✗ Refused</h3>“You claimed 660 but the evidence returns 654.”<div class="label" style="margin-top:10px">The server's real answer to a wrong count, tried on a copy of this job</div>`;

// Review
$("rev-label").textContent = "F9 · City replaced by another city · 6 customers";
$("checks").innerHTML = ["The SQL tests the cause itself", "The reviewer's own counter-check", "Specific root cause", "Real or cosmetic: the right call", "Useful impact and fix", "Covers the whole cause", "Every number checked", "Claims no more than it proves"].map((c, i) =>
  `<div class="check" data-at="${(1 + i * 0.12).toFixed(2)}"><em><span data-at="${(2.4 + i * 0.45).toFixed(2)}">✓</span></em>${c}</div>`).join("");
$("review").innerHTML = `<div class="card" data-at="3" style="margin-bottom:22px;font-size:26px"><div class="label" style="margin-bottom:6px">The reviewer's counter-check</div>“Among the 1986 customers on both sides only these 6 have a different city”</div>
  <div class="card" data-at="5.2" style="margin-bottom:22px;font-size:26px"><div class="label" style="margin-bottom:6px">What it says about the cause</div>“Why they changed is not in the data, and the finding says so”</div>
  <div class="verdict y" data-at="7.4"><h3>Accepted</h3>All 8 checks passed.</div>`;
$("rev-foot").innerHTML = `Two reviewers sent <b>49 SQL queries</b> and accepted all 9 findings. One that fails goes back to be fixed.`;

// Your decision
$("decide").innerHTML = `<div class="label">Question from ReconAgent</div>ReconAgent decision for F3. Verified mismatches: 654 (kinds: value_mismatch).
Marked as: real problem. AI reviewer: accept. The assistant proposes: accepted. Version 42eee42127c1.
Title written by the assistant: "Leading zero lost from postal codes that start with 0 (DE, FR, US)"

<span class="btn p">Accept<span class="hit" data-at="5.4" style="border-color:#fff;background:none"></span></span> <span class="btn" style="margin-left:14px">Reject</span>`;
$("decided").innerHTML = `<span class="ok">✓</span> Saved as <b>accepted, confirmed by you</b>. The assistant cannot answer this question for you.`;

// The report
const REPORT_SCALE = 1.0333;
const SCROLL = [[4, 1.6, 760], [7.2, 1.6, 900]];
$("stats").innerHTML = [["1402", "red", "mismatches from real problems"], ["2353", "soft", "cosmetic"], ["0", "green", "not explained"]].map(([n, cls, text], i) =>
  `<div class="card stat" data-at="${1 + i * 0.4}"><div class="big" style="color:var(--${cls})">${num0(Number(n))}</div><p>${text}</p></div>`).join("") +
  `<div class="card stat" data-at="2.6"><div class="big" style="font-size:44px;color:var(--text)">−174,128.41</div><p>in total credit limits. This data names no currency. Rounding moves it by only 0.14.</p></div>`;

// The profile, applied in the open items run
const agreedRules = [["dates", 240, "New date format"], ["company_codes", 240, "New company codes"], ["cleared_items", 30, "Only open items migrate"]];
$("agreed").innerHTML = `<table class="find">` + agreedRules.map(([id, n, why], i) => `<tr data-at="${(3.4 + i * 0.6).toFixed(1)}"><td style="height:98px"><span class="mono" style="color:var(--text)">${id}</span><div class="dim" style="font-size:22px">${why}</div></td>
  <td class="n"><b>${n}</b></td><td><span class="pill amber">agreed</span></td></tr>`).join("") + `</table>
  <div class="card" data-at="6.2" style="margin-top:26px;font-size:28px"><b>590</b> mismatches: <b class="warn">510</b> agreed, <b class="bad">80</b> left to investigate</div>`;
$("agreed-foot").innerHTML = `You confirm the profile first. Agreed differences are <b>verified and counted separately.</b><br><span class="label">This was an unattended test run, so a script confirmed the profile for the user.</span>`;

// Scores
const runs = [["Customers", "2,000 rows · v0.4.0", "9 / 9", "planted problems found", "$2.81", "4 min 26 s"], ["Sales orders", "2,000 rows · v0.4.0", "8 / 8", "planted problems found", "$2.32", "3 min 31 s"], ["Open items", "300 rows, with a profile · v0.4.1", "8 / 8", "found: 5 by Claude, 3 by the profile", "$1.60", "3 min 6 s"]];
$("scores").innerHTML = runs.map(([name, what, hit, by, cost, time], i) => `<div class="card" style="padding:32px 36px" data-at="${0.8 + i * 0.7}"><b style="font-size:34px">${name}</b><div class="label" style="font-size:22px">${what}</div>
  <div class="big" style="margin:34px 0 8px">${hit}</div><div style="color:var(--soft);font-size:27px">${by}</div>
  <table style="margin-top:26px;font-size:26px" class="plain"><tr><td class="dim">Mismatches explained</td><td class="n">100%</td></tr><tr><td class="dim">Precision</td><td class="n">100%</td></tr><tr><td class="dim">Cost</td><td class="n">${cost}</td></tr><tr><td class="dim">Time</td><td class="n">${time}</td></tr></table></div>`).join("");
$("score-foot").innerHTML = `Each card is a single run, on demo data. In all three, accepting or rejecting was <b>left to the user.</b>`;
