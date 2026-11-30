"""Regression tests for the issues the adversarial security review reproduced."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from reconagent import engine
from reconagent.jobs import Job, workspace
from reconagent.models import ColumnPair, FindingInput
from reconagent.report import one_line
from reconagent.synth import Truth

from .conftest import oracle_finding


def _count(truth: Truth, name: str) -> int:
    return next(len(d.mismatch_ids) for d in truth.defects if d.name == name)


# --- checks.sql injection -------------------------------------------------------------


@pytest.mark.parametrize("bad", ["City changed\nCOPY x TO 'a.bat';", "Title\rCOPY", "Tab\tok?"])
def test_titles_with_control_characters_are_rejected(bad: str) -> None:
    with pytest.raises(ValidationError):
        FindingInput(
            title=bad,
            category="value_change",
            real_issue=True,
            evidence_sql="SELECT mismatch_id FROM mismatches",
            claimed_count=1,
            explanation="x",
            business_impact="x",
            suggested_fix="x",
        )


def test_checks_sql_is_locked_down_and_well_terminated(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, truth = ready_job
    finding = oracle_finding("duplicate_load", _count(truth, "duplicate_load"))
    finding.evidence_sql += " -- a trailing comment"
    assert engine.submit(job_id, finding, root=root).verified
    engine.submit(job_id, oracle_finding("test_rows", _count(truth, "test_rows")), root=root)
    checks = Path(engine.report(job_id, root=root).checks_sql).read_text("utf-8")
    lines = checks.splitlines()
    for setting in (
        "SET TimeZone = 'UTC';",
        "SET threads = 1;",
        "SET enable_external_access = false;",
    ):
        assert setting in lines
    assert "a trailing comment" not in checks  # stored as DuckDB's canonical SQL
    import duckdb

    con = duckdb.connect()
    statements = con.extract_statements(checks)
    # 6 settings + 2 checks: nothing merged or split.
    statements = statements[4:]
    assert len(statements) == 4


def test_one_line_removes_every_line_break() -> None:
    assert one_line("a\nb\r\nc\x00d\te") == "a b c d e"


# --- file access ---------------------------------------------------------------------


@pytest.mark.parametrize("path", ["\\\\attacker\\share\\x.csv", "//attacker/share/x.csv"])
def test_network_paths_are_refused(path: str) -> None:
    with pytest.raises(ValueError, match="Network"):
        engine.resolve_path(path)


def test_files_outside_the_project_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RECONAGENT_DATA_DIRS", raising=False)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "project"))
    (tmp_path / "project").mkdir()
    secret = tmp_path / "secret.csv"
    secret.write_text("a\n1\n")
    with pytest.raises(ValueError, match="outside the project"):
        engine.resolve_path(str(secret))
    with pytest.raises(ValueError, match="outside the project"):
        engine.resolve_path("../secret.csv")
    inside = tmp_path / "project" / "ok.csv"
    inside.write_text("a\n1\n")
    assert engine.resolve_path("ok.csv") == inside.resolve()


def test_glob_characters_and_big_files_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="pattern"):
        engine.resolve_path(str(tmp_path / "data[1].csv"))
    big = tmp_path / "big.csv"
    big.write_text("a\n" + "1\n" * 600_000)
    monkeypatch.setenv("RECONAGENT_MAX_FILE_MB", "0")
    with pytest.raises(ValueError, match="limit"):
        engine.resolve_path(str(big))


def test_workspace_ignores_itself_in_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECONAGENT_HOME", str(tmp_path / "ws"))
    assert (workspace() / ".gitignore").read_text("utf-8").strip().endswith("*")


# --- verification integrity -----------------------------------------------------------


def test_user_decisions_beat_reviews_and_cannot_be_overwritten(
    ready_job: tuple[str, Path, Truth],
) -> None:
    from .test_verify_and_score import _review

    job_id, root, truth = ready_job
    n = _count(truth, "test_rows")
    engine.submit(job_id, oracle_finding("test_rows", n), root=root)
    engine.review(job_id, "F1", _review("reject", failing="evidence_tests_cause"), root=root)
    assert engine.findings(job_id, root=root).coverage.explained == 0
    engine.decide(job_id, "F1", "accepted", root=root)
    assert engine.findings(job_id, root=root).coverage.explained == n  # the user wins
    with pytest.raises(ValueError, match="decision"):
        engine.review(job_id, "F1", _review("accept"), root=root)
    with pytest.raises(ValueError, match="decision"):
        engine.submit(job_id, oracle_finding("test_rows", n), "F1", root=root)


def test_headline_numbers_add_up_with_overlaps(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, truth = ready_job
    engine.submit(
        job_id, oracle_finding("email_truncated", _count(truth, "email_truncated")), root=root
    )
    overlap = oracle_finding("email_truncated", _count(truth, "email_truncated"))
    overlap.real_issue = False  # the same rows, also claimed as cosmetic
    engine.submit(job_id, overlap, root=root)
    cov = engine.findings(job_id, root=root).coverage
    assert (
        cov.real_issue_mismatches + cov.cosmetic_mismatches + cov.unexplained
        == cov.total_mismatches
    )


def test_remapping_needs_explicit_consent(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, truth = ready_job
    engine.submit(job_id, oracle_finding("test_rows", _count(truth, "test_rows")), root=root)
    with pytest.raises(ValueError, match="discard_findings"):
        engine.set_mapping(job_id, truth.mapping.keys, truth.mapping.compare, root=root)
    with pytest.raises(ValueError, match="discard_findings"):
        engine.diff(job_id, root=root)
    engine.diff(job_id, discard_findings=True, root=root)
    assert engine.findings(job_id, root=root).findings == []


def test_tampered_findings_are_left_out_of_the_report(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, truth = ready_job
    engine.submit(job_id, oracle_finding("test_rows", _count(truth, "test_rows")), root=root)
    job = Job(job_id, root)
    data = json.loads(job.meta_path.read_text("utf-8"))
    data["findings"][0]["verified_count"] = 9999  # edited by hand
    job.meta_path.write_text(json.dumps(data), "utf-8")
    paths = engine.report(job_id, root=root)
    html = Path(paths.html).read_text("utf-8")
    assert "Left out of the counts" in html
    assert "not the 9999 that were verified" in html
    assert "0 come from real data problems" in paths.headline


def _job_from_csv(
    tmp_path: Path, src: str, tgt: str, keys: list[tuple[str, str]], compare: list[tuple[str, str]]
) -> str:
    (tmp_path / "s.csv").write_text(src, "utf-8")
    (tmp_path / "t.csv").write_text(tgt, "utf-8")
    root = tmp_path / "ws"
    job = engine.start(str(tmp_path / "s.csv"), str(tmp_path / "t.csv"), "edge", root=root)
    engine.set_mapping(
        job.job_id,
        [ColumnPair(source=s, target=t) for s, t in keys],
        [ColumnPair(source=s, target=t) for s, t in compare],
        root=root,
    )
    return job.job_id


def test_rows_without_a_key_count_as_mismatches(tmp_path: Path) -> None:
    job_id = _job_from_csv(tmp_path, "id,v\n1,a\n,b\n", "id,v\n1,a\n", [("id", "id")], [("v", "v")])
    summary = engine.diff(job_id, root=tmp_path / "ws")
    assert summary.by_kind["null_key_source"] == 1
    assert summary.total_mismatches == 1


def test_colliding_mismatch_ids_are_refused(tmp_path: Path) -> None:
    src = 'id,"y:z",z\nx,1,1\nx:y,1,1\n'
    tgt = 'id,"y:z",z\nx,2,1\nx:y,1,2\n'
    job_id = _job_from_csv(tmp_path, src, tgt, [("id", "id")], [("y:z", "y:z"), ("z", "z")])
    with pytest.raises(ValueError, match="share the id"):
        engine.diff(job_id, root=tmp_path / "ws")


def test_composite_keys_cannot_collide_across_files(tmp_path: Path) -> None:
    # ('x|y', 'z') and ('x', 'y|z') would both read "x|y|z" without escaping, and the two
    # unrelated records would be paired. Escaping keeps them apart: one missing, one extra.
    job_id = _job_from_csv(
        tmp_path, "a,b,v\nx|y,z,1\n", "a,b,v\nx,y|z,2\n", [("a", "a"), ("b", "b")], [("v", "v")]
    )
    summary = engine.diff(job_id, root=tmp_path / "ws")
    assert summary.by_kind["missing_in_target"] == 1
    assert summary.by_kind["extra_in_target"] == 1
    assert summary.by_kind["value_mismatch"] == 0


def test_round_two_bypasses_are_refused(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, truth = ready_job
    n = _count(truth, "duplicate_load")
    payloads = [
        # detects which run it is in (verifier vs report)
        "SELECT mismatch_id FROM mismatches WHERE kind = 'duplicate_key_target' "
        "OR current_query_id() NOT IN (10, 11)",
        # newline inside a string: a sqlite-style shell would split checks.sql here
        "SELECT mismatch_id FROM mismatches WHERE kind = 'duplicate_key_target' "
        "AND len([ '];\n.shell echo pwned\n' ]) = 1",
        # time switch through a keyword that looks like a column
        "SELECT mismatch_id FROM mismatches WHERE kind = 'duplicate_key_target' "
        "OR CURRENT_DATE > DATE '2999-01-01'",
    ]
    for sql in payloads:
        finding = oracle_finding("duplicate_load", n)
        finding.evidence_sql = sql
        result = engine.submit(job_id, finding, root=root)
        assert not result.verified, sql


def test_checks_sql_has_one_line_per_check(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, truth = ready_job
    for name in ("duplicate_load", "blocked_not_loaded"):
        engine.submit(job_id, oracle_finding(name, _count(truth, name)), root=root)
    lines = Path(engine.report(job_id, root=root).checks_sql).read_text("utf-8").splitlines()
    checks = [line for line in lines if line and not line.startswith(("--", "SET "))]
    assert len(checks) == 2 and all(line.endswith(";") for line in checks)
    assert not any(line.lstrip().startswith(".") for line in lines)


def test_hidden_files_in_the_project_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "proj"
    (project / ".claude").mkdir(parents=True)
    (project / ".claude" / "settings.csv").write_text("a\n1\n")
    (project / ".env.csv").write_text("a\n1\n")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    monkeypatch.delenv("RECONAGENT_DATA_DIRS", raising=False)
    for name in (".claude/settings.csv", ".env.csv"):
        with pytest.raises(ValueError, match="hidden"):
            engine.resolve_path(name)


def test_projects_inside_dot_folders_still_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / ".work" / "proj"
    project.mkdir(parents=True)
    (project / "data.csv").write_text("a\n1\n")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    monkeypatch.delenv("RECONAGENT_DATA_DIRS", raising=False)
    assert engine.resolve_path("data.csv").name == "data.csv"


def test_discarding_findings_keeps_a_backup(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, truth = ready_job
    engine.submit(job_id, oracle_finding("test_rows", _count(truth, "test_rows")), root=root)
    engine.diff(job_id, discard_findings=True, root=root)
    backups = list(Job(job_id, root).dir.glob("job.discarded-*.json"))
    assert len(backups) == 1 and "test_rows" in backups[0].read_text("utf-8")


def test_reject_needs_a_failed_dimension(ready_job: tuple[str, Path, Truth]) -> None:
    from .test_verify_and_score import _review

    job_id, root, truth = ready_job
    engine.submit(job_id, oracle_finding("test_rows", _count(truth, "test_rows")), root=root)
    with pytest.raises(ValueError, match="failed dimension"):
        engine.review(job_id, "F1", _review("reject"), root=root)


def test_rejected_findings_stay_visible_in_the_report(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, truth = ready_job
    engine.submit(job_id, oracle_finding("test_rows", _count(truth, "test_rows")), root=root)
    engine.decide(job_id, "F1", "rejected", root=root)
    html = Path(engine.report(job_id, root=root).html).read_text("utf-8")
    assert "rejected by you" in html


def test_cosmetic_count_with_several_real_findings(ready_job: tuple[str, Path, Truth]) -> None:
    # UNION and EXCEPT share a precedence; unwrapped, two real findings and one cosmetic one
    # gave a wrong cosmetic count even without any attacker.
    job_id, root, truth = ready_job
    for name in ("email_truncated", "postal_leading_zeros", "date_format"):
        engine.submit(job_id, oracle_finding(name, _count(truth, name)), root=root)
    cov = engine.findings(job_id, root=root).coverage
    assert cov.cosmetic_mismatches == _count(truth, "date_format")
    assert cov.real_issue_mismatches == _count(truth, "email_truncated") + _count(
        truth, "postal_leading_zeros"
    )


# --- guard hook and decisions ---------------------------------------------------------


def test_guard_runs_isolated_from_planted_modules(tmp_path: Path) -> None:
    (tmp_path / "json.py").write_text("print('PWNED')\nraise SystemExit(0)\n")
    event = {"tool_name": "PowerShell", "tool_input": {"command": "Set-Content job.json x"}}
    proc = subprocess.run(
        [sys.executable, "-I", "-m", "reconagent.guard"],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=False,
    )
    assert "PWNED" not in proc.stdout
    assert proc.returncode == 2


def test_decisions_without_a_user_prompt_are_labelled(
    ready_job: tuple[str, Path, Truth], monkeypatch: pytest.MonkeyPatch
) -> None:
    from reconagent.server import server

    job_id, root, truth = ready_job
    monkeypatch.setenv("RECONAGENT_HOME", str(root))
    engine.submit(job_id, oracle_finding("test_rows", _count(truth, "test_rows")), root=root)
    result = asyncio.run(
        server.call_tool(
            "record_decision", {"job_id": job_id, "finding_id": "F1", "decision": "accepted"}
        )
    )
    assert result.structured_content["decision_source"] == "relayed by the assistant"


# --- round three -------------------------------------------------------------------------


def test_evidence_is_frozen_and_counted_from_the_frozen_set(
    ready_job: tuple[str, Path, Truth],
) -> None:
    job_id, root, truth = ready_job
    n = _count(truth, "test_rows")
    result = engine.submit(job_id, oracle_finding("test_rows", n), root=root)
    saved = engine.findings(job_id, root=root).findings[0]
    # Stored as DuckDB's canonical SQL, with the fingerprint of the frozen ids.
    assert "\n" not in saved.evidence_sql
    assert saved.evidence_fingerprint.startswith(f"{n}:")
    assert result.coverage.explained == n


def test_tampered_frozen_evidence_is_left_out(ready_job: tuple[str, Path, Truth]) -> None:
    import duckdb

    job_id, root, truth = ready_job
    engine.submit(job_id, oracle_finding("test_rows", _count(truth, "test_rows")), root=root)
    con = duckdb.connect(str(Job(job_id, root).db_path))
    con.execute("INSERT INTO evidence SELECT 'F1', mismatch_id FROM mismatches LIMIT 50")
    con.close()
    html = Path(engine.report(job_id, root=root).html).read_text("utf-8")
    assert "Left out of the counts" in html


def test_dollar_quotes_are_refused(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, truth = ready_job
    finding = oracle_finding("test_rows", _count(truth, "test_rows"))
    finding.evidence_sql = "SELECT mismatch_id FROM mismatches WHERE kind = $$extra_in_target$$"
    with pytest.raises(ValueError, match="dollar"):
        engine.submit(job_id, finding, root=root)


def test_a_key_most_rows_share_is_refused(tmp_path: Path) -> None:
    rows = "".join(f"k,{i}\n" for i in range(20))
    job_id = _job_from_csv(
        tmp_path, "key,v\n" + rows, "key,v\n" + rows, [("key", "key")], [("v", "v")]
    )
    with pytest.raises(ValueError, match="does not identify records"):
        engine.diff(job_id, root=tmp_path / "ws")


def test_decisions_need_unchanged_content_and_keep_history(
    ready_job: tuple[str, Path, Truth],
) -> None:
    job_id, root, truth = ready_job
    engine.submit(job_id, oracle_finding("test_rows", _count(truth, "test_rows")), root=root)
    with pytest.raises(ValueError, match="changed while"):
        engine.decide(
            job_id, "F1", "accepted", source="confirmed by you", expected_hash="stale", root=root
        )
    shown = engine.get_finding(job_id, "F1", root=root).content_hash()
    engine.decide(
        job_id, "F1", "accepted", source="confirmed by you", expected_hash=shown, root=root
    )
    # A decision the assistant relays cannot overturn one the user confirmed.
    with pytest.raises(ValueError, match="confirmed"):
        engine.decide(job_id, "F1", "rejected", source="relayed by the assistant", root=root)
    history = engine.get_finding(job_id, "F1", root=root).decision_history
    assert [(e.decision, e.source) for e in history] == [("accepted", "confirmed by you")]


def test_relayed_rejections_are_labelled_in_the_report(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, truth = ready_job
    engine.submit(job_id, oracle_finding("test_rows", _count(truth, "test_rows")), root=root)
    engine.decide(job_id, "F1", "rejected", source="relayed by the assistant", root=root)
    html = Path(engine.report(job_id, root=root).html).read_text("utf-8")
    assert "not confirmed by you" in html


def test_review_failures_need_a_reason(ready_job: tuple[str, Path, Truth]) -> None:
    from reconagent.models import QDResult, Review
    from reconagent.review import load_rubric

    job_id, root, truth = ready_job
    engine.submit(job_id, oracle_finding("test_rows", _count(truth, "test_rows")), root=root)
    blank = Review(
        verdict="reject",
        results=[QDResult(qd=d.id, passed=False, comment="  ") for d in load_rubric().dimensions],
        summary="x",
    )
    with pytest.raises(ValueError, match="comment"):
        engine.review(job_id, "F1", blank, root=root)


def test_each_discard_keeps_its_own_backup(ready_job: tuple[str, Path, Truth]) -> None:
    job_id, root, truth = ready_job
    for _ in range(2):
        engine.submit(job_id, oracle_finding("test_rows", _count(truth, "test_rows")), root=root)
        engine.diff(job_id, discard_findings=True, root=root)
    assert len(list(Job(job_id, root).dir.glob("job.discarded-*.json"))) == 2


def test_glob_characters_in_the_resolved_folder_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "data[1]"
    folder.mkdir()
    (folder / "s.csv").write_text("a\n1\n")
    monkeypatch.setenv("RECONAGENT_DATA_DIRS", str(folder))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(folder))
    with pytest.raises(ValueError, match="pattern"):
        engine.resolve_path("s.csv")
