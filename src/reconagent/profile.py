"""Column statistics: nulls, distinct values, lengths, and how many values look like numbers or dates."""

from __future__ import annotations

from typing import Literal

import duckdb

from .models import ColumnProfile, ValueCount
from .sql import clip, date_formats_sql, one, qi

TABLES = {"source": "src", "target": "tgt"}


def profile_column(
    con: duckdb.DuckDBPyConnection, side: Literal["source", "target"], column: str
) -> ColumnProfile:
    table = TABLES[side]
    c = qi(column)
    rows, nulls, distinct, min_len, max_len, numeric_share, date_share = one(
        con,
        f"""
        SELECT
            count(*),
            count(*) - count({c}),
            count(DISTINCT {c}),
            min(length({c})),
            max(length({c})),
            coalesce(avg(CASE WHEN TRY_CAST(trim({c}) AS DOUBLE) IS NOT NULL THEN 1.0 ELSE 0 END)
                FILTER (WHERE {c} IS NOT NULL), 0),
            coalesce(avg(CASE WHEN try_strptime(trim({c}), {date_formats_sql()}) IS NOT NULL
                THEN 1.0 ELSE 0 END) FILTER (WHERE {c} IS NOT NULL), 0)
        FROM {table}
        """,
    )
    top = con.execute(
        f"SELECT {c}, count(*) AS n FROM {table} GROUP BY 1 ORDER BY n DESC, 1 LIMIT 5"
    ).fetchall()
    return ColumnProfile(
        side=side,
        column=column,
        rows=rows,
        nulls=nulls,
        distinct=distinct,
        min_length=min_len,
        max_length=max_len,
        numeric_share=round(float(numeric_share), 3),
        date_share=round(float(date_share), 3),
        top_values=[ValueCount(value=None if v is None else clip(v, 200), count=n) for v, n in top],
    )
