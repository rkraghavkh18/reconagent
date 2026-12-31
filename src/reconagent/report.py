"""Write the reconciliation report (HTML and Markdown) and the SQL checks for the next load.

Everything in a report can come from untrusted places: column names and file names from the
data, titles and explanations from the model. So text is escaped for each format, one-line
fields are kept on one line, and stored findings are re-verified before they are reported.
"""

from __future__ import annotations

import html
import re

import duckdb

from .customer_profile import (
    agreement_text,
    is_confirmed,
    job_bridge,
    rejected_rules,
    results_text,
    rule_result,
)
from .jobs import Job, write_text
from .models import Bridge, Coverage, Finding, JobMeta, ReportPaths, RuleResult
from .money import (
    Table,
    bridge_table,
    control_notes,
    control_table,
    effect_text,
    finding_class,
    unparsed_text,
)
from .sql import SQLRejected, canonical, check_select, one, one_line, quoted, reveal, sandbox
from .verify import (
    active,
    coverage,
    fingerprint,
    frozen_fingerprint,
    has_evidence_table,
    valid_body,
)

_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|<>~&])")


def md(text: object) -> str:
    """Escape text for Markdown and keep it on one line."""
    return _MD_SPECIAL.sub(r"\\\1", one_line(text))


def fence(code: str, lang: str = "sql") -> list[str]:
    """A code block whose fence is longer than any run of backticks inside it."""
    longest = max((len(m) for m in re.findall(r"`+", code)), default=0)
    ticks = "`" * max(3, longest + 1)
    return [f"{ticks}{lang}", code, ticks]


CLASS_NAMES = {"real": "Real issue", "cosmetic": "Cosmetic", "agreed": "Agreed"}


def _status(f: Finding, agreement: str = "") -> str:
    if f.origin == "agreed" and f.decision == "pending":
        return f"Agreed in the customer profile ({agreement})"
    if f.decision == "pending":
        decision = "Waiting for your decision"
    else:
        decision = "Accepted" if f.decision == "accepted" else "Rejected"
        decision += " (relayed by the assistant)" if "assistant" in f.decision_source else " by you"
    if f.origin == "agreed":
        return f"{decision} · Agreed in the customer profile ({agreement})"
    review = f"AI reviewer: {f.review.verdict}" if f.review else "Not reviewed"
    return f"{decision} · {review}"


def headline(
    cov: Coverage,
    not_compared: list[str] | None = None,
    awaiting_review: int = 0,
    rows_not_compared: int = 0,
    agreement: str = "",
) -> str:
    """agreement is who agreed to the profile, unless the user confirmed it directly."""
    agreed = f", {cov.agreed_mismatches:,} are agreed" if cov.agreed_mismatches else ""
    if agreed and agreement:
        agreed += f" ({agreement})"
    text = (
        f"{cov.total_mismatches:,} mismatches. {cov.real_issue_mismatches:,} come from real data "
        f"problems, {cov.cosmetic_mismatches:,} are cosmetic{agreed} and {cov.unexplained:,} are "
        "not explained yet."
    )
    if awaiting_review:
        text += f" {awaiting_review} finding(s) have not passed the AI review yet."
    if not_compared:
        text += f" Not compared, so not checked: {', '.join(not_compared)}."
    if rows_not_compared:
        text += (
            f" {rows_not_compared:,} rows share a key with another row, so their values were "
            "not compared."
        )
    return text


