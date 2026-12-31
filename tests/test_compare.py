"""Comparing mock loads. Evidence is hand-written, so no AI is involved."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest

from reconagent import engine
from reconagent.customer_profile import parse
from reconagent.jobs import Job
from reconagent.models import CONFIRMED, RELAYED, CauseComparison, ColumnPair, Comparison
from reconagent.server import server

from .conftest import ORACLE_OPEN_ITEMS, oracle_finding
from .test_profiles import CASE_RULE, _claim, _load, _yaml


def _loads(tmp_path: Path) -> tuple[list[str], Path]:
    """The three open_items loads, with every real cause submitted in the load it is in."""
    jobs = []
    for load in (1, 2, 3):
        job_id, root, truth = _load(tmp_path, load)
        for d in truth.defects:
            if d.name in ORACLE_OPEN_ITEMS:
                finding = oracle_finding(d.name, len(d.mismatch_ids), "open_items")
                assert engine.submit(job_id, finding, root=root).verified
        jobs.append(job_id)
    return jobs, tmp_path / "ws"


def _by_defect(c: Comparison) -> dict[str, CauseComparison]:
    return {x.title.removeprefix("Planted defect: "): x for x in c.causes}


def test_every_status_in_the_demo_family(tmp_path: Path) -> None:
    jobs, root = _loads(tmp_path)
    c = engine.compare_loads(jobs, root=root)
    causes = _by_defect(c)
    assert {k: v.status for k, v in causes.items()} == {
        "yen_divided_by_100": "fixed",
        "loaded_twice": "still open",
        "credit_memo_sign": "back",
        "company_1200_not_loaded": "not testable",
        "test_documents": "fixed",
        "usd_loaded_as_eur": "new",
    }
    states = {k: [s.state for s in v.states] for k, v in causes.items()}
    assert states["yen_divided_by_100"] == ["open", "clear", "clear"]
    assert states["credit_memo_sign"] == ["open", "clear", "open"]
    assert states["company_1200_not_loaded"] == ["open", "unknown", "unknown"]
    assert states["usd_loaded_as_eur"] == ["unknown", "unknown", "open"]
    assert causes["yen_divided_by_100"].detail == "25 of 25 affected records could be checked"
    assert "25 not in this load's source file" in causes["company_1200_not_loaded"].detail
    # The same cause found in several loads is one row.
    assert [len(causes[k].found_as) for k in ("loaded_twice", "credit_memo_sign")] == [3, 2]
    assert {a.rule_id: (a.status, a.matched) for a in c.agreed} == {
        "dates": ("agreed", 265),
        "company_codes": ("agreed", 265),
        "rounding": ("agreed", 0),
        "cleared_items": ("agreed", 30),
    }
    assert c.warnings == [] and c.left_out_columns == []


def test_counts_money_and_files(tmp_path: Path) -> None:
    jobs, root = _loads(tmp_path)
    c = engine.compare_loads(jobs, root=root)
    for job_id, x in zip(jobs, c.loads, strict=True):
        view = engine.findings(job_id, root=root)
        cov = view.coverage
        assert (x.total, x.real, x.cosmetic, x.agreed, x.unexplained) == (
            cov.total_mismatches,
            cov.real_issue_mismatches,
            cov.cosmetic_mismatches,
            cov.agreed_mismatches,
            cov.unexplained,
        )
        assert x.bridge == view.bridge and x.profile_sha256
    assert Path(c.html).parent == Path(c.markdown).parent == Job(jobs[-1], root).dir
    html, text = Path(c.html).read_text("utf-8"), Path(c.markdown).read_text("utf-8")
    for out in (html.lower(), text.lower()):
        for word in ("not testable", "still open", "money bridge, load 3"):
            assert word in out
        for verdict in ("no-go", "readiness", "ready for cutover", "score"):
            assert verdict not in out
    assert c.loads[0].bridge is not None
    assert sum(x.difference for x in c.loads[0].bridge.lines) != Decimal(0)


# --- small hand-made loads -----------------------------------------------------------------


def _small(
    tmp_path: Path,
    name: str,
    src: str,
    tgt: str,
    *claims: tuple[str, int],
    compare: str = "a st",
    profile: bytes | None = None,
    label: str = CONFIRMED,
) -> str:
    folder = tmp_path / name
    folder.mkdir()
    (folder / "s.csv").write_text(src, "utf-8")
    (folder / "t.csv").write_text(tgt, "utf-8")
    root = tmp_path / "ws"
    job = engine.start(str(folder / "s.csv"), str(folder / "t.csv"), name, root=root)
    if profile:
        engine.apply_profile(job.job_id, parse(profile), label, root=root)
    else:
        engine.set_mapping(
            job.job_id,
            [ColumnPair(source="id", target="id")],
            [ColumnPair(source=c, target=c) for c in compare.split()],
            root=root,
        )
    engine.diff(job.job_id, root=root)
    for where, count in claims:
        result = engine.submit(job.job_id, _claim(where, count, True), root=root)
        assert result.verified, result.notes
    return job.job_id


HEAD = "id,a,st\n"
GOOD = HEAD + "1,x,o\n2,x,o\n3,x,o\n4,x,o\n"
BROKEN = HEAD + "1,BAD,o\n2,BAD,o\n3,x,o\n4,x,o\n"
IS_BAD = "source_column = 'a' AND target_value = 'BAD'"


def _one(tmp_path: Path, *jobs: str) -> CauseComparison:
    causes = engine.compare_loads(list(jobs), root=tmp_path / "ws").causes
    assert len(causes) == 1
    return causes[0]


def test_records_that_were_not_loaded_are_not_called_fixed(tmp_path: Path) -> None:
    first = _small(tmp_path, "l1", GOOD, BROKEN, (IS_BAD, 2))
    # The broken records are simply missing from the next target.
    second = _small(tmp_path, "l2", GOOD, HEAD + "3,x,o\n4,x,o\n")
    cause = _one(tmp_path, first, second)
    assert cause.status == "not testable"
    assert cause.detail == (
        "0 of 2 affected records could be checked (2 not loaded into the target)"
    )
    # With one of them loaded and right, it can be judged, and the text says on how many.
    third = _small(tmp_path, "l3", GOOD, HEAD + "1,x,o\n3,x,o\n4,x,o\n")
    cause = _one(tmp_path, first, third)
    assert cause.status == "fixed" and cause.detail.startswith("1 of 2 affected records")


def test_a_record_that_leaves_and_returns_broken_is_still_open(tmp_path: Path) -> None:
    first = _small(tmp_path, "l1", GOOD, BROKEN, (IS_BAD, 2))
    without = HEAD + "3,x,o\n4,x,o\n"
    second = _small(tmp_path, "l2", without, without)
    third = _small(tmp_path, "l3", GOOD, BROKEN, (IS_BAD, 2))
    cause = _one(tmp_path, first, second, third)
    assert [s.state for s in cause.states] == ["open", "unknown", "open"]
    assert cause.status == "still open"  # not "back": it was never seen to be right


def test_a_duplicated_record_cannot_show_a_value_is_fixed(tmp_path: Path) -> None:
    more = "5,x,o\n6,x,o\n"
    first = _small(tmp_path, "l1", GOOD + more, BROKEN + more, (IS_BAD, 2))
    second = _small(tmp_path, "l2", GOOD + more, GOOD + more + "1,x,o\n2,x,o\n")
    cause = _one(tmp_path, first, second)
    assert cause.status == "not testable" and "2 duplicated" in cause.detail


def test_evidence_that_only_fits_its_own_load_is_exposed(tmp_path: Path) -> None:
    """A steered model could write SQL that finds nothing in the next load. The records still
    differ, and the comparison says so next to "fixed"."""
    first = _small(
        tmp_path, "l1", GOOD, BROKEN, (f"{IS_BAD} AND (SELECT count(*) FROM src) = 4", 2)
    )
    second = _small(tmp_path, "l2", GOOD + "5,x,o\n", BROKEN + "5,x,o\n")
    cause = _one(tmp_path, first, second)
    assert "2 of them still differ in the same place" in cause.detail


def test_sql_that_does_not_run_elsewhere_is_unknown(tmp_path: Path) -> None:
    src, tgt = "id,a,st,x\n1,x,o,1\n2,x,o,1\n", "id,a,st,x\n1,BAD,o,1\n2,x,o,1\n"
    where = (
        "source_column = 'a' AND record_key IN (SELECT _key FROM src_keyed WHERE \"x\" = '1') "
        "AND target_value = 'BAD'"
    )
    first = _small(tmp_path, "l1", src, tgt, (where, 1))
    second = _small(tmp_path, "l2", HEAD + "1,x,o\n2,x,o\n", HEAD + "1,x,o\n2,x,o\n")
    cause = _one(tmp_path, first, second)
    assert cause.status == "not testable" and "does not run on this load" in cause.detail


def test_the_same_cause_needs_ninety_percent_both_ways(tmp_path: Path) -> None:
    rows = range(1, 21)
    src = HEAD + "".join(f"{i},x,o\n" for i in rows)
    tgt = HEAD + "".join(f"{i},BAD,o\n" for i in rows)
    first = _small(tmp_path, "l1", src, tgt, (IS_BAD, 20))
    # 18 of 20 is the same cause; 17 of 20 is not.
    near = f"{IS_BAD} AND CAST(record_key AS INTEGER) <= 18"
    second = _small(tmp_path, "l2", src, tgt, (near, 18))
    assert len(_one(tmp_path, first, second).found_as) == 2
    far = f"{IS_BAD} AND CAST(record_key AS INTEGER) <= 17"
    third = _small(tmp_path, "l3", src, tgt, (far, 17))
    assert len(engine.compare_loads([first, third], root=tmp_path / "ws").causes) == 2


def test_a_cause_the_customer_agreed_to_later(tmp_path: Path) -> None:
    src, tgt = HEAD + "1,X,o\n2,X,o\n", HEAD + "1,x,o\n2,x,o\n"
    first = _small(tmp_path, "l1", src, tgt, ("source_column = 'a'", 2))
    second = _small(tmp_path, "l2", src, tgt, profile=_yaml(CASE_RULE), label=RELAYED)
    c = engine.compare_loads([first, second], root=tmp_path / "ws")
    assert c.causes[0].status == "agreed"
    assert any("profile is not the same in every load" in w for w in c.warnings)
    assert any("relayed by the assistant, not confirmed by you" in w for w in c.warnings)
    # A real finding on the same rows counts before the agreement, as in every report.
    engine.submit(second, _claim("source_column = 'a'", 2, True), root=tmp_path / "ws")
    assert _one(tmp_path, first, second).status == "still open"


def test_left_out_columns_and_other_warnings(tmp_path: Path) -> None:
    src, tgt = HEAD + "1,x,o\n2,x,o\n", HEAD + "1,BAD,p\n2,x,o\n"
    first = _small(tmp_path, "l1", src, tgt, ("source_column = 'st'", 1), (IS_BAD, 1))
    second = _small(tmp_path, "l2", src, tgt, (IS_BAD, 1), compare="a")
    c = engine.compare_loads([first, second], root=tmp_path / "ws")
    assert c.left_out_columns == ["st"] and '"st".' in c.warnings[0]
    assert [x.status for x in c.causes] == ["still open"]  # the cause on st is not compared
    assert [x.total for x in c.loads] == [1, 1]
    meta = Job(first, tmp_path / "ws").load()
    meta.created_at = "2999-01-01T00:00:00+00:00"
    Job(first, tmp_path / "ws").save(meta)
    c = engine.compare_loads([first, second], root=tmp_path / "ws")
    assert any("oldest load first" in w for w in c.warnings)


def test_tampered_findings_do_not_count(tmp_path: Path) -> None:
    first = _small(tmp_path, "l1", GOOD, BROKEN, (IS_BAD, 2))
    second = _small(tmp_path, "l2", GOOD, GOOD)
    con = duckdb.connect(str(Job(first, tmp_path / "ws").db_path))
    con.execute("DELETE FROM evidence")
    con.close()
    c = engine.compare_loads([first, second], root=tmp_path / "ws")
    assert c.causes == [] and any("is left out" in w for w in c.warnings)
    assert (c.loads[0].real, c.loads[0].unexplained) == (0, 2)


def test_comparing_another_target_column_is_said(tmp_path: Path) -> None:
    """The files are the same. Only the mapping changed, so nothing was fixed."""
    src, tgt = "id,a,st\n1,x,o\n2,x,o\n", "id,a,old,st\n1,BAD,x,o\n2,BAD,x,o\n"
    first = _small(tmp_path, "l1", src, tgt, (IS_BAD, 2))
    second = _small(tmp_path, "l2", src, tgt)
    root = tmp_path / "ws"
    engine.set_mapping(
        second, [ColumnPair(source="id", target="id")],
        [ColumnPair(source="a", target="old"), ColumnPair(source="st", target="st")], root=root,
    )  # fmt: skip
    engine.diff(second, root=root)
    c = engine.compare_loads([first, second], root=root)
    assert any(
        'Source column "a" was compared with different target columns: "a" in load 1, "old" in load 2'
        in w
        for w in c.warnings
    )


def test_a_key_pair_does_not_count_as_compared(tmp_path: Path) -> None:
    src, tgt = "id,k,a\n1,1,x\n2,2,x\n", "id,k,a\n1,1,x\n2,9,x\n"
    root = tmp_path / "ws"
    first = _small(tmp_path, "l1", src, tgt, ("source_column = 'k'", 1), compare="k a")
    # In load 2 the pair k=k is part of the key, so the diff never compares its values.
    second = _small(tmp_path, "l2", src, tgt, compare="k a")
    meta = Job(second, root).load()
    assert meta.mapping is not None
    meta.mapping.compare.append(ColumnPair(source="id", target="id"))
    Job(second, root).save(meta)
    assert engine.compare_loads([first, second], root=root).left_out_columns == []
    for job in (first, second):
        meta = Job(job, root).load()
        assert meta.mapping is not None
        if job == second:
            meta.mapping.keys = [ColumnPair(source="id", target="k")]
            meta.mapping.compare = [ColumnPair(source="id", target="k")]
        Job(job, root).save(meta)
    c = engine.compare_loads([first, second], root=root)
    assert set(c.left_out_columns) == {"a", "k"} and c.causes == []


def test_back_says_when_the_records_were_never_right(tmp_path: Path) -> None:
    pinned = f"{IS_BAD} AND (SELECT count(*) FROM src) = 4"
    first = _small(tmp_path, "l1", GOOD, BROKEN, (pinned, 2))
    second = _small(tmp_path, "l2", GOOD + "5,x,o\n", BROKEN + "5,x,o\n")
    third = _small(tmp_path, "l3", GOOD, BROKEN, (pinned, 2))
    c = engine.compare_loads([first, second, third], root=tmp_path / "ws")
    [cause] = c.causes
    assert cause.status == "back" and "2 records also differed in the same place" in cause.detail
    assert "clear (2 still differ)" in Path(c.html).read_text("utf-8")
    # The same for a cause that looks new only because of how its SQL was written.
    [cause] = engine.compare_loads([second, third], root=tmp_path / "ws").causes
    assert cause.status == "new"
    assert "already differed in the same place: 2 in load 1" in cause.detail


def test_rows_without_a_key_are_not_followed_by_position(tmp_path: Path) -> None:
    more = "3,x,o\n4,x,o\n"
    first = _small(
        tmp_path, "l1", HEAD + more, HEAD + ",LOST,o\n" + more, ("mismatch_id = 'null_tgt:0'", 1)
    )
    second = _small(tmp_path, "l2", HEAD + more, HEAD + "3,x,o\n,LOST,o\n4,x,o\n")
    cause = _one(tmp_path, first, second)
    assert cause.status == "fixed" and cause.states[-1].still_different == 0
    assert "cannot be followed between loads, and this one has 1 in the target" in cause.detail


def test_a_job_without_an_evidence_table_can_be_the_latest(tmp_path: Path) -> None:
    first = _small(tmp_path, "l1", GOOD, BROKEN, (IS_BAD, 2))
    second = _small(tmp_path, "l2", GOOD, BROKEN)
    con = duckdb.connect(str(Job(second, tmp_path / "ws").db_path))
    con.execute("DROP TABLE evidence")  # as written before v0.3
    con.close()
    assert _one(tmp_path, first, second).status == "still open"


def test_rules_rejected_in_one_load_only_are_named(tmp_path: Path) -> None:
    src, tgt = HEAD + "1,X,o\n2,X,o\n", HEAD + "1,x,o\n2,x,o\n"
    jobs = [_small(tmp_path, n, src, tgt, profile=_yaml(CASE_RULE)) for n in ("l1", "l2")]
    engine.decide(jobs[0], "F1", "rejected", source=CONFIRMED, root=tmp_path / "ws")
    c = engine.compare_loads(jobs, root=tmp_path / "ws")
    assert any(f"{jobs[0]}: r0; {jobs[1]}: none" in w for w in c.warnings)


def test_the_files_show_unreadable_amounts(tmp_path: Path) -> None:
    amounts = [{"source": "a", "target": "a"}]
    text = HEAD + '1,"5,000.00",o\n2,1,o\n'
    jobs = [_small(tmp_path, n, text, text, profile=_yaml(amounts=amounts)) for n in ("l1", "l2")]
    c = engine.compare_loads(jobs, root=tmp_path / "ws")
    for path in (c.html, c.markdown):
        assert "source 0 blank, 1 unreadable" in Path(path).read_text("utf-8")


def test_what_cannot_be_compared_is_refused(tmp_path: Path) -> None:
    a = _small(tmp_path, "l1", GOOD, GOOD)
    b = _small(tmp_path, "l2", GOOD, GOOD)
    root = tmp_path / "ws"
    for jobs, message in (([a], "2 to 5"), ([a, a], "only once"), ([a] * 6, "2 to 5")):
        with pytest.raises(ValueError, match=message):
            engine.compare_loads(jobs, root=root)
    engine.set_mapping(
        b, [ColumnPair(source="st", target="st")], [ColumnPair(source="a", target="a")], root=root
    )
    with pytest.raises(ValueError, match="no diff yet"):
        engine.compare_loads([a, b], root=root)
    meta = Job(b, root).load()
    meta.diff = Job(a, root).load().diff
    Job(b, root).save(meta)
    with pytest.raises(ValueError, match="same source key columns"):
        engine.compare_loads([a, b], root=root)


def test_opposite_orders_at_the_same_time_do_not_block(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    a = _small(tmp_path, "l1", GOOD, BROKEN, (IS_BAD, 2))
    b = _small(tmp_path, "l2", GOOD, GOOD)
    c = _small(tmp_path, "l3", GOOD, BROKEN, (IS_BAD, 2))
    orders = [[a, b], [b, a], [b, c, a], [a, c, b]] * 3
    with ThreadPoolExecutor(max_workers=len(orders)) as pool:
        futures = [pool.submit(engine.compare_loads, jobs, root) for jobs in orders]
        results = [f.result(timeout=60) for f in futures]
    assert [[x.job_id for x in r.loads] for r in results] == orders


def test_the_tool_and_escaping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "ws"
    a = _small(tmp_path, "l1", GOOD, BROKEN)
    b = _small(tmp_path, "l2", GOOD, GOOD)
    claim = _claim(IS_BAD, 2, True)
    claim.title = "<script>x</script> | [y](z)"
    engine.submit(a, claim, root=root)
    monkeypatch.setenv("RECONAGENT_HOME", str(root))
    result = asyncio.run(server.call_tool("compare_loads", {"job_ids": [a, b]}))
    content = result.structured_content
    assert content["causes"][0]["status"] == "fixed"
    assert "<script" not in Path(content["html"]).read_text("utf-8")
    assert r"\<script\>x\</script\> \| \[y\]" in Path(content["markdown"]).read_text("utf-8")
