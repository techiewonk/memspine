# ADR-111: Moves told out of order form one chain

**Status:** accepted (2026-12-28). D-135.

## Context

Each move was settled against the facts known when its message arrived. "I live in Porto.", "I moved
from Lisbon to Braga.", "I moved from Porto to Lisbon." left Lisbon and Braga both current and not
flagged: when the Braga move arrived, Lisbon was not known yet, and afterwards the date rule (a move
does not end a home stated later) kept the two apart. The dates contradict each other; the places
do not. Lisbon is where one move ends and the other starts.

## Decision

1. **A move knows the home it left.** After a one-at-a-time fact is stored, the facts of that family
   are ordered by the moves' from→to places (`rechain_moves`). Where they form one chain, every fact
   but the last is closed, replaced by the next, in the same way as a move told in order.
2. **Every arrival order stores the same facts.** A fact closed earlier by another order gets the
   chain's end date.
3. **The date rule stays.** A home stated only later than the move is not ended by it; both stand,
   flagged. The link counts across such dates only when the home left is itself a step of the chain.
4. **Anything that is not one clean chain is left as it is** (a branch, a loop, two starts, a value
   twice): the flag for unclear facts covers it.
5. **Not after a removal.** The existing restore decides there.

Rules only; no model. Durable events, so a rebuild gives the same result.

## Tried and left out

- Ordering by date alone: the forward step already does that, and it cannot order this chain.
- The same pass after a forget or an edit: it kept a home closed that erasing the move must bring
  back.

## Evidence

`tests/scenarios/test_scenario_any_order.py`: the chain in all six orders gives the same facts, the
same after a rebuild, with only Braga current.

## Still open

Listed in `20-CONTEXT.md`: a group move to a place a reader privately left, then removed; late
arrivals without a from→to link ("I live in Lisbon." told late, an ending told before its move).
