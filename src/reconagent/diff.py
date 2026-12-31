"""Find every difference between source and target, and attach cheap explanations.

The result is one table, mismatches, with one row per difference:

    missing_in_target     a key in the source that the target does not have
    extra_in_target       a key in the target that the source does not have
    duplicate_key_source  a key that appears more than once in the source
    duplicate_key_target  a key that appears more than once in the target
    value_mismatch        same key on both sides, but a column holds a different value

The hints are counts from simple rules, such as "trimming spaces makes 96 of these equal".
They are facts the agent can build on, not conclusions. Deciding what they mean is the
agent's job, and proving it is the verifier's.
"""

from __future__ import annotations

import duckdb

from .loader import check_reserved
from .models import (
    ColumnDiff,
    ColumnPair,
    CrossColumnHint,
    DiffSummary,
    ExamplePair,
    GroupHint,
    Mapping,
)
from .money import build_effects
from .sql import clip, date_formats_sql, one, qi, ql

EXAMPLE_CHARS = 200


def _short(value: str | None) -> str | None:
    return None if value is None else clip(value, EXAMPLE_CHARS)


KINDS = [
    "missing_in_target",
    "extra_in_target",
    "duplicate_key_source",
    "duplicate_key_target",
    "value_mismatch",
    "null_key_source",
    "null_key_target",
]

TABLES_NOTE = (
    "Tables for run_sql: src and tgt (the raw files, every value is text); src_keyed and "
    "tgt_keyed (the same rows plus _key, the record key as text); mismatches(mismatch_id, kind, "
    "record_key, source_column, target_column, source_value, target_value, detail). kind is one "
    "of missing_in_target, extra_in_target, duplicate_key_source, duplicate_key_target, "
    "value_mismatch, null_key_source, null_key_target. mismatch_id is "
    "'value:<key>:<source column>', 'missing:<key>', 'extra:<key>', 'dup_src:<key>', "
    "'dup_tgt:<key>', or 'null_src:<row>' / 'null_tgt:<row>' for rows with an empty key. "
    "To see the full source row behind a mismatch, join src_keyed ON src_keyed._key = "
    "mismatches.record_key. Evidence SQL for a finding must return a mismatch_id column, use "
    "only these tables, and give the same rows on every run."
)

GROUP_HINT_MAX_DISTINCT = 50


def _key_expr(columns: list[str]) -> str:
    """The record key as text.

    Composite keys join their parts with '|' after escaping '\\' and '|' inside each part, so
    the encoding is one-to-one: ('a|b', 'c') in one file can never collide with ('a', 'b|c')
    in the other. Keys without those characters read exactly as before. A composite key with
    any empty part counts as no key at all, so NULL and '' can never produce the same key.
    """
    if len(columns) == 1:
        return qi(columns[0])
    any_null = " OR ".join(f"{qi(c)} IS NULL" for c in columns)
    parts = ", ".join(f"replace(replace({qi(c)}, '\\', '\\\\'), '|', '\\|')" for c in columns)
    return f"CASE WHEN {any_null} THEN NULL ELSE concat_ws('|', {parts}) END"


def check_columns(mapping: Mapping, source_cols: list[str], target_cols: list[str]) -> None:
    missing = [p.source for p in mapping.keys + mapping.compare if p.source not in source_cols]
    missing += [p.target for p in mapping.keys + mapping.compare if p.target not in target_cols]
    if missing:
        raise ValueError(f"Unknown columns in mapping: {sorted(set(missing))}")
    sources = [p.source for p in mapping.compare]
    repeated = sorted({s for s in sources if sources.count(s) > 1})
    if repeated:
        raise ValueError(f"Each source column can be compared once. Repeated: {repeated}")


