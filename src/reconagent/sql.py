"""SQL helpers, and the read-only sandbox for every query the agent writes.

The agent's SQL is untrusted input. It runs with four layers of protection:
1. exactly one statement, and it must be a SELECT;
2. a read-only connection, so the job database cannot change;
3. external access off and settings locked, so no file or network reads or writes;
4. a time limit and a row limit.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import duckdb

from .models import Cell, QueryResult

DATE_FORMATS = [
    "%Y-%m-%d",
    "%d.%m.%Y",
    "%d/%m/%Y",
    "%m/%d/%Y",
    "%Y%m%d",
    "%d-%m-%Y",
    "%Y/%m/%d",
]
MAX_ROWS = 500


class SQLRejected(ValueError):
    """The SQL is not allowed, does not parse, failed, or ran too long."""


def qi(name: str) -> str:
    """Quote an identifier such as a column name."""
    return '"' + name.replace('"', '""') + '"'


def ql(value: str) -> str:
    """Quote a string literal."""
    return "'" + value.replace("'", "''") + "'"


def date_formats_sql() -> str:
    return "[" + ", ".join(ql(f) for f in DATE_FORMATS) + "]"


def one(con: duckdb.DuckDBPyConnection, sql: str, params: list[Any] | None = None) -> Any:
    """Run a query that returns one row and return that row."""
    row = con.execute(sql, params or []).fetchone()
    if row is None:
        raise RuntimeError("Query returned no rows.")
    return row


@contextmanager
def sandbox(db_path: Path) -> Iterator[duckdb.DuckDBPyConnection]:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        con.execute("SET memory_limit = '2GB'")
        con.execute("SET threads = 2")
        con.execute("SET enable_external_access = false")
        con.execute("SET lock_configuration = true")
        yield con
    finally:
        con.close()


def _cut_terminator(sql: str) -> str:
    """Drop the first semicolon outside quotes and comments, and everything after it.

    Only called once DuckDB has confirmed the text is a single statement, so anything
    after that semicolon can only be whitespace or comments.
    """
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch in ("'", '"'):
            end = sql.find(ch, i + 1)
            while end != -1 and end + 1 < n and sql[end + 1] == ch:  # doubled quote escape
                end = sql.find(ch, end + 2)
            i = n if end == -1 else end + 1
        elif sql.startswith("--", i):
            end = sql.find("\n", i)
            i = n if end == -1 else end + 1
        elif sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
        elif ch == ";":
            return sql[:i]
        else:
            i += 1
    return sql


def check_select(con: duckdb.DuckDBPyConnection, sql: str) -> str:
    """Return the SQL, ready to use as a subquery, if it is a single SELECT."""
    if not sql.strip():
        raise SQLRejected("The SQL is empty.")
    try:
        statements = con.extract_statements(sql)
    except duckdb.Error as exc:
        raise SQLRejected(f"The SQL does not parse: {exc}") from exc
    if len(statements) != 1:
        raise SQLRejected("Send exactly one statement.")
    if statements[0].type != duckdb.StatementType.SELECT:
        raise SQLRejected("Only SELECT queries are allowed. WITH ... SELECT is fine.")
    body = _cut_terminator(sql).strip()
    if not body:
        raise SQLRejected("The SQL is empty.")
    return body


def execute(
    con: duckdb.DuckDBPyConnection, sql: str, timeout_s: float = 15.0
) -> tuple[list[str], list[tuple[Any, ...]]]:
    """Run SQL and stop it if it takes longer than timeout_s."""
    timer = threading.Timer(timeout_s, con.interrupt)
    timer.start()
    try:
        con.execute(sql)
        columns = [d[0] for d in con.description or []]
        rows = con.fetchall()
    except duckdb.InterruptException as exc:
        raise SQLRejected(f"The query ran longer than {timeout_s:g}s and was stopped.") from exc
    except duckdb.Error as exc:
        raise SQLRejected(f"The query failed: {exc}") from exc
    finally:
        timer.cancel()
    return columns, rows


def wrap(body: str) -> str:
    """Use agent SQL as a subquery. The newlines stop a trailing -- comment eating the ')'."""
    return f"(\n{body}\n)"


def to_cell(value: Any) -> Cell:
    if value is None or isinstance(value, bool | int | float | str):
        return value
    return str(value)


def run_readonly(db_path: Path, sql: str, limit: int = 100, timeout_s: float = 15.0) -> QueryResult:
    limit = max(1, min(limit, MAX_ROWS))
    with sandbox(db_path) as con:
        body = check_select(con, sql)
        columns, rows = execute(
            con, f"SELECT * FROM {wrap(body)} AS q LIMIT {limit + 1}", timeout_s
        )
    return QueryResult(
        columns=columns,
        rows=[[to_cell(v) for v in row] for row in rows[:limit]],
        truncated=len(rows) > limit,
    )
