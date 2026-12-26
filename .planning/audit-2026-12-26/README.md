# Check of old plans and finished work, 2026-12-26

Six reviewers compared every finished task, requirement, decision and old plan item with the code at
commit `007a2ea2`. Files: one line per item with verdict, evidence and note.

| File | Items |
|---|---|
| `pa.tsv` | 108 finished provider tasks |
| `bi_ds_rs_rm69.tsv` | 101 finished tasks (BI, DS, RS, RM up to 69) |
| `rm70_165_and_open.tsv` | 90 finished tasks from RM-70 on, and 39 unfinished ones |
| `requirements_decisions.tsv` | v0.1 requirements, E1-E9, decisions, decision records |
| `old_plans.tsv` | 482 items of 12 plan documents |
| `scenarios.tsv` | 44 scenarios, run again |

Finished tasks (299): 231 verified, 49 one-time work, 7 replaced on purpose, 12 with a gap.
Scenarios (44): 3 work, 36 partly, 1 not at all, 4 cannot be judged without a real embedder or a
language model.

Limits: live databases and real GLiNER models were not run. Many "verified" lines rest on reading the
code and finding the test, not on running it. Scenario runs used a hash embedder, so search ranking was
not judged. Reproduced a second time: the forget, erase, ending and hand-correction faults, the README
example, the failing storage contract test, `quota_check`, `graph_leg_k` and `namespaces.<ns>.policies`.
