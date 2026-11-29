"""The agentic reviewer's rubric, and the rules for recording reviews and decisions.

The rubric is a list of quality dimensions (QDs), each a pass/fail question. Pass/fail is
deliberate: model judges agree with themselves and with people far more often on binary
questions than on 1-10 scores.
"""

from __future__ import annotations

from functools import cache
from importlib import resources
from typing import Literal

import yaml

from .models import Finding, JobMeta, Review, Rubric


@cache
def load_rubric() -> Rubric:
    text = resources.files("reconagent").joinpath("qds/findings.yaml").read_text("utf-8")
    return Rubric.model_validate(yaml.safe_load(text))


def _find(meta: JobMeta, finding_id: str) -> Finding:
    for f in meta.findings:
        if f.finding_id == finding_id:
            return f
    raise ValueError(
        f"No finding {finding_id!r}. Saved findings: {[f.finding_id for f in meta.findings]}"
    )


def record_review(meta: JobMeta, finding_id: str, review: Review) -> Finding:
    finding = _find(meta, finding_id)
    if finding.decision != "pending":
        raise ValueError(
            f"{finding_id} already has the user's decision ({finding.decision}); a review can "
            "no longer change it."
        )
    expected = {d.id for d in load_rubric().dimensions}
    given = [r.qd for r in review.results]
    if len(given) != len(set(given)):
        raise ValueError("Each quality dimension may appear only once.")
    if set(given) != expected:
        missing = sorted(expected - set(given))
        unknown = sorted(set(given) - expected)
        raise ValueError(
            f"Review must score every dimension once. Missing {missing}, unknown {unknown}."
        )
    all_passed = all(r.passed for r in review.results)
    if review.verdict == "accept" and not all_passed:
        raise ValueError("Accept only when every dimension passes. Use revise or reject.")
    if review.verdict != "accept" and all_passed:
        raise ValueError(
            f"A {review.verdict} needs at least one failed dimension that says what is wrong."
        )
    finding.review = review
    return finding


def record_decision(
    meta: JobMeta,
    finding_id: str,
    decision: Literal["accepted", "rejected"],
    note: str,
    source: str = "",
) -> Finding:
    finding = _find(meta, finding_id)
    finding.decision = decision
    finding.decision_note = note
    finding.decision_source = source
    return finding
