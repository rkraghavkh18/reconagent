"""Load the source and target files into the job database.

Every value is stored as text. If DuckDB guessed types, '00123' would become 123 and
'31.12.2024' might become a date, and the very differences we are hunting would vanish.
"""

from __future__ import annotations

import os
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


def _limit(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def load_table(con: duckdb.DuckDBPyConnection, table: str, path: Path) -> SideInfo:
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    reader = READERS.get(path.suffix.lower())
    if reader is None:
        raise ValueError(f"Unsupported file type {path.suffix!r}. Use CSV, TSV, Parquet or JSON.")
    max_rows = _limit("RECONAGENT_MAX_ROWS", 5_000_000)
    if reader == "read_parquet":
        # A small Parquet file can expand to a huge table; check its row count first.
        declared = one(con, f"SELECT sum(num_rows) FROM parquet_file_metadata({ql(str(path))})")[0]
        if declared and int(declared) > max_rows:
            raise ValueError(
                f"{path.name} has {int(declared):,} rows, above the {max_rows:,} limit."
            )
    if reader == "read_csv":
        source = f"read_csv({ql(str(path))}, all_varchar = true, header = true, sample_size = -1)"
    else:
        source = f"{reader}({ql(str(path))})"

    con.execute(f"CREATE OR REPLACE TEMP VIEW _raw AS SELECT * FROM {source}")
    described = con.execute("DESCRIBE _raw").fetchall()
    columns = [str(r[0]) for r in described]
    floats = [str(r[0]) for r in described if str(r[1]) in ("DOUBLE", "FLOAT")]
    if not columns:
        raise ValueError(f"No columns found in {path}")
    too_long = [c for c in columns if len(c) > 200]
    if too_long:
        raise ValueError(f"A column name in {path.name} is longer than 200 characters. Rename it.")
    if "_key" in columns:
        raise ValueError("A column named _key is reserved by ReconAgent. Rename it first.")

    select = ", ".join(f"CAST({qi(c)} AS VARCHAR) AS {qi(c)}" for c in columns)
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
