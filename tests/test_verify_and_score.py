from __future__ import annotations

from pathlib import Path

import pytest

from reconagent import engine
from reconagent.jobs import Job
from reconagent.models import QDResult, Review
from reconagent.review import load_rubric
from reconagent.score import score
from reconagent.synth import Truth

from .conftest import oracle_finding


def _count(truth: Truth, name: str) -> int:
    return next(len(d.mismatch_ids) for d in truth.defects if d.name == name)


def test_perfect_agent_explains_everything(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, truth = ready_job
    for d in truth.defects:
        result = engine.submit(job_id, oracle_finding(d.name, len(d.mismatch_ids)), root=root)
        assert result.verified, (d.name, result.notes)
        assert result.overlaps == {}

    view = engine.findings(job_id, root=root)
    assert view.coverage.unexplained == 0
    assert view.coverage.explained == view.coverage.total_mismatches

    result = score(Job(job_id, root), truth)
    assert result.defects_found == result.defects_total
    assert result.category_accuracy == 1.0
    assert result.real_issue_accuracy == 1.0
    assert result.coverage == 1.0


def test_wrong_count_is_not_saved(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, truth = ready_job
    real = _count(truth, "duplicate_load")
    result = engine.submit(job_id, oracle_finding("duplicate_load", real + 5), root=root)
    assert not result.verified
    assert result.finding_id is None
    assert result.actual_count == real
    assert any("claimed" in n for n in result.notes)
    assert engine.findings(job_id, root=root).findings == []


def test_evidence_must_return_mismatch_ids(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, _ = ready_job
    finding = oracle_finding("duplicate_load", 1)
    finding.evidence_sql = (
        "SELECT DISTINCT record_key FROM mismatches WHERE kind = 'duplicate_key_target'"
    )
    result = engine.submit(job_id, finding, root=root)
    assert not result.verified
    assert "mismatch_id" in result.notes[0]


def test_writes_in_evidence_are_rejected(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, _ = ready_job
    finding = oracle_finding("duplicate_load", 1)
    finding.evidence_sql = "DELETE FROM mismatches"
    result = engine.submit(job_id, finding, root=root)
    assert not result.verified
    assert "SELECT" in result.notes[0]


def test_overlap_is_reported_and_findings_can_be_revised(
    ready_job: tuple[str, Path, Truth],
) -> None:
    job_id, root, truth = ready_job
    first = engine.submit(
        job_id, oracle_finding("email_truncated", _count(truth, "email_truncated")), root=root
    )
    assert first.verified and first.finding_id == "F1"

    # A narrower finding over some of the same rows: keys ending in 1.
    subset = (
        "SELECT mismatch_id FROM mismatches WHERE kind = 'value_mismatch' "
        "AND source_column = 'SMTP_ADDR' AND record_key LIKE '%1'"
    )
    n = engine.sql(job_id, f"SELECT count(*) FROM ({subset})", root=root).rows[0][0]
    assert isinstance(n, int) and n > 0
    broad = oracle_finding("email_truncated", n)
    broad.evidence_sql = subset
    second = engine.submit(job_id, broad, root=root)
    assert second.verified and second.overlaps == {"F1": n}

    revised = engine.submit(
        job_id, oracle_finding("wrong_city", _count(truth, "wrong_city")), "F2", root=root
    )
    assert revised.finding_id == "F2" and revised.overlaps == {}
    titles = [f.title for f in engine.findings(job_id, root=root).findings]
    assert titles == ["Planted defect: email_truncated", "Planted defect: wrong_city"]


def _review(verdict: str, failing: str | None = None) -> Review:
    return Review(
        verdict=verdict,  # type: ignore[arg-type]
        results=[
            QDResult(qd=d.id, passed=d.id != failing, comment="ok")
            for d in load_rubric().dimensions
        ],
        summary="test",
    )


def test_review_rules(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, truth = ready_job
    engine.submit(job_id, oracle_finding("test_rows", _count(truth, "test_rows")), root=root)

    with pytest.raises(ValueError, match="every dimension"):
        engine.review(job_id, "F1", _review("accept", failing="counter_check"), root=root)
    partial = _review("accept")
    partial.results = partial.results[:2]
    with pytest.raises(ValueError, match="Missing"):
        engine.review(job_id, "F1", partial, root=root)

    saved = engine.review(job_id, "F1", _review("accept"), root=root)
    assert saved.review is not None and saved.review.verdict == "accept"


def test_rejected_findings_stop_counting(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, truth = ready_job
    engine.submit(job_id, oracle_finding("test_rows", _count(truth, "test_rows")), root=root)
    before = engine.findings(job_id, root=root).coverage.explained
    engine.decide(job_id, "F1", "rejected", "not a real cause", root=root)
    after = engine.findings(job_id, root=root).coverage.explained
    assert before == _count(truth, "test_rows") and after == 0


def test_report_is_written(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, truth = ready_job
    for d in truth.defects:
        engine.submit(job_id, oracle_finding(d.name, len(d.mismatch_ids)), root=root)
    engine.decide(job_id, "F1", "accepted", root=root)
    paths = engine.report(job_id, root=root)
    html = Path(paths.html).read_text("utf-8")
    assert "0 are not explained yet" in paths.headline
    assert "Accepted by you" in html
    assert "<script" not in html
    checks = Path(paths.checks_sql).read_text("utf-8")
    assert "duplicate_key_target" in checks  # real issues get a check
    assert "ERDAT" not in checks  # cosmetic ones do not


def test_parallel_submissions_are_all_saved(ready_job: tuple[str, Path, Truth]) -> None:
    """Investigators may submit at the same moment; no finding may be lost or share an id."""
    from concurrent.futures import ThreadPoolExecutor

    job_id, root, truth = ready_job
    with ThreadPoolExecutor(max_workers=len(truth.defects)) as pool:
        results = list(
            pool.map(
                lambda d: engine.submit(
                    job_id, oracle_finding(d.name, len(d.mismatch_ids)), root=root
                ),
                truth.defects,
            )
        )
    assert all(r.verified for r in results)
    saved = engine.findings(job_id, root=root).findings
    assert len(saved) == len(truth.defects)
    assert len({f.finding_id for f in saved}) == len(saved)
