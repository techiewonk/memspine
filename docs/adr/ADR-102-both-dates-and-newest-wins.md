# ADR-102: A fact keeps both dates, and the newest one is current

**Status:** Accepted; dates implemented (RM-174), the choice between facts is RM-166
**Date:** 2026-12-25
**Decider:** Repository owner
**Register:** D-126. Builds on D-100 (precision), ADR-099 (moves) and ADR-101 (who decides).

## Context

A rule fact was stored with the day of the message as its event date. "I moved last year", said on
2 May 2026, looked like a move on 2 May 2026.

## Decision

- **Both dates are kept.** `source_at` is when it was said. `valid_from` is when it happened, with
  `event_precision` (day, week, month, year) and `event_basis`. The tags are `happened:` and `said:`.
- A fact with no stated time keeps the day it was said, marked `inferred`.
- A date is read only from words that mark a change or a start, next to the value. A month without
  a year and a date after the message stay text.
- **The newest fact is current**, by when it happened. The older one is kept as history.
- When rules and model are both unsure, both facts stay and are flagged. Nothing is deleted.
- The first model is a local one. Jev is added at the same connection point.
- A prior claim still ends when the change was said (ADR-099), so it never ends before it began.
- `privacy.erasure_rederive` is on by default: sleep rewrites a summary that used an erased message.

## Consequences

- An inferred date says "true on that day", not "began on that day". Comparing it with a stated
  start is an unclear case for the decision layer, not a plain newest-wins.
- The erased text leaves the disk at the next sleep, not at the forget itself.
- The personal and move rules are English only (RM-188).
- **Time zones.** The zone of a message is the one it declares (`tz`), else the offset in its
  timestamp, else +00:00. A fact keeps the zone of its source (`source_tz`; empty means +00:00), so
  "last month" is read on the speaker's calendar. The event date is stored as that calendar date.
  `source_clock.timezone_origin` says `declared`, `source` or `default`.
- This replaces the ADR-090 / D-100 Q-S2 rule that a message time without a zone stays undated
  text. `Engine.write(valid_from=...)` still refuses a naive value.
- Two statements of one dated fact support each other: the message clock a date was read from is
  not part of the claim (`trust/restatement.py`).
- A list card with an erased item is dropped and built again from the facts that are left.
- No migration and no new setting.