def integrity(con: duckdb.DuckDBPyConnection, findings: list[Finding]) -> dict[str, str]:
    """Re-run every finding's evidence. Returns finding id -> problem for those that no
    longer verify (for example because job.json was edited by hand)."""
    broken: dict[str, str] = {}
    if findings and not has_evidence_table(con):  # a job from before v0.3
        why = "an older version saved it without freezing its ids; submit it again"
        return {f.finding_id: why for f in findings}
    for f in findings:
        body = valid_body(con, f)
        if body is None:
            broken[f.finding_id] = "its evidence SQL no longer passes the safety checks"
            continue
        # Three things must agree: the fingerprint stored with the finding, the ids frozen at
        # verification, and a fresh run of the query. All counts come from the frozen ids.
        rerun = fingerprint(con, body)
        frozen = frozen_fingerprint(con, f.finding_id)
        stored = f.evidence_fingerprint
        existing_row = con.execute(
            "SELECT count(*) FROM evidence e JOIN mismatches m ON m.mismatch_id = e.mismatch_id "
            "WHERE e.finding_id = ?",
            [f.finding_id],
        ).fetchone()
        existing = int(existing_row[0]) if existing_row else 0
        if (
            rerun != frozen
            or stored != f"{frozen[0]}:{frozen[1]}"
            or frozen[0] != f.verified_count
            or existing != frozen[0]
        ):
            broken[f.finding_id] = (
                f"its evidence now returns {rerun[0]} ids against {frozen[0]} frozen at "
                f"verification, not the {f.verified_count} that were verified"
            )
    return broken


def _not_compared(meta: JobMeta) -> tuple[list[str], list[str]]:
    assert meta.mapping is not None
    used = meta.mapping.keys + meta.mapping.compare
    src = [reveal(c) for c in meta.source.columns if c not in {p.source for p in used}]
    tgt = [reveal(c) for c in meta.target.columns if c not in {p.target for p in used}]
    return src, tgt


def _unconfirmed(meta: JobMeta) -> str:
    """Who agreed, when that has to be said next to every agreed number."""
    return "" if is_confirmed(meta.profile) else agreement_text(meta.profile)


def _profile_lines(meta: JobMeta) -> list[str]:
    """Plain text about the applied profile. The caller escapes it."""
    if meta.profile is None or meta.diff is None:
        return []
    return [
        f"Name, from the file: {quoted(meta.profile.profile.name)}",
        f"Agreement: {agreement_text(meta.profile)}",
        f"SHA-256 of the file: {meta.profile.sha256}",
        *results_text(meta.diff.agreed_rules),
    ]


BRIDGE_NOTE = (
    "Difference is target minus source. The parts add up to it exactly; each mismatch counts "
    "once. Gross is the sum of absolute effects, shown where errors partly cancel out."
)
CONTROL_NOTE = "Totals per group. This table is not attributed to causes."


def md_table(table: Table) -> list[str]:
    header, rows = table
    return [
        "| " + " | ".join(md(h) for h in header) + " |",
        "|" + "---|" * len(header),
        *["| " + " | ".join(md(c) for c in row) + " |" for row in rows],
        "",
    ]


def html_table(table: Table) -> str:
    header, rows = table

    def cells(tag: str, values: list[str]) -> str:
        return "".join(f"<{tag}>{html.escape(one_line(v))}</{tag}>" for v in values)

    body = "".join(f"<tr>{cells('td', row)}</tr>" for row in rows)
    return f"<div class='scroll'><table><tr>{cells('th', header)}</tr>{body}</table></div>"


def _bridge_md(b: Bridge) -> list[str]:
    lines = ["## Money bridge", "", *md_table(bridge_table(b)), md(BRIDGE_NOTE), ""]
    lines += [f"- {md(unparsed_text(u))}" for u in b.unparsed] + [""]
    if b.totals_by:
        lines += ["### Control totals", "", *md_table(control_table(b)), md(CONTROL_NOTE), ""]
        for note in control_notes(b):
            lines += [md(note), ""]
    return lines


