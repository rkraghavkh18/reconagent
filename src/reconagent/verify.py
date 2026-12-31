"""Check every finding by running its evidence SQL once, freeze the result, and count from it.

A finding is only saved if its evidence query:
- passes the evidence policy (a deterministic, read-only SELECT over the job's tables),
- has a canonical form (DuckDB's regeneration from its parse tree) that is a fixed point and
  returns exactly the same ids, so what is stored and shown is exactly what was verified,
- returns a mismatch_id column with only existing ids, each once,
- returns exactly as many ids as the finding claims, with the same fingerprint every run.

The verified ids are then frozen in the job database (table `evidence`). Coverage, overlaps,
scores and the report all count from those frozen sets and never re-run evidence to decide
what is explained. The report re-runs each canonical query only to check that it still
matches its frozen fingerprint.

The model can still be wrong about why those rows differ. Catching that is the reviewer's
job. But it cannot invent counts, because the counts come from SQL, checked and frozen.
"""

from __future__ import annotations

from pathlib import Path

import duckdb

from .jobs import Job
from .models import AmountEffect, Coverage, Finding, FindingInput, JobMeta, Verification
from .money import finding_class, finding_effects
from .sql import SQLRejected, canonical, check_select, execute, sandbox, wrap

EVIDENCE_DDL = "CREATE TABLE IF NOT EXISTS evidence (finding_id VARCHAR NOT NULL, mismatch_id VARCHAR NOT NULL)"


def evidence_ids_sql(body: str) -> str:
    return f"SELECT DISTINCT CAST(q.mismatch_id AS VARCHAR) AS mismatch_id FROM {wrap(body)} AS q"


def active(findings: list[Finding]) -> list[Finding]:
    """Findings that count. The user's own decision always wins. Without one, a reviewer's
    reject takes the finding out."""
    return [
        f
        for f in findings
        if f.decision == "accepted"
        or (f.decision == "pending" and not (f.review and f.review.verdict == "reject"))
    ]


def valid_body(con: duckdb.DuckDBPyConnection, finding: Finding) -> str | None:
    """The finding's evidence if it still passes every check, else None. Stored findings are
    re-checked rather than trusted, in case job.json was edited by hand."""
    try:
        return check_select(con, finding.evidence_sql, evidence=True)
    except SQLRejected:
        return None


def fingerprint(con: duckdb.DuckDBPyConnection, body: str) -> tuple[int, int]:
    """Count and order-independent hash of the ids a query returns."""
    row = execute(
        con,
        f"SELECT count(*), coalesce(bit_xor(hash(mismatch_id)), 0) FROM ({evidence_ids_sql(body)})",
        60,
    )[1][0]
    return int(row[0]), int(row[1])


def frozen_fingerprint(con: duckdb.DuckDBPyConnection, finding_id: str) -> tuple[int, int]:
    row = con.execute(
        "SELECT count(*), coalesce(bit_xor(hash(mismatch_id)), 0) FROM evidence "
        "WHERE finding_id = ?",
        [finding_id],
    ).fetchone()
    assert row is not None
    return int(row[0]), int(row[1])


def _has_evidence_table(con: duckdb.DuckDBPyConnection) -> bool:
    row = con.execute(
        "SELECT count(*) FROM duckdb_tables() WHERE table_name = 'evidence'"
    ).fetchone()
    return bool(row and row[0])


def _ids_of(findings: list[Finding]) -> list[str]:
    return [f.finding_id for f in findings]


