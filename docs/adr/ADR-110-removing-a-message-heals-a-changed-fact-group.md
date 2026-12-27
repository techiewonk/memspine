# ADR-110: Removing a message heals a changed-fact group

**Status:** accepted (2026-12-28). D-134.

## Context

A fact that changes over time (where someone lives, where they work) is kept as a small group: the
old value, a "no longer X" that ends it, and the new value. A later change told in private replaces
the group's fact only for the reader it was told to (ADR-108), noted on the private fact by the id
of the fact it replaced.

When a message is removed — forgotten softly, erased hard, or edited — the group was left reading as
if part of a change had half-happened. Two shapes showed up (Finding 3, order step):

- **An ending with nothing behind it.** "I quit my job" ends a known Acme job. Remove the message
  that said Acme, and the "no longer Acme" stayed, a negative about a value no message states any
  more.
- **A note pointing at a gone fact.** A private move noted the group home it replaced. Remove that
  home and an older one comes back; the note still named the gone one, so the older home counted as
  un-replaced — the private reader saw it again, flagged as a dispute.

Both are baked into the event log at removal time, so a rebuild reproduced them; they are not a
projection bug.

## Decision

After a soft forget, a hard erase or an edit, with the namespace write lock held, the changed-fact
group is reconciled so it reads as if the removed or edited message had never been said:

1. **An ending whose value lost its last source is archived.** A derived "no longer V" (its value
   comes from the ended fact, so V is not in its own words) holds only while some live message
   states V. When none does, it is archived. A negative the user stated themselves (V is in their
   words) is left alone, as is one whose value another message still carries.
2. **A reader note follows the group's current fact.** When the wider fact a private change replaced
   is removed and an older one comes back, the note is moved onto the fact that is now current for
   the reader. A fact that already replaced one, or that tells a move (which ends a home; a second
   job does not), may take that place; otherwise the two values simply stand, flagged.
3. **A dispute that no longer stands is cleared** (the existing settle step).

Every step is a durable event (write / decay-transition), so a rebuild gives the same result. The
pass is idempotent and safe to repeat, and leaves a settled group untouched.

Privacy and deletion stay decided by the rules, never by a model: the pass only moves the group to
what the surviving messages already say, and never widens who can see a fact.

## Tried and left out

- **Re-running the whole change resolver on rebuild.** More general, but it reopens settled groups
  and re-reads the store per record; this extends the existing reconciliation at the three removal
  points instead.
- **Making a later private fact always replace an older group fact for its readers.** Wrong for a
  second job, which should stand disputed against the first, not replace it. The move test keeps the
  two apart.

## Evidence

`tests/scenarios/test_scenario_private_changes.py` (38 cases) and the order-step repros for the two
shapes pass and are rebuild-consistent. See the order step's known-limit entry in
`.planning/phases/20-one-method-for-changing-facts/20-CONTEXT.md`.