def run_diff(con: duckdb.DuckDBPyConnection, mapping: Mapping) -> DiffSummary:
    src_keys = [p.source for p in mapping.keys]
    tgt_keys = [p.target for p in mapping.keys]
    for table in ("src", "tgt"):  # a job loaded by an earlier version was not checked for this
        check_reserved([str(r[0]) for r in con.execute(f"DESCRIBE {table}").fetchall()])
    con.execute(
        f"CREATE OR REPLACE TABLE src_keyed AS SELECT {_key_expr(src_keys)} AS _key, * FROM src"
    )
    con.execute(
        f"CREATE OR REPLACE TABLE tgt_keyed AS SELECT {_key_expr(tgt_keys)} AS _key, * FROM tgt"
    )
    con.execute(
        """
        CREATE OR REPLACE TABLE mismatches (
            mismatch_id VARCHAR NOT NULL,
            kind VARCHAR NOT NULL,
            record_key VARCHAR,
            source_column VARCHAR,
            target_column VARCHAR,
            source_value VARCHAR,
            target_value VARCHAR,
            detail VARCHAR
        )
        """
    )

    # Verified evidence ids are frozen here by the verifier; a new diff starts with none.
    con.execute(
        "CREATE OR REPLACE TABLE evidence (finding_id VARCHAR NOT NULL, mismatch_id VARCHAR NOT NULL)"
    )

    # A key most rows share hides almost every difference: values are only compared for keys
    # that appear once, so a constant key would leave a near-empty mismatch list.
    dup_rows: dict[str, int] = {}
    for table, side in (("src_keyed", "source"), ("tgt_keyed", "target")):
        total = int(one(con, f"SELECT count(*) FROM {table}")[0])
        shared = int(
            one(
                con,
                f"SELECT coalesce(sum(n), 0) FROM (SELECT count(*) AS n FROM {table} "
                "WHERE _key IS NOT NULL GROUP BY _key HAVING count(*) > 1)",
            )[0]
        )
        dup_rows[side] = shared
        if total and shared > 0.5 * total:
            raise ValueError(
                f"The key does not identify records: {shared:,} of {total:,} {side} rows share a "
                "key value, so their values cannot be compared. Choose a key that is unique, or "
                "a composite key."
            )

    # Rows with no key cannot be matched at all. They are differences too, so they get
    # their own mismatch rows and count towards what still needs explaining.
    for table, prefix, kind in (
        ("src_keyed", "null_src", "null_key_source"),
        ("tgt_keyed", "null_tgt", "null_key_target"),
    ):
        con.execute(
            f"""
            INSERT INTO mismatches
            SELECT '{prefix}:' || rowid, '{kind}', NULL, NULL, NULL, NULL, NULL,
                   'record key is empty'
            FROM {table} WHERE _key IS NULL
            """
        )

    for table, prefix, kind in (
        ("src_keyed", "dup_src", "duplicate_key_source"),
        ("tgt_keyed", "dup_tgt", "duplicate_key_target"),
    ):
        con.execute(
            f"""
            INSERT INTO mismatches
            SELECT '{prefix}:' || _key, '{kind}', _key, NULL, NULL, NULL, NULL,
                   count(*) || ' rows share this key'
            FROM {table} WHERE _key IS NOT NULL
            GROUP BY _key HAVING count(*) > 1
            """
        )

    for this, other, prefix, kind in (
        ("src_keyed", "tgt_keyed", "missing", "missing_in_target"),
        ("tgt_keyed", "src_keyed", "extra", "extra_in_target"),
    ):
        con.execute(
            f"""
            INSERT INTO mismatches
            SELECT '{prefix}:' || a._key, '{kind}', a._key, NULL, NULL, NULL, NULL, NULL
            FROM (SELECT DISTINCT _key FROM {this} WHERE _key IS NOT NULL) AS a
            WHERE NOT EXISTS (SELECT 1 FROM {other} AS b WHERE b._key = a._key)
            """
        )

    # Values are only compared for keys that appear exactly once on each side.
    # A duplicated key has no single "right" row to compare against.
    for name, table in (("u_src", "src_keyed"), ("u_tgt", "tgt_keyed")):
        con.execute(
            f"""
            CREATE OR REPLACE TEMP VIEW {name} AS
            SELECT * FROM {table} WHERE _key IN (
                SELECT _key FROM {table} WHERE _key IS NOT NULL
                GROUP BY _key HAVING count(*) = 1)
            """
        )
    matched = int(one(con, "SELECT count(*) FROM u_src s JOIN u_tgt t ON s._key = t._key")[0])

    key_pairs = {(p.source, p.target) for p in mapping.keys}
    compare = [p for p in mapping.compare if (p.source, p.target) not in key_pairs]
    for p in compare:
        sc, tc = qi(p.source), qi(p.target)
        con.execute(
            f"""
            INSERT INTO mismatches
            SELECT 'value:' || s._key || ':' || {ql(p.source)}, 'value_mismatch', s._key,
                   {ql(p.source)}, {ql(p.target)}, s.{sc}, t.{tc}, NULL
            FROM u_src s JOIN u_tgt t ON s._key = t._key
            WHERE s.{sc} IS DISTINCT FROM t.{tc}
            """
        )

    # Every mismatch must have its own id, or a verified count could cover the wrong rows.
    clash = con.execute(
        "SELECT mismatch_id FROM mismatches GROUP BY 1 HAVING count(*) > 1 LIMIT 1"
    ).fetchone()
    if clash:
        raise ValueError(
            f"Two differences share the id {clash[0]!r}. Key values or column names that "
            "contain ':' can cause this. Rename the column or choose another key."
        )

    build_effects(con, mapping)

    by_kind = dict.fromkeys(KINDS, 0)
    for kind, n in con.execute("SELECT kind, count(*) FROM mismatches GROUP BY kind").fetchall():
        by_kind[str(kind)] = int(n)

    columns = [_column_diff(con, p) for p in compare]
    group_hints: list[GroupHint] = []
    group_hints += _group_hints(
        con, "missing_in_target", "src_keyed", [c for c in _cols(con, "src")]
    )
    group_hints += _group_hints(con, "extra_in_target", "tgt_keyed", [c for c in _cols(con, "tgt")])
    group_hints += _group_hints(con, "duplicate_key_target", "tgt_keyed", _cols(con, "tgt"))

    return DiffSummary(
        source_rows=int(one(con, "SELECT count(*) FROM src")[0]),
        target_rows=int(one(con, "SELECT count(*) FROM tgt")[0]),
        source_null_keys=int(one(con, "SELECT count(*) FROM src_keyed WHERE _key IS NULL")[0]),
        target_null_keys=int(one(con, "SELECT count(*) FROM tgt_keyed WHERE _key IS NULL")[0]),
        matched_keys=matched,
        total_mismatches=sum(by_kind.values()),
        by_kind=by_kind,
        columns=[c for c in columns if c.mismatches > 0],
        rows_under_duplicate_keys_source=dup_rows["source"],
        rows_under_duplicate_keys_target=dup_rows["target"],
        cross_column_hints=_cross_column_hints(
            con, [p for p, c in zip(compare, columns, strict=True) if c.mismatches > 0]
        ),
        group_hints=group_hints,
        key_normalization_matches=_key_normalization_matches(con),
        tables=TABLES_NOTE,
    )


