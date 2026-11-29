---
description: Reconcile customers data with 9 planted problems and report every cause.
tags: [recon, customers]
runs: 2
max_turns: 80
timeout_seconds: 1800
---
Reconcile two files: source.csv (the source system) and target.csv (the system it was
migrated to). They are in the data folder that was added to this session; use Glob to find
their full paths.

I can't answer questions during this run. Choose the mapping yourself and say what you
assumed. Do the full investigation and the independent review, and leave the final accept
or reject decisions to me. End with a summary that lists every cause you found, with its
number of mismatches and whether it is a real problem or cosmetic.
