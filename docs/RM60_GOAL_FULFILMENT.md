# RM60 explicit goal fulfilment

The embedding application can attest that a cited source span says an occurred
event fulfils a specific goal. `memspine.memory.goals.record_fulfilment` accepts
typed, current references to the goal, event and relationship source. It writes
one ordinary `prospective` relationship record. It never edits the goal or event.
The relationship is an explicit host claim; Memspine validates source identity,
registry types and current eligibility, but cannot decide whether arbitrary
natural-language testimony is true.

The older `prospective_report` remains a lexical advisory for legacy tagged
records. Canonical envelope records are excluded from that conversion because
the pure report has no current source or governance context for *any* envelope,
including claim kinds outside goals and events. Legacy records remain in the
advisory pool when mixed with canonical records. Its legacy `done` count is
never used by `goal_state` or goal watches.

## Host API

1. Resolve `claim_reference(engine, record_id, namespace=...)` for the goal and
   event, and `source_reference(...)` for each raw source that states their
   relationship. A source reference pins record version, current source binding
   hash and canonical envelope hash (if any).
2. Construct one or more `RelationshipCitation(source=..., start=..., end=...)`
   with segment zero and nonempty character spans in the raw source content.
3. Call `record_fulfilment(engine, namespace=..., goal=..., event=...,
   relationship_support=[...], actor="host:principal")`. The actor must identify
   a trusted host principal. Do not call this API automatically from extraction.
4. Read `goal_state(engine, goal_record_id, namespace=...)`. `achieved` is true
   only while at least one explicit proof and every dependency are current and
   eligible. Its derived `LifecycleState` is `closed`/`done` only in that case.

`Engine.watch(content, ..., goal=goal_ref)` subscribes to that pinned goal
claim. Exactly one of `goal`, `due_at` or `entity` may be supplied. A goal watch
fires when a valid relation becomes known after subscription. Polling is read
only; `acknowledge_watch` archives a fired watch idempotently.
Each poll also checks the watch record's own current consent, viewer visibility,
erasure state and live status. A withdrawn watch cannot fire even when its goal
and relation remain eligible.

## Identity and replay

The relation record ID is `gf_` plus the SHA256 request digest. The request
digest covers the namespace, exact goal and event snapshots, sorted relationship
citations, complete dependency closure and actor. The relation envelope and
typed proof each have their own SHA256 integrity binding. The ordinary WRITE
gives the relation its own source sequence and acceptance time. A repeat of the
same request returns the existing valid record without another WRITE; an
archived, corrupt or erased deterministic ID is never resurrected.
This serializes retries through the Engine's namespace lock. Independent Engine
instances have separate locks; the deterministic ID keeps the read model at
one relation identity, but this API does not promise exactly one append across
concurrent processes.

Full mode replays the ordinary WRITE and acknowledgement delta. Rolling and
ephemeral modes read retained projected records; they never infer an absent
proof from an old event or keyword overlap. Every goal read and poll checks the
current records projector offset against the committed event head. A lagged
projection fails closed for achievement and does not fire goal watches.

The proof stores only IDs, digests and span offsets. All source and endpoint IDs
are also ordinary `source.parents`, so existing erasure closure can remove the
relation. Revoking or erasing a necessary source withdraws the achieved view;
it does not transition a stored terminal goal back to open. Multiple valid
relations yield one achieved view and one notification per watch poll.
Goal state revalidates the goal's complete source closure even when no relation
exists. Goal and event assertion-key relations must agree with their registry
predicates, and every endpoint or role-binding support/binding span and retained
quote must agree exactly with the pinned current source content. These checks
also run when reading a previously stored proof and after replay.
