"""Check every finding by running its evidence SQL, and track how much is explained.

A finding is only saved if its evidence query:
- is a single read-only SELECT that returns a mismatch_id column,
- returns only ids that exist in the mismatches table, each once,
- returns exactly as many ids as the finding claims.

The model can still be wrong about why those rows differ. Catching that is the
reviewer's job. But it cannot invent counts, because the counts come from SQL.
"""

from __future__ import annotations

import duckdb

from .jobs import Job
from .models import Coverage, Finding, FindingInput, JobMeta, Verification
from .sql import SQLRejected, check_select, execute, sandbox, wrap


def evidence_ids_sql(body: str) -> str:
    return f"SELECT DISTINCT q.mismatch_id FROM {wrap(body)} AS q"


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


def _union(con: duckdb.DuckDBPyConnection, findings: list[Finding]) -> str | None:
    bodies = [b for b in (valid_body(con, f) for f in findings) if b is not None]
    parts = [evidence_ids_sql(b) for b in bodies]
    return "\nUNION\n".join(parts) if parts else None


def fingerprint(con: duckdb.DuckDBPyConnection, body: str) -> tuple[int, int]:
    """Count and order-independent hash of the ids a query returns."""
    row = execute(
        con,
        f"SELECT count(*), coalesce(bit_xor(hash(mismatch_id)), 0) FROM ({evidence_ids_sql(body)})",
        60,
    )[1][0]
    return int(row[0]), int(row[1])


def _count_in(con: duckdb.DuckDBPyConnection, ids_sql: str | None) -> int:
    if ids_sql is None:
        return 0
    sql = f"SELECT count(*) FROM mismatches WHERE mismatch_id IN ({ids_sql})"
    return int(execute(con, sql, 60)[1][0][0])


def coverage(con: duckdb.DuckDBPyConnection, findings: list[Finding]) -> Coverage:
    live = active(findings)
    total = int(execute(con, "SELECT count(*) FROM mismatches")[1][0][0])
    explained_sql = _union(con, live)
    not_explained = f"WHERE mismatch_id NOT IN ({explained_sql})" if explained_sql else ""
    by_kind = execute(
        con, f"SELECT kind, count(*) FROM mismatches {not_explained} GROUP BY 1 ORDER BY 2 DESC", 60
    )[1]
    by_col = execute(
        con,
        f"SELECT source_column, count(*) FROM mismatches {not_explained} "
        f"{'AND' if not_explained else 'WHERE'} kind = 'value_mismatch' GROUP BY 1 ORDER BY 2 DESC",
        60,
    )[1]
    explained = _count_in(con, explained_sql)
    real_sql = _union(con, [f for f in live if f.real_issue])
    cosmetic_sql = _union(con, [f for f in live if not f.real_issue])
    if cosmetic_sql and real_sql:
        # A mismatch explained by both a real and a cosmetic finding counts as real, so the
        # headline numbers always add up: real + cosmetic + unexplained = total. Each side is
        # wrapped: UNION and EXCEPT share a precedence and would otherwise mix left to right.
        cosmetic_sql = (
            f"SELECT mismatch_id FROM (\n{cosmetic_sql}\n) AS c\nEXCEPT\n"
            f"SELECT mismatch_id FROM (\n{real_sql}\n) AS r"
        )
    return Coverage(
        total_mismatches=total,
        explained=explained,
        unexplained=total - explained,
        real_issue_mismatches=_count_in(con, real_sql),
        cosmetic_mismatches=_count_in(con, cosmetic_sql),
        unexplained_by_kind={str(k): int(n) for k, n in by_kind},
        unexplained_by_column={str(c): int(n) for c, n in by_col},
    )


def _next_id(meta: JobMeta) -> str:
    numbers = [int(f.finding_id[1:]) for f in meta.findings if f.finding_id[1:].isdigit()]
    return f"F{max(numbers, default=0) + 1}"


def verify_and_save(
    job: Job, meta: JobMeta, finding: FindingInput, replace_id: str | None = None
) -> Verification:
    if meta.diff is None:
        raise ValueError("Run run_diff before submitting findings.")
    if replace_id:
        old = next((f for f in meta.findings if f.finding_id == replace_id), None)
        if old is None:
            raise ValueError(f"No finding {replace_id!r} to replace.")
        if old.decision != "pending":
            raise ValueError(
                f"{replace_id} already has the user's decision ({old.decision}). Submit a new "
                "finding instead; the user will decide on it separately."
            )

    problems: list[str] = []
    overlaps: dict[str, int] = {}
    actual: int | None = None
    kinds: list[str] = []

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
            stats = execute(
                con,
                f"""
                SELECT count(*), count(DISTINCT q.mismatch_id),
                       count(*) FILTER (WHERE q.mismatch_id NOT IN
                                        (SELECT mismatch_id FROM mismatches))
                FROM {wrap(body)} AS q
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
            if fingerprint(con, body) != fingerprint(con, body):
                problems.append(
                    "The evidence returns different rows on each run, so it cannot be verified."
                )
            kinds = [
                str(r[0])
                for r in execute(
                    con,
                    f"SELECT DISTINCT m.kind FROM {wrap(body)} AS q "
                    "JOIN mismatches m ON m.mismatch_id = q.mismatch_id ORDER BY 1",
                )[1]
            ]
            for other in active(meta.findings):
                other_body = valid_body(con, other)
                if other.finding_id == replace_id or other_body is None:
                    continue
                shared = int(
                    execute(
                        con,
                        f"SELECT count(*) FROM ({evidence_ids_sql(body)} "
                        f"INTERSECT {evidence_ids_sql(other_body)})",
                        60,
                    )[1][0][0]
                )
                if shared:
                    overlaps[other.finding_id] = shared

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
            saved = Finding(
                **finding.model_dump(),
                finding_id=saved_id,
                verified_count=actual,
                kinds=kinds,
                verifier_notes=notes,
            )
            if replace_id:
                meta.findings = [saved if f.finding_id == replace_id else f for f in meta.findings]
            else:
                meta.findings.append(saved)
        cov = coverage(con, meta.findings)

    if saved_id:
        job.save(meta)
    return Verification(
        verified=verified,
        finding_id=saved_id,
        claimed_count=finding.claimed_count,
        actual_count=actual,
        notes=notes,
        overlaps=overlaps,
        coverage=cov,
    )
