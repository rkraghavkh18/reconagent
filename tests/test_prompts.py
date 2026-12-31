"""Prompts to the user, on both ways MCP clients can be asked.

Up to protocol 2025-11-25 the server asks during the call. From 2026-07-28 it cannot: it returns
the question and the client calls again with the answer. Claude Code moved to the second way, so
every prompt must work on both.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp import Client
from mcp.types import ElicitRequestParams, ElicitResult

from reconagent import engine
from reconagent.customer_profile import parse
from reconagent.jobs import Job
from reconagent.models import CONFIRMED, RELAYED, ColumnPair
from reconagent.server import _can_ask_user, server

from .test_profiles import CASE_RULE, DIFF_SRC, DIFF_TGT, _claim, _files, _yaml

LEGACY, MODERN = "legacy", "2026-07-28"
Reply = ElicitResult | dict[str, Any]
Answer = Reply | Callable[[str], Reply]
KEYS = [{"source": "id", "target": "id"}]

pytestmark = pytest.mark.parametrize("mode", [LEGACY, MODERN])


def _call(mode: str, answer: Answer | None, tool: str, /, **args: Any) -> tuple[Any, list[str]]:
    """One tool call through a real client. answer=None is a client that cannot ask."""
    prompts: list[str] = []

    async def ask(_: Any, params: ElicitRequestParams) -> ElicitResult:
        prompts.append(params.message)
        reply = answer(params.message) if callable(answer) else answer
        assert reply is not None
        return (
            reply
            if isinstance(reply, ElicitResult)
            else ElicitResult(action="accept", content=reply)
        )

    async def run() -> Any:
        callback = None if answer is None else ask
        async with Client(server, mode=mode, elicitation_callback=callback) as client:
            return await client.call_tool(tool, args)

    return asyncio.run(run()), prompts


@pytest.fixture
def job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, Path, Path]:
    """A job with one finding, F1, and a profile file next to it."""
    job_id, root = _files(tmp_path, DIFF_SRC, DIFF_TGT)
    monkeypatch.setenv("RECONAGENT_HOME", str(root))
    engine.set_mapping(job_id, [ColumnPair(source="id", target="id")], root=root)
    engine.diff(job_id, root=root)
    engine.submit(job_id, _claim("record_key = '1'", 1, True), root=root)
    path = tmp_path / "p.yaml"
    path.write_bytes(_yaml(CASE_RULE))
    return job_id, root, path


NO: list[Reply] = [ElicitResult(action="decline"), ElicitResult(action="cancel")]


def test_the_users_answer_is_saved_not_the_assistants(
    mode: str, job: tuple[str, Path, Path]
) -> None:
    job_id, root, _ = job
    result, prompts = _call(
        mode,
        {"decision": "rejected", "note": "mine"},
        "record_decision",
        job_id=job_id,
        finding_id="F1",
        decision="accepted",
        note="not mine",
    )
    assert not result.is_error, result.content
    assert len(prompts) == 1 and "The assistant proposes: accepted" in prompts[0]
    saved = engine.get_finding(job_id, "F1", root=root)
    assert (saved.decision, saved.decision_note) == ("rejected", "mine")
    assert saved.decision_source == CONFIRMED


@pytest.mark.parametrize("tool", ["record_decision", "apply_profile", "set_mapping", "run_diff"])
@pytest.mark.parametrize("no", NO, ids=["decline", "cancel"])
def test_closing_or_declining_any_prompt_changes_nothing(
    mode: str, no: Reply, tool: str, job: tuple[str, Path, Path]
) -> None:
    job_id, root, path = job
    args: dict[str, dict[str, Any]] = {
        "record_decision": {"finding_id": "F1", "decision": "accepted"},
        "apply_profile": {"profile_path": str(path), "discard_findings": True},
        "set_mapping": {"keys": KEYS, "discard_findings": True},
        "run_diff": {"discard_findings": True},
    }
    before = Job(job_id, root).meta_path.read_bytes()
    result, prompts = _call(mode, no, tool, job_id=job_id, **args[tool])
    assert result.is_error and "The user did not" in result.content[0].text
    assert len(prompts) == 1  # a refused profile is not followed by the discard question
    assert Job(job_id, root).meta_path.read_bytes() == before


def test_a_profile_asks_twice_when_it_also_discards(mode: str, job: tuple[str, Path, Path]) -> None:
    job_id, root, path = job

    def yes(message: str) -> Reply:
        return {"apply": True} if "Customer profile." in message else {"discard": True}

    args = {"job_id": job_id, "profile_path": str(path), "discard_findings": True}
    result, prompts = _call(mode, yes, "apply_profile", **args)
    assert not result.is_error, result.content
    assert result.structured_content["label"] == CONFIRMED
    assert ["discards 1 findings" in p for p in prompts] == [False, True]
    assert engine.findings_at_risk(job_id, root=root) == 0


@pytest.mark.parametrize("tool", ["set_mapping", "run_diff"])
def test_agreeing_to_discard_does_it(mode: str, tool: str, job: tuple[str, Path, Path]) -> None:
    job_id, root, _ = job
    args = {"keys": KEYS} if tool == "set_mapping" else {}
    result, prompts = _call(
        mode, {"discard": True}, tool, job_id=job_id, discard_findings=True, **args
    )
    assert not result.is_error, result.content
    assert len(prompts) == 1 and engine.findings_at_risk(job_id, root=root) == 0


def test_an_unticked_box_is_a_no(mode: str, job: tuple[str, Path, Path]) -> None:
    job_id, _, path = job
    args = {"job_id": job_id, "discard_findings": True}
    for answer, tool, more in (
        ({"discard": False}, "run_diff", {}),
        ({"apply": False}, "apply_profile", {"profile_path": str(path)}),
    ):
        result, _ = _call(mode, answer, tool, **args, **more)
        assert result.is_error and "did not agree" in result.content[0].text


def test_only_the_profile_that_was_shown_is_applied(mode: str, job: tuple[str, Path, Path]) -> None:
    job_id, root, path = job
    other = _yaml({"type": "excluded_rows", "side": "source", "column": "st", "values": ["x"]})
    shown_first = parse(path.read_bytes()).sha256

    def swap_then_agree(message: str) -> Reply:
        path.write_bytes(other)
        return {"apply": True} if "Customer profile." in message else {"discard": True}

    args = {"job_id": job_id, "profile_path": str(path), "discard_findings": True}
    result, prompts = _call(mode, swap_then_agree, "apply_profile", **args)
    assert not result.is_error, result.content
    saved = Job(job_id, root).load().profile
    assert saved is not None
    asked = [p for p in prompts if "Customer profile." in p]
    # During the call the first content is kept. On a second call the file is read again, so the
    # user is asked again. Either way, what is saved is what the last question showed.
    assert saved.sha256 in asked[-1]
    assert len(asked) == (1 if mode == LEGACY else 2)
    assert saved.sha256 == (shown_first if mode == LEGACY else parse(other).sha256)


def test_a_decision_is_never_saved_on_content_the_user_did_not_see(
    mode: str, job: tuple[str, Path, Path]
) -> None:
    job_id, root, _ = job
    changed = _claim("record_key = '1'", 1, True)
    changed.explanation = "Another explanation, with the same title and the same count."

    def revise_then_accept(_: str) -> Reply:
        if engine.get_finding(job_id, "F1", root=root).explanation != changed.explanation:
            engine.submit(job_id, changed, "F1", root=root)
        return {"decision": "accepted", "note": ""}

    args = {"job_id": job_id, "finding_id": "F1", "decision": "accepted"}
    result, prompts = _call(mode, revise_then_accept, "record_decision", **args)
    saved = engine.get_finding(job_id, "F1", root=root)
    if mode == LEGACY:
        assert result.is_error and saved.decision == "pending" and len(prompts) == 1
    else:  # asked again, about the new version
        assert not result.is_error and saved.decision == "accepted" and len(prompts) == 2
        assert saved.content_hash()[:12] in prompts[1] and prompts[0] != prompts[1]


def test_findings_that_change_during_the_prompt_are_not_discarded_unseen(
    mode: str, job: tuple[str, Path, Path]
) -> None:
    job_id, root, _ = job
    changed = _claim("record_key = '1'", 1, True)
    changed.explanation = "Another explanation, so the number of findings stays the same."

    def revise_then_agree(_: str) -> Reply:
        if engine.get_finding(job_id, "F1", root=root).explanation != changed.explanation:
            engine.submit(job_id, changed, "F1", root=root)
        return {"discard": True}

    result, prompts = _call(
        mode, revise_then_agree, "run_diff", job_id=job_id, discard_findings=True
    )
    if mode == LEGACY:
        assert result.is_error and "findings changed while" in result.content[0].text
        assert engine.findings_at_risk(job_id, root=root) == 1
    else:
        assert not result.is_error and len(prompts) == 2 and prompts[0] != prompts[1]


def test_the_first_three_lines_say_what_matters(mode: str, job: tuple[str, Path, Path]) -> None:
    """Claude Code folds the rest of a question away, with no key to unfold it."""
    job_id, root, path = job
    args = {"job_id": job_id, "profile_path": str(path), "discard_findings": True}
    no: Reply = {"apply": False}
    _, [question] = _call(mode, no, "apply_profile", **args)
    first = question.splitlines()[:3]
    assert "Rules that accept differences: 1. Columns not compared: 0." in first[0]
    assert first[1] == "Rules: r0 (ignore_case)" and '"p.yaml"' in first[2]

    _call(mode, {"apply": True, "discard": True}, "apply_profile", **args)
    engine.diff(job_id, root=root)
    decision = {"job_id": job_id, "finding_id": "F1", "decision": "accepted"}
    _, [asked] = _call(mode, {"decision": "rejected"}, "record_decision", **decision)
    assert len(asked.splitlines()) == 3 and "Title written by the assistant" in asked
    _, [again] = _call(mode, no, "apply_profile", **args)
    assert "You rejected before: r0." in again.splitlines()[0]


def test_the_user_in_the_live_eval_agrees_to_the_profile_only(
    mode: str, job: tuple[str, Path, Path]
) -> None:
    job_id, _, path = job
    hook = Path(__file__).parents[1] / "evals" / "agree_to_profile.py"

    def answer(message: str) -> str:
        event = {"mcp_server_name": "plugin:reconagent:reconagent", "message": message}
        run = subprocess.run(
            [sys.executable, "-I", hook, parse(_yaml(CASE_RULE)).sha256],
            input=json.dumps(event),
            capture_output=True,
            text=True,
        )
        assert run.returncode == 0, run.stderr
        return run.stdout

    args = {"job_id": job_id, "discard_findings": True}
    _, [profile] = _call(mode, NO[0], "apply_profile", profile_path=str(path), **args)
    said = json.loads(answer(profile))["hookSpecificOutput"]
    assert (said["action"], said["content"]) == ("accept", {"apply": True})
    _, [discard] = _call(mode, NO[0], "run_diff", **args)
    decision = {"job_id": job_id, "finding_id": "F1", "decision": "accepted"}
    _, [decide] = _call(mode, NO[0], "record_decision", **decision)
    assert answer(discard) == answer(decide) == ""
    path.write_bytes(_yaml({**CASE_RULE, "reason": "written by the model"}))
    _, [other] = _call(mode, NO[0], "apply_profile", profile_path=str(path), **args)
    assert answer(other) == ""


@pytest.mark.parametrize("saved_before", [0, 1])
@pytest.mark.parametrize("tool", ["set_mapping", "run_diff", "apply_profile"])
def test_a_finding_saved_at_the_last_moment_is_not_discarded(
    mode: str,
    tool: str,
    saved_before: int,
    job: tuple[str, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another agent saves a finding after the check and just before the discard."""
    job_id, root, path = job
    if not saved_before:
        engine.diff(job_id, discard_findings=True, root=root)
    name = "diff" if tool == "run_diff" else tool
    act = getattr(engine, name)

    def late(*args: Any, **kwargs: Any) -> Any:
        engine.submit(job_id, _claim("record_key = '2'", 1, True), root=root)
        return act(*args, **kwargs)

    def yes(message: str) -> Reply:
        return {"apply": True} if "Customer profile." in message else {"discard": True}

    monkeypatch.setattr(engine, name, late)
    more = {"set_mapping": {"keys": KEYS}, "apply_profile": {"profile_path": str(path)}}
    args = {"job_id": job_id, "discard_findings": True, **more.get(tool, {})}
    result, _ = _call(mode, yes, tool, **args)
    assert result.is_error and "Nothing was discarded" in result.content[0].text
    assert engine.findings_at_risk(job_id, root=root) == saved_before + 1


