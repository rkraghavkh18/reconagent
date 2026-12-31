from __future__ import annotations

from pathlib import Path

import pytest

from reconagent import engine
from reconagent.models import FindingInput
from reconagent.synth import Truth, write_dataset

# Evidence SQL a careful investigator would write for each planted defect. Each WHERE
# clause encodes the cause, not just the column. Tests use these as a "perfect agent".
ORACLE: dict[str, tuple[str, bool, str]] = {
    "date_format": (
        "format_difference",
        False,
        "SELECT mismatch_id FROM mismatches WHERE kind = 'value_mismatch' "
        "AND source_column = 'ERDAT' "
        "AND try_strptime(source_value, '%d.%m.%Y') = try_strptime(target_value, '%Y-%m-%d')",
    ),
    "rounding": (
        "rounding",
        False,
        "SELECT mismatch_id FROM mismatches WHERE kind = 'value_mismatch' "
        "AND source_column = 'CREDIT_LIMIT' AND length(split_part(source_value, '.', 2)) = 3 "
        "AND abs(CAST(source_value AS DOUBLE) - CAST(target_value AS DOUBLE)) <= 0.005000001",
    ),
    "trailing_spaces": (
        "whitespace_or_case",
        False,
        "SELECT mismatch_id FROM mismatches WHERE kind = 'value_mismatch' "
        "AND source_column = 'NAME1' AND rtrim(source_value) = target_value",
    ),
    "email_truncated": (
        "truncation",
        True,
        "SELECT mismatch_id FROM mismatches WHERE kind = 'value_mismatch' "
        "AND source_column = 'SMTP_ADDR' AND length(target_value) = 30 "
        "AND starts_with(source_value, target_value)",
    ),
    "postal_leading_zeros": (
        "format_difference",
        True,
        "SELECT mismatch_id FROM mismatches WHERE kind = 'value_mismatch' "
        "AND source_column = 'PSTLZ' AND source_value LIKE '0%' "
        "AND ltrim(source_value, '0') = target_value",
    ),
    "wrong_city": (
        "value_change",
        True,
        "SELECT mismatch_id FROM mismatches WHERE kind = 'value_mismatch' AND source_column = 'ORT01'",
    ),
    "blocked_not_loaded": (
        "missing_rows",
        True,
        "SELECT m.mismatch_id FROM mismatches m JOIN src_keyed s ON s._key = m.record_key "
        "WHERE m.kind = 'missing_in_target' AND s.STATUS = 'BLOCKED'",
    ),
    "test_rows": (
        "extra_rows",
        True,
        "SELECT m.mismatch_id FROM mismatches m JOIN tgt_keyed t ON t._key = m.record_key "
        "WHERE m.kind = 'extra_in_target' AND t.customer_name LIKE 'TEST CUSTOMER%'",
    ),
    "duplicate_load": (
        "duplicate_keys",
        True,
        "SELECT mismatch_id FROM mismatches WHERE kind = 'duplicate_key_target'",
    ),
}