def _bridge_html(b: Bridge) -> str:
    unparsed = "".join(f"<li>{html.escape(one_line(unparsed_text(u)))}</li>" for u in b.unparsed)
    out = (
        f"<h2>Money bridge</h2>{html_table(bridge_table(b))}"
        f"<p class='muted'>{html.escape(BRIDGE_NOTE)}</p><ul class='muted'>{unparsed}</ul>"
    )
    if b.totals_by:
        out += (
            f"<h3>Control totals</h3>{html_table(control_table(b))}"
            f"<p class='muted'>{html.escape(CONTROL_NOTE)} {html.escape(' '.join(control_notes(b)))}</p>"
        )
    return out


def _effects(b: Bridge | None, finding_id: str) -> list[str]:
    """The finding's net and gross effect on each amount, as plain text."""
    if b is None:
        return []
    return [effect_text(e) for f in b.findings if f.finding_id == finding_id for e in f.effects]


def _markdown(
    meta: JobMeta,
    cov: Coverage,
    findings: list[Finding],
    broken: dict[str, str],
    money: Bridge | None = None,
) -> str:
    assert meta.diff is not None and meta.mapping is not None
    d = meta.diff
    src_left, tgt_left = _not_compared(meta)
    lines = [
        f"# Reconciliation report: {md(meta.name)}",
        "",
        f"**{headline(cov, agreement=md(_unconfirmed(meta)))}**",
        "",
        f"- Source: {md(meta.source.path)} ({d.source_rows:,} rows)",
        f"- Target: {md(meta.target.path)} ({d.target_rows:,} rows)",
        f"- Keys compared on both sides: {d.matched_keys:,}",
        "",
        "## What was compared",
        "",
        "Key: " + ", ".join(f"{md(k.source)} = {md(k.target)}" for k in meta.mapping.keys),
        "",
        "| Source column | Target column |",
        "|---|---|",
        *[f"| {md(reveal(p.source))} | {md(reveal(p.target))} |" for p in meta.mapping.compare],
        "",
    ]
    if src_left or tgt_left:
        lines += [
            "**Not compared** (differences in these columns are not checked): "
            + "; ".join(
                [f"source {md(c)}" for c in src_left] + [f"target {md(c)}" for c in tgt_left]
            ),
            "",
        ]
    lines += [
        "| Kind | Mismatches |",
        "|---|---|",
        *[f"| {md(k)} | {n:,} |" for k, n in d.by_kind.items() if n],
        "",
        *(_bridge_md(money) if money else []),
        *(
            ["## Customer profile", "", *[f"- {md(t)}" for t in _profile_lines(meta)], ""]
            if meta.profile
            else []
        ),
        "## Findings",
        "",
    ]
    if not findings:
        lines.append("No findings yet.")
    for f in findings:
        lines += [
            f"### {md(f.finding_id)}. {md(f.title)}",
            "",
            f"- **{CLASS_NAMES[finding_class(f)]}** · {md(f.category)} · "
            f"{f.verified_count:,} mismatches (verified)",
            f"- {md(_status(f, agreement_text(meta.profile)))}",
            *[f"- Effect on {md(t)}" for t in _effects(money, f.finding_id)],
            "",
            md(f.explanation),
            "",
            f"**Business impact:** {md(f.business_impact)}",
            "",
            f"**Fix:** {md(f.suggested_fix)}",
            "",
            *fence(f.evidence_sql.strip()),
            "",
        ]
        lines += [f"- Verifier: {md(n)}" for n in f.verifier_notes]
        if f.review:
            lines.append(f"AI reviewer summary: {md(f.review.summary)}")
            lines += [
                f"- Failed {md(r.qd)}: {md(r.comment)}" for r in f.review.results if not r.passed
            ]
        lines.append("")
    if broken:
        lines += ["## Left out of the counts", ""]
        lines += [f"- {md(fid)}: {md(why)}" for fid, why in broken.items()]
        lines.append("")
    lines += ["## Not explained yet", ""]
    if cov.unexplained == 0:
        lines.append("Every mismatch in the compared columns is covered by a finding.")
    else:
        lines += [f"- {md(k)}: {n:,}" for k, n in cov.unexplained_by_kind.items()]
        lines += [
            f"- value_mismatch in {md(c)}: {n:,}" for c, n in cov.unexplained_by_column.items()
        ]
    return "\n".join(lines) + "\n"


