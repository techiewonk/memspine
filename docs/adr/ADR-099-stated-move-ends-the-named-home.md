# ADR-099: A stated move ends the home it names

**Status:** Accepted; implemented, separate review pending
**Date:** 2026-12-25
**Decider:** Repository owner (memory scenario 1, RM-167)
**Register:** D-123. Refines ADR-078 R1; extends the ADR-088 amendment of 2026-11-02.

## Context

ADR-078 R1 keeps dated residence history and several homes, and closes a residence only with
support. The rules read "I moved from Lisbon to Porto" but left Lisbon current, so a read
returned both homes as if both were true now.

## Decision

- "I moved (relocated) from X to Y" is the support R1 asks for. The sender's one current home X
  is closed and kept as history, and Y is current.
- The move event (`move_destination`), not the new home, ends X. It works when Y was already
  known, and erasing the move restores X.
- Everything weaker keeps every home: "I live in Y", "I moved to Y", a plan, a negation, a
  condition, a visit, another person's move, or a move from a place not known as home.
- X may be a stored claim or one stated earlier in the same window. A home stated later than the
  move is not ended by it. Several matching claims stay open and are reported `ambiguous_move`.
- The event is written first and the home closes against the record that was really stored. A
  quarantined move ends nothing.
- X ends at the time of the message that states the move. The rule does not invent an exact day
  from "last month"; the period stays on the move event.

## Options considered

1. Keep both homes (before): never wrong about a second home, but wrong after every move.
2. Let any new "I live in Y" replace X: loses real second homes; rejected by ADR-078.
3. Attach the change to the new home: fails when Y is already known, and erasure cannot restore X.

## Consequences

- "I live in Porto now" still keeps both homes. Reading it as a change belongs to the decision
  layer (RM-166), not to more word rules. No conflict flag is raised for it yet.
- An older "I live in Lisbon" that arrives after the move is stored as current (RM-175).
- English only. Other languages are RM-188.
- `ClaimTarget` gains the action `end` and a same-window target. No migration, no new setting.
