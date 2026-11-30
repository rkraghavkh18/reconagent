from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import duckdb
import pytest

from reconagent.sql import SQLRejected, check_select, run_readonly, sandbox


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "t.duckdb"
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE mismatches AS SELECT range AS n, 'id' || range AS mismatch_id, "
        "'value_mismatch' AS kind, '1.234' AS source_value, '1.23' AS target_value FROM range(10)"
    )
    for name in ("src", "tgt", "src_keyed", "tgt_keyed"):
        con.execute(f"CREATE TABLE {name} AS SELECT 'id1' AS _key, 'x' AS v")
    con.close()
    return path


@pytest.fixture
def evidence_con(db: Path) -> Iterator[duckdb.DuckDBPyConnection]:
    with sandbox(db, deterministic=True) as con:
        yield con


# --- exploration queries (run_sql): security rules ------------------------------------


def test_select_works_and_limits_rows(db: Path) -> None:
    result = run_readonly(db, "SELECT n FROM mismatches ORDER BY n", limit=3)
    assert result.columns == ["n"]
    assert result.rows == [[0], [1], [2]]
    assert result.truncated


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT count(*) AS c FROM mismatches; -- done",
        "SELECT count(*) AS c FROM mismatches -- trailing comment",
        "SELECT count(*) AS c FROM mismatches /* ; */ ;",
        "SELECT count(*) AS c FROM mismatches WHERE ';' <> 'x;y'",
        "WITH m AS (SELECT * FROM mismatches) SELECT count(*) AS c FROM m",
    ],
)
def test_semicolons_comments_and_ctes_are_handled(db: Path, sql: str) -> None:
    assert run_readonly(db, sql).rows == [[10]]


def test_exploration_may_use_limit(db: Path) -> None:
    assert len(run_readonly(db, "SELECT n FROM mismatches LIMIT 2").rows) == 2


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE mismatches",
        "CREATE TABLE x AS SELECT 1",
        "INSERT INTO mismatches VALUES (1, 'x', 'y', 'z', 'w')",
        "SELECT 1; SELECT 2",
        "COPY mismatches TO 'out.csv'",
        "ATTACH 'other.duckdb'",
        "SET enable_external_access = true",
        "INSTALL httpfs",
        "SHOW mismatches",
    ],
)
def test_statements_other_than_select_are_rejected(db: Path, sql: str) -> None:
    with pytest.raises(SQLRejected):
        run_readonly(db, sql)


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("SELECT * FROM read_csv('C:/Windows/win.ini')", "Table functions"),
        ("SELECT * FROM query('SELECT 1')", "Table functions"),
        ("SELECT path FROM duckdb_databases()", "Table functions"),
        ("SELECT * FROM information_schema.tables", "Unknown table"),
        ("SELECT * FROM pg_tables", "Unknown table"),
        ("SELECT * FROM other_table", "Unknown table"),
        ("SELECT current_setting('threads')", "environment"),
        ("SELECT current_query()", "environment"),
        ("SELECT current_query_id()", "environment"),
        ("SELECT getenv('HOME')", "environment"),
        ("SELECT CURRENT_USER", "environment"),
        ("SELECT ago(INTERVAL 1 DAY)", "not allowed"),
        ("SELECT pg_sleep(1)", "environment"),
        ("SELECT repeat('x', 1000000000)", "environment"),
        ("SELECT mismatch_id FROM mismatches USING SAMPLE 3", "Sampling"),
        ("WITH d AS (DELETE FROM mismatches RETURNING *) SELECT * FROM d", "plain SELECT"),
        ("WITH pg_tables AS (SELECT 1 AS x) SELECT * FROM pg_tables", "shadows"),
        ("WITH src AS (SELECT 1 AS x) SELECT * FROM src", "shadows"),
    ],
)
def test_security_rules_apply_to_every_query(db: Path, sql: str, reason: str) -> None:
    with pytest.raises(SQLRejected, match=reason):
        run_readonly(db, sql)


def test_file_reads_blocked_even_inside_a_select(db: Path, tmp_path: Path) -> None:
    secret = tmp_path / "secret.csv"
    secret.write_text("a\n1\n")
    with pytest.raises(SQLRejected):
        run_readonly(db, f"SELECT * FROM read_csv('{secret.as_posix()}')")