CSS = """
:root { --ink:#1d1d1f; --body:#424245; --muted:#6e6e73; --line:#e5e5ea; --soft:#f5f5f7; }
* { box-sizing: border-box; }
body { margin:0; font:16px/1.55 -apple-system, "Segoe UI", Roboto, Arial, sans-serif;
       color:var(--body); background:#fff; }
main { max-width: 920px; margin: 0 auto; padding: 40px 20px 80px; }
h1, h2, h3 { color:var(--ink); line-height:1.25; }
h1 { font-size: 30px; margin: 0 0 8px; }
.headline { font-size: 20px; color: var(--ink); margin: 16px 0 28px; }
.grid { display:grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 12px; }
.stat { background: var(--soft); border-radius: 14px; padding: 14px 16px; }
.stat b { display:block; font-size: 24px; color: var(--ink); }
.card { border: 1px solid var(--line); border-radius: 16px; padding: 20px; margin: 16px 0; }
.tag { display:inline-block; font-size: 12px; padding: 2px 10px; border-radius: 999px;
       background: var(--soft); margin-right: 6px; }
.real { background: var(--ink); color: #fff; }
.muted { color: var(--muted); font-size: 14px; }
.warn { border-left: 4px solid var(--ink); padding: 8px 12px; background: var(--soft); }
pre { background: var(--soft); padding: 12px; border-radius: 10px; overflow-x: auto; font-size: 13px;
      white-space: pre-wrap; }
table { border-collapse: collapse; width: 100%; }
.scroll { overflow-x: auto; }
td, th { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--line); }
"""


def _html(
    meta: JobMeta,
    cov: Coverage,
    findings: list[Finding],
    broken: dict[str, str],
    money: Bridge | None = None,
) -> str:
    assert meta.diff is not None and meta.mapping is not None
    d = meta.diff

    def e(text: object) -> str:
        return html.escape(one_line(text))

    label = _unconfirmed(meta)
    stats = [
        ("Mismatches", cov.total_mismatches),
        ("Real problems", cov.real_issue_mismatches),
        ("Cosmetic", cov.cosmetic_mismatches),
        *(
            [(f"Agreed ({label})" if label else "Agreed", cov.agreed_mismatches)]
            if cov.agreed_mismatches
            else []
        ),
        ("Not explained", cov.unexplained),
    ]
    cards = []
    for f in findings:
        failed = "".join(
            f"<li>{e(r.qd)}: {e(r.comment)}</li>"
            for r in (f.review.results if f.review else [])
            if not r.passed
        )
        review_html = (
            f"<p class='muted'>AI reviewer: {e(f.review.summary)}</p>"
            + (f"<ul class='muted'>{failed}</ul>" if failed else "")
            if f.review
            else ""
        )
        notes = "".join(f"<li>{e(n)}</li>" for n in f.verifier_notes)
        effects = "".join(f"<br>Effect on {e(t)}" for t in _effects(money, f.finding_id))
        cards.append(
            f"""
            <div class="card">
              <span class="tag {"real" if f.real_issue else ""}">
                {CLASS_NAMES[finding_class(f)]}</span>
              <span class="tag">{e(f.category)}</span>
              <span class="tag">{f.verified_count:,} mismatches, verified</span>
              <h3>{e(f.finding_id)}. {e(f.title)}</h3>
              <p class="muted">{e(_status(f, agreement_text(meta.profile)))}{effects}</p>
              <p>{e(f.explanation)}</p>
              <p><b>Business impact.</b> {e(f.business_impact)}</p>
              <p><b>Fix.</b> {e(f.suggested_fix)}</p>
              <details><summary>Evidence SQL</summary><pre>{html.escape(f.evidence_sql.strip())}</pre></details>
              {f"<ul class='muted'>{notes}</ul>" if notes else ""}
              {review_html}
            </div>"""
        )
    src_left, tgt_left = _not_compared(meta)
    not_compared = (
        "<p class='warn'><b>Not compared:</b> "
        + e("; ".join([f"source {c}" for c in src_left] + [f"target {c}" for c in tgt_left]))
        + ". Differences in these columns are not checked.</p>"
        if src_left or tgt_left
        else ""
    )
    pairs = "".join(
        f"<tr><td>{e(p.source)}</td><td>{e(p.target)}</td></tr>" for p in meta.mapping.compare
    )
    keys = e(", ".join(f"{reveal(k.source)} = {reveal(k.target)}" for k in meta.mapping.keys))
    broken_html = (
        "<h2>Left out of the counts</h2><ul>"
        + "".join(f"<li>{e(fid)}: {e(why)}</li>" for fid, why in broken.items())
        + "</ul>"
        if broken
        else ""
    )
    unexplained = "".join(
        f"<tr><td>{e(k)}</td><td>{n:,}</td></tr>" for k, n in cov.unexplained_by_kind.items()
    )
    kinds = "".join(f"<tr><td>{e(k)}</td><td>{n:,}</td></tr>" for k, n in d.by_kind.items() if n)
    profile_html = (
        "<h2>Customer profile</h2><ul>"
        + "".join(f"<li>{e(t)}</li>" for t in _profile_lines(meta))
        + "</ul>"
        if meta.profile
        else ""
    )
    stat_html = "".join(f'<div class="stat"><b>{n:,}</b>{e(label)}</div>' for label, n in stats)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Reconciliation report: {e(meta.name)}</title><style>{CSS}</style></head>
