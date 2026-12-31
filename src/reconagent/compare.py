"""Compare 2 to 5 mock loads of the same migration: what is fixed, open, back or new.

Every real cause found in any load is run again, as SQL, in every load. What makes this more
than comparing counts is the third state. A cause that returns no rows is only clear if at
least one record it affected could be checked in that load. Records that left the extract, or
were not loaded at all, prove nothing, so the cause is unknown there, never fixed.

The output lists facts. It does not say whether the data is ready.
"""

from __future__ import annotations

import html
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field

import duckdb

from .customer_profile import agreement_text, is_confirmed, job_bridge, rejected_rules
from .jobs import Job, write_text
from .models import (
    AgreedInLatest,
    AppliedProfile,
    Bridge,
    CauseComparison,
    CauseState,
    Comparison,
    Finding,
    JobMeta,
    LoadStatus,
    LoadSummary,
)
from .money import (
    CLASS_RANK,
    UNEXPLAINED_RANK,
    Table,
    bridge_table,
    finding_class,
    ranks_sql,
    unparsed_text,
)
from .report import BRIDGE_NOTE, CSS, html_table, integrity, md, md_table, rule_results
from .sql import SQLRejected, clip, execute, one_line, ql, quoted, sandbox
from .verify import active, evidence_ids_sql, valid_body

MIN_LOADS, MAX_LOADS = 2, 5
SAME_CAUSE = 0.9
EVIDENCE_TIMEOUT = 60


@dataclass
class _Rows:
    """What one finding's SQL returns in one load: id -> (kind, record key)."""

    ids: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    error: str = ""


@dataclass
class _Load:
    job: Job
    meta: JobMeta
    con: duckdb.DuckDBPyConnection
    live: list[Finding]
    broken: dict[str, str]


@dataclass
class _Cause:
    found: list[tuple[int, Finding]]  # (load number, finding), oldest first
    rows: list[list[_Rows]]  # per finding, per load

    def ids(self, load: int) -> dict[str, tuple[str, str | None]]:
        out: dict[str, tuple[str, str | None]] = {}
        for per_load in self.rows:
            out.update(per_load[load].ids)
        return out

    def error(self, load: int) -> str:
        return next((r[load].error for r in self.rows if r[load].error), "")


@contextmanager
def _locked(jobs: list[Job]) -> Iterator[None]:
    """Always in the same order, so two comparisons that share jobs cannot block each other."""
    with ExitStack() as stack:
        for job in sorted(jobs, key=lambda j: str(j.dir.resolve())):
            stack.enter_context(job.lock)
        yield


def _compared(meta: JobMeta) -> dict[str, str]:
    """Source column -> target column, for the pairs the diff really compared. It skips a pair
    that is also a key pair."""
    assert meta.mapping is not None
    keys = {(k.source, k.target) for k in meta.mapping.keys}
    return {p.source: p.target for p in meta.mapping.compare if (p.source, p.target) not in keys}


def _common_columns(metas: list[JobMeta]) -> tuple[list[str], list[str]]:
    """Source columns every load compared, and the ones only some of them did."""
    per_load = [list(_compared(m)) for m in metas]
    common = [c for c in per_load[0] if all(c in columns for columns in per_load)]
    left_out = sorted({c for columns in per_load for c in columns} - set(common))
    return common, left_out


def _in_scope(common: list[str]) -> str:
    """Mismatches that every load could have found."""
    columns = ", ".join(ql(c) for c in common) or "NULL"
    return f"(m.kind <> 'value_mismatch' OR m.source_column IN ({columns}))"


def _run(load: _Load, finding: Finding, scope: str) -> _Rows:
    body = valid_body(load.con, finding)
    if body is None:
        return _Rows(error="its SQL does not run on this load")
    try:
        rows = execute(
            load.con,
            f"SELECT m.mismatch_id, m.kind, m.record_key FROM ({evidence_ids_sql(body)}) e "
            f"JOIN mismatches m ON m.mismatch_id = e.mismatch_id WHERE {scope}",
            EVIDENCE_TIMEOUT,
        )[1]
    except SQLRejected as exc:
        return _Rows(error=f"its SQL does not run on this load: {clip(one_line(exc), 200)}")
    return _Rows(ids={str(i): (str(k), None if r is None else str(r)) for i, k, r in rows})


def _same(a: set[str], b: set[str]) -> bool:
    shared = len(a & b)
    return bool(shared) and shared >= SAME_CAUSE * len(a) and shared >= SAME_CAUSE * len(b)


