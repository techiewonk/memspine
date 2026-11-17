# RM-165 durable full-scale evidence

The opt-in 1,000-event calibration and selected full-scale public rebuild tests
require `MEMSPINE_TEST_RM165_EVIDENCE_DIR` to name an existing external directory.
Each creates an exclusive `rm165-calibration-v1-<uuid>` or
`rm165-full-v1-<uuid>` child. Every JSONL observation is flushed and fsynced
before the test proceeds. A final manifest hashes the event stream and each
separate artifact. A missing or unwritable destination fails either test.

Each run records the independent fixture oracle and actual normalized graph
digests before rebuild, after public rebuild, after reopen, and after tail hard
erasure. A narrowly scoped observer records the actual return from the original
`Neo4jGraphStore.verification_digest()` for both source and target. At the
persisted `verified` journal state it records the production proof preimage,
including the observed lost count, and checks its SHA-256 against the journal.
It also records all projector counts and offsets, route and journal revisions,
every bounded retirement batch, foreign sibling digests, and tail erasure checks.
The same observer wraps the real public `Engine.rebuild()` in both tests.
Event kinds are emitted and validated using the exact `EventKind.value` strings,
including `memory.forget`.

For this historical acceptance, set `MEMSPINE_TEST_RM165_ACCEPTANCE=1` and
`MEMSPINE_TEST_RM165_PRIOR_MANIFEST` to the preserved archive's `manifest.json`.
The fixture verifies the copied historical artifacts and archived scale source
against that manifest, then links their hashes in the new manifest. Ordinary
opt-in scale runs can omit these historical provenance variables. The accepted
runtime worktree base was `7914731a`. Before this instrumentation edit, the
selected scale test had SHA-256
`cdf3d6daa96937d9918f22104760afb92273f9afdaaf485ff204e4574b226382`,
identical to the archived original raw bytes. Runtime code is outside this
evidence change.

The candidate worktree has no owned RM-136 stack state. For the root-owned
native recipe, set `MEMSPINE_TEST_OWNED_SERVICES_LAUNCHER` to the absolute
genuine Main `scripts/local_services.py` path and
`MEMSPINE_TEST_OWNED_SERVICES_LAUNCHER_SHA256` to its checked file digest.
The reviewed historical path is
`C:\Users\hembad\Documents\GitHub\memspine-restructure\scripts\local_services.py`
with SHA-256
`e6e3e24dff67d5ba2a375c79d6e051c910de9e1a66cdf22ece3c602c511234f1`.
The selector loads that file at its real location, checks its reported ROOT
and STATE path, and pins path, digest, ROOT, and STATE through teardown.
PostgreSQL, MongoDB, and Neo4j must each match the same project, owner,
running status, and loopback port. An explicit missing or changed selector
fails; with no selector, the candidate-relative launcher retains the ordinary
absent-stack skip. The evidence contains only allowlisted launcher identity
fields, never state contents, passwords, environment dumps, or credential URLs.

Use `rm165_scale_evidence.validate_calibration(run_dir)` on the real 249-node,
751-edge, 1,000-event calibration before the long rerun. Use
`rm165_scale_evidence.validate_scale(run_dir)` on the 39,999-node, 120,000-edge
full-scale run. The validators reject the other profile; calibration has no
pre-rebuild sacrificial erasure and cannot satisfy full-scale acceptance. They
verify artifact hashes, exact phase cardinality and order, arithmetic, both
digest formats and their physical scopes, reconstructed proof linkage, every
projector offset and canonical head, retirement order and totals, route
persistence, tail erasure, and cleanup after scratch fixture teardown. The
journal validator requires preparing, replaying, one or more draining
checkpoints, verified, active, and cleaned states with contiguous revisions.
The before-rebuild projector offsets must precede the first preparing save;
the test records them before calling public `Engine.rebuild()`.
It permits repeated draining checkpoint saves while requiring both production
digests before persisted verification, proof capture before activation, every
retirement batch after activation and before cleaned, and terminal readback
after public return. Both profiles have rehashed negative controls for
misplaced or duplicated journal states and corrupted revisions. The
`cleanup_complete` event is written only after scoped Neo4j labels are empty
and the scratch Mongo database is absent. The in-test manifest deliberately
leaves `pytest_process_passed` null. The supervisor's exit code and JUnit
result after all fixture teardown remain authoritative. The separate
calibration and full-scale execution remain under the root-owned native recipe.
