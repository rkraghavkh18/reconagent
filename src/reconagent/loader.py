"""Load the source and target files into the job database.

Every value is stored as text. If DuckDB guessed types, '00123' would become 123 and
'31.12.2024' might become a date, and the very differences we are hunting would vanish.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import duckdb

from .models import SideInfo
from .sql import one, qi, ql

READERS = {
    ".csv": "read_csv",
    ".tsv": "read_csv",
    ".txt": "read_csv",
    ".parquet": "read_parquet",
    ".json": "read_json",
    ".jsonl": "read_json",
    ".ndjson": "read_json",
}


MAX_JSON_FIELDS = 5000
# DuckDB's own text quotes the line or record it could not read, and this text goes to the
# model, so only the reason is passed on.
REASONS = {
    "duplicate key": "a record has the same field twice",
    "duplicate name": "a record has the same field twice",
    "maximum line size": "a line is too long",
    "maximum_object_size": "a record is too large",
    "malformed json": "it is not valid JSON",
    "utf-8": "it is not UTF-8 text",
    "utf8": "it is not UTF-8 text",
    "unicode": "it is not UTF-8 text",
    "footer": "it is not a complete Parquet file",
    "magic bytes": "it is not a Parquet file",
    "parquet": "it is not a valid Parquet file",
    "out of memory": "there is not enough memory for it",
}


def _reason(exc: duckdb.Error) -> str:
    # The reason comes before any quoted content, so a value cannot pick another reason.
    text = re.split(r'Object \{|Original Line:|LINE \d+:|"', str(exc))
    known = next((why for word, why in REASONS.items() if word in text[0].lower()), None)
    known = known or next((why for w, why in REASONS.items() if w in str(exc).lower()), None)
    line = re.search(r"\bline:? (\d+)\b", text[0], re.IGNORECASE)
    return (known or "its format is not valid") + (f" (line {line[1]})" if line else "")


def _limit(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def check_reserved(columns: list[str]) -> None:
    """The diff adds a column _key. DuckDB ignores case in column names, so a file's own _KEY
    would be read as the record key there, and none of its differences would show."""
    if any(c.lower() == "_key" for c in columns):
        raise ValueError("A column named _key is reserved by ReconAgent. Rename it first.")


def _float_columns(con: duckdb.DuckDBPyConnection, types: dict[str, str]) -> list[str]:
    """Columns with values stored as floating point, which may have lost digits already."""
    from_json = [c for c, t in types.items() if t == "JSON"]
    found = {c for c, t in types.items() if t in ("DOUBLE", "FLOAT")}
    if from_json:
        checks = ", ".join(f"bool_or(json_type({qi(c)}) = 'DOUBLE')" for c in from_json)
        flags = one(con, f"SELECT {checks} FROM _raw")
        found |= {c for c, flag in zip(from_json, flags, strict=True) if flag}
    return [c for c in types if c in found]


def load_table(con: duckdb.DuckDBPyConnection, table: str, path: Path) -> SideInfo:
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    reader = READERS.get(path.suffix.lower())
    if reader is None:
        raise ValueError(f"Unsupported file type {path.suffix!r}. Use CSV, TSV, Parquet or JSON.")
    try:
        return _load(con, table, path, reader, _limit("RECONAGENT_MAX_ROWS", 5_000_000))
    except duckdb.Error as exc:
        raise ValueError(f"{path.name} could not be read: {_reason(exc)}.") from exc


def _load(
    con: duckdb.DuckDBPyConnection, table: str, path: Path, reader: str, max_rows: int
) -> SideInfo:
    if reader == "read_parquet":
        # A small Parquet file can expand to a huge table; check its row count first.
        declared = one(con, f"SELECT sum(num_rows) FROM parquet_file_metadata({ql(str(path))})")[0]
        if declared and int(declared) > max_rows:
            raise ValueError(
                f"{path.name} has {int(declared):,} rows, above the {max_rows:,} limit."
            )
    if reader == "read_csv":
        source = f"read_csv({ql(str(path))}, all_varchar = true, header = true, sample_size = -1)"
    elif reader == "read_json":
        # Depth 1 finds the fields of a record but leaves every value as JSON. With types
        # guessed from a sample, a decimal after many whole numbers would be rounded, and
        # date-like or id-like text would be rewritten.
        source = (
            f"read_json({ql(str(path))}, sample_size = -1, maximum_depth = 1, "
            "map_inference_threshold = -1)"
        )
    else:
        source = f"read_parquet({ql(str(path))})"
    con.execute(f"CREATE OR REPLACE TEMP VIEW _raw AS SELECT * FROM {source}")
    types = {str(r[0]): str(r[1]) for r in con.execute("DESCRIBE _raw").fetchall()}
    if reader != "read_json":
        # A Parquet column can be typed JSON too. It holds text, which is kept as it is.
        types = {c: "VARCHAR" if t == "JSON" else t for c, t in types.items()}
    elif len(types) > MAX_JSON_FIELDS:
        raise ValueError(
            f"{path.name} has {len(types):,} different fields, above the {MAX_JSON_FIELDS:,} "
            "limit. It may hold one object with a field per record instead of a list of records."
        )
    columns = list(types)
    if not columns:
        raise ValueError(f"No columns found in {path}")
    too_long = [c for c in columns if len(c) > 200]
    if too_long:
        raise ValueError(f"A column name in {path.name} is longer than 200 characters. Rename it.")
    check_reserved(columns)

    select = ", ".join(
        f"{qi(c)} ->> '$' AS {qi(c)}" if t == "JSON" else f"CAST({qi(c)} AS VARCHAR) AS {qi(c)}"
        for c, t in types.items()
    )
    floats = _float_columns(con, types)
    con.execute(f"CREATE OR REPLACE TABLE {table} AS SELECT {select} FROM _raw")
    con.execute("DROP VIEW _raw")
    rows = int(one(con, f"SELECT count(*) FROM {table}")[0])
    longest = int(
        one(
            con,
            f"SELECT coalesce(max(greatest({', '.join(f'length({qi(c)})' for c in columns)})), 0) FROM {table}",
        )[0]
    )
    max_value = _limit("RECONAGENT_MAX_VALUE_KB", 1024) * 1024
    if rows > max_rows or longest > max_value:
        con.execute(f"DROP TABLE {table}")
        raise ValueError(
            f"{path.name} is too large to reconcile safely ({rows:,} rows, longest value "
            f"{longest:,} characters; limits {max_rows:,} rows and {max_value:,} characters). "
            "Raise RECONAGENT_MAX_ROWS or RECONAGENT_MAX_VALUE_KB if you have the memory."
        )
    return SideInfo(path=str(path), rows=rows, columns=columns, float_columns=floats)
