"""SQL helpers, and the sandbox for every query the agent writes.

Agent SQL is untrusted, and a verified finding must mean the same thing every time its
evidence runs. Two policies, both checked on DuckDB's own parse tree (json_serialize_sql):

Security, for every agent query (run_sql and evidence):
  one SELECT; only the job's five tables; no table functions, SHOW or macros; every
  function must exist in DuckDB's catalog as a scalar, aggregate or window function; nothing
  that reveals the environment (current_setting, version, current_user, ...), including the
  keyword forms written without parentheses; CTE names may not shadow catalog objects.

Evidence, additionally, because the report and checks.sql re-run it:
  only functions DuckDB marks CONSISTENT (same input, same output); no order- or
  tie-dependent aggregates, no window functions, no LIMIT, OFFSET or sampling; no control or
  invisible characters anywhere. Evidence runs single-threaded with insertion order kept.

Underneath both: a read-only connection, external access off and settings locked, UTC, a
time limit, a row limit and a cap on each returned value.

Known limit: DuckDB cannot interrupt every operation, so one query building a huge value can
use a lot of memory before the timeout fires.
"""

from __future__ import annotations

import json
import threading
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cache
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
ALLOWED_TABLE_REFS = frozenset({"BASE_TABLE", "JOIN", "SUBQUERY", "EMPTY", "EXPRESSION_LIST"})
USABLE_FUNCTION_TYPES = frozenset({"scalar", "aggregate", "window"})

# Reveal or depend on the environment. Refused in every query.
ENVIRONMENT_FUNCTIONS = frozenset(
    {
        "current_setting",
        "current_query",
        "current_query_id",
        "current_transaction_id",
        "current_connection_id",
        "current_database",
        "current_catalog",
        "current_schema",
        "current_schemas",
        "current_user",
        "current_role",
        "session_user",
        "user",
        "getenv",
        "version",
        "txid_current",
        "nextval",
        "setval",
        "index_key",
        "currval",
        "query",
        "query_table",
        "json_execute_serialized_sql",
        "json_deserialize_sql",
        "json_serialize_sql",
        "json_serialize_plan",
        "stats",
        "vector_type",
        "write_log",
        "repeat",
        "now",
        "today",
        "get_current_time",
        "get_current_timestamp",
        "transaction_timestamp",
        "in_search_path",
        "getvariable",
        "error",
        "sleep_ms",
    }
)
# DuckDB binds these single-word column names to functions (CURRENT_TIMESTAMP and friends).
KEYWORD_FUNCTIONS = frozenset(
    {
        "current_timestamp",
        "current_date",
        "current_time",
        "localtimestamp",
        "localtime",
        "current_user",
        "current_role",
        "session_user",
        "user",
        "current_catalog",
        "current_schema",
    }
)
# DuckDB defines some everyday functions as macros. Macros expand to arbitrary SQL (ago()
# becomes current_timestamp), so only these reviewed, deterministic ones are allowed.
SAFE_MACROS = frozenset(
    {
        "split_part",
        "if",
        "nullif",
        "date_add",
        "days_in_month",
        "fdiv",
        "array_append",
        "array_prepend",
        "array_pop_back",
        "array_pop_front",
        "array_push_back",
        "array_push_front",
        "array_reverse",
        "list_append",
        "list_prepend",
        "list_reverse",
        "list_count",
        "list_sum",
        "list_min",
        "list_max",
        "list_avg",
        "json",
        "geomean",
        "geometric_mean",
        "weighted_avg",
        "wavg",
    }
)
# Results depend on row order or on ties, so the same data can give different answers.
ORDER_DEPENDENT = frozenset(
    {
        "first",
        "last",
        "any_value",
        "arbitrary",
        "list",
        "array_agg",
        "string_agg",
        "group_concat",
        "listagg",
        "min_by",
        "max_by",
        "arg_min",
        "arg_max",
        "argmin",
        "argmax",
        "arg_min_null",
        "arg_max_null",
        "mode",
        "approx_count_distinct",
        "approx_quantile",
        "approx_top_k",
        "reservoir_quantile",
        "age",
    }
)

