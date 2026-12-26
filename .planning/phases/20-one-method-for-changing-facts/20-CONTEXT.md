# Phase 20: One Method for Changing Facts - detailed plan

Owner decisions of 2026-12-26 are in [PROJECT.md](../../PROJECT.md) and ADR-107. Requirements
CHG-01 to CHG-09; tasks RM-166 to RM-169, RM-175, RM-199, RM-213.

Order of work (the owner asked to go one by one; each step is tested before the next):

| Step | Plan | What | Files |
|---|---|---|---|
| 1 | 20-04 | Endings without a new value | `derive/information/extract/endings.py`, `workers/windows/resolve.py`, `tests/scenarios/test_scenario_endings.py` |
| 2 | 20-03 | A change rule per kind of fact in the vocabulary (one at a time, several, never changes), read by one resolver | `semantics/catalog.json`, `semantics/registry.py`, `trust/claim_disputes.py`, `derive/knowledge/claim_change.py`, `workers/windows/resolve.py` |
| 3 | 20-04 | Corrections: "Actually ...", "Correction: ..." | `derive/information/extract/discourse_rules.py`, `core/correction.py`, `workers/windows/resolve.py` |
| 4 | 20-05 | Edited and late messages; two people who disagree | `ingest/`, `workers/windows/deposit.py`, `trust/claim_disputes.py` |
| 5 | 20-03 | Local model for unclear cases, behind the rule check | `services/decider/`, `services/llm/`, `prompts/defaults/`, `workers/windows/resolve.py` |
| 6 | 20-01, 20-02 | One claim with many labels: review the stored form, then build | `store/`, `schemas/durable/`, ADR-100 |

## Before a model becomes a default

- `gemma4:12b` was best of the models compared on 2026-12-26 (48 own messages, 56 facts), but the
  test was small and written by the same author. It is repeated with new examples first.
- The evidence goes to `tests/verification-results/`.

## Known limits to settle in this phase

- A private move does not close a home known to a wider group.
- A text to translate or a quoted chat ("Translate: I live in Lisbon.") is still read as a new fact
  about the speaker. It ends or corrects nothing.
- "I live in Porto.", "I live in Lisbon.", then a correction that is erased: Porto stays closed,
  although both should be back and flagged (review of corrections, medium, rare).
- Seen once and not repeated in more than 20 tries: one fact in two audiences, both endings erased,
  and the private copy stayed closed. Cause unknown; watch for it.
- "It's Lisbon, not Porto" long into a conversation about the home corrects nothing. The local model
  (step 5) may read it.
- A hidden (not erased) message can leave the fact it closed closed; settled with edited messages.
- Deleting a joint correction that names an erased person reopens the outdated original
  (review of 19-05, low to medium).
- Endings not read yet: one inside a longer message about other things, "I quit Northwind" (may be a product), "I retired", lowercase place names,
  a job named and quit in one message, and a quit that arrives before the job. The local model
  (step 5) is meant for these.