ORACLE_ORDERS: dict[str, tuple[str, bool, str]] = {
    "quantity_format": (
        "format_difference",
        False,
        "SELECT mismatch_id FROM mismatches WHERE kind = 'value_mismatch' "
        "AND source_column = 'MENGE' "
        "AND TRY_CAST(source_value AS DOUBLE) = TRY_CAST(target_value AS DOUBLE)",
    ),
    "date_format": (
        "format_difference",
        False,
        "SELECT mismatch_id FROM mismatches WHERE kind = 'value_mismatch' "
        "AND source_column = 'AUDAT' "
        "AND try_strptime(source_value, '%Y%m%d') = try_strptime(target_value, '%Y-%m-%d')",
    ),
    "yen_divided_by_100": (
        "unit_or_scale",
        True,
        "SELECT m.mismatch_id FROM mismatches m JOIN src_keyed s ON s._key = m.record_key "
        "WHERE m.kind = 'value_mismatch' AND m.source_column = 'NETWR' AND s.WAERS = 'JPY' "
        "AND abs(CAST(m.source_value AS DOUBLE) / 100 - TRY_CAST(m.target_value AS DOUBLE)) < 0.001",
    ),
    "mojibake": (
        "other",
        True,
        "SELECT mismatch_id FROM mismatches WHERE kind = 'value_mismatch' "
        "AND source_column = 'NAME1' AND target_value LIKE '%Ã%'",
    ),
    "material_lowercase": (
        "whitespace_or_case",
        False,
        "SELECT mismatch_id FROM mismatches WHERE kind = 'value_mismatch' "
        "AND source_column = 'MATNR' AND lower(source_value) = target_value",
    ),
    "quantity_value_swap": (
        "mapping_error",
        True,
        "SELECT m.mismatch_id FROM mismatches m "
        "JOIN src_keyed s ON s._key = m.record_key JOIN tgt_keyed t ON t._key = m.record_key "
        "WHERE m.kind = 'value_mismatch' AND m.source_column IN ('MENGE', 'NETWR') "
        "AND TRY_CAST(t.net_value AS DOUBLE) = TRY_CAST(s.MENGE AS DOUBLE) "
        "AND abs(TRY_CAST(t.quantity AS DOUBLE) - TRY_CAST(s.NETWR AS DOUBLE) "
        "/ CASE WHEN s.WAERS = 'JPY' THEN 100 ELSE 1 END) < 0.001",
    ),
    "rejected_not_loaded": (
        "missing_rows",
        True,
        "SELECT m.mismatch_id FROM mismatches m JOIN src_keyed s ON s._key = m.record_key "
        "WHERE m.kind = 'missing_in_target' AND s.ABGRU = '02'",
    ),
    "header_rows": (
        "extra_rows",
        True,
        "SELECT m.mismatch_id FROM mismatches m JOIN tgt_keyed t ON t._key = m.record_key "
        "WHERE m.kind = 'extra_in_target' AND t.line_no = '000000'",
    ),
}
# Real causes only: the agreed differences come from the profile.
ORACLE_OPEN_ITEMS: dict[str, tuple[str, bool, str]] = {
    "yen_divided_by_100": (
        "unit_or_scale",
        True,
        "SELECT m.mismatch_id FROM mismatches m JOIN src_keyed s ON s._key = m.record_key "
        "WHERE m.kind = 'value_mismatch' AND m.source_column = 'WRBTR' AND s.WAERS = 'JPY' "
        "AND TRY_CAST(m.source_value AS DECIMAL(18,2)) = 100 * TRY_CAST(m.target_value AS DECIMAL(18,2))",
    ),
    "loaded_twice": (
        "duplicate_keys",
        True,
        "SELECT mismatch_id FROM mismatches WHERE kind = 'duplicate_key_target'",
    ),
    "credit_memo_sign": (
        "value_change",
        True,
        "SELECT m.mismatch_id FROM mismatches m JOIN src_keyed s ON s._key = m.record_key "
        "WHERE m.kind = 'value_mismatch' AND m.source_column = 'WRBTR' AND s.BLART = 'DG' "
        "AND m.source_value = '-' || m.target_value",
    ),
    "company_1200_not_loaded": (
        "missing_rows",
        True,
        "SELECT m.mismatch_id FROM mismatches m JOIN src_keyed s ON s._key = m.record_key "
        "WHERE m.kind = 'missing_in_target' AND s.BUKRS = '1200'",
    ),
    "test_documents": (
        "extra_rows",
        True,
        "SELECT m.mismatch_id FROM mismatches m JOIN tgt_keyed t ON t._key = m.record_key "
        "WHERE m.kind = 'extra_in_target' AND t.document_no LIKE 'TEST%'",
    ),
    "usd_loaded_as_eur": (
        "value_change",
        True,
        "SELECT mismatch_id FROM mismatches WHERE kind = 'value_mismatch' "
        "AND source_column = 'WAERS' AND source_value = 'USD' AND target_value = 'EUR'",
    ),
}
ORACLES = {"customers": ORACLE, "orders": ORACLE_ORDERS, "open_items": ORACLE_OPEN_ITEMS}


def oracle_finding(defect: str, count: int, family: str = "customers") -> FindingInput:
    category, real, sql = ORACLES[family][defect]
    return FindingInput(
        title=f"Planted defect: {defect}",
        category=category,  # type: ignore[arg-type]
        real_issue=real,
        evidence_sql=sql,
        claimed_count=count,
        explanation=f"Explains the {defect} mismatches.",
        business_impact="Test impact.",
        suggested_fix="Test fix.",
    )


@pytest.fixture(autouse=True)
def _allow_test_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test data lives in pytest's temp folder, outside the project, so allow it the way a
    user would allow another data folder."""
    monkeypatch.setenv("RECONAGENT_DATA_DIRS", str(tmp_path))


@pytest.fixture
def demo(tmp_path: Path) -> tuple[Path, Path, Truth]:
    source, target, truth = write_dataset(tmp_path / "data", rows=600, seed=11)
    return source, target, Truth.model_validate_json(truth.read_text("utf-8"))


@pytest.fixture
def ready_job(tmp_path: Path, demo: tuple[Path, Path, Truth]) -> tuple[str, Path, Truth]:
    """A job that has been loaded, mapped with the true mapping, and diffed."""
    source, target, truth = demo
    root = tmp_path / "ws"
    summary = engine.start(str(source), str(target), "test", root=root)
    engine.set_mapping(summary.job_id, truth.mapping.keys, truth.mapping.compare, root=root)
    engine.diff(summary.job_id, root=root)
    return summary.job_id, root, truth
