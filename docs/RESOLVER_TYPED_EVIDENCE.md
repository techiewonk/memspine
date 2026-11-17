# Typed resolver evidence

The resolver reads entity types only from accepted canonical envelope registry
fields. `subject_type` applies to the subject; `object_entity_type` applies to
an object whose `object_kind` is `entity`. Concepts, documents, software, and
named events can therefore carry types on either side of a claim. Text,
number, and temporal objects receive no entity type. An untyped name stays
unknown; spelling, tags, roles, and an event-log identifier do not supply a
default type.

Each name and type contribution cites the exact raw records and versions in
the canonical claim. A typed source can promote an existing untyped index
node. If that source is erased or changed, its type support is withdrawn while
an independently supported name or typed restatement remains. The resolver's
`ent_<digest>` identity and the associative index's `ent:<namespace>:<uuid>`
identity remain separate systems.

Resolver preparation does not append markers or warm the registry. With the
outbox enabled, the accepted facts effect stores a quote-free manifest of
deposited claim IDs, versions, envelope digests, and raw source snapshots.
After the effect becomes COMPLETE, projection reads that persisted receipt;
recovery runs before its checkpoint and does not need to run the extractor
again. In inline mode, the accepted canonical WRITE carries its own distinct
quote-free intent. Startup awaits recovery of those persisted inline intents
before serving, even if the current resolver flag or outbox mode has changed.
Projection failure leaves pending work for retry.

The native projection append checks the current canonical claim, envelope,
raw records, source versions and hashes, visibility, quarantine, erasure
fences, and the applicable authorization receipt in one provider transaction.
It refuses a committed source change that has not reached the records
projection cursor. A stable effect, claim, and mention selector key returns
the original marker on retry; changed input under that key is rejected.
Rolling mode retains these receipt-bearing markers while normal erasure still
scrubs their name and type text. Ephemeral mode keeps resolver support in
process memory and does not claim a durable marker history.

`QualifierFilter.subject_entity_types` and `object_entity_types` constrain
the graph contribution of public search. Unknown or old edges lacking the
explicit qualifier do not satisfy a requested type. Other hybrid search legs
can still return records outside that graph filter. RM46 inverse views read
the same type qualifiers and source-bound admission state.
