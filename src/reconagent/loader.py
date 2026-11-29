"""Load the source and target files into the job database.

Every value is stored as text. If DuckDB guessed types, '00123' would become 123 and
'31.12.2024' might become a date, and the very differences we are hunting would vanish.
"""

from __future__ import annotations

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


def load_table(con: duckdb.DuckDBPyConnection, table: str, path: Path) -> SideInfo:
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    reader = READERS.get(path.suffix.lower())
    if reader is None:
        raise ValueError(f"Unsupported file type {path.suffix!r}. Use CSV, TSV, Parquet or JSON.")
    if reader == "read_csv":
        source = f"read_csv({ql(str(path))}, all_varchar = true, header = true, sample_size = -1)"
    else:
        source = f"{reader}({ql(str(path))})"

    con.execute(f"CREATE OR REPLACE TEMP VIEW _raw AS SELECT * FROM {source}")
    columns = [str(r[0]) for r in con.execute("DESCRIBE _raw").fetchall()]
    if not columns:
        raise ValueError(f"No columns found in {path}")
    if "_key" in columns:
        raise ValueError("A column named _key is reserved by ReconAgent. Rename it first.")

    select = ", ".join(f"CAST({qi(c)} AS VARCHAR) AS {qi(c)}" for c in columns)
    con.execute(f"CREATE OR REPLACE TABLE {table} AS SELECT {select} FROM _raw")
    con.execute("DROP VIEW _raw")
    rows = int(one(con, f"SELECT count(*) FROM {table}")[0])
    return SideInfo(path=str(path), rows=rows, columns=columns)