# Families of aggregates whose result picks a tied row (arg_max_nulls_last, max_by, ...).
ORDER_DEPENDENT_PREFIXES = ("arg_max", "arg_min", "argmax", "argmin", "max_by", "min_by")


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


@cache
def _function_catalog() -> dict[str, frozenset[tuple[str, str | None]]]:
    """Function name -> set of (type, stability), from DuckDB's own catalog."""
    con = duckdb.connect()
    try:
        rows = con.execute(
            "SELECT lower(function_name), function_type, stability FROM duckdb_functions()"
        ).fetchall()
    finally:
        con.close()
    out: dict[str, set[tuple[str, str | None]]] = {}
    for name, ftype, stability in rows:
        out.setdefault(str(name), set()).add((str(ftype), stability))
    return {k: frozenset(v) for k, v in out.items()}


@contextmanager
def sandbox(db_path: Path, deterministic: bool = False) -> Iterator[duckdb.DuckDBPyConnection]:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        con.execute("SET memory_limit = '2GB'")
        # Evidence runs single-threaded with insertion order kept, so order-sensitive
        # operations cannot give a different answer on the next run.
        con.execute(f"SET threads = {1 if deterministic else 2}")
        con.execute("SET preserve_insertion_order = true")
        con.execute("SET TimeZone = 'UTC'")
        con.execute("SET Calendar = 'gregorian'")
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


