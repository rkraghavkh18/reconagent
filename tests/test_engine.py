from __future__ import annotations

from pathlib import Path

import duckdb

from reconagent import engine
from reconagent.jobs import Job
from reconagent.synth import Truth


def test_mapping_suggestion_matches_names_and_values(
    tmp_path: Path, demo: tuple[Path, Path, Truth]
) -> None:
    source, target, _ = demo
    summary = engine.start(str(source), str(target), "map", root=tmp_path / "ws")
    pairs = {p.source: p.target for p in summary.suggestion.pairs}
    # Matched by values even though the names have nothing in common.
    assert pairs["KUNNR"] == "customer_id"
    assert pairs["NAME1"] == "customer_name"
    # Names and values both differ: left for the agent to pair.
    assert "ERDAT" in summary.suggestion.unmatched_source
    assert "created_on" in summary.suggestion.unmatched_target
    assert summary.suggestion.key_candidates[0].columns[0].source == "KUNNR"


def test_values_are_loaded_as_text(tmp_path: Path, demo: tuple[Path, Path, Truth]) -> None:
    source, target, _ = demo
    summary = engine.start(str(source), str(target), "text", root=tmp_path / "ws")
    con = duckdb.connect(str(Job(summary.job_id, tmp_path / "ws").db_path), read_only=True)
    try:
        types = {str(r[1]) for r in con.execute("DESCRIBE src").fetchall()}
        padded = con.execute("SELECT count(*) FROM src WHERE NAME1 LIKE '%  '").fetchone()
    finally:
        con.close()
    assert types == {"VARCHAR"}
    assert padded is not None and padded[0] > 0  # trailing spaces survive loading


def test_diff_finds_exactly_the_planted_mismatches(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, truth = ready_job
    con = duckdb.connect(str(Job(job_id, root).db_path), read_only=True)
    try:
        found = {str(r[0]) for r in con.execute("SELECT mismatch_id FROM mismatches").fetchall()}
    finally:
        con.close()
    planted = {i for d in truth.defects for i in d.mismatch_ids}
    assert found == planted


def test_hints_point_at_the_causes(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, truth = ready_job
    meta = Job(job_id, root).load()
    assert meta.diff is not None
    planted = {d.name: len(d.mismatch_ids) for d in truth.defects}
    hints = {c.source_column: c.hints for c in meta.diff.columns}
    assert hints["ERDAT"]["same_date_other_format"] == planted["date_format"]
    assert hints["NAME1"] == {"same_after_trim": planted["trailing_spaces"]}
    assert hints["SMTP_ADDR"]["target_is_cut_off_source"] == planted["email_truncated"]
    assert hints["SMTP_ADDR"]["cut_off_max_length"] == 30
    assert hints["PSTLZ"]["same_without_leading_zeros"] == planted["postal_leading_zeros"]
    assert hints["CREDIT_LIMIT"]["numbers_within_0_005"] == planted["rounding"]
    assert "target_is_cut_off_source" not in hints["CREDIT_LIMIT"]

    blocked = [g for g in meta.diff.group_hints if g.kind == "missing_in_target"]
    assert any(g.column == "STATUS" and g.value == "BLOCKED" for g in blocked)
    assert meta.diff.by_kind["duplicate_key_target"] == planted["duplicate_load"]


def test_sample_returns_full_rows_for_missing_records(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, _ = ready_job
    result = engine.sample(job_id, "missing_in_target", limit=5, root=root)
    assert "STATUS" in result.columns
    status = result.columns.index("STATUS")
    assert {row[status] for row in result.rows} == {"BLOCKED"}


def test_old_job_files_still_load() -> None:
    from reconagent.models import KeyCandidate

    old = {
        "source": "KUNNR",
        "target": "customer_id",
        "source_distinct_ratio": 1.0,
        "target_distinct_ratio": 0.99,
        "source_nulls": 0,
        "target_nulls": 0,
    }
    k = KeyCandidate.model_validate(old)
    assert [(c.source, c.target) for c in k.columns] == [("KUNNR", "customer_id")]


def test_no_cross_column_hints_without_a_swap(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, _ = ready_job
    meta = Job(job_id, root).load()
    assert meta.diff is not None and meta.diff.cross_column_hints == []
