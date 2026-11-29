"""SQL helpers, and the read-only sandbox for every query the agent writes.

The agent's SQL is untrusted input, and a verified finding must mean the same thing every
time its evidence runs. So agent SQL passes five layers:

1. exactly one statement, and DuckDB must classify it as a SELECT;
2. a check on DuckDB's own parse tree (json_serialize_sql): only plain SELECT nodes, only
   the job's five tables, no table functions, no sampling, no LIMIT without ORDER BY, and no
   functions whose result changes between runs or reveals the environment (random, now,
   current_setting, current_query, getenv, ...);
3. a read-only connection, so the job database cannot change;
4. external access off and settings locked, so no file or network reads or writes;
5. a time limit, a row limit and a cap on the size of each returned value.
"""

from __future__ import annotations

import json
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
MAX_CELL_CHARS = 1000

JOB_TABLES = frozenset({"src", "tgt", "src_keyed", "tgt_keyed", "mismatches"})
ALLOWED_NODES = frozenset({"SELECT_NODE", "SET_OPERATION_NODE", "RECURSIVE_CTE_NODE", "CTE_NODE"})
ALLOWED_TABLE_REFS = frozenset(
    {"BASE_TABLE", "JOIN", "SUBQUERY", "EMPTY", "EXPRESSION_LIST", "PIVOT", "SHOW_REF"}
)
# Functions whose result differs between runs, or that reveal or reach the environment.
DENIED_FUNCTIONS = frozenset(
    {
        "random",
        "setseed",
        "uuid",
        "gen_random_uuid",
        "uuidv4",
        "uuidv7",
        "now",
        "today",
        "current_date",
        "current_time",
        "current_timestamp",
        "get_current_time",
        "get_current_timestamp",
        "current_localtime",
        "current_localtimestamp",
        "localtime",
        "localtimestamp",
        "transaction_timestamp",
        "statement_timestamp",
        "current_setting",
        "current_query",
        "current_database",
        "current_catalog",
        "current_schema",
        "current_schemas",
        "current_user",
        "session_user",
        "user",
        "getenv",
        "version",
        "txid_current",
        "nextval",
        "currval",
        "query",
        "query_table",
        "json_execute_serialized_sql",
        "json_deserialize_sql",
        "json_serialize_sql",
        "json_serialize_plan",
    }
)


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
        con.execute("SET max_temp_directory_size = '1GB'")
        con.execute("SET autoinstall_known_extensions = false")
        con.execute("SET autoload_known_extensions = false")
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


def _walk(obj: Any) -> Iterator[dict[str, Any]]:
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            yield from _walk(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _walk(value)


def check_tree(con: duckdb.DuckDBPyConnection, body: str) -> None:
    """Reject anything in the parse tree that could make the query reach outside the job's
    tables or return different rows on another run."""
    try:
        raw = one(con, "SELECT json_serialize_sql(?::VARCHAR)", [body])[0]
    except duckdb.Error as exc:
        raise SQLRejected(f"The SQL could not be checked: {exc}") from exc
    tree = json.loads(raw)
    if tree.get("error"):
        raise SQLRejected(f"The SQL could not be checked: {tree.get('error_message', 'unknown')}")

    nodes = list(_walk(tree))
    cte_names = {
        str(entry.get("key", "")).lower()
        for node in nodes
        if isinstance(node.get("cte_map"), dict)
        for entry in node["cte_map"].get("map", [])
    }
    allowed_tables = JOB_TABLES | cte_names

    for node in nodes:
        kind = node.get("type")
        if isinstance(kind, str) and kind.endswith("_NODE") and kind not in ALLOWED_NODES:
            raise SQLRejected(f"Only plain SELECT queries are allowed (found {kind}).")
        if node.get("sample") is not None and "sample" in node:
            raise SQLRejected("Sampling returns different rows on every run. Remove USING SAMPLE.")
        if "table_name" in node or kind == "TABLE_FUNCTION":
            if kind not in ALLOWED_TABLE_REFS:
                raise SQLRejected("Table functions are not allowed. Query the job's tables.")
            if kind == "BASE_TABLE":
                name = str(node.get("table_name", "")).lower()
                schema = str(node.get("schema_name") or "").lower()
                catalog = str(node.get("catalog_name") or "")
                if name not in allowed_tables or schema not in ("", "main") or catalog:
                    raise SQLRejected(
                        f"Unknown table {name!r}. Query only src, tgt, src_keyed, tgt_keyed "
                        "and mismatches."
                    )
        function = node.get("function_name")
        if isinstance(function, str):
            fn = function.lower()
            if fn in DENIED_FUNCTIONS or fn.startswith(("duckdb_", "pragma_")):
                raise SQLRejected(
                    f"{function}() is not allowed: its result changes between runs or depends "
                    "on the environment, so evidence using it could not be re-verified."
                )
        modifiers = node.get("modifiers")
        if isinstance(modifiers, list):
            types = {m.get("type") for m in modifiers if isinstance(m, dict)}
            if (
                types & {"LIMIT_MODIFIER", "LIMIT_PERCENT_MODIFIER"}
                and "ORDER_MODIFIER" not in types
            ):
                raise SQLRejected(
                    "LIMIT without ORDER BY can return different rows on each run. Add ORDER BY."
                )


def check_select(con: duckdb.DuckDBPyConnection, sql: str) -> str:
    """Return the SQL, ready to use as a subquery, if it passes every check."""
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
    check_tree(con, body)
    try:
        con.execute(f"DESCRIBE SELECT * FROM {wrap(body)} AS q")
    except duckdb.Error as exc:
        raise SQLRejected(f"The SQL does not work as a query: {exc}") from exc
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


def clip(text: str, limit: int = MAX_CELL_CHARS) -> str:
    """Cap untrusted text before it goes back to the model."""
    return text if len(text) <= limit else text[:limit] + f"... [{len(text) - limit} more chars]"


def to_cell(value: Any) -> Cell:
    if value is None or isinstance(value, bool | int | float):
        return value
    return clip(value if isinstance(value, str) else str(value))


def run_readonly(db_path: Path, sql: str, limit: int = 100, timeout_s: float = 15.0) -> QueryResult:
    limit = max(1, min(limit, MAX_ROWS))
    with sandbox(db_path) as con:
        body = check_select(con, sql)
        columns, rows = execute(
            con, f"SELECT * FROM {wrap(body)} AS q LIMIT {limit + 1}", timeout_s
        )
    return QueryResult(
        columns=[clip(c, 200) for c in columns],
        rows=[[to_cell(v) for v in row] for row in rows[:limit]],
        truncated=len(rows) > limit,
    )
