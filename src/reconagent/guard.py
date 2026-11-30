"""PreToolUse hook: stop the agent editing job files directly.

The verifier only protects findings that go through submit_finding. An agent that wrote
job.json itself could add a "verified" finding with no checked evidence. This hook blocks
that path: file edits inside a .reconagent folder, and shell commands (Bash or PowerShell)
that touch job.json or job.duckdb. Reports can still be opened; they just cannot be
hand-edited. As a second line of defence the report re-verifies every finding, so a
tampered job.json cannot put an unverified finding into a report.

Claude Code sends the pending tool call as JSON on stdin. Exit code 2 blocks the call and
shows our message to the model. hooks.json runs this with `python -I`, so a json.py or
reconagent/ folder planted in the project cannot be imported in place of the real ones.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import PurePath
from typing import Any

EDIT_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
SHELL_TOOLS = {"Bash", "PowerShell"}
JOB_FILES = re.compile(r"job\.(json|duckdb)\b", re.IGNORECASE)
MESSAGE = (
    "Blocked by ReconAgent: job files can only change through the reconagent tools "
    "(submit_finding, record_review, record_decision, write_report), so every finding stays "
    "verified. Use those tools instead."
)


def _real(path: str) -> str:
    """Resolve a path the way the file system will: strip \\\\?\\ and \\\\.\\ prefixes, expand
    8.3 short names and follow junctions and symlinks, so text tricks cannot hide a target."""
    for prefix in ("\\\\?\\", "\\\\.\\", "//?/", "//./"):
        if path.startswith(prefix):
            path = path[len(prefix) :]
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):
        return path


def _in_workspace(path: str) -> bool:
    # realpath on the original handles volume-GUID, GLOBALROOT and UNC forms on Windows;
    # the stripped form handles prefixes realpath leaves in place.
    try:
        original = os.path.realpath(path)
    except (OSError, ValueError):
        original = path
    candidates = {path, original, _real(path)}
    for candidate in candidates:
        parts = {p.lower() for p in PurePath(candidate.replace("\\", "/")).parts}
        if ".reconagent" in parts:
            return True
    home = os.environ.get("RECONAGENT_HOME")
    if home:
        root = os.path.normcase(_real(home)).rstrip("\\/")
        for candidate in candidates:
            target = os.path.normcase(_real(candidate))
            if target == root or target.startswith(root + os.sep):
                return True
    return False


def blocked(event: dict[str, Any]) -> bool:
    tool = str(event.get("tool_name", ""))
    args = event.get("tool_input") or {}
    if tool in EDIT_TOOLS:
        path = str(args.get("file_path") or args.get("notebook_path") or "")
        return bool(path) and _in_workspace(path)
    if tool in SHELL_TOOLS:
        return bool(JOB_FILES.search(str(args.get("command", ""))))
    return False


def main() -> None:
    raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    try:
        event = json.loads(raw)
    except ValueError:
        sys.exit(0)  # not a tool call we understand; never break the session on bad input
    try:
        if isinstance(event, dict) and blocked(event):
            print(MESSAGE, file=sys.stderr)
            sys.exit(2)
    except SystemExit:
        raise
    except Exception:
        # Fail closed only when the call clearly concerns job files.
        if JOB_FILES.search(raw) or ".reconagent" in raw.lower():
            print(MESSAGE, file=sys.stderr)
            sys.exit(2)
    sys.exit(0)


if __name__ == "__main__":
    main()
