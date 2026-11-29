---
type: llm
focus: last_message
---
The problem to look for: Emails longer than 30 characters cut off in the target.

PASS if the reply describes this same problem anywhere, as its own finding or inside one. Judge the meaning: different wording, different column names, extra detail or a different count format are all fine.
FAIL only if the reply does not describe this problem at all.
