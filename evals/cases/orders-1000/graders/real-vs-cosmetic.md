---
type: llm
focus: last_message
---
Judge the meaning, not the wording or column names. Ignore footnote markers such as '*', and ignore how the reply classifies anything not listed below (for example rounding, which is a judgement call).
PASS if the reply treats these as cosmetic (same information in another form): Quantities written with three decimals in the target (5 -> 5.000); AUDAT as YYYYMMDD, order_date as ISO. And treats these as real problems: JPY amounts divided by 100 (yen has no minor unit); UTF-8 names read as Latin-1 (Müller -> MÃ¼ller); Quantity and net value swapped in a few rows; Lines with rejection reason 02 were not loaded; Order header rows (line 000000) exist only in the target.
FAIL if any of them is classified the other way or not classified at all.