def _causes(loads: list[_Load], scope: str) -> list[_Cause]:
    causes: list[_Cause] = []
    for number, load in enumerate(loads):
        for f in load.live:
            if finding_class(f) != "real" or f.finding_id in load.broken:
                continue
            rows = [_run(other, f, scope) for other in loads]
            here = set(rows[number].ids)
            if not here:
                continue  # only about columns that some load did not compare
            for cause in causes:
                if any(_same(set(r[number].ids), here) for r in cause.rows):
                    cause.found.append((number, f))
                    cause.rows.append(rows)
                    break
            else:
                causes.append(_Cause(found=[(number, f)], rows=[rows]))
    return causes


@dataclass
class _Checked:
    affected: int
    checkable: int
    still_different: int
    why_not: str
    note: str


def _check(load: _Load, affected: dict[str, tuple[str, str | None]]) -> _Checked:
    """Can the records a cause affected in an earlier load be judged in this one?"""
    ids = list(affected)
    row = load.con.execute(
        """
        WITH a AS (SELECT unnest(?::VARCHAR[]) AS id, unnest(?::VARCHAR[]) AS kind,
                          unnest(?::VARCHAR[]) AS k),
        s AS (SELECT _key, count(*) AS n FROM src_keyed
              WHERE _key IN (SELECT k FROM a) GROUP BY 1),
        t AS (SELECT _key, count(*) AS n FROM tgt_keyed
              WHERE _key IN (SELECT k FROM a) GROUP BY 1),
        per_id AS (
            SELECT coalesce(a.k, a.id) AS record,
                   coalesce(s.n, 0) AS sn, coalesce(t.n, 0) AS tn,
                   CASE WHEN a.kind = 'value_mismatch' THEN sn = 1 AND tn = 1
                        WHEN a.kind = 'missing_in_target' THEN sn > 0
                        WHEN a.kind IN ('duplicate_key_source', 'duplicate_key_target')
                            THEN sn > 0 AND tn > 0
                        ELSE true END AS ok,
                   a.kind NOT IN ('null_key_source', 'null_key_target')
                       AND a.id IN (SELECT mismatch_id FROM mismatches) AS still
            FROM a LEFT JOIN s ON s._key = a.k LEFT JOIN t ON t._key = a.k),
        per_record AS (
            SELECT record, bool_and(ok) AS ok, bool_or(still) AS still,
                   any_value(sn) AS sn, any_value(tn) AS tn
            FROM per_id GROUP BY record)
        SELECT count(*), count(*) FILTER (WHERE ok), count(*) FILTER (WHERE still),
               count(*) FILTER (WHERE NOT ok AND sn = 0),
               count(*) FILTER (WHERE NOT ok AND sn > 0 AND tn = 0),
               count(*) FILTER (WHERE NOT ok AND sn > 0 AND tn > 0)
        FROM per_record
        """,
        [ids, [affected[i][0] for i in ids], [affected[i][1] for i in ids]],
    ).fetchone()
    assert row is not None
    total, ok, still, no_source, no_target, repeated = (int(v) for v in row)
    reasons = [
        f"{n:,} {text}"
        for n, text in (
            (no_source, "not in this load's source file"),
            (no_target, "not loaded into the target"),
            (repeated, "duplicated"),
        )
        if n
    ]
    empty = {"null_key_source": "source", "null_key_target": "target"}
    kinds = sorted({kind for kind, _ in affected.values()} & set(empty))
    notes = []
    for kind in kinds:
        n = load.con.execute("SELECT count(*) FROM mismatches WHERE kind = ?", [kind]).fetchone()
        assert n is not None
        # The id of such a row is its position in the file, so it cannot be recognised again.
        notes.append(
            f"rows with an empty key cannot be followed between loads, and this one has "
            f"{int(n[0]):,} in the {empty[kind]}"
        )
    return _Checked(total, ok, still, ", ".join(reasons), "; ".join(notes))


def _already_there(load: _Load, ids: dict[str, tuple[str, str | None]]) -> int:
    """How many of these mismatches exist in a load, whatever its evidence says."""
    followable = [i for i, (kind, _) in ids.items() if not kind.startswith("null_key")]
    row = load.con.execute(
        "SELECT count(*) FROM mismatches WHERE mismatch_id IN (SELECT unnest(?::VARCHAR[]))",
        [followable],
    ).fetchone()
    assert row is not None
    return int(row[0])


