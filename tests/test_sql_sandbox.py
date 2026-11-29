from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from reconagent.sql import SQLRejected, run_readonly


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "t.duckdb"
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE mismatches AS SELECT range AS n, 'id' || range AS mismatch_id FROM range(10)"
    )
    con.close()
    return path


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
    result = run_readonly(db, sql)
    assert result.rows == [[10]]


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE mismatches",
        "CREATE TABLE x AS SELECT 1",
        "INSERT INTO mismatches VALUES (1, 'x')",
        "SELECT 1; SELECT 2",
        "COPY mismatches TO 'out.csv'",
        "ATTACH 'other.duckdb'",
        "SET enable_external_access = true",
        "INSTALL httpfs",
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
        ("SELECT * FROM other_table", "Unknown table"),
        ("SELECT mismatch_id FROM mismatches WHERE random() < 0.5", "random"),
        ("SELECT mismatch_id, now() FROM mismatches", "now"),
        ("SELECT current_setting('threads')", "current_setting"),
        ("SELECT current_query()", "current_query"),
        ("SELECT getenv('HOME')", "getenv"),
        ("SELECT mismatch_id FROM mismatches USING SAMPLE 3", "Sampling"),
        ("SELECT mismatch_id FROM mismatches LIMIT 3", "ORDER BY"),
        ("WITH d AS (DELETE FROM mismatches RETURNING *) SELECT * FROM d", "plain SELECT"),
    ],
)
def test_parse_tree_check_rejects_unsafe_or_unstable_sql(db: Path, sql: str, reason: str) -> None:
    with pytest.raises(SQLRejected, match=reason):
        run_readonly(db, sql)


def test_limit_with_order_by_is_fine(db: Path) -> None:
    assert run_readonly(db, "SELECT n FROM mismatches ORDER BY n LIMIT 2").rows == [[0], [1]]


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
    con.execute("CREATE TABLE mismatches AS SELECT repeat('x', 50000) AS mismatch_id")
    con.close()
    cell = run_readonly(path, "SELECT mismatch_id FROM mismatches").rows[0][0]
    assert isinstance(cell, str) and len(cell) < 1100 and "more chars" in cell
