"""PreToolUse hook: stop the agent editing job files directly.

The verifier only protects findings that go through submit_finding. An agent that wrote
job.json itself could add a "verified" finding with no checked evidence. This hook blocks
that path: file edits inside a .reconagent folder, and shell commands that touch job.json or
job.duckdb. Reports can still be opened; they just cannot be hand-edited.

Claude Code sends the pending tool call as JSON on stdin. Exit code 2 blocks the call and
shows our message to the model.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import PurePath
from typing import Any

EDIT_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
JOB_FILES = re.compile(r"job\.(json|duckdb)\b", re.IGNORECASE)
MESSAGE = (
    "Blocked by ReconAgent: job files can only change through the reconagent tools "
    "(submit_finding, record_review, record_decision, write_report), so every finding stays "
    "verified. Use those tools instead."
)


def _in_workspace(path: str) -> bool:
    parts = {p.lower() for p in PurePath(path.replace("\\", "/")).parts}
    if ".reconagent" in parts:
        return True
    home = os.environ.get("RECONAGENT_HOME")
    if home:
        norm = os.path.normcase(os.path.abspath(path))
        return norm.startswith(os.path.normcase(os.path.abspath(home)))
    return False


def blocked(event: dict[str, Any]) -> bool:
    tool = str(event.get("tool_name", ""))
    args = event.get("tool_input") or {}
    if tool in EDIT_TOOLS:
        path = str(args.get("file_path") or args.get("notebook_path") or "")
        return bool(path) and _in_workspace(path)
    if tool == "Bash":
        return bool(JOB_FILES.search(str(args.get("command", ""))))
    return False


def main() -> None:
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        sys.exit(0)  # not our business; never break the session on bad input
    if isinstance(event, dict) and blocked(event):
        print(MESSAGE, file=sys.stderr)
        sys.exit(2)
    sys.exit(0)


if __name__ == "__main__":
    main()
