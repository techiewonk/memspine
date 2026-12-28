# Phase 20: One Method for Changing Facts - detailed plan

Owner decisions of 2026-12-26 are in [PROJECT.md](../../PROJECT.md) and ADR-107. Requirements
CHG-01 to CHG-09; tasks RM-166 to RM-169, RM-175, RM-199, RM-213, RM-225 to RM-227.

State on 2026-12-28: steps 1 to 3 are built and in review; step 4 is built except two people who
disagree (RM-199); steps 5 and 6 are not started. The owner moved the local model for facts
(Phase 21, plans 21-01 and 21-02) ahead of RM-199.

Order of work (the owner asked to go one by one; each step is tested before the next):

| Step | Plan | What | Files |
|---|---|---|---|
| 1 | 20-04 | Endings without a new value | `derive/information/extract/endings.py`, `workers/windows/resolve.py`, `tests/scenarios/test_scenario_endings.py` |
| 2 | 20-03 | A change rule per kind of fact in the vocabulary (one at a time, several, never changes), read by one resolver | `semantics/catalog.json`, `semantics/registry.py`, `trust/claim_disputes.py`, `derive/knowledge/claim_change.py`, `workers/windows/resolve.py` |
| 3 | 20-04 | Corrections: "Actually ...", "Correction: ..." | `derive/information/extract/discourse_rules.py`, `core/correction.py`, `workers/windows/resolve.py` |
| 4 | 20-05 | Edited and late messages; two people who disagree | `ingest/`, `workers/windows/deposit.py`, `trust/claim_disputes.py` |
| 5 | 20-03 | Local model for unclear cases, behind the rule check | `services/decider/`, `services/llm/`, `prompts/defaults/`, `workers/windows/resolve.py` |
| 6 | 20-01, 20-02 | One claim with many labels: review the stored form, then build | `store/`, `schemas/durable/`, ADR-100 |

## Step 4 in detail: edited messages (20-05, RM-175)

Tried on 2026-12-27, before any change:

| Case | Today |
|---|---|
| The same message id with new text | Refused: "changed content; explicit revision required" |
| `correct(message, new text)` | The raw text changes, but the facts of the old text stay current and the new text is not read |
| "I live in Porto.", "I moved from Porto to Lisbon.", the second message is hidden | Lisbon goes, Porto stays closed: no home is left |

Build in this order, a test for each line:

1. Built: a soft forget settles facts as erasing does: what the message closed comes back, unless
   something else still keeps it closed.
   Files: `trust/pipeline/erasure.py`, `trust/pipeline/erasure_state/correction.py`.
   The review found that a confirmed "forget this" request left the earlier fact closed; it now comes
   back. A no restores everything, also when the change was forgotten while the request waited.
   Until the answer, no home is shown. When another message still names the new value without
   saying it was a move, both stay and are flagged; when it says so, the earlier one stays closed.
   Tests: `tests/scenarios/test_scenario_hidden_changes.py`.
2. Built, with 3 to 6: `Engine.edit_message(message_id, new_text, edited_at)`, only for its author or the application.
   The new text is a new record that keeps the sender, conversation, day and audience of the
   message, and the message id moves to it (a new operation of the intake ledger, SQL and MongoDB),
   so replies still find it and sending the latest text again is a repeat. The old text stays in
   history. A fact only the old text stated is closed as wrong, what the old text closed comes
   back, and the new text is read. A fact another message also states stays.
   Files: `ingest/write/editing.py`, `ingest/write/correction.py`, `api/engine/writing.py`,
   `api/engine/trust.py`, `api/handle.py`, `api/rest/app.py`, the intake ledgers, `trust/pipeline/`.
3. `correct()` on a message does the same, so there is one way to change one.
4. The same id with new text stays refused, so a reused id by mistake cannot rewrite a memory. The
   refusal names `edit_message`.
5. Erasing an edited message erases every version of it.
6. Late messages: a late fact after two changes ends at the first of them, not the last
   (`derive/pipeline/integrate.py`).
7. Built: the *middle* message arrives last. Tried 2026-12-27 by sending three messages in all six
   orders, for six sets. What holds today is the same in every order for moves, endings and likes,
   but Porto (January), Braga (March), then "I moved to Lisbon" (February) leaves Porto ending in
   March, and a late "I no longer live in Porto" does not bring its end forward either. The end
   now moves to the earlier change, and back when that message is erased. The six-order check is a
   test (`tests/scenarios/test_scenario_any_order.py`).
   Not in this item: "I left X for Y" before X is known changes nothing, so a job that was left can
   stay open (local model, step 5); a correction that arrives before the mistake is flagged.

## A change told in private (owner, 2026-12-27)

A change told in private leaves the facts of a wider group as they are. "I live in Porto." in the
group, then "I moved to Lisbon." in private: the group keeps Porto, Ravi's own chats use Lisbon.
Today the group's copy ends on the day of the private message, which shows that something changed.
It holds for moves, endings and corrections, and for erasing and cancelling them. When Ravi says or
shares the move in the group, the group's copy ends too. This replaces the line on audiences in
ADR-107, "Endings in detail".

Built 2026-12-27 ([ADR-108](../../../docs/adr/ADR-108-a-change-told-in-private.md)); tests in
`tests/scenarios/test_scenario_private_changes.py`. How it is built:

1. A message may end, correct or date a stored fact only when everybody who sees the fact also sees the
   message. One check (`store/visibility_policy.py`), used where `workers/windows/resolve.py` collects
   the known facts, so moves, endings, corrections and late changes all follow it.
