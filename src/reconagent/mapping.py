"""Suggest which source column matches which target column, and which column is the key.

Two cheap signals, no AI:
- name similarity ("customer_name" and "CustomerName" match),
- value overlap ("KUNNR" and "customer_id" hold the same values, so they match).

Columns whose names and values both differ, such as ERDAT ("31.12.2024") and created_on
("2024-12-31"), stay unmatched. Those need judgement, which is the agent's job.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from itertools import combinations

import duckdb

from .models import ColumnPair, KeyCandidate, MappingSuggestion, PairSuggestion
from .sql import one, qi

SAMPLE = 300
TARGET_DISTINCT_LIMIT = 200_000
MIN_CONFIDENCE = 0.6
KEY_NAME_HINT = re.compile(r"(id|key|no|nr|num|number|code|kunnr|lifnr|matnr)$", re.IGNORECASE)


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _name_score(a: str, b: str) -> float:
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if min(len(na), len(nb)) >= 3 and (na in nb or nb in na):
        return 0.85
    return SequenceMatcher(None, na, nb).ratio()


def _distinct_values(
    con: duckdb.DuckDBPyConnection, table: str, column: str, limit: int
) -> set[str]:
    rows = con.execute(
        f"SELECT DISTINCT left(trim({qi(column)}), 200) FROM {table} "
        f"WHERE {qi(column)} IS NOT NULL LIMIT {limit}"
    ).fetchall()
    return {str(r[0]) for r in rows}


def suggest_mapping(
    con: duckdb.DuckDBPyConnection, source_cols: list[str], target_cols: list[str]
) -> MappingSuggestion:
    src_samples = {c: _distinct_values(con, "src", c, SAMPLE) for c in source_cols}
    tgt_values = {c: _distinct_values(con, "tgt", c, TARGET_DISTINCT_LIMIT) for c in target_cols}

    scored: list[tuple[float, str, str, str]] = []
    for s in source_cols:
        for t in target_cols:
            name = _name_score(s, t)
            sample = src_samples[s]
            overlap = len(sample & tgt_values[t]) / len(sample) if sample else 0.0
            if name >= overlap:
                score, reason = name, f"names match ({name:.0%} similar)"
            else:
                score, reason = overlap, f"{overlap:.0%} of sampled source values appear in target"
            scored.append((score, s, t, reason))

    # Greedy assignment: best-scoring pairs first, each column used once.
    pairs: list[PairSuggestion] = []
    used_s: set[str] = set()
    used_t: set[str] = set()
    for score, s, t, reason in sorted(scored, key=lambda x: -x[0]):
        if score < MIN_CONFIDENCE or s in used_s or t in used_t:
            continue
        pairs.append(PairSuggestion(source=s, target=t, confidence=round(score, 2), reason=reason))
        used_s.add(s)
        used_t.add(t)

    order = {c: i for i, c in enumerate(source_cols)}
    pairs.sort(key=lambda p: order[p.source])
    return MappingSuggestion(
        pairs=pairs,
        unmatched_source=[c for c in source_cols if c not in used_s],
        unmatched_target=[c for c in target_cols if c not in used_t],
        key_candidates=key_candidates(con, list(pairs)),
    )


COMPOSITE_SEARCH_COLUMNS = 10


def _key_expr(columns: list[str]) -> str:
    if len(columns) == 1:
        return qi(columns[0])
    return "concat_ws('|', " + ", ".join(f"coalesce({qi(c)}, '')" for c in columns) + ")"


def _uniqueness(
    con: duckdb.DuckDBPyConnection, table: str, columns: list[str]
) -> tuple[float, int]:
    expr = _key_expr(columns)
    null_check = " OR ".join(f"{qi(c)} IS NULL" for c in columns)
    rows, distinct, nulls = one(
        con,
        f"SELECT count(*), count(DISTINCT {expr}), count(*) FILTER (WHERE {null_check}) "
        f"FROM {table}",
    )
    return (distinct / rows if rows else 0.0), int(nulls)


def _identifier_like(con: duckdb.DuckDBPyConnection, table: str, column: str) -> bool:
    """False for columns that hold decimal amounts. Unique by chance is not an identifier:
    random net values can all differ without being a key."""
    c = qi(column)
    decimals, filled = one(
        con,
        f"SELECT count(*) FILTER (WHERE contains({c}, '.') AND TRY_CAST(trim({c}) AS DOUBLE) "
        f"IS NOT NULL), count({c}) FROM {table}",
    )
    return bool(filled) and decimals / filled < 0.5


def _candidate(
    con: duckdb.DuckDBPyConnection, pairs: list[ColumnPair]
) -> tuple[KeyCandidate, bool]:
    s_ratio, s_nulls = _uniqueness(con, "src", [p.source for p in pairs])
    t_ratio, t_nulls = _uniqueness(con, "tgt", [p.target for p in pairs])
    candidate = KeyCandidate(
        columns=[ColumnPair(source=p.source, target=p.target) for p in pairs],
        source_distinct_ratio=round(s_ratio, 4),
        target_distinct_ratio=round(t_ratio, 4),
        source_nulls=s_nulls,
        target_nulls=t_nulls,
    )
    return candidate, s_ratio >= 0.95 and t_ratio >= 0.9


def key_candidates(
    con: duckdb.DuckDBPyConnection, pairs: list[PairSuggestion] | list[ColumnPair]
) -> list[KeyCandidate]:
    usable = [
        ColumnPair(source=p.source, target=p.target)
        for p in pairs
        if _identifier_like(con, "src", p.source) and _identifier_like(con, "tgt", p.target)
    ]
    found: list[KeyCandidate] = []
    unique_alone: set[str] = set()
    for p in usable:
        cand, ok = _candidate(con, [p])
        if ok:
            found.append(cand)
        if cand.source_distinct_ratio == 1.0:
            unique_alone.add(p.source)

    # No single column identifies a row (order lines: order no + line no). Try pairs, and
    # keep only minimal ones: a pair is pointless if either column is unique on its own.
    if not any(k.source_distinct_ratio == 1.0 and k.source_nulls == 0 for k in found):
        for a, b in combinations(usable[:COMPOSITE_SEARCH_COLUMNS], 2):
            if a.source in unique_alone or b.source in unique_alone:
                continue
            cand, ok = _candidate(con, [a, b])
            if ok and cand.source_distinct_ratio == 1.0:
                found.append(cand)

    def rank(k: KeyCandidate) -> tuple[bool, bool, int, float]:
        unique_in_source = k.source_distinct_ratio == 1.0 and k.source_nulls == 0
        named_like_key = any(
            KEY_NAME_HINT.search(c.source) or KEY_NAME_HINT.search(c.target) for c in k.columns
        )
        return (not unique_in_source, not named_like_key, len(k.columns), -k.target_distinct_ratio)

    return sorted(found, key=rank)[:5]