def test_slow_query_is_stopped(db: Path) -> None:
    with pytest.raises(SQLRejected, match="stopped"):
        run_readonly(
            db,
            "SELECT count(*) FROM mismatches a, mismatches b, mismatches c, "
            "mismatches d, mismatches e, mismatches f, mismatches g, mismatches h, "
            "mismatches i, mismatches j, mismatches k, mismatches l",
            timeout_s=0.5,
        )


def test_long_values_are_capped(tmp_path: Path) -> None:
    path = tmp_path / "big.duckdb"
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE mismatches AS SELECT lpad('x', 50000, 'x') AS mismatch_id")
    con.close()
    cell = run_readonly(path, "SELECT mismatch_id FROM mismatches").rows[0][0]
    assert isinstance(cell, str) and len(cell) < 1100 and "more chars" in cell


# --- evidence: determinism rules on top -----------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT mismatch_id FROM mismatches WHERE try_strptime(source_value, '%d.%m.%Y') IS NULL",
        "SELECT mismatch_id FROM mismatches WHERE length(split_part(source_value, '.', 2)) = 3",
        "SELECT mismatch_id FROM mismatches WHERE abs(CAST(source_value AS DOUBLE) - "
        "TRY_CAST(target_value AS DOUBLE)) <= 0.005000001",
        "SELECT mismatch_id FROM mismatches WHERE regexp_matches(source_value, '^[0-9]')",
        "WITH g AS (SELECT kind FROM mismatches GROUP BY kind HAVING count(*) > 1) "
        "SELECT mismatch_id FROM mismatches WHERE kind IN (SELECT kind FROM g)",
        "SELECT m.mismatch_id FROM mismatches m JOIN src_keyed s ON s._key = m.mismatch_id "
        "WHERE s.v = 'x'",
    ],
)
def test_ordinary_evidence_passes(evidence_con: duckdb.DuckDBPyConnection, sql: str) -> None:
    check_select(evidence_con, sql, evidence=True)


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("SELECT mismatch_id FROM mismatches WHERE random() < 0.5", "change between runs"),
        (
            "SELECT mismatch_id FROM mismatches WHERE now() > TIMESTAMP '2000-01-01'",
            "environment",
        ),
        # Round three: constructs that pick tied rows or change equality.
        ("SELECT mismatch_id COLLATE nocase AS mismatch_id FROM mismatches", "COLLATE"),
        ("SELECT DISTINCT ON (kind) mismatch_id FROM mismatches", "DISTINCT ON"),
        (
            "SELECT m.mismatch_id FROM mismatches m ASOF JOIN mismatches n ON m.n >= n.n",
            "ASOF",
        ),
        ("SELECT m.mismatch_id FROM mismatches m POSITIONAL JOIN mismatches n", "POSITIONAL"),
        (
            "SELECT arg_max_nulls_last(mismatch_id, n) AS mismatch_id FROM mismatches",
            "row order",
        ),
        (
            "SELECT mismatch_id FROM (SELECT mismatch_id, geomean(n) OVER () AS g "
            "FROM mismatches) WHERE g > 0",
            "Window",
        ),
        (
            "SELECT mismatch_id FROM mismatches WHERE CURRENT_TIMESTAMP > '2000-01-01'",
            "environment",
        ),
        ("SELECT first(mismatch_id) AS mismatch_id FROM mismatches", "row order"),
        ("SELECT any_value(mismatch_id) AS mismatch_id FROM mismatches", "row order"),
        (
            "SELECT mismatch_id FROM (SELECT mismatch_id, row_number() OVER () AS rn "
            "FROM mismatches) WHERE rn = 1",
            "Window",
        ),
        ("SELECT mismatch_id FROM mismatches ORDER BY mismatch_id LIMIT 1", "LIMIT"),
        ("SELECT mismatch_id FROM mismatches ORDER BY kind LIMIT 3", "LIMIT"),
        (
            "SELECT mismatch_id FROM mismatches WHERE age(TIMESTAMP '2000-01-01') IS NOT NULL",
            "row order",
        ),
        # A newline inside quoted text would let a shell split checks.sql differently.
        (
            "SELECT mismatch_id FROM mismatches WHERE len(['];\n.shell echo pwned']) = 1",
            "line breaks",
        ),
        # Bidi override characters can make evidence look like it tests something else.
        ("SELECT mismatch_id FROM mismatches WHERE kind = 'value\u202e_mismatch'", "invisible"),
    ],
)
def test_evidence_rules(evidence_con: duckdb.DuckDBPyConnection, sql: str, reason: str) -> None:
    with pytest.raises(SQLRejected, match=reason):
        check_select(evidence_con, sql, evidence=True)
