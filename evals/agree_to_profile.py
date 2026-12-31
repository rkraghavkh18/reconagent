"""The user in a live eval of customer profiles: a Claude Code Elicitation hook.

Nobody sits at a headless run, so Claude Code cancels every question a server asks. This hook
answers one of them, the profile the prompt named, with yes. Every other question, such as
accepting a finding, gets no answer and stays cancelled.
"""

from __future__ import annotations

import json
import sys

question = str(json.load(sys.stdin).get("message", ""))
if question.startswith("ReconAgent: Customer profile."):
    answer = {"hookEventName": "Elicitation", "action": "accept", "content": {"apply": True}}
    print(json.dumps({"hookSpecificOutput": answer}))