def _strings(obj: Any) -> Iterator[str]:
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for value in obj.values():
            yield from _strings(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _strings(value)


def has_hidden_characters(text: str) -> bool:
    """Control, format (bidi, zero-width) and line or paragraph separator characters."""
    return any(unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") for ch in text)


def serialize(con: duckdb.DuckDBPyConnection, body: str) -> dict[str, Any]:
    try:
        raw = one(con, "SELECT json_serialize_sql(?::VARCHAR)", [body])[0]
    except duckdb.Error as exc:
        raise SQLRejected(f"The SQL could not be checked: {exc}") from exc
    tree: dict[str, Any] = json.loads(raw)
    if tree.get("error"):
        raise SQLRejected(f"The SQL could not be checked: {tree.get('error_message', 'unknown')}")
    return tree


def _binds_as_table(con: duckdb.DuckDBPyConnection, name: str) -> bool:
    """Ask DuckDB itself whether a bare name already means a table or view (system views
    such as pg_tables included)."""
    try:
        con.execute(f"DESCRIBE SELECT * FROM {qi(name)}")
    except duckdb.Error:
        return False
    return True


def _check_function(node: dict[str, Any], name: str, evidence: bool) -> None:
    fn = name.lower()
    if fn in ENVIRONMENT_FUNCTIONS or fn.startswith(("duckdb_", "pragma_", "pg_", "current_")):
        raise SQLRejected(f"{name}() is not allowed: it depends on or reveals the environment.")
    if evidence and node.get("class") == "WINDOW":
        raise SQLRejected(
            f"{name}() OVER (...) is not allowed in evidence. Window results can depend on row "
            "order; select the mismatch_ids with a WHERE clause instead."
        )
    if evidence and (fn in ORDER_DEPENDENT or fn.startswith(ORDER_DEPENDENT_PREFIXES)):
        raise SQLRejected(
            f"{name}() is not allowed in evidence: its result depends on row order or ties."
        )
    if fn in SAFE_MACROS:
        return
    usable = {
        (t, s) for t, s in _function_catalog().get(fn, frozenset()) if t in USABLE_FUNCTION_TYPES
    }
    if not usable:
        raise SQLRejected(
            f"{name}() is not allowed. Use built-in scalar, aggregate or window functions."
        )
    if not evidence:
        return
    if node.get("class") == "WINDOW" or all(t == "window" for t, _ in usable):
        raise SQLRejected(
            f"{name}() OVER (...) is not allowed in evidence. Window results can depend on row "
            "order; select the mismatch_ids with a WHERE clause instead."
        )
    if fn in ORDER_DEPENDENT:
        raise SQLRejected(
            f"{name}() is not allowed in evidence: its result depends on row order or ties."
        )
    if not any(s == "CONSISTENT" for _, s in usable):
        raise SQLRejected(
            f"{name}() is not allowed in evidence: its result can change between runs, so the "
            "evidence could not be re-verified."
        )


def check_tree(con: duckdb.DuckDBPyConnection, body: str, evidence: bool = False) -> None:
    """Reject anything that could reach outside the job's tables or reveal the environment
    and, for evidence, anything that could return different rows on another run."""
    tree = serialize(con, body)
    nodes = list(_walk(tree))
    cte_names = {
        str(entry.get("key", "")).lower()
        for node in nodes
        if isinstance(node.get("cte_map"), dict)
        for entry in node["cte_map"].get("map", [])
    }
    # A CTE named like an existing view would let a reference outside the CTE's scope reach
    # that view, so CTE names must not mean anything on their own.
    clash = sorted(n for n in cte_names if n in JOB_TABLES or _binds_as_table(con, n))
    if clash:
        raise SQLRejected(f"Rename the CTE {clash[0]!r}: it shadows a table or view.")
    allowed_tables = JOB_TABLES | cte_names

    if evidence and any(has_hidden_characters(s) for s in _strings(tree)):
        raise SQLRejected(
            "Evidence may not contain line breaks, control characters or invisible characters "
            "inside quoted text or names. Use chr(10) if you need to match a newline."
        )

    for node in nodes:
        kind = node.get("type")
        if isinstance(kind, str) and kind.endswith("_NODE") and kind not in ALLOWED_NODES:
            raise SQLRejected(f"Only plain SELECT queries are allowed (found {kind}).")
        if "sample" in node and node.get("sample") is not None:
            raise SQLRejected("Sampling returns different rows on every run. Remove USING SAMPLE.")
        if "table_name" in node or kind in ("TABLE_FUNCTION", "SHOW_REF"):
            if kind not in ALLOWED_TABLE_REFS:
                raise SQLRejected(
                    "Table functions and SHOW are not allowed. Query the job's tables."
                )
            if kind == "BASE_TABLE":
                name = str(node.get("table_name", "")).lower()
                schema = str(node.get("schema_name") or "").lower()
                catalog = str(node.get("catalog_name") or "")
                if name not in allowed_tables or schema not in ("", "main") or catalog:
                    raise SQLRejected(
                        f"Unknown table {name!r}. Query only src, tgt, src_keyed, tgt_keyed "
                        "and mismatches."
                    )
        if node.get("class") == "COLUMN_REF":
            parts = node.get("column_names") or []
            if len(parts) == 1 and str(parts[0]).lower() in KEYWORD_FUNCTIONS:
                raise SQLRejected(
                    f"{parts[0]} is not allowed: it depends on the environment. To use a column "
                    'with this name, qualify it (s."name").'
                )
        function = node.get("function_name")
        if isinstance(function, str):
            _check_function(node, function, evidence)
        if evidence:
            if node.get("class") == "COLLATE" or kind == "COLLATE":
                raise SQLRejected(
                    "COLLATE is not allowed in evidence: it changes which ids count as equal."
                )
            if kind == "JOIN" and node.get("ref_type") in ("ASOF", "POSITIONAL"):
                raise SQLRejected(
                    f"{node.get('ref_type')} JOIN is not allowed in evidence: which rows pair up "
                    "can depend on row order. Use a regular join on keys."
                )
            modifiers = node.get("modifiers")
            if isinstance(modifiers, list):
                types = {m.get("type") for m in modifiers if isinstance(m, dict)}
                if types & {"LIMIT_MODIFIER", "LIMIT_PERCENT_MODIFIER"}:
                    raise SQLRejected(
                        "LIMIT and OFFSET are not allowed in evidence: they cannot express a "
                        "cause. Select exactly the rows the cause explains with WHERE."
                    )
                if any(
                    isinstance(m, dict)
                    and m.get("type") == "DISTINCT_MODIFIER"
                    and m.get("distinct_on_targets")
                    for m in modifiers
                ):
                    raise SQLRejected(
                        "DISTINCT ON is not allowed in evidence: it keeps whichever tied row "
                        "comes first. Use plain DISTINCT."
                    )


def check_select(con: duckdb.DuckDBPyConnection, sql: str, evidence: bool = False) -> str:
    """Return the SQL, ready to use as a subquery, if it passes the policy."""
    if not sql.strip():
        raise SQLRejected("The SQL is empty.")
    if evidence and has_hidden_characters(
        sql.replace("\n", " ").replace("\r", " ").replace("\t", " ")
    ):
        raise SQLRejected("Evidence may not contain control or invisible characters.")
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
    check_tree(con, body, evidence)
    try:
        con.execute(f"DESCRIBE SELECT * FROM {wrap(body)} AS q")
    except duckdb.Error as exc:
        raise SQLRejected(f"The SQL does not work as a query: {exc}") from exc
    return body


def canonical(con: duckdb.DuckDBPyConnection, body: str) -> str:
    """The query as DuckDB regenerates it from its own parse tree: no comments, and on one
    line because evidence cannot contain line breaks in quoted text."""
    text = str(one(con, "SELECT json_deserialize_sql(json_serialize_sql(?::VARCHAR))", [body])[0])
    return " ".join(text.split("\n"))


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
        raise SQLRejected(f"The query failed: {clip(str(exc), 500)}") from exc
    finally:
        timer.cancel()
    return columns, rows


def wrap(body: str) -> str:
    """Use agent SQL as a subquery. The newlines stop a trailing -- comment eating the ')'."""
    return f"(\n{body}\n)"


def clip(text: str, limit: int = MAX_CELL_CHARS) -> str:
    """Cap untrusted text before it goes back to the model."""
    return text if len(text) <= limit else text[:limit] + f"... [{len(text) - limit} more chars]"


def one_line(text: object) -> str:
    """Collapse all whitespace, including line breaks and control characters."""
    return " ".join("".join(ch if ch.isprintable() else " " for ch in str(text)).split())


# Printable according to Unicode, but drawn as nothing or as a blank.
_LOOKS_BLANK = frozenset(
    [0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0]
    + [0x13441, 0x13442, 0x16FE4, 0x1D159]
    + [*range(0x180B, 0x1810), *range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0)]
)


def reveal(text: str) -> str:
    """The text with everything a reader could not see written as an escape: control and
    invisible characters, unusual spaces, and spaces at the ends or next to each other. Two
    different values therefore never look the same because of a character nobody can see. An
    accent stored apart from its letter is escaped too, since it looks like the usual form."""
    out = []
    split_accents = not unicodedata.is_normalized("NFC", text)
    for i, ch in enumerate(text):
        plain_space = ch == " " and 0 < i < len(text) - 1 and text[i - 1] != " "
        visible = ch != " " and ch.isprintable() and ord(ch) not in _LOOKS_BLANK
        if split_accents and unicodedata.category(ch).startswith("M"):
            visible = False
        if unicodedata.normalize("NFC", ch) != ch:  # the Kelvin sign, drawn exactly like a K
            visible = False
        if visible or plain_space:
            out.append(ch)
        else:
            out.append(f"\\u{ord(ch):04x}" if ord(ch) < 0x10000 else f"\\U{ord(ch):08x}")
    return "".join(out)


def quoted(text: object) -> str:
    """Text from a file, in quotes it cannot close, with nothing hidden or tidied away."""
    escaped = str(text).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{reveal(escaped)}"'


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
