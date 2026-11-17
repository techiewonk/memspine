# RM-59 canonical directive isolation

An asserted `SemanticEnvelope` can describe a directive. The fact gate now
classifies a stored envelope against the active built-in semantic registry before
using it for standing answers, profiles, histories, reconciliation, integration,
patterns, or mined fact substitution. A valid `statement_kind=directive` remains
available to typed graph edges, but does not become a user fact. A stale digest,
predicate version, predicate/kind disagreement, missing required role or
qualifier, withdrawn definition, foreign scope, or unsupported role is invalid
typed content and cannot fall back to an untyped fact.

Ordinary retrieval can still return a valid directive in asserted or reported
modality. Composition labels it as procedural, preserves its modality and
includes its typed polarity, qualifiers and role values, and wraps
the entire item as untrusted advisory evidence. Its original text remains
visible. The read checks that each cited parent still exists in the same
namespace at the cited version, remains active and unquarantined, and passes
current consent. Exact quoted spans must still match the source. The optional
current-state presentation never labels a directive as a `CURRENT` fact.
An occurrence whose canonical envelope status is `hidden` is suppressed from
retrieval and derived fact/edge views for every modality and statement kind;
its independently eligible raw parent turn is unaffected.
The graph facts, timeline, current-state history, cards, profile slots,
profile cards and novelty headers use the same factual classification.
Erasure, revocation and changed source versions therefore remove a typed
claim from these presentations. The source turn itself can remain attributed
raw evidence, and a separate factual claim from that turn remains eligible.

For registry property predicates, `PredicateTyping.property_context` now
persists the exact context map that the canonical fact door validated. It is
independent of `cardinality_scope`. The reader repeats the active registry's
full compatibility check using this map, including numeric, unit, currency
and required-context rules. A legacy claim without required property context
cannot be presented as an asserted fact; its raw source remains retrievable.
The classifier exposes `missing_required_property_context:<keys>` as a
diagnostic for that case.
No context is inferred or backfilled into old claims. Absent context is omitted
from every envelope dump, including `exclude_none=False`, preserving old
canonical bytes and restatement claim digests. Present context participates
in those digests.

The registry declares `instructed` as a directive. It declares `prefers` and
`restricted_by` as assertions, so ordinary personal preferences and factual
constraints retain their fact behavior. Its generic preference/restriction
schemas do not express whether an assertion applies to an agent's conduct.
Assistant-directed applicability must be supplied through an explicit
procedural ingestion path; this change does not infer it from wording, a named
assistant, or a dataset-specific phrase. The rules producer currently has no
extraction rule for `instructed`, so this change does not claim automatic
directive extraction.
