"""The MCP layer: tools are registered with schemas, and calls round-trip through JSON."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from reconagent.server import server
from reconagent.synth import Truth

EXPECTED_TOOLS = {
    "start_recon",
    "profile_column",
    "set_mapping",
    "apply_profile",
    "run_diff",
    "sample_mismatches",
    "run_sql",
    "submit_finding",
    "list_findings",
    "get_review_rubric",
    "record_review",
    "record_decision",
    "write_report",
    "compare_loads",
}


def _call(name: str, args: dict[str, Any]) -> Any:
    return asyncio.run(server.call_tool(name, args))


def test_all_tools_have_descriptions_and_schemas() -> None:
    tools = asyncio.run(server.list_tools())
    assert {t.name for t in tools} == EXPECTED_TOOLS
    for t in tools:
        assert t.description and len(t.description) > 40, t.name
        assert t.output_schema is not None, t.name


def test_tool_round_trip(
    tmp_path: Path, demo: tuple[Path, Path, Truth], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RECONAGENT_HOME", str(tmp_path / "ws"))
    source, target, truth = demo

    started = _call("start_recon", {"source_path": str(source), "target_path": str(target)})
    assert not started.is_error
    job_id = started.structured_content["job_id"]

    mapping = truth.mapping.model_dump()
    assert not _call("set_mapping", {"job_id": job_id, **mapping}).is_error
    diff = _call("run_diff", {"job_id": job_id})
    assert diff.structured_content["total_mismatches"] == sum(
        len(d.mismatch_ids) for d in truth.defects
    )

    # In-process, a failing tool raises ToolError; over the wire the client receives it as
    # an error result with this message, which tells the model what to fix.
    with pytest.raises(ToolError, match="Only SELECT"):
        _call("run_sql", {"job_id": job_id, "sql": "DROP TABLE mismatches"})
    ok = _call("run_sql", {"job_id": job_id, "sql": "SELECT count(*) AS n FROM mismatches"})
    assert not ok.is_error
