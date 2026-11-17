# Admission context for detached work

Graph and in-place maintenance admission holders belong to the task that acquired
them. An async task copies its creator's `ContextVar` values by default. A window
worker scheduled during a write could start after that write released its holders.
The copied, released token then raised before the worker could acquire its own
holder. An async window could accept one fact and lose the remaining facts while
its effect was acknowledged.

`background_admission_context()` copies the caller context and clears the graph
and maintenance holder bindings plus graph SQL delegation in that copy. It keeps
trace, privacy, model priority, namespace, and job context. Detached workers,
recovery tasks, timers, schedulers, and persistent provider loops receive a new
copy when scheduled. Each operation acquires and releases its own native holders.
The caller's context and holder rows are unchanged.

Tasks that a parent explicitly awaits as part of one operation retain their
normal context. The graph and maintenance gates continue to reject a child that
tries to use an inherited released holder. Existing read and mutation forks use
their exact live parent holder when the gate allows them.

Window readiness budgets its recovery, staging, and outbox wait under one
deadline. Staging runs in a tracked detached task, so a timed-out or cancelled
read can release its holder while native staging settles. A later readiness call
reuses pending staging or retries a failed stage. Shutdown joins these tasks
before closing the outbox. Shutdown itself runs as one owned task: repeated
caller cancellation waits for staging and native bookkeeping to settle, then
closes the outbox before returning cancellation. Until recovery or staging
settles, readiness reports `partial` with `window` pending. An explicit flush
still joins recovery and reports its failure. This lets a pinned read release
its holder so an in-place drain can finish and recovery can continue.

The public engine stop joins its one shared teardown task through repeated
caller cancellation. Providers close only after the window stop has settled.
If the caller was cancelled, stop returns that cancellation after cleanup; a
cleanup failure is logged with its sanitized error type.

Window shutdown requests runner stop before its first await. Scheduled recovery
checks that request before starting, and active recovery finishes its native
claim and releases any acquired lease before the outbox closes. The runner
checks the stop request between stages, reconciliation, retries, claims, and
items. An accepted item can finish or have its exact lease released under the
existing grace rule; later queued work remains durable for restart.

A zero or negative readiness budget performs no native snapshot or staging. It
reports registered capabilities as pending because their current durable
watermarks cannot be certified without I/O; unregistered capabilities remain
unavailable. An empty capability request is immediately ready.
