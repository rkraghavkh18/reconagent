"""The second demo family: composite key, scale errors, mojibake, a cross-column swap."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from reconagent import engine
from reconagent.jobs import Job
from reconagent.models import ColumnPair
from reconagent.score import score
from reconagent.synth import Truth, write_dataset

from .conftest import oracle_finding


@pytest.fixture
def orders(tmp_path: Path) -> tuple[Path, Path, Truth]:
    source, target, truth = write_dataset(tmp_path / "orders", rows=800, seed=5, family="orders")
    return source, target, Truth.model_validate_json(truth.read_text("utf-8"))


def _prepare(
    tmp_path: Path, orders: tuple[Path, Path, Truth], keys: list[ColumnPair]
) -> tuple[str, Path]:
    source, target, truth = orders
    root = tmp_path / "ws"
    summary = engine.start(str(source), str(target), "orders", root=root)
    engine.set_mapping(summary.job_id, keys, truth.mapping.compare, root=root)
    engine.diff(summary.job_id, root=root)
    return summary.job_id, root


def test_composite_key_is_suggested(tmp_path: Path, orders: tuple[Path, Path, Truth]) -> None:
    source, target, _ = orders
    summary = engine.start(str(source), str(target), "keys", root=tmp_path / "ws")
    # Order number and line number are each repeated; only together are they unique.
    # Net value is unique by chance, but amounts are never suggested as keys.
    best = summary.suggestion.key_candidates[0]
    assert [(c.source, c.target) for c in best.columns] == [
        ("VBELN", "order_id"),
        ("POSNR", "line_no"),
    ]
    assert best.source_distinct_ratio == 1.0
    assert not any(
        c.source == "NETWR" for k in summary.suggestion.key_candidates for c in k.columns
    )
    assert "MENGE" in summary.suggestion.unmatched_source  # 5 vs 5.000: no value overlap


def test_diff_finds_exactly_the_planted_mismatches(
    tmp_path: Path, orders: tuple[Path, Path, Truth]
) -> None:
    truth = orders[2]
    job_id, root = _prepare(tmp_path, orders, truth.mapping.keys)
    con = duckdb.connect(str(Job(job_id, root).db_path), read_only=True)
    try:
        found = {str(r[0]) for r in con.execute("SELECT mismatch_id FROM mismatches").fetchall()}
    finally:
        con.close()
    assert found == {i for d in truth.defects for i in d.mismatch_ids}


def test_scale_hint_spots_the_yen_problem(tmp_path: Path, orders: tuple[Path, Path, Truth]) -> None:
    truth = orders[2]
    job_id, root = _prepare(tmp_path, orders, truth.mapping.keys)
    meta = Job(job_id, root).load()
    assert meta.diff is not None
    netwr = next(c for c in meta.diff.columns if c.source_column == "NETWR")
    assert any(k.startswith("source_divided_by_target_is_100") for k in netwr.hints)


@pytest.mark.parametrize("reverse_key", [False, True])
def test_perfect_agent_scores_full_marks(
    tmp_path: Path, orders: tuple[Path, Path, Truth], reverse_key: bool
) -> None:
    truth = orders[2]
    keys = list(reversed(truth.mapping.keys)) if reverse_key else truth.mapping.keys
    job_id, root = _prepare(tmp_path, orders, keys)
    for d in truth.defects:
        result = engine.submit(
            job_id, oracle_finding(d.name, len(d.mismatch_ids), "orders"), root=root
        )
        assert result.verified, (d.name, result.notes)
    assert engine.findings(job_id, root=root).coverage.unexplained == 0
    result = score(Job(job_id, root), truth)
    assert result.defects_found == result.defects_total
    assert result.category_accuracy == 1.0


def test_cross_column_hint_flags_the_swap(tmp_path: Path, orders: tuple[Path, Path, Truth]) -> None:
    truth = orders[2]
    job_id, root = _prepare(tmp_path, orders, truth.mapping.keys)
    meta = Job(job_id, root).load()
    assert meta.diff is not None
    swapped_rows = (
        len(next(d for d in truth.defects if d.name == "quantity_value_swap").mismatch_ids) // 2
    )
    hints = {
        (h.source_column, h.found_in_target_column): h.rows for h in meta.diff.cross_column_hints
    }
    # Quantity landed in net_value on every swapped row. The other direction misses yen rows,
    # where the swapped value had also been divided by 100, so it may be lower.
    assert hints[("MENGE", "net_value")] == swapped_rows
    assert 0 < hints.get(("NETWR", "quantity"), 0) <= swapped_rows
    assert set(hints) <= {("MENGE", "net_value"), ("NETWR", "quantity")}