2. The fact of the private message notes which wider facts it replaces for those who see it. A read that
   returns or could return the private fact leaves the noted ones out. An ending without a new value does
   the same with its own record.
3. The note is part of the private record. Erasing, hiding or editing the private message takes it away,
   and the group's fact was never touched, so nothing has to be brought back.
4. Said in the group later, the ordinary change applies there. Shared: everybody who sees the private
   fact gets it in place of the old one, until that is taken back.
5. After the first review: what a message means for the group is decided only from facts the whole
   group can see; the facts of each other audience get a look of their own. Before that, a move told
   first in private and then to the group left the group with both homes.
6. Tests: the group's facts equal those of the same conversation without its private messages (random
   conversations); move, ending, correction and late change in private; who finds what; share later; erase, forget
   request, edit, rebuild; two groups with different people. Older tests of "ends in every copy" change.

## Check on real benchmarks (REL-08)

Before and after the phase, as described in [BENCHMARK-PLAN](../../BENCHMARK-PLAN.md): a baseline now,
and the same check when the phase closes.

Baseline, step A, 2026-12-27 ([numbers](../../../tests/verification-results/rel08-baseline-20261227/README.md)):
the code before the phase and the code of today find the same evidence and return contexts of the same
size on all 1,876 questions. The change rules were hardly used: 475 facts came from about 14,700 messages,
8 of them about a home or a job. So the benchmarks can only show this phase's work once more facts are
found (Phase 21). The owner chose the order: private changes, the sender's name in search, the local
model for facts, then two people who disagree.

Explained (2026-12-28, profiled one HaluMem user, 2,454 messages, no model calls, cProfile on the
same two code trees): the phase added a fact-change resolution pass in the window worker
(`workers/windows/resolve.py` _resolve_endings/_changes/_corrections/_moves, feeding the new
`derive/information/extract/endings.py` and `derive/knowledge/claim_change.py`). It ran 0 times
before and about 577,000 times now: for each incoming record it re-reads the window's known facts
(`_prepare_records` 464 -> 575,589) and compares the candidate with all of them. HaluMem changes a
lot, so it fires constantly. The work itself is cheap; the cost is that each call makes an async
store round-trip through aiosqlite (`get_record` 80,550 -> 708,001), which goes over a socketpair +
thread queue + greenlet, so the time shows up as asyncio event-loop/socket churn (~2x the loop turns),
not as CPU in the new code. It is the inherent cost of changing facts, not a defect. A later
optimisation (read a window's known facts once and compare in memory, instead of per-record
round-trips) would remove most of it; tracked as RM-225. Evidence:
`tests/verification-results/halumem-slowdown-20261228/` (on disk).

## Before a model becomes a default

- `gemma4:12b` was best of the models compared on 2026-12-26 (48 own messages, 56 facts), but the
  test was small and written by the same author. It is repeated with new examples first.
- The evidence goes to `tests/verification-results/`.

## Known limits to settle in this phase

- Second review of the private step (2026-12-27): finding 3, medium — **fixed 2026-12-28**
  (ADR-110/D-134, RM-226). Removing or editing a message no longer leaves the person who saw a
  private change with a stale or flagged extra fact. After a forget, hard erase or edit the group is
  reconciled: an ending whose value lost its last source is archived, and a private change's reader
  note moves onto the group's now-current fact (bringing back an older group home when a newer one is
  removed), then the stale dispute clears. A user-stated negative and a settled group are left alone;
  the move test keeps a second job disputed rather than replacing the first. Durable events, so the
  state is the same after a rebuild. The HIGH findings from the same review (private facts flagging
  the group; a quit not reopening a private job) and the ephemeral-log note staleness were fixed
  earlier.
- Review of the order step (2026-12-27), older and still open:
  - **Fixed 2026-12-28 (ADR-111, RM-227):** "I live in Porto.", "I moved from Lisbon to Braga.",
    "I moved from Porto to Lisbon." in any order now leaves only Braga current.
  - A group move to a value a reader privately left: "I live in Porto." (group), "I moved to Lisbon."
    (private), "I moved to Porto." (group). The two Porto statements merge into one group home, so
    removing the second one does not bring the reader's private Lisbon back — it was archived when
    the group moved to Porto, and the merged home still stands. The reader keeps Porto, not Lisbon.
    Not Finding 3 (ADR-110 leaves it as it was before); needs the group's current home ordered by
    its newest live source, which the reconciliation reads but the restore path does not.
  - Late arrival, low: an ending told before the move it ends; a late "Actually ..., not ...";
    "I live in Lisbon." told late overlaps; "also" followed by a move; "no longer hate" first.
- A text to translate or a quoted chat ("Translate: I live in Lisbon.") is still read as a new fact
  about the speaker. It ends or corrects nothing.
- "I live in Porto.", "I live in Lisbon.", then a correction that is erased: Porto stays closed,
  although both should be back and flagged (review of corrections, medium, rare).
- Seen once and not repeated in more than 20 tries: one fact in two audiences, both endings erased,
  and the private copy stayed closed. Cause unknown; watch for it.
- "It's Lisbon, not Porto" long into a conversation about the home corrects nothing. The local model
  (step 5) may read it.
- Deleting a joint correction that names an erased person reopens the outdated original
  (review of 19-05, low to medium).
- Endings not read yet: one inside a longer message about other things, "I quit Northwind" (may be a product), "I retired", lowercase place names,
  a job named and quit in one message, and a quit that arrives before the job. The local model
  (step 5) is meant for these.