def coverage(con: duckdb.DuckDBPyConnection, findings: list[Finding]) -> Coverage:
    """How much is explained, counted only from frozen, verified id sets."""
    live = active(findings)
    total = int(execute(con, "SELECT count(*) FROM mismatches")[1][0][0])
    have = _has_evidence_table(con)

    def explained_ids(subset: list[Finding]) -> str:
        if not have or not subset:
            return "SELECT NULL::VARCHAR AS mismatch_id WHERE false"
        ids = ", ".join("'" + i.replace("'", "''") + "'" for i in _ids_of(subset))
        return (
            "SELECT DISTINCT e.mismatch_id FROM evidence e JOIN mismatches m "
            f"ON m.mismatch_id = e.mismatch_id WHERE e.finding_id IN ({ids})"
        )

    def count(sql: str) -> int:
        return int(execute(con, f"SELECT count(*) FROM ({sql})", 60)[1][0][0])

    all_sql = explained_ids(live)
    real_sql = explained_ids([f for f in live if finding_class(f) == "real"])
    cosmetic_sql = explained_ids([f for f in live if finding_class(f) == "cosmetic"])
    judged_sql = explained_ids([f for f in live if finding_class(f) != "agreed"])
    agreed_sql = explained_ids([f for f in live if finding_class(f) == "agreed"])
    # Real beats cosmetic and cosmetic beats agreed (the same order as money.CLASS_RANK), so
    # the headline always adds up: real + cosmetic + agreed + unexplained = total.
    cosmetic_only = f"SELECT mismatch_id FROM ({cosmetic_sql}) AS c EXCEPT SELECT mismatch_id FROM ({real_sql}) AS r"
    agreed_only = f"SELECT mismatch_id FROM ({agreed_sql}) AS a EXCEPT SELECT mismatch_id FROM ({judged_sql}) AS j"
    not_explained = f"WHERE mismatch_id NOT IN ({all_sql})"
    by_kind = execute(
        con, f"SELECT kind, count(*) FROM mismatches {not_explained} GROUP BY 1 ORDER BY 2 DESC", 60
    )[1]
    by_col = execute(
        con,
        f"SELECT source_column, count(*) FROM mismatches {not_explained} "
        "AND kind = 'value_mismatch' GROUP BY 1 ORDER BY 2 DESC",
        60,
    )[1]
    explained = count(all_sql)
    return Coverage(
        total_mismatches=total,
        explained=explained,
        unexplained=total - explained,
        real_issue_mismatches=count(real_sql),
        cosmetic_mismatches=count(cosmetic_only),
        agreed_mismatches=count(agreed_only),
        unexplained_by_kind={str(k): int(n) for k, n in by_kind},
        unexplained_by_column={str(c): int(n) for c, n in by_col},
    )


def _next_id(meta: JobMeta) -> str:
    numbers = [int(f.finding_id[1:]) for f in meta.findings if f.finding_id[1:].isdigit()]
    return f"F{max(numbers, default=0) + 1}"


def _freeze(db_path: Path, finding_id: str, ids: list[str]) -> None:
    con = duckdb.connect(str(db_path))
    try:
        con.execute("SET enable_external_access = false")
        con.execute(EVIDENCE_DDL)
        con.execute("DELETE FROM evidence WHERE finding_id = ?", [finding_id])
        con.execute("INSERT INTO evidence SELECT ?, unnest(?::VARCHAR[])", [finding_id, ids])
    finally:
        con.close()


