"""Write the reconciliation report (HTML and Markdown) and the SQL checks for the next load."""

from __future__ import annotations

import html

from .jobs import Job
from .models import Coverage, Finding, JobMeta, ReportPaths
from .sql import sandbox
from .verify import active, coverage


def _status(f: Finding) -> str:
    decision = {
        "accepted": "Accepted by you",
        "rejected": "Rejected by you",
        "pending": "Waiting for your decision",
    }
    review = f"Reviewer: {f.review.verdict}" if f.review else "Not reviewed"
    return f"{decision[f.decision]} · {review}"


def headline(cov: Coverage) -> str:
    return (
        f"{cov.total_mismatches:,} mismatches. {cov.real_issue_mismatches:,} come from real data "
        f"problems, {cov.cosmetic_mismatches:,} are cosmetic and {cov.unexplained:,} are not "
        "explained yet."
    )


def _markdown(meta: JobMeta, cov: Coverage, findings: list[Finding]) -> str:
    assert meta.diff is not None
    d = meta.diff
    lines = [
        f"# Reconciliation report: {meta.name}",
        "",
        f"**{headline(cov)}**",
        "",
        f"- Source: `{meta.source.path}` ({d.source_rows:,} rows)",
        f"- Target: `{meta.target.path}` ({d.target_rows:,} rows)",
        f"- Keys compared on both sides: {d.matched_keys:,}",
        "",
        "| Kind | Mismatches |",
        "|---|---|",
        *[f"| {k} | {n:,} |" for k, n in d.by_kind.items() if n],
        "",
        "## Findings",
        "",
    ]
    if not findings:
        lines.append("No findings yet.")
    for f in findings:
        lines += [
            f"### {f.finding_id}. {f.title}",
            "",
            f"- **{'Real issue' if f.real_issue else 'Cosmetic'}** · {f.category} · "
            f"{f.verified_count:,} mismatches (verified)",
            f"- {_status(f)}",
            "",
            f.explanation,
            "",
            f"**Business impact:** {f.business_impact}",
            "",
            f"**Fix:** {f.suggested_fix}",
            "",
            "```sql",
            f.evidence_sql.strip(),
            "```",
            "",
        ]
        if f.review:
            failed = [r for r in f.review.results if not r.passed]
            lines.append(f"Reviewer summary: {f.review.summary}")
            lines += [f"- Failed {r.qd}: {r.comment}" for r in failed]
            lines.append("")
    lines += ["## Not explained yet", ""]
    if cov.unexplained == 0:
        lines.append("Every mismatch is covered by a finding.")
    else:
        lines += [f"- {k}: {n:,}" for k, n in cov.unexplained_by_kind.items()]
        lines += [f"- value_mismatch in {c}: {n:,}" for c, n in cov.unexplained_by_column.items()]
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
pre { background: var(--soft); padding: 12px; border-radius: 10px; overflow-x: auto; font-size: 13px; }
table { border-collapse: collapse; width: 100%; }
td, th { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--line); }
"""


def _html(meta: JobMeta, cov: Coverage, findings: list[Finding]) -> str:
    assert meta.diff is not None
    e = html.escape
    d = meta.diff
    stats = [
        ("Mismatches", cov.total_mismatches),
        ("Real problems", cov.real_issue_mismatches),
        ("Cosmetic", cov.cosmetic_mismatches),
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
            f"<p class='muted'>Reviewer: {e(f.review.summary)}</p>"
            + (f"<ul class='muted'>{failed}</ul>" if failed else "")
            if f.review
            else ""
        )
        cards.append(
            f"""
            <div class="card">
              <span class="tag {"real" if f.real_issue else ""}">
                {"Real issue" if f.real_issue else "Cosmetic"}</span>
              <span class="tag">{e(f.category)}</span>
              <span class="tag">{f.verified_count:,} mismatches, verified</span>
              <h3>{e(f.finding_id)}. {e(f.title)}</h3>
              <p class="muted">{e(_status(f))}</p>
              <p>{e(f.explanation)}</p>
              <p><b>Business impact.</b> {e(f.business_impact)}</p>
              <p><b>Fix.</b> {e(f.suggested_fix)}</p>
              <details><summary>Evidence SQL</summary><pre>{e(f.evidence_sql.strip())}</pre></details>
              {review_html}
            </div>"""
        )
    unexplained = "".join(
        f"<tr><td>{e(k)}</td><td>{n:,}</td></tr>" for k, n in cov.unexplained_by_kind.items()
    )
    kinds = "".join(f"<tr><td>{e(k)}</td><td>{n:,}</td></tr>" for k, n in d.by_kind.items() if n)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Reconciliation report: {e(meta.name)}</title><style>{CSS}</style></head>
<body><main>
<h1>Reconciliation report: {e(meta.name)}</h1>
<p class="muted">Source {e(meta.source.path)} ({d.source_rows:,} rows) ·
Target {e(meta.target.path)} ({d.target_rows:,} rows)</p>
<p class="headline">{e(headline(cov))}</p>
<div class="grid">{"".join(f'<div class="stat"><b>{n:,}</b>{e(label)}</div>' for label, n in stats)}</div>
<h2>Mismatches by kind</h2><table>{kinds}</table>
<h2>Findings</h2>{"".join(cards) or "<p>No findings yet.</p>"}
<h2>Not explained yet</h2>
{"<p>Every mismatch is covered by a finding.</p>" if cov.unexplained == 0 else f"<table>{unexplained}</table>"}
<p class="muted">Generated by ReconAgent. Every count above comes from a SQL query, not from the model.</p>
</main></body></html>
"""


def _checks(findings: list[Finding]) -> str:
    out = [
        "-- SQL checks from ReconAgent.",
        "-- Run each one against the ReconAgent job for the next load.",
        "-- Each should return zero rows once its issue is fixed.",
        "",
    ]
    for f in findings:
        if f.real_issue:
            out += [f"-- {f.finding_id}: {f.title}", f.evidence_sql.strip().rstrip(";") + ";", ""]
    return "\n".join(out)


def write_report(job: Job, meta: JobMeta) -> ReportPaths:
    if meta.diff is None:
        raise ValueError("Run run_diff before writing a report.")
    with sandbox(job.db_path) as con:
        cov = coverage(con, meta.findings)
    findings = active(meta.findings)
    paths = {
        "html": job.dir / "report.html",
        "markdown": job.dir / "report.md",
        "checks_sql": job.dir / "checks.sql",
    }
    paths["html"].write_text(_html(meta, cov, findings), "utf-8")
    paths["markdown"].write_text(_markdown(meta, cov, findings), "utf-8")
    paths["checks_sql"].write_text(_checks(findings), "utf-8")
    return ReportPaths(headline=headline(cov), **{k: str(v) for k, v in paths.items()})