def _states(loads: list[_Load], cause: _Cause) -> list[CauseState]:
    states: list[CauseState] = []
    affected: dict[str, tuple[str, str | None]] = {}  # from the latest earlier open load
    for number, load in enumerate(loads):
        rows = cause.ids(number)
        error = cause.error(number)
        if rows:
            state = CauseState(job_id=load.job.job_id, state="open", mismatches=len(rows))
            affected = rows
        elif error:
            # One failing query is enough: without its answer the cause cannot be called clear.
            state = CauseState(job_id=load.job.job_id, state="unknown", detail=error)
        elif not affected:
            state = CauseState(
                job_id=load.job.job_id, state="unknown", detail="no rows, and not seen before"
            )
        else:
            c = _check(load, affected)
            state = CauseState(
                job_id=load.job.job_id,
                state="clear" if c.checkable else "unknown",
                affected=c.affected,
                checkable=c.checkable,
                still_different=c.still_different,
                detail=f"{c.checkable:,} of {c.affected:,} affected records could be checked"
                + (f" ({c.why_not})" if c.why_not else "")
                + (f"; {c.note}" if c.note else ""),
            )
        states.append(state)
    return states


def _status(
    states: list[CauseState], agreed_now: bool, already: list[int], unconfirmed: str
) -> tuple[LoadStatus, str]:
    """already: how many of the latest load's mismatches of this cause each load has.
    unconfirmed: who agreed in the latest load, unless the user confirmed it directly."""
    now = states[-1]
    if now.state == "unknown":
        return "not testable", now.detail
    if now.state == "clear":
        detail = now.detail
        if now.still_different:
            detail += (
                f"; {now.still_different:,} of them still differ in the same place, but this "
                "cause's SQL no longer matches them"
            )
        return "fixed", detail
    rows = f"{now.mismatches:,} mismatches"
    if agreed_now:
        return "agreed", f"{rows}, all covered by agreed rules{unconfirmed}"
    known = [s for s in states[:-1] if s.state != "unknown"]
    if not any(s.state == "open" for s in known):
        seen = [f"{n:,} in load {i}" for i, n in enumerate(already, start=1) if n]
        if seen:
            rows += f"; some of them already differed in the same place: {', '.join(seen)}"
        return "new", rows
    if known[-1].state == "open":
        return "still open", rows
    if known[-1].still_different:
        rows += (
            f"; {known[-1].still_different:,} records also differed in the same place in the load "
            "where this cause was clear"
        )
    return "back", rows


def _unconfirmed(profile: AppliedProfile | None) -> str:
    return "" if profile is None or is_confirmed(profile) else f" ({agreement_text(profile)})"


def _class_ids(load: _Load, wanted: str) -> set[str]:
    ids = [f.finding_id for f in load.live if finding_class(f) == wanted]
    if not ids:
        return set()  # a job from before v0.3 has no evidence table
    return {
        str(r[0])
        for r in load.con.execute(
            "SELECT DISTINCT mismatch_id FROM evidence WHERE finding_id IN "
            "(SELECT unnest(?::VARCHAR[]))",
            [ids],
        ).fetchall()
    }


def _summary(load: _Load, scope: str, money: Bridge | None) -> LoadSummary:
    counts = {
        int(rank): int(n)
        for rank, n in load.con.execute(
            f"SELECT coalesce(c.rank, {UNEXPLAINED_RANK}), count(*) FROM mismatches m "
            f"LEFT JOIN ({ranks_sql(load.live)}) c ON c.mismatch_id = m.mismatch_id "
            f"WHERE {scope} GROUP BY 1"
        ).fetchall()
    }
    meta = load.meta
    return LoadSummary(
        job_id=load.job.job_id,
        name=meta.name,
        created_at=meta.created_at,
        total=sum(counts.values()),
        real=counts.get(CLASS_RANK["real"], 0),
        cosmetic=counts.get(CLASS_RANK["cosmetic"], 0),
        agreed=counts.get(CLASS_RANK["agreed"], 0),
        unexplained=counts.get(UNEXPLAINED_RANK, 0),
        agreement=agreement_text(meta.profile) if meta.profile else "",
        profile_sha256=meta.profile.sha256 if meta.profile else "",
        bridge=money,
    )


