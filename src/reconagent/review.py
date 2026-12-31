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

from .jobs import now_iso
from .models import CONFIRMED, DecisionEvent, Finding, JobMeta, Review, Rubric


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
    if finding.origin == "agreed":
        raise ValueError(
            f"{finding_id} comes from the customer profile, so there is nothing to review. The "
            "user can still reject it with record_decision."
        )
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
    failed_with_reason = [r for r in review.results if not r.passed and r.comment.strip()]
    if review.verdict != "accept" and (all_passed or not failed_with_reason):
        raise ValueError(
            f"A {review.verdict} needs at least one failed dimension with a comment that says "
            "what is wrong."
        )
    finding.review = review
    return finding


def record_decision(
    meta: JobMeta,
    finding_id: str,
    decision: Literal["accepted", "rejected"],
    note: str,
    source: str = "",
    expected_hash: str | None = None,
) -> Finding:
    finding = _find(meta, finding_id)
    if expected_hash is not None and finding.content_hash() != expected_hash:
        raise ValueError(
            f"{finding_id} changed while the user was being asked, so the decision was not "
            "saved. Ask again."
        )
    if finding.decision_source == CONFIRMED and source != CONFIRMED:
        if decision == finding.decision:
            # Nothing to change. Saving it would replace the user's own confirmation with a
            # relayed one, which the next relayed decision could then overturn.
            return finding
        raise ValueError(
            f"The user confirmed '{finding.decision}' for {finding_id} directly. A relayed "
            "decision cannot change that; the user has to confirm the change."
        )
    if finding.origin == "agreed" and meta.profile is not None:
        # Kept with the profile, because the next diff makes the agreed findings again.
        kept = [r for r in meta.profile.rejected_rules if r != finding.agreed_rule]
        meta.profile.rejected_rules = (
            [*kept, finding.agreed_rule] if decision == "rejected" else kept
        )
    finding.decision = decision
    finding.decision_note = note
    finding.decision_source = source
    finding.decision_history.append(
        DecisionEvent(decision=decision, source=source, note=note, at=now_iso())
    )
    return finding
