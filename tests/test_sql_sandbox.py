from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from reconagent.sql import SQLRejected, run_readonly


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "t.duckdb"
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE t AS SELECT range AS n FROM range(10)")
    con.close()
    return path


def test_select_works_and_limits_rows(db: Path) -> None:
    result = run_readonly(db, "SELECT n FROM t ORDER BY n", limit=3)
    assert result.columns == ["n"]
    assert result.rows == [[0], [1], [2]]
    assert result.truncated


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT count(*) AS c FROM t; -- done",
        "SELECT count(*) AS c FROM t -- trailing comment",
        "SELECT count(*) AS c FROM t /* ; */ ;",
        "SELECT count(*) AS c FROM t WHERE ';' <> 'x;y'",
    ],
)
def test_semicolons_and_comments_are_handled(db: Path, sql: str) -> None:
    result = run_readonly(db, sql)
    assert result.rows == [[10]]


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE t",
        "CREATE TABLE x AS SELECT 1",
        "INSERT INTO t VALUES (1)",
        "SELECT 1; SELECT 2",
        "COPY t TO 'out.csv'",
        "SELECT * FROM read_csv('C:/Windows/win.ini')",
        "ATTACH 'other.duckdb'",
        "SET enable_external_access = true",
        "INSTALL httpfs",
    ],
)
def test_unsafe_sql_is_rejected(db: Path, sql: str) -> None:
    with pytest.raises(SQLRejected):
        run_readonly(db, sql)


def test_file_reads_blocked_even_inside_a_select(db: Path, tmp_path: Path) -> None:
    secret = tmp_path / "secret.csv"
    secret.write_text("a\n1\n")
    with pytest.raises(SQLRejected):
        run_readonly(db, f"SELECT * FROM read_csv('{secret.as_posix()}')")


def test_slow_query_is_stopped(db: Path) -> None:
    with pytest.raises(SQLRejected, match="stopped"):
        run_readonly(db, "SELECT count(*) FROM range(100000000000) a", timeout_s=0.5)
