# ADR-098: MongoDB durable intake and outbox

**Status:** Proposed; RM-152 implementation verification in progress  
**Date:** 2026-11-16  
**Decider:** Repository owner, RM-152 design checkpoint  
**Register:** D-122 (pending integration)

## Context

MongoDB already owns the canonical records, event log, and ordered outbox item stream.
Intake intents, public message identities, derivation discovery, the job book, effect
fences, and envelope dead letters were still SQL-only. Permitting workers or window
extraction without durable counterparts would lose work or erasure decisions on restart.

## Decision

- The Mongo records provider implements the unchanged `IntakeLedger` and `OutboxStore`
  ports in the same replica-set database. The async intake adapter borrows the records
  connector; the synchronous job book borrows its lazily opened sync handle. Neither
  adapter owns or closes that connector.
- Intake acceptance, apply/fail, public message identity, derivation discovery, and
  policy activation use majority-acknowledged snapshot transactions. The canonical
  outbox item stays in the existing collection, with the existing per-scope/stage
  counter and zero-based offsets. Discovery identity, policy revision, and queued item
  commit together. An acknowledged or ambiguously acknowledged operation is read by
  its stable identity before retry; it is not replayed as a second item.
- The job book persists FIFO sequence, one running job per scope/stage, epoch leases,
  progress and holes, staged windows, source membership, and immutable effect
  authorization. A shared scope/stage write-reservation document in `counters` is
  updated before intake item, source, and effect reads inside each transaction. Erasure
  increments the source generation, scrubs retained and staged windows, invalidates
  source-bound effects, and queues surviving sources in the same transaction. Stale
  leases and snapshots cannot finalize effects.
- Window extraction's dead letters use a records-owned Mongo collection and monotonic
  counter. A window worker owns its queued writer; closing it settles pending writes.
  Content remains opt-in under the existing tap policy.
- The current Mongo collection format is versioned. An old or unversioned database is
  refused without adoption or mutation. SQL-only sleep, cost-ledger persistence,
  controlled provider switching, pgvector, and SQL adjacency remain separate gaps.

## Verification boundary

Owned replica-set checks have exercised intake acceptance/discovery, two-client job
claim and lease/effect ordering, erasure of staged items, exact retries after simulated
lost commit responses, public Engine ingestion and inline drain, durable failed-window
letters, and clean stop/reopen. These bounded tests use fresh owned databases and
local stub extraction. They do not establish process-kill recovery, Temporal transport,
or wider failure interleavings. RM-152 remains open for those gates and two independent
reviews on frozen source.
