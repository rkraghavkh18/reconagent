---
type: llm
focus: last_message
---
Judge the meaning, not the wording or column names. Ignore footnote markers such as '*', and ignore how the reply classifies anything not listed below (for example rounding, which is a judgement call).
PASS if the reply treats these as cosmetic (same information in another form): ERDAT exported as DD.MM.YYYY, created_on stored as ISO YYYY-MM-DD; Trailing spaces in NAME1 trimmed in the target. And treats these as real problems: Emails longer than 30 characters cut off in the target; Postal codes lost their leading zeros in the target; A few cities changed to another city in the same country; Customers with STATUS = BLOCKED were not loaded; Test customers exist only in the target; Some customers were loaded twice into the target.
FAIL if any of them is classified the other way or not classified at all.