def _warnings(loads: list[_Load], left_out: list[str], same_amounts: bool) -> list[str]:
    out: list[str] = []
    if left_out:
        out.append(
            "Not every load compared these source columns, so they are left out here: "
            + ", ".join(map(quoted, left_out))
            + "."
        )
    # A renamed column is normal, but comparing another target column can also make a problem
    # disappear, so it is always said.
    targets: list[dict[str, list[str]]] = []
    for x in loads:
        assert x.meta.mapping is not None
        # A key column can be compared as well, with another target column.
        pairs = {(p.source, p.target) for p in x.meta.mapping.keys + x.meta.mapping.compare}
        used: dict[str, list[str]] = {}
        for source, target in sorted(pairs):
            used.setdefault(source, []).append(target)
        targets.append(used)
    for column in [c for c in targets[0] if all(c in t for t in targets)]:
        names = [t[column] for t in targets]
        if any(n != names[0] for n in names):
            out.append(
                f"Source column {quoted(column)} was compared with different target columns: "
                + ", ".join(
                    f"{' and '.join(map(quoted, n))} in load {i}"
                    for i, n in enumerate(names, start=1)
                )
                + ". A change in its mismatches may only come from that."
            )
    hashes = [x.meta.profile.sha256 if x.meta.profile else "" for x in loads]
    if len(set(hashes)) > 1:
        out.append(
            "The customer profile is not the same in every load, so agreed counts cannot be "
            "compared directly."
        )
    rejected = [rejected_rules(x.meta) for x in loads]
    if any(r != rejected[0] for r in rejected):
        out.append(
            "Agreed rules were rejected in some loads only, so agreed counts cannot be compared "
            "directly: "
            + "; ".join(
                f"{x.job.job_id}: {', '.join(sorted(r)) or 'none'}"
                for x, r in zip(loads, rejected, strict=True)
            )
            + "."
        )
    for x in loads:
        if x.meta.profile and not is_confirmed(x.meta.profile):
            out.append(f"{x.job.job_id}: the profile was {agreement_text(x.meta.profile)}.")
        for fid, why in x.broken.items():
            out.append(f"{x.job.job_id} {fid} is left out: {why}.")
    created = [x.meta.created_at for x in loads]
    if created != sorted(created):
        out.append(
            "The jobs were not created in the order they are compared in. Check that they are "
            "listed oldest load first."
        )
    if not same_amounts and any(x.meta.mapping and x.meta.mapping.amounts for x in loads):
        out.append("The loads do not use the same amount columns, so no money bridge is shown.")
    return out


def compare_loads(jobs: list[Job]) -> Comparison:
    """Compare loads, oldest first, and write comparison.html and comparison.md into the
    folder of the last one."""
    if not MIN_LOADS <= len(jobs) <= MAX_LOADS:
        raise ValueError(f"Compare {MIN_LOADS} to {MAX_LOADS} jobs, oldest first.")
    if len({j.job_id for j in jobs}) != len(jobs):
        raise ValueError("Each job can be listed only once.")
    with _locked(jobs):
        metas = [j.load() for j in jobs]
        for j, m in zip(jobs, metas, strict=True):
            if m.diff is None or m.mapping is None:
                raise ValueError(f"{j.job_id} has no diff yet. Run run_diff on it first.")
        keys = [[k.source for k in m.mapping.keys] for m in metas if m.mapping]
        if any(k != keys[0] for k in keys):
            raise ValueError(
                "The jobs do not use the same source key columns in the same order, so their "
                "records cannot be matched: "
                + "; ".join(
                    f"{j.job_id}: {', '.join(map(quoted, k))}"
                    for j, k in zip(jobs, keys, strict=True)
                )
            )
        with ExitStack() as stack:
            loads = []
            for j, m in zip(jobs, metas, strict=True):
                con = stack.enter_context(sandbox(j.db_path, deterministic=True))
                broken = integrity(con, active(m.findings))
                live = [f for f in active(m.findings) if f.finding_id not in broken]
                loads.append(_Load(j, m, con, live, broken))
            result = _compare(loads)
        folder = jobs[-1].dir
        paths = (folder / "comparison.html", folder / "comparison.md")
        result.html, result.markdown = (str(p) for p in paths)
        write_text(paths[0], _html(result))
        write_text(paths[1], _markdown(result))
    return result


def _compare(loads: list[_Load]) -> Comparison:
    common, left_out = _common_columns([x.meta for x in loads])
    scope = _in_scope(common)
    amounts = [x.meta.mapping.amounts for x in loads if x.meta.mapping]
    same_amounts = all(a == amounts[0] for a in amounts)
    summaries = [
        _summary(
            x,
            scope,
            job_bridge(x.con, x.meta, x.live) if same_amounts else None,
        )
        for x in loads
    ]
    latest = loads[-1]
    # Real and cosmetic findings count before agreed ones, here as everywhere else.
    agreed_ids = _class_ids(latest, "agreed") - (
        _class_ids(latest, "real") | _class_ids(latest, "cosmetic")
    )
    causes = []
    for cause in _causes(loads, scope):
        states = _states(loads, cause)
        now = cause.ids(len(loads) - 1)
        status, detail = _status(
            states,
            bool(now) and set(now) <= agreed_ids,
            [_already_there(x, now) for x in loads[:-1]] if now else [],
            _unconfirmed(latest.meta.profile),
        )
        causes.append(
            CauseComparison(
                title=cause.found[-1][1].title,
                status=status,
                detail=detail,
                found_as=[f"{loads[n].job.job_id} {f.finding_id}" for n, f in cause.found],
                states=states,
            )
        )
    return Comparison(
        loads=summaries,
        causes=causes,
        agreed=[
            AgreedInLatest(
                rule_id=r.rule_id,
                type=r.type,
                matched=r.matched,
                unconfirmed=_unconfirmed(latest.meta.profile),
                warning=r.warning,
            )
            for r in rule_results(latest.con, latest.meta)
            if not r.rejected and r.finding_id not in latest.broken
        ],
        left_out_columns=left_out,
        warnings=_warnings(loads, left_out, same_amounts),
    )