def _cols(con: duckdb.DuckDBPyConnection, table: str) -> list[str]:
    return [str(r[0]) for r in con.execute(f"DESCRIBE {table}").fetchall()]


def _column_diff(con: duckdb.DuckDBPyConnection, pair: ColumnPair) -> ColumnDiff:
    fmts = date_formats_sql()
    s, t = "trim(source_value)", "trim(target_value)"
    where = f"kind = 'value_mismatch' AND source_column = {ql(pair.source)}"
    # Each rule after the first only counts rows that trimming alone does not explain,
    # so one cause (trailing spaces) does not show up under three different hints.
    beyond_trim = f"{s} <> {t}"
    s_num, t_num = f"TRY_CAST({s} AS DOUBLE)", f"TRY_CAST({t} AS DOUBLE)"
    cut_off = (
        f"{beyond_trim} AND {s_num} IS NULL AND length({t}) < length({s}) AND starts_with({s}, {t})"
    )
    row = one(
        con,
        f"""
        SELECT
            count(*),
            count(*) FILTER (WHERE {s} = {t}),
            count(*) FILTER (WHERE {beyond_trim} AND lower({s}) = lower({t})),
            count(*) FILTER (WHERE {beyond_trim} AND {s_num} = {t_num}),
            count(*) FILTER (WHERE {s_num} <> {t_num} AND abs({s_num} - {t_num}) <= 0.005000001),
            count(*) FILTER (WHERE {beyond_trim}
                             AND try_strptime({s}, {fmts}) = try_strptime({t}, {fmts})),
            count(*) FILTER (WHERE {beyond_trim} AND ltrim({s}, '0') = ltrim({t}, '0')),
            count(*) FILTER (WHERE {cut_off}),
            coalesce(max(length({t})) FILTER (WHERE {cut_off}), 0),
            count(*) FILTER (WHERE source_value IS NULL),
            count(*) FILTER (WHERE target_value IS NULL)
        FROM mismatches WHERE {where}
        """,
    )
    names = [
        "same_after_trim",
        "same_ignoring_case",
        "same_number",
        "numbers_within_0_005",
        "same_date_other_format",
        "same_without_leading_zeros",
        "target_is_cut_off_source",
        "cut_off_max_length",
        "source_is_null",
        "target_is_null",
    ]
    total = int(row[0])
    hints = {n: int(v) for n, v in zip(names, row[1:], strict=True) if v}

    ratio = con.execute(
        f"""
        SELECT r, count(*) AS n FROM (
            SELECT round(TRY_CAST({s} AS DOUBLE) / NULLIF(TRY_CAST({t} AS DOUBLE), 0), 6) AS r
            FROM mismatches WHERE {where})
        WHERE r IS NOT NULL AND r <> 1
        GROUP BY r ORDER BY n DESC LIMIT 1
        """
    ).fetchone()
    if ratio and ratio[1] >= 3 and ratio[1] >= 0.2 * total:
        hints[f"source_divided_by_target_is_{ratio[0]:g}"] = int(ratio[1])

    examples = con.execute(
        f"SELECT record_key, source_value, target_value FROM mismatches WHERE {where} "
        "ORDER BY hash(mismatch_id) LIMIT 3"
    ).fetchall()
    return ColumnDiff(
        source_column=pair.source,
        target_column=pair.target,
        mismatches=total,
        hints=hints,
        examples=[
            ExamplePair(
                record_key=clip(k, EXAMPLE_CHARS), source_value=_short(a), target_value=_short(b)
            )
            for k, a, b in examples
        ],
    )