def verify_and_save(
    job: Job,
    meta: JobMeta,
    finding: FindingInput,
    replace_id: str | None = None,
    agreed_rule: str = "",
) -> Verification:
    """agreed_rule is passed only by engine.diff, for a rule of the customer profile."""
    if meta.diff is None:
        raise ValueError("Run run_diff before submitting findings.")
    if replace_id:
        old = next((f for f in meta.findings if f.finding_id == replace_id), None)
        if old is None:
            raise ValueError(f"No finding {replace_id!r} to replace.")
        if old.origin == "agreed":
            raise ValueError(
                f"{replace_id} comes from the customer profile and cannot be replaced. Submit a "
                "new finding instead; a real or cosmetic finding counts before an agreed one."
            )
        if old.decision != "pending":
            raise ValueError(
                f"{replace_id} already has the user's decision ({old.decision}). Submit a new "
                "finding instead; the user will decide on it separately."
            )
    if "$" in finding.evidence_sql:
        raise ValueError(
            "Evidence may not contain '$' (dollar-quoted strings parse differently in other "
            "tools). Use ordinary quotes."
        )

    problems: list[str] = []
    overlaps: dict[str, int] = {}
    actual: int | None = None
    kinds: list[str] = []
    ids: list[str] = []
    canon = ""
    fp: tuple[int, int] = (0, 0)

    with sandbox(job.db_path, deterministic=True) as con:
        body: str | None = None
        try:
            body = check_select(con, finding.evidence_sql, evidence=True)
            columns, _ = execute(con, f"SELECT * FROM {wrap(body)} AS q LIMIT 0")
            if "mismatch_id" not in columns:
                problems.append("The evidence SQL must return a column named mismatch_id.")
                body = None
        except SQLRejected as exc:
            problems.append(str(exc))
            body = None

        if body is not None:
            # Store and show the query exactly as DuckDB understands it. It must be a fixed
            # point of the round trip and return the same ids, or it is refused.
            try:
                canon = canonical(con, body)
                stable_text = canonical(con, canon) == canon
                check_select(con, canon, evidence=True)
                fp = fingerprint(con, canon)
                same_rows = fp == fingerprint(con, body) == fingerprint(con, canon)
            except SQLRejected as exc:
                problems.append(f"The evidence could not be normalised: {exc}")
                body = None
            else:
                if not (stable_text and same_rows):
                    problems.append(
                        "The evidence changes meaning or rows when DuckDB regenerates it, or "
                        "returns different rows on each run, so it cannot be verified. Write a "
                        "plainer query."
                    )
                    body = None

        if body is not None:
            stats = execute(
                con,
                f"""
                SELECT count(*), count(DISTINCT q.mismatch_id),
                       count(*) FILTER (WHERE q.mismatch_id NOT IN
                                        (SELECT mismatch_id FROM mismatches))
                FROM {wrap(canon)} AS q
                """,
                60,
            )[1][0]
            rows, distinct, unknown = (int(v) for v in stats)
            actual = distinct
            if distinct == 0:
                problems.append("The evidence returns no rows.")
            if unknown:
                problems.append(f"{unknown} returned ids are not in the mismatches table.")
            if rows != distinct:
                problems.append(
                    f"The evidence returns duplicate ids ({rows} rows, {distinct} distinct). "
                    "Use SELECT DISTINCT."
                )
            if distinct != finding.claimed_count:
                problems.append(
                    f"You claimed {finding.claimed_count} but the evidence returns {distinct}."
                )
            ids = [str(r[0]) for r in execute(con, evidence_ids_sql(canon), 120)[1]]
            kinds = [
                str(r[0])
                for r in con.execute(
                    "SELECT DISTINCT kind FROM mismatches WHERE mismatch_id IN "
                    "(SELECT unnest(?::VARCHAR[])) ORDER BY 1",
                    [ids],
                ).fetchall()
            ]
            if _has_evidence_table(con):
                others = [f for f in active(meta.findings) if f.finding_id != replace_id]
                for fid, shared in con.execute(
                    "SELECT finding_id, count(*) FROM evidence WHERE finding_id IN "
                    "(SELECT unnest(?::VARCHAR[])) AND mismatch_id IN (SELECT unnest(?::VARCHAR[])) "
                    "GROUP BY 1 ORDER BY 1",
                    [_ids_of(others), ids],
                ).fetchall():
                    overlaps[str(fid)] = int(shared)

    verified = body is not None and not problems
    notes = list(problems)
    if overlaps:
        notes.append(
            "Shares mismatches with "
            + ", ".join(f"{k} ({v})" for k, v in overlaps.items())
            + ". Check the causes do not double count."
        )

    saved_id: str | None = None
    if verified and actual is not None:
        saved_id = replace_id or _next_id(meta)
        _freeze(job.db_path, saved_id, ids)
        saved = Finding(
            **{**finding.model_dump(), "evidence_sql": canon},
            finding_id=saved_id,
            origin="agreed" if agreed_rule else "investigated",
            agreed_rule=agreed_rule,
            verified_count=actual,
            evidence_fingerprint=f"{fp[0]}:{fp[1]}",
            kinds=kinds,
            verifier_notes=notes,
        )
        if replace_id:
            meta.findings = [saved if f.finding_id == replace_id else f for f in meta.findings]
        else:
            meta.findings.append(saved)
        job.save(meta)

    with sandbox(job.db_path, deterministic=True) as con:
        cov = coverage(con, meta.findings)
        amounts: list[AmountEffect] = (
            finding_effects(con, meta.mapping, [saved_id])[saved_id] if saved_id else []
        )
    return Verification(
        verified=verified,
        finding_id=saved_id,
        claimed_count=finding.claimed_count,
        actual_count=actual,
        notes=notes,
        overlaps=overlaps,
        coverage=cov,
        amounts=amounts,
    )
