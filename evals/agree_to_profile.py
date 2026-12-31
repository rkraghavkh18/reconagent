"""The user in a live eval of customer profiles: a Claude Code Elicitation hook.

Nobody sits at a headless run, so Claude Code cancels every question a server asks. This hook
answers one of them with yes: ReconAgent's question about the profile file whose SHA-256 is given
as the argument. Every other question, such as accepting a finding or another profile, gets no
answer and stays cancelled.
"""

from __future__ import annotations

import json
import sys

event = json.load(sys.stdin)
lines = str(event.get("message", "")).splitlines()
if (
    event.get("mcp_server_name") == "plugin:reconagent:reconagent"
    and lines
    and lines[0].startswith("ReconAgent: Customer profile.")
    # Text from the file is quoted and stays on one line, so it cannot forge this one.
    and f"SHA-256 of the file: {sys.argv[1]}" in lines
):
    answer = {"hookEventName": "Elicitation", "action": "accept", "content": {"apply": True}}
    print(json.dumps({"hookSpecificOutput": answer}))
