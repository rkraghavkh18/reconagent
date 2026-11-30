"""Score a job's findings against planted ground truth, with set arithmetic.

A planted defect counts as found when one finding's evidence covers at least 90% of the
defect's mismatches and at least 90% of that finding's evidence belongs to the defect.
"""

from __future__ import annotations

from collections.abc import Callable

from pydantic import BaseModel

from .jobs import Job
from .models import Finding, JobMeta
from .sql import sandbox
from .synth import Truth
from .verify import active, coverage

THRESHOLD = 0.9


class DefectScore(BaseModel):
    defect: str
    mismatches: int
    found: bool
    finding_id: str | None
    recall: float
    precision: float
    category_ok: bool
    real_issue_ok: bool | None


class Score(BaseModel):
    defects: list[DefectScore]
    defects_found: int
    defects_total: int
    category_accuracy: float
    real_issue_accuracy: float | None
    findings_total: int
    findings_matching_a_defect: int
    coverage: float


def evidence_sets(job: Job, findings: list[Finding]) -> dict[str, set[str]]:
    """The frozen, verified ids of each finding: exactly what the verifier checked."""
    out: dict[str, set[str]] = {}
    with sandbox(job.db_path, deterministic=True) as con:
        for f in findings:
            rows = con.execute(
                "SELECT mismatch_id FROM evidence WHERE finding_id = ?", [f.finding_id]
            ).fetchall()
            out[f.finding_id] = {str(r[0]) for r in rows}
    return out


def _key_order(truth: Truth, meta: JobMeta) -> Callable[[str], str]:
    """Rewrite truth ids when the agent chose the same composite key in another order.

    (order, line) and (line, order) identify the same rows; only the text of the key
    differs. Picking a different order is not a mistake, so it should not cost points.
    """
    truth_keys = [k.source for k in truth.mapping.keys]
    job_keys = [k.source for k in meta.mapping.keys] if meta.mapping else truth_keys
    if job_keys == truth_keys or sorted(job_keys) != sorted(truth_keys):
        return lambda mid: mid
    perm = [truth_keys.index(k) for k in job_keys]

    def remap(mid: str) -> str:
        prefix, rest = mid.split(":", 1)
        key, column = rest.rsplit(":", 1) if prefix == "value" else (rest, None)
        parts = key.split("|")
        key = "|".join(parts[i] for i in perm)
        return f"{prefix}:{key}" + (f":{column}" if column else "")

    return remap


def score(job: Job, truth: Truth) -> Score:
    meta = job.load()
    findings = active(meta.findings)
    sets = evidence_sets(job, findings)
    by_id = {f.finding_id: f for f in findings}
    remap = _key_order(truth, meta)

    results: list[DefectScore] = []
    matched_findings: set[str] = set()
    for d in truth.defects:
        target = {remap(i) for i in d.mismatch_ids}
        best_id, best_recall, best_precision = None, 0.0, 0.0
        for fid, ids in sets.items():
            shared = len(target & ids)
            recall = shared / len(target)
            precision = shared / len(ids) if ids else 0.0
            if recall > best_recall or (recall == best_recall and precision > best_precision):
                best_id, best_recall, best_precision = fid, recall, precision
        found = best_recall >= THRESHOLD and best_precision >= THRESHOLD
        f = by_id.get(best_id) if (found and best_id) else None
        if f:
            matched_findings.add(f.finding_id)
        results.append(
            DefectScore(
                defect=d.name,
                mismatches=len(target),
                found=found,
                finding_id=best_id if found else None,
                recall=round(best_recall, 3),
                precision=round(best_precision, 3),
                category_ok=bool(f and f.category in d.categories),
                real_issue_ok=None
                if d.real_issue is None
                else bool(f and f.real_issue == d.real_issue),
            )
        )

    graded_real = [r for r in results if r.real_issue_ok is not None]
    with sandbox(job.db_path, deterministic=True) as con:
        cov = coverage(con, meta.findings)
    return Score(
        defects=results,
        defects_found=sum(r.found for r in results),
        defects_total=len(results),
        category_accuracy=round(sum(r.category_ok for r in results) / len(results), 3),
        real_issue_accuracy=(
            round(sum(bool(r.real_issue_ok) for r in graded_real) / len(graded_real), 3)
            if graded_real
            else None
        ),
        findings_total=len(findings),
        findings_matching_a_defect=len(matched_findings),
        coverage=round(cov.explained / cov.total_mismatches, 3) if cov.total_mismatches else 1.0,
    )
