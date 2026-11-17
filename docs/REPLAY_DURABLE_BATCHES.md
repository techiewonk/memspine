# Durable replay batches

`catch_up` reads at most `REPLAY_BATCH_SIZE` events per page. For projectors other
than `records` and `entity_index`, it calls `apply_replay_batch` on that page and
advances the durable offset only after the method returns. The default method
applies events in order with the existing immediate per-event durability.

The vector and lexical projectors use a store's explicit `replay_scope()`
capability when present. A replay scope is an async context manager that owns a
nestable native commit hold and flushes it on exit. Built-in LanceDB (shared and
per-namespace), Tantivy, and the versioned vector-space wrapper provide this
capability. The wrapper lazily enrolls each child it routes through during the
page, including newly created and old registered spaces; a child shared by
multiple spaces is enrolled once. Its child holds remain owned by the replay
task and outer holds survive nested scopes. The wrapper changes its frame from
OPEN to CLOSING before any child exits. While cleanup runs it rejects routing,
reads, space metadata changes, and nested replay scopes, and latches even a
rejection swallowed by a child. Every entered child still gets an exit attempt;
replay cannot checkpoint a page with cleanup reentry. Every ordinary read still
flushes pending writes before serving results. A FORGET retains its place in
the event order; a later WRITE of the same ID can restore it.

The replay worker owns both acquisition and release of its context-local hold.
If its caller is cancelled, the worker finishes native I/O, bookkeeping and
cleanup before cancellation propagates. The cancelled page is never
checkpointed. A failed apply or flush also leaves its offset behind, so replay
may redeliver the page. Projection operations must therefore remain idempotent.

`records` keeps its row-and-cursor fold, and `entity_index` keeps its conservative
certified-prefix scan. Custom stores without deferral hooks continue to use
immediate ordered apply. Legacy custom stores with `defer_writes` or
`defer_commits` hooks require an explicit `replay_scope()` to participate in
replay, including when reached through the versioned wrapper. The hooks alone
cannot establish ownership or immediate durability throughout the page. A
provider may migrate by implementing an owned durable scope or a guarded no-op
scope that rejects active or unknown holds and guarantees immediate durability
through the whole page. The provider owns this contract; replay does not infer
it from a private boolean or call an unmatched legacy flush.

This change addresses the number of native commits during catch-up and rebuild.
It does not alter the live write batch size, event-log retention, or model
inference throughput.