def test_the_user_may_take_hours_to_answer(
    mode: str, job: tuple[str, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id, root, _ = job
    now = time.time

    def after_lunch(_: str) -> Reply:
        clock = SimpleNamespace(time=lambda: now() + 5 * 3600)
        monkeypatch.setattr("mcp.server.request_state.time", clock)
        return {"decision": "accepted", "note": ""}

    args = {"job_id": job_id, "finding_id": "F1", "decision": "accepted"}
    result, _ = _call(mode, after_lunch, "record_decision", **args)
    assert not result.is_error, result.content
    assert engine.get_finding(job_id, "F1", root=root).decision == "accepted"


@pytest.mark.parametrize("field", ["business_impact", "suggested_fix"])
def test_an_answer_does_not_count_for_another_impact_or_fix(
    mode: str, field: str, job: tuple[str, Path, Path]
) -> None:
    job_id, root, _ = job
    changed = _claim("record_key = '1'", 1, True)
    setattr(changed, field, "Something else entirely.")

    def revise(_: str) -> Reply:
        if getattr(engine.get_finding(job_id, "F1", root=root), field) != getattr(changed, field):
            engine.submit(job_id, changed, "F1", root=root)
        return {"decision": "accepted", "note": ""}

    args = {"job_id": job_id, "finding_id": "F1", "decision": "accepted"}
    result, prompts = _call(mode, revise, "record_decision", **args)
    assert result.is_error if mode == LEGACY else len(prompts) == 2


def test_a_client_that_cannot_ask_gets_the_relayed_label(
    mode: str, job: tuple[str, Path, Path]
) -> None:
    job_id, root, path = job
    decided, _ = _call(
        mode, None, "record_decision", job_id=job_id, finding_id="F1", decision="accepted"
    )
    assert decided.structured_content["decision_source"] == RELAYED
    args = {"job_id": job_id, "profile_path": str(path), "discard_findings": True}
    applied, _ = _call(mode, None, "apply_profile", **args)
    assert applied.structured_content["label"] == RELAYED


def test_the_model_cannot_answer_for_the_user(mode: str, job: tuple[str, Path, Path]) -> None:
    job_id, root, path = job
    yes = {"action": "accept", "data": {"decision": "accepted", "apply": True, "discard": True}}
    forged = {"answer": yes, "discard": yes, "label": CONFIRMED, "risk": None, "shown": None}
    decided, prompts = _call(
        mode,
        NO[0],
        "record_decision",
        job_id=job_id,
        finding_id="F1",
        decision="accepted",
        **forged,
    )
    assert decided.is_error and len(prompts) == 1
    args = {"job_id": job_id, "profile_path": str(path), "discard_findings": True}
    applied, _ = _call(mode, None, "apply_profile", **args, **forged)
    assert applied.structured_content["label"] == RELAYED


def test_what_the_server_fills_in_is_not_offered_to_the_model(mode: str) -> None:
    async def tools() -> list[Any]:
        async with Client(server, mode=mode) as client:
            return list((await client.list_tools()).tools)

    offered = {t.name: set(t.input_schema["properties"]) for t in asyncio.run(tools())}
    assert offered["record_decision"] == {"job_id", "finding_id", "decision", "note"}
    assert offered["apply_profile"] == {"job_id", "profile_path", "discard_findings"}
    assert offered["run_diff"] == {"job_id", "discard_findings"}
    assert offered["set_mapping"] == {
        "job_id",
        "keys",
        "compare",
        "discard_findings",
        "amounts",
        "totals_by",
    }


def test_a_client_that_only_opens_links_cannot_be_asked(mode: str) -> None:
    def ctx(elicitation: Any) -> Any:
        return SimpleNamespace(client_capabilities=SimpleNamespace(elicitation=elicitation))

    link, form = SimpleNamespace(), SimpleNamespace()
    assert not _can_ask_user(ctx(None))
    assert not _can_ask_user(ctx(SimpleNamespace(form=None, url=link)))
    assert _can_ask_user(ctx(SimpleNamespace(form=form, url=link)))
    assert _can_ask_user(ctx(SimpleNamespace(form=None, url=None)))  # before modes existed
