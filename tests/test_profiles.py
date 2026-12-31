"""Customer profiles: strict loading, rules that cannot hide a real problem, and agreement
that only the user can give."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import duckdb
import pytest
import yaml
from mcp.client.client import Client
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ElicitRequestParams, ElicitResult

from reconagent import engine
from reconagent.customer_profile import MAX_BYTES, parse
from reconagent.jobs import Job
from reconagent.models import CONFIRMED, RELAYED, FindingInput, RuleResult
from reconagent.server import server
from reconagent.synth import OPEN_ITEMS_PROFILE, Truth, write_open_items

from .conftest import ORACLE_OPEN_ITEMS, oracle_finding
from .test_verify_and_score import _review

AGREED = {"date_format": "dates", "company_code_recode": "company_codes"}
AGREED["cleared_items"] = "cleared_items"

BASE: dict[str, Any] = {
    "version": 1,
    "name": "Test",
    "keys": [{"source": "id", "target": "id"}],
    "compare": [{"source": "a", "target": "a"}, {"source": "st", "target": "st"}],
}


def _yaml(*rules: dict[str, Any], **extra: Any) -> bytes:
    rules = tuple({"id": f"r{i}", "reason": "because", **r} for i, r in enumerate(rules))
    return yaml.safe_dump({**BASE, **extra, "agreed": list(rules)}).encode()


def _files(tmp_path: Path, src: str, tgt: str) -> tuple[str, Path]:
    (tmp_path / "s.csv").write_text(src, "utf-8")
    (tmp_path / "t.csv").write_text(tgt, "utf-8")
    root = tmp_path / "ws"
    job = engine.start(str(tmp_path / "s.csv"), str(tmp_path / "t.csv"), "profile", root=root)
    return job.job_id, root


def _run(
    tmp_path: Path, src: str, tgt: str, *rules: dict[str, Any], label: str = CONFIRMED
) -> tuple[str, Path, list[RuleResult]]:
    job_id, root = _files(tmp_path, src, tgt)
    engine.apply_profile(job_id, parse(_yaml(*rules)), label, root=root)
    return job_id, root, engine.diff(job_id, root=root).agreed_rules


def _ids(job_id: str, root: Path, finding_id: str) -> set[str]:
    con = duckdb.connect(str(Job(job_id, root).db_path), read_only=True)
    try:
        rows = con.execute(
            "SELECT mismatch_id FROM evidence WHERE finding_id = ?", [finding_id]
        ).fetchall()
    finally:
        con.close()
    return {str(r[0]) for r in rows}


def _all_ids(job_id: str, root: Path) -> set[str]:
    con = duckdb.connect(str(Job(job_id, root).db_path), read_only=True)
    try:
        return {str(r[0]) for r in con.execute("SELECT mismatch_id FROM mismatches").fetchall()}
    finally:
        con.close()


def _load(tmp_path: Path, load: int, label: str = CONFIRMED) -> tuple[str, Path, Truth]:
    data = tmp_path / "open_items"
    if not data.exists():
        write_open_items(data)
    folder = data / f"load{load}"
    root = tmp_path / "ws"
    job = engine.start(
        str(folder / "source.csv"), str(folder / "target.csv"), f"load{load}", root=root
    )
    engine.apply_profile(
        job.job_id, engine.load_profile(str(data / "profile.yaml")), label, root=root
    )
    engine.diff(job.job_id, root=root)
    truth = Truth.model_validate_json((folder / "truth.json").read_text("utf-8"))
    return job.job_id, root, truth


# --- the demo family ---------------------------------------------------------------------


@pytest.mark.parametrize("load", [1, 2, 3])
def test_open_items_are_fully_explained(tmp_path: Path, load: int) -> None:
    job_id, root, truth = _load(tmp_path, load)
    planted = [i for d in truth.defects for i in d.mismatch_ids]
    assert len(planted) == len(set(planted))  # no mismatch belongs to two defects
    assert _all_ids(job_id, root) == set(planted)

    view = engine.findings(job_id, root=root)
    by_rule = {f.agreed_rule: f for f in view.findings}
    for d in truth.defects:
        if d.name in AGREED:
            assert _ids(job_id, root, by_rule[AGREED[d.name]].finding_id) == set(d.mismatch_ids)
        else:
            finding = oracle_finding(d.name, len(d.mismatch_ids), "open_items")
            assert engine.submit(job_id, finding, root=root).verified, d.name
    results = {r.rule_id: r for r in view.agreed_rules}
    assert results["rounding"].matched == 0 and results["rounding"].finding_id is None
    assert not any(r.warning for r in results.values())

    view = engine.findings(job_id, root=root)
    cov = view.coverage
    agreed = sum(len(d.mismatch_ids) for d in truth.defects if d.name in AGREED)
    assert cov.unexplained == 0 and cov.agreed_mismatches == agreed
    assert cov.real_issue_mismatches + agreed == cov.total_mismatches
    assert view.bridge is not None
    for x in view.bridge.lines:
        assert x.real.net + x.cosmetic.net + x.agreed.net + x.unexplained.net == x.difference
        assert x.unexplained.gross == 0


def test_planted_defects_per_load_and_stable_documents(tmp_path: Path) -> None:
    write_open_items(tmp_path / "o")
    loads = [
        Truth.model_validate_json((tmp_path / "o" / f"load{i}" / "truth.json").read_text("utf-8"))
        for i in (1, 2, 3)
    ]
    names = [{d.name for d in t.defects} - set(AGREED) for t in loads]
    assert names[0] == set(ORACLE_OPEN_ITEMS) - {"usd_loaded_as_eur"}
    assert names[1] == {"loaded_twice"}
    assert names[2] == {"loaded_twice", "credit_memo_sign", "usd_loaded_as_eur"}
    assert [t.rows for t in loads] == [300, 300, 300]
    # The yen and credit memo documents are in every extract, so "fixed" can be checked.
    first = {d.name: d.mismatch_ids for d in loads[0].defects}
    for i in (2, 3):
        text = (tmp_path / "o" / f"load{i}" / "source.csv").read_text("utf-8")
        for name in ("yen_divided_by_100", "credit_memo_sign"):
            assert all(m.split(":")[1].split("|")[0] in text for m in first[name])
        assert ",1200," not in text


def test_committed_open_items_match_the_generator(tmp_path: Path) -> None:
    committed = Path(__file__).resolve().parent.parent / "examples" / "open_items"
    write_open_items(tmp_path / "o")
    for path in sorted((tmp_path / "o").rglob("*.*")):
        original = committed / path.relative_to(tmp_path / "o")
        assert path.read_text("utf-8") == original.read_text("utf-8"), path.name


# --- loading -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (b"[1, 2]", "must be a YAML mapping"),
        (b"version: '1'\nname: x\n", "version: 1"),
        (b"version: true\nname: x\n", "version: 1"),
        (b"version: 1\nname: 0100\n", "quotes"),
        (b"version: 1\nname: NO\n", "quotes"),
        (b"version: 1\nname: 2026-01-01\n", "quotes"),
        (b"version: 1\nname:\n", "quotes"),
        (_yaml().replace(b"name: Test", b"name: Test\nsurprise: 'x'"), "surprise"),
        (b"a: &x [y]\nb: *x\n", "aliases"),
        (b"version: 1\nname: [", "not valid YAML"),
        (b"\xff\xfe\x00", "UTF-8"),
        (b"x" * (MAX_BYTES + 1), "larger than 64 KB"),
        (b"[" * 20000, "nested|not valid YAML"),
        (b"!!python/object/apply:os.system ['echo']", "not valid YAML"),
        (_yaml({"type": "sql", "column": "a"}), "type"),
        (
            _yaml({"type": "value_map", "column": "a", "map": {"1000": "x"}}).replace(
                b"'1000'", b"1000"
            ),
            "quotes",
        ),
        (_yaml({"type": "ignore_case", "column": "id"}), "key column"),
        (_yaml({"type": "ignore_case", "column": "zz"}), "not a source column in compare"),
        (_yaml({"type": "ignore_case", "column": "a", "id": "a b"}), "id"),
        (_yaml({"type": "value_map", "column": "a", "map": {"x$$": "y"}}), "invisible"),
        (_yaml({"type": "value_map", "column": "a", "map": {"x\u202e": "y"}}), "invisible"),
        (_yaml({"type": "value_map", "column": "a", "map": {"x\n": "y"}}), "invisible"),
        (_yaml({"type": "value_map", "column": "a", "map": {"x": "x"}}), "itself"),
        (
            _yaml(
                {"type": "same_date", "column": "a", "source_format": "%s", "target_format": "%Y"}
            ),
            "not supported",
        ),
        *[
            (_yaml({"type": "numeric_tolerance", "column": "a", "max_difference": v}), "above zero")
            for v in ("0", "0.00", "-1", "1e9", "inf", "0.0000001", " 1")
        ],
        (
            _yaml(
                {"type": "ignore_case", "column": "a", "id": "same"},
                {"type": "ignore_case", "column": "st", "id": "same"},
            ),
            "own id",
        ),
    ],
)
def test_bad_profiles_are_refused(text: bytes, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse(text)


def test_profile_columns_must_exist_and_paths_are_confined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id, root = _files(tmp_path, "id,a\n1,x\n", "id,a\n1,x\n")
    rule = {"type": "excluded_rows", "side": "target", "column": "gone", "values": ["x"]}
    with pytest.raises(ValueError, match='source "st", target "gone", target "st"'):
        engine.profile_text(job_id, parse(_yaml(rule)), root=root)
    monkeypatch.setenv("RECONAGENT_DATA_DIRS", str(tmp_path / "ws"))
    (tmp_path / "p.yaml").write_bytes(_yaml())
    with pytest.raises(ValueError, match="outside the project"):
        engine.load_profile(str(tmp_path / "p.yaml"))


# --- rules cannot hide a real problem ---------------------------------------------------------


def test_tolerance_never_matches_blank_or_unreadable_values(tmp_path: Path) -> None:
    src = "id,a,st\n1,0.004,x\n2,0.004,x\n3,,x\n4,1.00,x\n5,1.00-,x\n6,1.00,x\n7,n/a,x\n"
    tgt = "id,a,st\n1,,x\n2,n/a,x\n3,0.004,x\n4,1.01,x\n5,-1.01,x\n6,1.011,x\n7,,x\n"
    rule = {"type": "numeric_tolerance", "column": "a", "max_difference": "0.01"}
    job_id, root, [result] = _run(tmp_path, src, tgt, rule)
    assert result.matched == 2
    assert _ids(job_id, root, "F1") == {"value:4:a", "value:5:a"}


def test_excluded_rows_need_every_row_of_the_key(tmp_path: Path) -> None:
    src = "id,a,st\n1,x,C\n2,x,C\n2,x,O\n3,x,C\n3,x,C\n4,x,\n5,x,C\n6,x,O\n7,x,O\n8,x,O\n9,x,O\n"
    tgt = "id,a,st\n5,x,C\n6,x,O\n7,x,O\n8,x,O\n9,x,O\nT,x,C\n"
    rule = {"type": "excluded_rows", "side": "source", "column": "st", "values": ["C"]}
    job_id, root, [result] = _run(tmp_path, src, tgt, rule)
    # 2 has an open row, 4 is blank, T is only in the target: none of them is covered.
    assert _ids(job_id, root, "F1") == {"missing:1", "missing:3"}
    assert result.not_followed == 1  # 5 was excluded and loaded anyway
    assert "loaded anyway" in result.warning


def test_value_map_reports_records_that_kept_the_old_value(tmp_path: Path) -> None:
    src = "id,a,st\n1,1000,x\n2,1000,x\n3,1000,x\n4,2000,x\n"
    tgt = "id,a,st\n1,DE01,x\n2,1000,x\n3,DE99,x\n4,2000,x\n"
    rule = {"type": "value_map", "column": "a", "map": {"1000": "DE01"}}
    job_id, root, [result] = _run(tmp_path, src, tgt, rule)
    assert _ids(job_id, root, "F1") == {"value:1:a"}
    assert result.not_followed == 1
    html = Path(engine.report(job_id, root=root).html).read_text("utf-8")
    assert "WARNING: Rule r0 was not followed: 1 matched records still hold the old value." in html


def test_target_side_spaces_and_case_rules(tmp_path: Path) -> None:
    src = "id,a,st\n1,Ab ,x\n2,AB,x\n3,AB ,x\n"
    tgt = "id,a,st\n1,Ab,x\n2,ab,x\n3,ab,x\nT1,z,TEST\nT2,z,x\n"
    job_id, root, results = _run(
        tmp_path,
        src,
        tgt,
        {"type": "ignore_outer_spaces", "column": "a"},
        {"type": "ignore_case", "column": "a"},
        {"type": "excluded_rows", "side": "target", "column": "st", "values": ["TEST"]},
    )
    assert [_ids(job_id, root, f"F{i}") for i in (1, 2, 3)] == [
        {"value:1:a"},
        {"value:2:a"},
        {"extra:T1"},
    ]
    assert engine.findings(job_id, root=root).coverage.unexplained == 2  # row 3 and T2


def test_control_totals_follow_an_agreed_recode(tmp_path: Path) -> None:
    job_id, root, _ = _load(tmp_path, 2)
    b = engine.findings(job_id, root=root).bridge
    assert b is not None and {c.group for c in b.control_totals} == {"DE01", "FR01"}
    # If the user rejects the recode, the old and new codes show up apart again.
    fid = next(
        f.finding_id
        for f in engine.findings(job_id, root=root).findings
        if f.agreed_rule == "company_codes"
    )
    engine.decide(job_id, fid, "rejected", source=CONFIRMED, root=root)
    b = engine.findings(job_id, root=root).bridge
    assert b is not None and {"1000", "DE01"} <= {c.group for c in b.control_totals}


# --- agreed is its own class ---------------------------------------------------------------

DIFF_SRC = "id,a,st\n1,X,x\n2,X,x\n3,X,x\n4,q,x\n"
DIFF_TGT = "id,a,st\n1,x,x\n2,x,x\n3,x,x\n4,z,x\n"
CASE_RULE = {"type": "ignore_case", "column": "a"}


def _claim(where: str, count: int, real: bool) -> FindingInput:
    return FindingInput(
        title="A claim about some rows",
        category="value_change",
        real_issue=real,
        evidence_sql=f"SELECT mismatch_id FROM mismatches WHERE {where}",
        claimed_count=count,
        explanation="x",
        business_impact="x",
        suggested_fix="x",
    )


def test_real_beats_cosmetic_beats_agreed(tmp_path: Path) -> None:
    job_id, root, _ = _run(tmp_path, DIFF_SRC, DIFF_TGT, CASE_RULE)
    engine.submit(job_id, _claim("record_key IN ('1', '2')", 2, False), root=root)
    engine.submit(job_id, _claim("record_key = '1'", 1, True), root=root)
    cov = engine.findings(job_id, root=root).coverage
    counts = (cov.real_issue_mismatches, cov.cosmetic_mismatches, cov.agreed_mismatches)
    assert counts == (1, 1, 1)
    assert sum(counts) + cov.unexplained == cov.total_mismatches == 4


def test_the_model_cannot_claim_agreed(tmp_path: Path) -> None:
    job_id, root, _ = _run(tmp_path, DIFF_SRC, DIFF_TGT, CASE_RULE)
    data = {**_claim("record_key = '4'", 1, False).model_dump(), "origin": "agreed"}
    data["agreed_rule"] = "r0"
    engine.submit(job_id, FindingInput.model_validate(data), root=root)
    saved = engine.get_finding(job_id, "F2", root=root)
    assert saved.origin == "investigated" and saved.agreed_rule == ""
    assert "origin" not in FindingInput.model_json_schema()["properties"]


def test_agreed_findings_cannot_be_replaced_or_reviewed(tmp_path: Path) -> None:
    job_id, root, _ = _run(tmp_path, DIFF_SRC, DIFF_TGT, CASE_RULE)
    with pytest.raises(ValueError, match="cannot be replaced"):
        engine.submit(job_id, _claim("record_key = '1'", 1, False), "F1", root=root)
    with pytest.raises(ValueError, match="nothing to review"):
        engine.review(job_id, "F1", _review("accept"), root=root)
    engine.decide(job_id, "F1", "rejected", source=CONFIRMED, root=root)
    cov = engine.findings(job_id, root=root).coverage
    assert cov.agreed_mismatches == 0 and cov.unexplained == 4


def test_agreed_headline_status_and_hash(tmp_path: Path) -> None:
    job_id, root, _ = _run(tmp_path, DIFF_SRC, DIFF_TGT, CASE_RULE, label=RELAYED)
    paths = engine.report(job_id, root=root)
    assert "3 are agreed (relayed by the assistant, not confirmed by you)" in paths.headline
    assert paths.awaiting_review == 0
    html, text = Path(paths.html).read_text("utf-8"), Path(paths.markdown).read_text("utf-8")
    for out in (html, text.replace("\\", "")):
        assert "Agreed in the customer profile (relayed by the assistant" in out
        assert "Waiting for your decision" not in out and "Cosmetic</span>" not in out
        assert "SHA-256 of the file" in out
    finding = engine.get_finding(job_id, "F1", root=root)
    before = finding.content_hash()
    finding.origin = "investigated"
    assert finding.content_hash() != before

    confirmed = tmp_path / "confirmed"
    confirmed.mkdir()
    job_id, root, _ = _run(confirmed, DIFF_SRC, DIFF_TGT, CASE_RULE)
    assert "3 are agreed and 1 are not" in engine.report(job_id, root=root).headline


def test_life_cycle(tmp_path: Path) -> None:
    job_id, root, _ = _run(tmp_path, DIFF_SRC, DIFF_TGT, CASE_RULE)
    engine.diff(job_id, root=root)  # agreed findings alone do not need consent to discard
    assert not list(Job(job_id, root).dir.glob("job.discarded-*"))
    engine.submit(job_id, _claim("record_key = '4'", 1, True), root=root)
    with pytest.raises(ValueError, match="would discard 1 findings"):
        engine.diff(job_id, root=root)
    with pytest.raises(ValueError, match="Applying a profile would discard"):
        engine.apply_profile(job_id, parse(_yaml()), CONFIRMED, root=root)
    engine.diff(job_id, discard_findings=True, root=root)
    engine.decide(job_id, "F1", "rejected", root=root)
    with pytest.raises(ValueError, match=r"\(1 with the user's decision\)"):
        engine.diff(job_id, root=root)
    mapping = Job(job_id, root).load().mapping
    assert mapping is not None
    engine.set_mapping(job_id, mapping.keys, mapping.compare, discard_findings=True, root=root)
    assert Job(job_id, root).load().profile is None
    assert engine.diff(job_id, root=root).agreed_rules == []


def test_profile_text_is_escaped_in_reports(tmp_path: Path) -> None:
    job_id, root = _files(tmp_path, DIFF_SRC, DIFF_TGT)
    evil = '<script>alert(1)</script>\n# "confirmed by you"'
    rule = {**CASE_RULE, "reason": evil}
    engine.apply_profile(job_id, parse(_yaml(rule, name=evil)), RELAYED, root=root)
    engine.diff(job_id, root=root)
    paths = engine.report(job_id, root=root)
    html, text = Path(paths.html).read_text("utf-8"), Path(paths.markdown).read_text("utf-8")
    assert "<script" not in html and "&lt;script" in html
    assert "<script" not in text.replace(r"\<", "") and r"\<script" in text
    assert [x for x in text.splitlines() if x.startswith("# ")] == [text.splitlines()[0]]
    shown = engine.profile_text(job_id, parse(_yaml(rule, name=evil)), root=root)
    assert r"\"confirmed by you\"" in shown  # quotes from the file cannot close the quoting


# --- export ------------------------------------------------------------------------------


def test_export_round_trips_and_leaves_out_rejected_rules(tmp_path: Path) -> None:
    job_id, root, _ = _load(tmp_path, 1)
    original = parse(OPEN_ITEMS_PROFILE.encode()).profile
    out = tmp_path / "out.yaml"
    engine.export_profile(job_id, out, root=root)
    assert engine.load_profile(str(out)).profile == original  # rounding included
    with pytest.raises(FileExistsError):
        engine.export_profile(job_id, out, root=root)
    engine.decide(job_id, "F1", "rejected", root=root)
    engine.export_profile(job_id, tmp_path / "less.yaml", root=root)
    left = engine.load_profile(str(tmp_path / "less.yaml")).profile
    assert [r.id for r in left.agreed] == ["company_codes", "rounding", "cleared_items"]


# --- the user's agreement ------------------------------------------------------------------


def _with_client(answer: Any, *calls: tuple[str, dict[str, Any]]) -> tuple[list[Any], list[str]]:
    """Call tools through a real client that can ask the user, who answers with `answer`."""
    prompts: list[str] = []

    async def ask(_: Any, params: ElicitRequestParams) -> ElicitResult:
        prompts.append(params.message)
        reply = answer(params.message) if callable(answer) else answer
        return ElicitResult(action="accept", content=reply)

    async def run() -> list[Any]:
        async with Client(server, mode="legacy", elicitation_callback=ask) as client:
            return [await client.call_tool(name, args) for name, args in calls]

    return asyncio.run(run()), prompts


@pytest.fixture
def profile_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, Path, Path]:
    job_id, root = _files(tmp_path, DIFF_SRC, DIFF_TGT)
    monkeypatch.setenv("RECONAGENT_HOME", str(root))
    path = tmp_path / "p.yaml"
    path.write_bytes(_yaml(CASE_RULE))
    return job_id, root, path


def test_the_user_confirms_exactly_what_was_shown(profile_job: tuple[str, Path, Path]) -> None:
    job_id, root, path = profile_job
    shown = path.read_bytes()

    def swap_then_agree(message: str) -> dict[str, bool]:
        # The file changes while the prompt is open. The user agreed to what they saw.
        path.write_bytes(
            _yaml({"type": "excluded_rows", "side": "source", "column": "st", "values": ["x"]})
        )
        return {"apply": True}

    [result], [prompt] = _with_client(
        swap_then_agree, ("apply_profile", {"job_id": job_id, "profile_path": str(path)})
    )
    assert not result.is_error, result.content
    assert result.structured_content["label"] == CONFIRMED
    assert 'accept differences in upper and lower case. Reason, from the file: "because"' in prompt
    assert "NOT compared, so never checked: none" in prompt
    saved = Job(job_id, root).load().profile
    assert saved is not None and saved.profile == parse(shown).profile
    assert saved.sha256 == parse(shown).sha256 and saved.sha256 in prompt


def test_a_declined_profile_changes_nothing(profile_job: tuple[str, Path, Path]) -> None:
    job_id, root, path = profile_job
    before = Job(job_id, root).meta_path.read_bytes()
    [result], _ = _with_client(
        {"apply": False}, ("apply_profile", {"job_id": job_id, "profile_path": str(path)})
    )
    assert result.is_error and "did not agree" in result.content[0].text
    assert Job(job_id, root).meta_path.read_bytes() == before


def test_without_a_prompt_the_agreement_is_relayed(profile_job: tuple[str, Path, Path]) -> None:
    job_id, _, path = profile_job
    args = {"job_id": job_id, "profile_path": str(path)}
    result = asyncio.run(server.call_tool("apply_profile", args))
    assert result.structured_content["label"] == RELAYED
    with pytest.raises(ToolError, match="outside the project|File not found"):
        asyncio.run(server.call_tool("apply_profile", {**args, "profile_path": "/nope.yaml"}))


def test_the_decision_prompt_says_agreed(profile_job: tuple[str, Path, Path]) -> None:
    job_id, root, path = profile_job
    engine.apply_profile(job_id, engine.load_profile(str(path)), RELAYED, root=root)
    engine.diff(job_id, root=root)
    [result], [prompt] = _with_client(
        {"decision": "rejected", "note": ""},
        ("record_decision", {"job_id": job_id, "finding_id": "F1", "decision": "accepted"}),
    )
    assert "Marked as: agreed in the customer profile (relayed by the assistant" in prompt
    assert "cosmetic" not in prompt
    assert result.structured_content["decision"] == "rejected"


def test_command_line_runs_are_labelled_and_export_refuses_to_overwrite(tmp_path: Path) -> None:
    def cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "reconagent.cli", *args],
            capture_output=True, text=True, cwd=tmp_path, check=False,
        )  # fmt: skip

    assert cli("demo", "--family", "open_items").returncode == 0
    data = tmp_path / "examples" / "open_items"
    assert not (tmp_path / "examples" / "customers").exists()
    files = [str(data / "load1" / f"{side}.csv") for side in ("source", "target")]
    run = cli("run", *files, "--profile", str(data / "profile.yaml"))
    assert run.returncode == 0, run.stderr
    assert "Agreement: applied from the command line, not confirmed" in run.stdout
    assert "Agreed (applied from the command line, not confirmed): 510 mismatches" in run.stdout
    assert "rounding (numeric_tolerance): matched nothing" in run.stdout
    job_id = next(x for x in run.stdout.splitlines() if x.startswith("Job: "))[5:]
    assert cli("profile", "export", job_id, "--out", "p.yaml").returncode == 0
    again = cli("profile", "export", job_id, "--out", "p.yaml")
    assert again.returncode != 0 and "already exists" in again.stderr
    meta = json.loads((tmp_path / ".reconagent" / job_id / "job.json").read_text("utf-8"))
    assert meta["profile"]["label"] == "applied from the command line, not confirmed"