def _group_hints(
    con: duckdb.DuckDBPyConnection, kind: str, table: str, columns: list[str]
) -> list[GroupHint]:
    """Values that most rows in a group share but few other rows do (e.g. status = BLOCKED)."""
    group_total = int(
        one(con, f"SELECT count(DISTINCT record_key) FROM mismatches WHERE kind = {ql(kind)}")[0]
    )
    if group_total == 0:
        return []
    all_keys = int(one(con, f"SELECT count(DISTINCT _key) FROM {table}")[0])
    hints: list[GroupHint] = []
    for col in columns:
        if col == "_key":
            continue
        c = qi(col)
        if int(one(con, f"SELECT count(DISTINCT {c}) FROM {table}")[0]) > GROUP_HINT_MAX_DISTINCT:
            continue
        rows = con.execute(
            f"""
            WITH g AS (SELECT DISTINCT record_key FROM mismatches WHERE kind = {ql(kind)})
            SELECT k.{c},
                   count(DISTINCT k._key) FILTER (WHERE k._key IN (SELECT record_key FROM g)),
                   count(DISTINCT k._key)
            FROM {table} k GROUP BY 1 ORDER BY 2 DESC LIMIT 3
            """
        ).fetchall()
        for value, in_group, total in rows:
            share_in_group = in_group / group_total
            share_overall = total / all_keys if all_keys else 1.0
            if in_group >= 2 and share_in_group >= 0.8 and share_overall <= 0.5:
                hints.append(
                    GroupHint(
                        kind=kind,  # type: ignore[arg-type]
                        column=col,
                        value=_short(value),
                        rows_in_group_with_value=int(in_group),
                        rows_in_group=group_total,
                        all_rows_with_value=int(total),
                    )
                )
    return hints


CROSS_COLUMN_MAX = 15


def _cross_column_hints(
    con: duckdb.DuckDBPyConnection, pairs: list[ColumnPair]
) -> list[CrossColumnHint]:
    """For each pair of mismatching columns A and B: on how many records where both differ
    did the source value of A arrive in target column B? Two columns swapped shows up in
    both directions. Per-column investigation would otherwise split it into two findings."""
    hints: list[CrossColumnHint] = []
    pairs = pairs[:CROSS_COLUMN_MAX]
    for a in pairs:
        for b in pairs:
            if a.source == b.source:
                continue
            sa, tb = f"s.{qi(a.source)}", f"t.{qi(b.target)}"
            rows = int(
                one(
                    con,
                    f"""
                    SELECT count(*)
                    FROM (SELECT record_key FROM mismatches
                          WHERE kind = 'value_mismatch' AND source_column = {ql(a.source)}) ma
                    JOIN (SELECT record_key FROM mismatches
                          WHERE kind = 'value_mismatch' AND source_column = {ql(b.source)}) mb
                      ON ma.record_key = mb.record_key
                    JOIN src_keyed s ON s._key = ma.record_key
                    JOIN tgt_keyed t ON t._key = ma.record_key
                    WHERE trim({tb}) = trim({sa})
                       OR TRY_CAST(trim({tb}) AS DOUBLE) = TRY_CAST(trim({sa}) AS DOUBLE)
                    """,
                )[0]
            )
            if rows >= 2:
                hints.append(
                    CrossColumnHint(
                        source_column=a.source,
                        found_in_target_column=b.target,
                        instead_of_target_column=a.target,
                        rows=rows,
                    )
                )
    return hints


def _key_normalization_matches(con: duckdb.DuckDBPyConnection) -> int:
    norm = "lower(ltrim(trim({}), '0'))"
    return int(
        one(
            con,
            f"""
            SELECT count(*) FROM mismatches m
            WHERE m.kind = 'missing_in_target' AND EXISTS (
                SELECT 1 FROM mismatches e
                WHERE e.kind = 'extra_in_target'
                  AND {norm.format("e.record_key")} = {norm.format("m.record_key")})
            """,
        )[0]
    )