# --- output ------------------------------------------------------------------------------


def loads_table(c: Comparison) -> Table:
    header = ["Load", "Job", "Total", "Real", "Cosmetic", "Agreed", "Not explained", "Profile"]
    rows = [
        [
            str(i),
            x.job_id,
            f"{x.total:,}",
            f"{x.real:,}",
            f"{x.cosmetic:,}",
            f"{x.agreed:,}",
            f"{x.unexplained:,}",
            f"{x.profile_sha256[:12]} ({x.agreement})" if x.profile_sha256 else "none",
        ]
        for i, x in enumerate(c.loads, start=1)
    ]
    return header, rows


def _state_text(s: CauseState) -> str:
    if s.state == "open":
        return f"open ({s.mismatches:,})"
    return f"{s.state} ({s.still_different:,} still differ)" if s.still_different else s.state


def causes_table(c: Comparison) -> Table:
    """The causes, then the rules agreed in the latest load."""
    header = ["Cause", *[f"Load {i}" for i in range(1, len(c.loads) + 1)], "Status", "Detail"]
    rows = [[x.title, *map(_state_text, x.states), x.status, x.detail] for x in c.causes]
    blank = [""] * (len(c.loads) - 1)
    for a in c.agreed:
        detail = "matched nothing" if not a.matched else f"{a.matched:,} mismatches"
        detail += a.unconfirmed
        rows.append(
            [
                f"Agreed rule {a.rule_id} ({a.type})",
                *blank,
                f"{a.matched:,}",
                "agreed",
                " ".join([detail, a.warning]).strip(),
            ]
        )
    return header, rows


NOTES = [
    "Open: the cause's SQL returns rows. Clear: it returns none, and at least one affected "
    "record could be checked. Unknown: it returns none and nothing could be checked, or it does "
    "not run on that load.",
    "Affected records are those from the latest earlier load where the cause was open.",
    "This page lists what the data shows. It does not judge whether the data is ready.",
]


def _markdown(c: Comparison) -> str:
    lines = ["# Load comparison", "", *md_table(loads_table(c))]
    if c.warnings:
        lines += [*[f"- **Note:** {md(w)}" for w in c.warnings], ""]
    lines += ["## Causes", "", *md_table(causes_table(c)), *[f"- {md(n)}" for n in NOTES], ""]
    for i, x in enumerate(c.loads, start=1):
        if x.bridge:
            lines += [f"## Money bridge, load {i}", "", *md_table(bridge_table(x.bridge))]
            lines += [*[f"- {md(unparsed_text(u))}" for u in x.bridge.unparsed], ""]
    if any(x.bridge for x in c.loads):
        lines += [md(BRIDGE_NOTE), ""]
    return "\n".join(lines)


def _html(c: Comparison) -> str:
    def e(text: object) -> str:
        return html.escape(one_line(text))

    warnings = "".join(f"<p class='warn'>{e(w)}</p>" for w in c.warnings)
    bridges = "".join(
        f"<h2>Money bridge, load {i}</h2>{html_table(bridge_table(x.bridge))}<ul class='muted'>"
        + "".join(f"<li>{e(unparsed_text(u))}</li>" for u in x.bridge.unparsed)
        + "</ul>"
        for i, x in enumerate(c.loads, start=1)
        if x.bridge
    )
    if bridges:
        bridges += f"<p class='muted'>{e(BRIDGE_NOTE)}</p>"
    notes = "".join(f"<li>{e(n)}</li>" for n in NOTES)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Load comparison</title><style>{CSS}</style></head>
<body><main>
<h1>Load comparison</h1>
{html_table(loads_table(c))}
{warnings}
<h2>Causes</h2>
{html_table(causes_table(c))}
<ul class="muted">{notes}</ul>
{bridges}
<p class="muted">Generated by ReconAgent. Every count above comes from a SQL query, not from the model.</p>
</main></body></html>
"""
