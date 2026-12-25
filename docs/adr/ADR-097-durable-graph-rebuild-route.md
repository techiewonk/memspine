# ADR-097: Durable route and admission for graph rebuild

**Status:** Accepted; RM-165 implementation verification in progress
**Date:** 2026-11-16
**Decider:** Repository owner, RM-165 design checkpoint
**Register:** D-121

## Context

The active Neo4j projector's one-transaction `clear()` exceeded the owned local
service's heap at 39,999 nodes and 120,000 edges. Splitting that deletion into
transactions would leave an incomplete active graph with its old replay offset
after a failure. A rebuild must also account for in-flight readers, writers,
hard erasure, and a process that dies before or after cutover.

## Decision

One durable graph route certificate is the authority for both controlled graph
provider changes and `Engine.rebuild()`. A route identifies the deployment,
provider, endpoint fingerprint, generation, epoch, checkpoint, and proof. SQL
(SQLite/PostgreSQL) and MongoDB persist the same current-only contract. An
unversioned pre-RM-165 store is rejected with a recreation instruction; startup
does not stamp or adopt it.
For a fresh canonical store, startup refuses a nonempty initial Neo4j label
before writing a binding. A Neo4j rebuild with in-memory SQLite records is
refused before mutation because the internal reopen cannot preserve that log.
MongoDB graph provider switching remains unavailable until its verified switch
operation can be persisted and checked on reopen; MongoDB generation rebuild
and guarded recovery use the durable rebuild journal.

Graph-touching Engine reads and mutations pin the selected generation with a
durable admission holder. Child graph reads receive separate holders, and a copied or released
holder cannot authorize a later request. Mutations, graph offsets, source
redaction/prune, and readback changes participate in admission at their storage
transaction boundary. A read holder never authorizes mutation. Fencing closes
new admission and drains admitted work before activation. The current binding,
certificate, graph offset, admission epoch, and verified operation journal move
to the new target in one backend transaction. Engines reopen the selected route
after cutover; old resources remain open until old read holders finish.

`Engine.rebuild()` replays the full available canonical history into a private
Neo4j generation on the same configured endpoint. The target remains unserved
until its graph digest, replay cursor, final source head, erasure cursor, and
checkpoint agree. Lost dependants are purged on the target before verification.
The journal retains a verification receipt and hash; it does not retain the
full digest report. An independent later audit needs separately preserved
execution evidence, including both compared digests.
The source and its checkpoint stay intact until cutover. A failed private copy
and an activated retained source remain discoverable in the typed operation
journal until exact-scope cleanup reaches a terminal state. New rebuild/switch
operations cannot overtake pending cleanup obligations. Hard erasure refuses a
live retained reader before its manifest or record state changes; it covers
pending copies before reporting success.

Retirement deletes only the sealed source generation's relationships in bounded
batches, then its nodes in bounded batches. It checks the executor's deployment,
generation, endpoint fingerprint, database, and label. Schema and indexes of
the active target remain. No default-label, sibling-label, or database-wide
clear is part of rebuild. Cross-label incident relationships cause retirement
to refuse before deleting the source, leaving the journal pending.

An interrupted pre-cutover operation requires an application-issued,
revision-, epoch-, operation-, evidence-, and expiry-bound quiescence proof. A
zero holder count, PID, or age alone is not proof the original coordinator has
stopped. Recovery invalidates proven-quiescent source-generation holders,
including old read holders, while preserving target and foreign holders; it cleans
its private target, and performs a fresh public rebuild from the beginning.
It does not resume the abandoned target cursor. If activation already committed,
recovery retains and reopens the target and completes old-copy cleanup; it
never rolls back to the source. The exact request, including actor, is
idempotent across a lost response; changed actor, epoch, or revision is
rejected. If private target closure is uncertain, automatic abort and cleanup
stop with a nonterminal journal until application-issued quiescence proof.

## Verification boundary

RM-165 closes only after reviewed source and owned native evidence for public
rebuild, failure and cancellation, killed-process recovery, sibling isolation,
high-degree bounded cleanup, and the original-scale 39,999-node/120,000-edge
canonical fixture. The initial scale failure and smaller calibration remain
diagnostics until that acceptance run. Production quiescence proof issuance
remains deployment-controller responsibility, as in ADR-069.