<body><main>
<h1>Reconciliation report: {e(meta.name)}</h1>
<p class="muted">Source {e(meta.source.path)} ({d.source_rows:,} rows) ·
Target {e(meta.target.path)} ({d.target_rows:,} rows)</p>
<p class="headline">{e(headline(cov, agreement=_unconfirmed(meta)))}</p>
<div class="grid">{stat_html}</div>
<h2>What was compared</h2>
<p>Key: {keys}</p>
<table><tr><th>Source column</th><th>Target column</th></tr>{pairs}</table>
{not_compared}
<h2>Mismatches by kind</h2><table>{kinds}</table>
{_bridge_html(money) if money else ""}
{profile_html}
<h2>Findings</h2>{"".join(cards) or "<p>No findings yet.</p>"}
{broken_html}
<h2>Not explained yet</h2>
{"<p>Every mismatch in the compared columns is covered by a finding.</p>" if cov.unexplained == 0 else f"<table>{unexplained}</table>"}
<p class="muted">Generated by ReconAgent. Every count above comes from a SQL query, not from the model.</p>
</main></body></html>
"""


def _checks(con: duckdb.DuckDBPyConnection, findings: list[Finding]) -> str:
    out = [
        "-- SQL checks from ReconAgent.",
        "-- Run each one against the ReconAgent job for the next load.",
        "-- Each should return zero rows once its issue is fixed.",
        "-- The SET lines below are required: they give the checks the same session the",
        "-- evidence was verified in (UTC, one thread, insertion order) and stop anything in",
        "-- this file from reading or writing files.",
        "SET TimeZone = 'UTC';",
        "SET Calendar = 'gregorian';",
        "SET threads = 1;",
        "SET preserve_insertion_order = true;",
        "SET enable_external_access = false;",
        "SET lock_configuration = true;",
        "",
    ]
    for f in findings:
        body = valid_body(con, f)
        if not f.real_issue or body is None:
            continue
        # Write the query as DuckDB regenerates it from its parse tree: no comments, one
        # line (evidence cannot hold line breaks in quoted text), and exactly what was
        # checked. It is re-checked and must return the same rows, or it is left out, so no
        # other SQL dialect or shell can split it differently.
        text = canonical(con, body)
        try:
            same = check_select(con, text, evidence=True) and fingerprint(con, text) == fingerprint(
                con, body
            )
        except SQLRejected:
            same = False
        title = f"-- {one_line(f.finding_id)}: {one_line(f.title)}"
        if same and "\n" not in text and "\r" not in text:
            out += [title, text + ";", ""]
        else:
            out += [title, "-- (left out: the query could not be regenerated safely)", ""]
    return "\n".join(out)


def rule_results(con: duckdb.DuckDBPyConnection, meta: JobMeta) -> list[RuleResult]:
    """Counted again from the job database, like every other number in the report."""
    if meta.profile is None or meta.mapping is None:
        return []
    ids = {f.agreed_rule: f.finding_id for f in meta.findings if f.origin == "agreed"}
    rejected = rejected_rules(meta)
    return [
        rule_result(con, rule, meta.mapping, ids.get(rule.id), rule.id in rejected)
        for rule in meta.profile.profile.agreed
    ]


def write_report(job: Job, meta: JobMeta) -> ReportPaths:
    if meta.diff is None or meta.mapping is None:
        raise ValueError("Run run_diff before writing a report.")
    with sandbox(job.db_path, deterministic=True) as con:
        live = active(meta.findings)
        broken = integrity(con, live)
        trusted = [f for f in meta.findings if f.finding_id not in broken]
        cov = coverage(con, trusted)
        findings = [f for f in live if f.finding_id not in broken]
        checks = _checks(con, findings)
        money = job_bridge(con, meta, findings)
        rules = rule_results(con, meta)
        # Numbers printed in the report come from the job database, not from job.json.
        by_kind = dict.fromkeys(meta.diff.by_kind, 0)
        for kind, n in con.execute("SELECT kind, count(*) FROM mismatches GROUP BY 1").fetchall():
            by_kind[str(kind)] = int(n)
        rows = {t: int(one(con, f"SELECT count(*) FROM {t}")[0]) for t in ("src", "tgt")}
    meta = meta.model_copy(
        update={
            "diff": meta.diff.model_copy(
                update={
                    "by_kind": by_kind,
                    "source_rows": rows["src"],
                    "target_rows": rows["tgt"],
                    "agreed_rules": rules,
                }
            )
        }
    )
    assert meta.diff is not None
    # Rejected findings stay visible, with who rejected them, instead of vanishing.
    rejected_ids = {f.finding_id for f in live}
    for f in meta.findings:
        if f.finding_id not in rejected_ids:
            if f.decision == "rejected":
                who = (
                    "the assistant, relayed and not confirmed by you"
                    if "assistant" in f.decision_source
                    else "you"
                )
            else:
                who = "the AI reviewer"
            broken[f.finding_id] = f"rejected by {who}: {one_line(f.title)}"
    src_left, tgt_left = _not_compared(meta)
    not_compared = [f"source {c}" for c in src_left] + [f"target {c}" for c in tgt_left]
    to_review = [f for f in findings if f.origin != "agreed"]
    awaiting = sum(1 for f in to_review if not (f.review and f.review.verdict == "accept"))
    paths = {
        "html": job.dir / "report.html",
        "markdown": job.dir / "report.md",
        "checks_sql": job.dir / "checks.sql",
    }
    write_text(paths["html"], _html(meta, cov, findings, broken, money))
    write_text(paths["markdown"], _markdown(meta, cov, findings, broken, money))
    write_text(paths["checks_sql"], checks)
    return ReportPaths(
        headline=headline(
            cov,
            not_compared,
            awaiting,
            meta.diff.rows_under_duplicate_keys_source + meta.diff.rows_under_duplicate_keys_target,
            _unconfirmed(meta),
        ),
        not_compared=not_compared,
        awaiting_review=awaiting,
        **{k: str(v) for k, v in paths.items()},
    )
