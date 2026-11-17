# ADR-089: Opaque entity identity with evidence-based linking

**Status:** Accepted
**Date:** 2026-11-01
**Decider:** Repository owner (decision rounds 1-8, 2026-11-01)
**Register:** D-113

## Context

Canonical entity nodes are keyed by name (`ent:NS:alex`), so two different people with the
same name merge on asserted edges (DS-10). Mention surface nodes reuse the `ent:` prefix
(RM-127), so any scan keyed on the prefix can misread them as entities.

## Decision

- Canonical entities get opaque ids `ent:NS:<uuid7>` with a maintained name/alias index
  carrying type and status (`confirmed`, `provisional`, `contested`, `pending_merge`).
- Surface nodes move to `surface:NS:LABEL:SURFACE`. Mention occurrences keep `mention:`.
- **Auto-link rule.** A new mention links to an existing entity automatically only when,
  in the same namespace, exactly one entity matches by exact name or alias with a compatible
  type (`basis=unique_name`). With two or more candidates, or a type clash, the mention
  starts or joins a provisional entity, with the candidates recorded. Retrieval similarity
  only proposes (D-100).
- Merges need cited evidence and are undone on revocation or erasure of that evidence
  (RM-55). Grantee-scoped merges stay invisible to the grantor (F13).
- Fresh schema, no alias for the old name-keyed ids.

## Consequences

Same-name people stay distinct unless evidence joins them. Entity seeding and lookup go
through the name index (RM-110 cache) instead of parsing node ids.

## Amendment 2026-11-01 (direction review)

- The entity id is minted once, inside the committed effect payload, and recorded in the
  event log. Projectors and replay never mint ids. A replay-equality test rebuilds the
  graph and the index and compares entity ids.
- A `unique_name` link has status `provisional` until cited identity evidence (an alias,
  coreference or an explicit merge) confirms it. This partially supersedes ADR-078 E1 and
  contract C03 for exact-name links within one namespace.
- Uniqueness is checked against the complete name index at the source's known sequence.
  A capped, truncated or deferred lookup never auto-links.
- The name index is a rebuildable projection in `storage.records`, built from entity,
  alias, link and merge events. It extends the RM-110 entity cache and is never a second
  source of truth.
- A compatible type means the same entity type, or either side untyped. Anything else is a
  clash, which gives a new provisional entity.
- Auto-link never crosses namespaces. Grantee merges (RM-55, F13) keep their visibility
  rules.

## Amendment 2026-11-17 (existing subject pin tags)

An eligible subject may carry exactly one `entity_ref:new` or
`entity_ref:ent:<same-namespace>:<opaque-id>` tag. `new` mints one identity in the
accepted WRITE payload; an existing id binds only when its index row has current,
visible, live backing and its type is compatible with the incoming subject.
An explicit request with an empty, malformed, foreign, missing, hidden, erased,
or conflicting target fails the write. A pin without an eligible subject fails.
An already linked record keeps its subject on rewrite; a conflicting pin does
not reassign it. Retries and replay use committed links rather than minting ids.
The `ent_` resolver handle and `surface:`/`mention:` ids are not graph pins.
This amendment describes the existing write tag, not a separate pin verb.

The chosen target backing record is checked again in the native accepted-WRITE
transaction. It is an acceptance witness only. After acceptance, the pinning
record independently contributes the same opaque identity. Erasing or hiding
the old witness later does not remove that contribution; erasing or withdrawing
the pinning record does. Internal archival and metadata rewrites preserve the
committed subject binding without repeating the historical witness check.
The accepted WRITE also checks every secondary entity link against the complete
current ADR-089 name/type decision in the same native transaction. A fresh
secondary link must carry the selector's exact basis, provisional status,
representative, and sorted candidates; a minting branch may use only its
prepared absent ID. A prior committed same-record secondary link instead keeps
its exact historical ID and decision metadata through a lawful rewrite, even
if today's name groups have changed. A changed fresh decision refuses the
native append and permits bounded re-preparation outside the transaction with
the same subject ID, intake identity, and chosen witness. Persistent movement
leaves an episodic intent resumable. The pin tag still applies only to its
subject. Mongo pin admission writes the existing
entity-index state guard in its accepted-WRITE transaction before witness reads,
so concurrent projection or purge changes conflict with a stale decision.
The native seal also refuses cue/shared bookkeeping records and nonpositive
trust as sources of fresh pinned entity effects. Configurable name filters
(blocklist, allowed names, and turn mentions) remain Engine policy: native
storage has no policy authority and does not certify that exact configured
name set for a direct raw caller. A canonical entity role binding supplies a
name only when `role_name` is a nonblank string and its entity `value` is a
nonblank string; ordinary and native parsers use the same source-shape rule.
Fresh pin requests cannot use the historical replay door: transfer reads exact
canonical source events, while current WRITE append doors require a native
accepted pin seal. Lawfully redacted history retains its original event
fingerprint and projects no positive link. Ephemeral mode folds records and
entity links in one transaction, retains only current state, and cannot rebuild
or silently switch a nonempty database to a retained event-log mode.
