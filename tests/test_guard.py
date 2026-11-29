from __future__ import annotations

import json
import subprocess
import sys

import pytest

from reconagent.guard import blocked


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("Write", {"file_path": "/work/.reconagent/demo-1a2b3c/job.json"}),
        ("Edit", {"file_path": "C:\\work\\.reconagent\\demo-1a2b3c\\report.html"}),
        ("Bash", {"command": "echo '{}' > .reconagent/demo-1a2b3c/job.json"}),
        ("Bash", {"command": "duckdb .reconagent/x/job.duckdb 'delete from mismatches'"}),
    ],
)
def test_direct_job_edits_are_blocked(tool: str, args: dict[str, str]) -> None:
    assert blocked({"tool_name": tool, "tool_input": args})


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("Write", {"file_path": "/work/notes.md"}),
        ("Bash", {"command": "start .reconagent/demo-1a2b3c/report.html"}),
        ("Bash", {"command": "uv run pytest -q"}),
        ("Read", {"file_path": "/work/.reconagent/demo-1a2b3c/job.json"}),
    ],
)
def test_normal_work_is_allowed(tool: str, args: dict[str, str]) -> None:
    assert not blocked({"tool_name": tool, "tool_input": args})


def test_hook_exit_code_blocks_and_explains() -> None:
    event = {"tool_name": "Write", "tool_input": {"file_path": ".reconagent/a/job.json"}}
    proc = subprocess.run(
        [sys.executable, "-m", "reconagent.guard"],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "submit_finding" in proc.stderr
