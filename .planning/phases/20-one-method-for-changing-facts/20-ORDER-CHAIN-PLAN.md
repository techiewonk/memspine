# Order step: re-resolve a changeable-fact group as one chain

**Owner decision 2026-12-28.** Closes the order-step late-move chain left open in `20-CONTEXT.md`.
New decision → ADR-111 + register row + PROJECT.md Key Decisions row.

## Problem

The window resolver settles each move against the state **at the moment the message arrives**
(`workers/windows/resolve.py`, `discourse_rules.resolve_move`). A move that arrives late, or whose
dates contradict the chain, is not slotted into the timeline:

- **Braga chain** — "I live in Porto." (Jan), "I moved from Lisbon to Braga." (Feb),
  "I moved from Porto to Lisbon." (Mar). Lisbon and Braga both end active and unflagged. The Braga
  move's origin (Lisbon) is only established by a *later-dated* message, and `resolve_move` refuses
  to end a home stated later than the move (`when <= at`), so the chain never links. The dates are
  self-contradictory; only the from→to link resolves it.

## Decision (as built)

Order a one-at-a-time family into **one chain by its moves' from→to links** (`derive/pipeline/integrate.py:rechain_moves`):

1. Each `resides_in` of a move knows the home it left: the `move_origin` of the same message.
   That origin is its predecessor.
2. Where the links form a single chain (one start, no branch, no cycle, no value twice), every
   fact but the last is closed, superseded by the next, with the same archival a move in order
   does (`_close_superseded`). A fact closed earlier by another arrival order gets the chain's
   end date, so every order stores the same facts.
3. **The date rule stays.** A move does not end a home stated only later than the move; the two
   stand, flagged. A link across such a date clash is trusted only when the home left is itself a
   step of the chain (it has its own origin).
4. A family that is not one clean chain is left to the dispute flag. No link, no change.
5. Durable `WRITE` events only; idempotent; the close date is clamped so no interval inverts.

Runs after a one-at-a-time fact is stored (`derive/pipeline/integrate.py`). It does **not** run
after a removal: there the existing restore decides, and a second ordering pass kept a home closed
that erasing the move must bring back (tried, 3 tests failed, taken out).

Dates alone order nothing new here: the forward resolver already uses them.

## Non-goals

- Privacy/audience decisions stay with the rules (ADR-108), never a model; the pass only orders
  facts the reader already sees and never widens an audience.
- Not benchmark-tuned; the family's change rule (one-at-a-time) comes from the vocabulary.

## Acceptance

- `tests/scenarios/test_scenario_any_order.py`: the Braga chain in all six arrival orders leaves
  only Braga current, stores the same facts and is the same after a rebuild.
- Erasing a move still brings back the home it ended (`test_scenario_change_residence.py`).
- Late arrivals without a from→to link are **not** covered; they stay listed in 20-CONTEXT.
- `test_scenario_private_changes.py`, `test_scenario_hidden_changes.py` stay green.
- The full check ends with 0 failures.
