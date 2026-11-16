"""Read-only display orientations of admitted canonical graph claims (RM-46).

The graph leg owns admission and ranking. This module runs after the final read
context is trimmed, while the public read still holds its graph-generation pin.
It never writes an edge or changes a hit, score, or evidence count.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from memspine.config.constants import EDGE_LINEAGE_MAX_DEPTH
from memspine.memories.associative.entities import canonical_entity
from memspine.memories.associative.entity_index import record_entity_ids
from memspine.memories.associative.store import match_key
from memspine.schemas.durable.identity import AssertionKey, occurrence_id
from memspine.schemas.durable.identity import _digest as identity_digest
from memspine.schemas.durable.semantic import SemanticEnvelope
from memspine.scope import Scope
from memspine.semantics.lifecycle import LIFECYCLE_STATUSES
from memspine.semantics.modes import PARTICIPATION_MODES, TRANSPORT_MODES
from memspine.semantics.registry import load_builtin_packs, load_builtin_registry
from memspine.services.graph.base import GraphEdge
from memspine.services.graph.qualifiers import (
    AssertionModality,
    ClaimState,
    EdgeQualifiers,
    ErasureState,
    Polarity,
    QualifierFilter,
    TimePrecision,
    edge_qualifiers,
)
from memspine.store.envelope import to_envelope
from memspine.store.keys import edge_key
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.trust.restatement import valid_proof
from memspine.trust.visibility import visible_to


@dataclass(frozen=True, slots=True)
class GraphReadView:
    """One orientation of one persisted projection; ``asserted=False`` is display only."""

    claim_id: str
    record_id: str
    edge_key: str
    assertion_id: str
    occurrence_id: str
    namespace: str
    original_subject: str
    original_predicate: str
    original_object: str
    subject: str
    label: str
    object: str
    focus: str
    direction: str
    asserted: bool
    subject_entity_type: str
    object_entity_type: str
    registry_digest: str
    predicate_version: int
    evidence_ids: tuple[str, ...]
    qualifiers: EdgeQualifiers
    role_bindings: tuple[Any, ...]


def _tag(record: MemoryRecord, prefix: str) -> str | None:
    return next((tag[len(prefix) :] for tag in record.tags if tag.startswith(prefix)), None)


def _expected_modality(
    record: MemoryRecord, claim: SemanticEnvelope
) -> tuple[AssertionModality | None, Polarity]:
    modality = claim.assessment.modality
    negated = claim.assessment.negated
    if modality == "asserted" and not negated:
        tags = set(record.tags)
        if "retract" in tags:
            modality = "negated"
        elif tags & {"tentative", "hypothetical", "planned", "reported", "question"}:
            modality = next(
                (
                    item
                    for item in ("hypothetical", "planned", "reported", "question")
                    if item in tags
                ),
                "hypothetical",
            )
        elif record.provenance_class == "assistant_proposed":
            modality = "reported"
    mapping = {
        "asserted": AssertionModality.ASSERTED,
        "negated": AssertionModality.ASSERTED,
        "hypothetical": AssertionModality.HYPOTHETICAL,
        "planned": AssertionModality.INTENDED,
        "reported": AssertionModality.REPORTED,
        "question": AssertionModality.QUESTIONED,
    }
    return mapping.get(
        modality
    ), Polarity.NEGATIVE if modality == "negated" or negated else Polarity.POSITIVE


def _expected_time(
    record: MemoryRecord,
) -> tuple[datetime | None, datetime | None, bool | None, TimePrecision | None]:
    time = to_envelope(record).time
    event = time.event
    start = event.start.at if event is not None and event.start is not None else None
    end = event.end.at if event is not None and event.end is not None else None
    valid_from = start or time.source_time or time.recorded_at
    valid_to = end
    if valid_from is not None and valid_to is not None and valid_to <= valid_from:
        valid_to = None
    precision = time.event_precision
    return (
        valid_from,
        valid_to,
        True if valid_from is not None and valid_to is None else None,
        (
            TimePrecision(precision)
            if isinstance(precision, str) and precision in {item.value for item in TimePrecision}
            else None
        ),
    )


async def _live_roots(
    eng: Any, namespace: str, evidence_ids: Sequence[str]
) -> dict[str, list[str]] | None:
    """Recheck the compiler's bounded source-parent lineage against current live rows."""
    cache: dict[str, frozenset[str] | None] = {}

    async def roots_of(record_id: str, depth: int, path: frozenset[str]) -> frozenset[str] | None:
        if record_id in path or depth > EDGE_LINEAGE_MAX_DEPTH:
            return None
        if record_id in cache:
            return cache[record_id]
        record = await eng._storage.get_record(record_id)
        if (
            record is None
            or record.namespace != namespace
            or record.status is not RecordStatus.ACTIVATED
            or record.quarantined
            or not eng._consent_ok(record)
            or await eng._live_view(record) is None
        ):
            cache[record_id] = None
            return None
        if not record.source.parents:
            found = frozenset({record_id})
        else:
            acc: set[str] = set()
            found = frozenset()
            for parent in dict.fromkeys(record.source.parents):
                sub = await roots_of(parent, depth + 1, path | {record_id})
                if sub is None:
                    found = None
                    break
                acc.update(sub)
            if found is not None:
                found = frozenset(acc)
        cache[record_id] = found
        return found

    roots: dict[str, list[str]] = {}
    for item in evidence_ids:
        found = await roots_of(item, 0, frozenset())
        if found is None:
            return None
        roots[item] = sorted(found)
    return roots


async def materialize_graph_views(
    eng: Any,
    namespace: str,
    focus: str,
    hit_edges: Sequence[GraphEdge],
    context_records: Sequence[MemoryRecord],
    qualifier_filter: QualifierFilter | None,
    viewer: str | None,
) -> tuple[GraphReadView, ...]:
    """Render only current, typed, supported projections reached by the graph leg."""
    if not hit_edges or not focus or eng._graph is None or eng._associative is None:
        return ()
    index = await eng._associative.entity_lookup(namespace)
    focus_nodes = set(await index.get(match_key(focus)))
    if not focus_nodes:
        return ()
    current = {
        (
            stored_edge.src,
            stored_edge.dst,
            stored_edge.rel_type,
            stored_edge.properties.get("edge_key"),
        ): stored_edge
        for stored_edge in await eng._graph.frontier_edges(
            list({hit.src for hit in hit_edges}), namespace=namespace
        )
        if stored_edge.weight > 0
    }
    retained = {record.record_id for record in context_records}
    registry = load_builtin_registry()
    pack_versions = {pack.pack_id: str(pack.pack_version) for pack in load_builtin_packs()}
    records = await eng._storage.get_records(
        list({str(candidate.properties.get("record_id") or "") for candidate in hit_edges})
    )
    evidence_ids: set[str] = set()
    for candidate in hit_edges:
        raw_evidence = candidate.properties.get("evidence_ids")
        if isinstance(raw_evidence, list | tuple):
            evidence_ids.update(item for item in raw_evidence if isinstance(item, str))
        raw_erased = candidate.properties.get("evidence_erased")
        if isinstance(raw_erased, list | tuple):
            evidence_ids.update(item for item in raw_erased if isinstance(item, str))
    evidence = await eng._storage.get_records(list(evidence_ids))
    links = await record_entity_ids(eng._storage, namespace, list(records))
    views: list[GraphReadView] = []
    seen: set[tuple[str, str, str]] = set()
    for hit in hit_edges:
        key = (hit.src, hit.dst, hit.rel_type, hit.properties.get("edge_key"))
        edge = current.get(key)
        if edge is None or edge.properties != hit.properties:
            continue  # changed generation, stale version or retraction
        props = edge.properties
        rid = props.get("record_id")
        if (
            props.get("compiled") != "edge_compiler"
            or props.get("edge_kind") != "projection"
            or not isinstance(rid, str)
            or rid not in records
            or props.get("tentative")
            or props.get("closed")
        ):
            continue
        record = records[rid]
        if (
            record.namespace != namespace
            or record.memory_type != "semantic"
            or record.status is not RecordStatus.ACTIVATED
            or record.quarantined
            or not eng._consent_ok(record)
            or await eng._live_view(record) is None
            or (viewer is not None and not visible_to(record, viewer))
        ):
            continue
        # A multi-parent derivation is conjunctive unless the deposit carries
        # the system-validated independent-restatement proof. A partial evidence
        # erasure cannot turn its remaining premise into independent support.
        if props.get("evidence_erased") and not valid_proof(record):
            continue
        q = edge_qualifiers(props)  # strict raw parse: malformed/missing stays unknown
        raw_ids = props.get("evidence_ids")
        if (
            q is None
            or q.scope != namespace
            or q.erasure_state is not ErasureState.ACTIVE
            or q.claim_state not in (ClaimState.CURRENT, ClaimState.CONTESTED)
            or q.binding_status != "bound"
            or q.claim_id != rid
            or not isinstance(raw_ids, list)
            or not raw_ids
            or not all(isinstance(item, str) and item for item in raw_ids)
            or len(set(raw_ids)) != len(raw_ids)
            or q.evidence_ids != tuple(raw_ids)
            or not set(raw_ids) <= retained
            or q.occurrence_id != props.get("occurrence_id")
            or q.polarity is None
            or q.assertion_modality is None
            or q.event_role is not None
            or q.known_at != record.recorded_at
            or q.trust != record.trust
            or (q.provenance.source_id if q.provenance is not None else None)
            != record.source.message_id
        ):
            continue
        support_visible = True
        for item in raw_ids:
            source = evidence.get(item)
            if (
                source is None
                or source.namespace != namespace
                or source.status is not RecordStatus.ACTIVATED
                or source.quarantined
                or not eng._consent_ok(source)
                or await eng._live_view(source) is None
                or (viewer is not None and not visible_to(source, viewer))
            ):
                support_visible = False
                break
        if not support_visible:
            continue
        raw_claim = record.fingerprint.envelope
        if not isinstance(raw_claim, dict):
            continue
        try:
            claim = SemanticEnvelope.model_validate(raw_claim)
        except ValueError:
            continue
        typing = claim.registry
        cited_versions = {
            item.turn.source_id: item.turn.source_version
            for item in claim.evidence
            if item.turn is not None
        }
        if (
            typing is None
            or typing.registry_digest != registry.digest
            or claim.record_id not in (None, rid)
            or claim.status not in ("active", "contested")
            or claim.subject is None
            or claim.object is None
            or typing.object_kind != "entity"
            or typing.object_entity_type is None
            or claim.assertion_key.rel != typing.predicate
            or edge.rel_type not in (typing.predicate, f"fact:{typing.predicate}")
            or any(
                item not in cited_versions or evidence[item].version != cited_versions[item]
                for item in raw_ids
            )
        ):
            continue
        spec = registry.predicates.get(typing.predicate)
        pack = registry.owner("predicate", typing.predicate)
        if (
            spec is None
            or spec.version != typing.predicate_version
            or typing.subject_type not in spec.subject_types
            or typing.object_entity_type not in spec.object_entity_types
            or typing.object_kind not in spec.value_kinds
            or typing.cardinality != spec.cardinality
            or pack is None
            or q.vocabulary_pack != pack
            or q.vocabulary_version != pack_versions.get(pack)
        ):
            continue
        # The canonical claim's explicit types are the source of display typing.
        # New RM-51 edge columns, when present, must agree; their absence does not
        # turn the predicate's broad allowed-type set into an endpoint type.
        if (getattr(q, "subject_entity_type", None) not in (None, typing.subject_type)) or (
            getattr(q, "object_entity_type", None) not in (None, typing.object_entity_type)
        ):
            continue
        nodes = links.get(rid, {})
        subject = claim.subject.surface
        object_ = claim.object.surface
        if (
            nodes.get(canonical_entity(subject)) != edge.src
            or nodes.get(canonical_entity(object_)) != edge.dst
        ):
            continue
        # The compiler's source set includes its generated envelope citations
        # and the current record parents. A projection cannot silently omit a
        # conjunctive premise by changing both copies of its evidence list.
        generated = to_envelope(record)
        required = set(record.source.parents)
        required.update(item.turn.source_id for item in generated.evidence if item.turn is not None)
        erased = props.get("evidence_erased")
        if erased and (
            not isinstance(erased, list)
            or not all(isinstance(item, str) and item for item in erased)
            or not valid_proof(record)
            or q.claim_state is not ClaimState.CONTESTED
            or not props.get("contested")
            or any(
                (source := evidence.get(item)) is not None
                and source.status is RecordStatus.ACTIVATED
                for item in erased
            )
        ):
            continue
        if set(raw_ids) != required - set(erased or ()):
            continue
        roots = props.get("evidence_roots")
        live_roots = await _live_roots(eng, namespace, raw_ids)
        if live_roots is None:
            if roots or q.independent_support_count is not None:
                continue
            counted = None
            single_root = None
        else:
            if roots != live_roots:
                continue
            distinct = {root for item in raw_ids for root in live_roots[item]}
            counted = len(distinct)
            single_root = next(iter(distinct)) if counted == 1 else None
        if (
            q.independent_support_count != counted
            or (q.provenance.lineage_root if q.provenance else None) != single_root
        ):
            continue
        # Qualifiers are graph properties, not an independent truth source. Recompute
        # every field that can admit a filtered sidecar from the stored claim/record.
        modality, polarity = _expected_modality(record, claim)
        valid_from, valid_to, open_ended, precision = _expected_time(record)
        source_at = generated.time.source_time
        event = generated.time.event
        status = _tag(record, "lifecycle:")
        lifecycle: tuple[str | None, str | None]
        outcome = claim.outcome
        if outcome != "none":
            lifecycle = ("closed", outcome) if status in (None, "closed") else (None, None)
        elif status in LIFECYCLE_STATUSES and _tag(record, "outcome:") is None:
            lifecycle = (status, None)
        else:
            lifecycle = (None, None)
        expected_claim_qualifiers: dict[str, str] = {}
        for name, value in claim.qualifiers.items():
            definition = registry.properties.get(name)
            if (
                definition is None
                or definition.category != "qualifier"
                or typing.predicate not in definition.predicates
                or value.kind not in definition.value_kinds
                or (
                    definition.allowed_values
                    and value.kind == "text"
                    and value.text not in definition.allowed_values
                )
            ):
                continue
            expected_claim_qualifiers[name] = (
                str(value.amount)
                if value.kind == "number"
                else "true"
                if value.flag
                else "false"
                if value.kind == "boolean"
                else str(value.text)
            )
        for name in ("participation_mode", "transport_mode"):
            raw = _tag(record, f"{name}:")
            definition = registry.properties.get(name)
            if (
                raw is not None
                and name not in expected_claim_qualifiers
                and definition is not None
                and definition.category == "qualifier"
                and typing.predicate in definition.predicates
                and "text" in definition.value_kinds
                and (not definition.allowed_values or raw in definition.allowed_values)
            ):
                expected_claim_qualifiers[name] = raw
        origin = (
            "reflection"
            if record.source.channel == "reflection"
            else "agent_observation"
            if record.source.channel == "observation"
            else "tool_output"
            if record.source.channel == "agent_tool"
            else "raw_message"
            if record.source.channel == "message"
            and record.provenance_class in {"user_stated", "assistant_proposed", "user_confirmed"}
            else "document"
            if record.provenance_class == "document"
            else None
        )
        expected_state = (
            ClaimState.CONTESTED if erased or claim.status == "contested" else ClaimState.CURRENT
        )
        if (
            q.valid_from != valid_from
            or q.valid_to != valid_to
            or q.valid_open_ended != open_ended
            or q.valid_precision != precision
            or q.valid_approximate is not None
            or props.get("valid_from") != (valid_from.isoformat() if valid_from else None)
            or props.get("valid_to") != (valid_to.isoformat() if valid_to else None)
            or props.get("source_at") != (source_at.isoformat() if source_at else None)
            or props.get("event_precision") != generated.time.event_precision
            or props.get("event_basis")
            != (event.start.basis if event is not None and event.start is not None else None)
            or q.assertion_modality != modality
            or q.polarity != polarity
            or props.get("negated") != (polarity is Polarity.NEGATIVE)
            or props.get("status") != claim.status
            or props.get("contested") != (expected_state is ClaimState.CONTESTED)
            or q.claim_state != expected_state
            or props.get("trust") != record.trust
            or q.lifecycle_status != lifecycle[0]
            or q.lifecycle_outcome != lifecycle[1]
            or q.statement_kind != (claim.statement_kind or spec.statement_kind)
            or q.claim_qualifiers != (expected_claim_qualifiers or None)
            or q.participation_mode
            != (
                expected_claim_qualifiers.get("participation_mode")
                if expected_claim_qualifiers.get("participation_mode") in PARTICIPATION_MODES
                else None
            )
            or q.transport_mode
            != (
                expected_claim_qualifiers.get("transport_mode")
                if expected_claim_qualifiers.get("transport_mode") in TRANSPORT_MODES
                else None
            )
            or (q.provenance.origin_type if q.provenance else None) != origin
            or (q.provenance.principal if q.provenance else None) is not None
            or (q.provenance.source_span if q.provenance else None) is not None
            or q.supersedes is not None
            or q.subject_binding is not None
            or q.perspective is not None
            or q.grants is not None
            or q.context_location is not None
            or q.applicability_condition is not None
            or q.extraction_confidence is not None
            or q.extraction_method is not None
            or q.extraction_model is not None
            or q.extraction_version is not None
            or q.recurrence_series_id is not None
            or q.completeness is not None
        ):
            continue
        # Optional topic and sensitivity detectors can be model supplied. Their
        # graph copy has no independent canonical receipt here, so expose unknown
        # rather than letting it satisfy a read-side filter.
        q = q.model_copy(
            update={
                "topical_domain": None,
                "topical_domain_source": None,
                "sensitivity": None,
                "sensitivity_checked": None,
                "sensitivity_labeller": None,
                "sensitivity_labeller_version": None,
                "sensitivity_confidence": None,
            }
        )
        if qualifier_filter is not None and (
            qualifier_filter.exclude_topical_domains is not None
            or qualifier_filter.exclude_sensitivities is not None
        ):
            continue  # an unverified detector result cannot prove an exclusion
        if qualifier_filter is not None and not qualifier_filter.matches(q):
            continue
        # Reconstruct only the compiler's identity inputs from structured
        # record fields. Keep read below derive's import boundary.
        rel = next((tag[4:] for tag in record.tags if tag.startswith("rel:")), None)
        kind = next((tag[5:] for tag in record.tags if tag.startswith("kind:")), None)
        dst = next((tag[4:] for tag in record.tags if tag.startswith("dst:")), None)
        assertion_key = AssertionKey(
            src=generated.assertion_key.src,
            rel=rel or generated.assertion_key.rel,
            dst=canonical_entity(dst) if dst else "",
            kind=kind or generated.assertion_key.kind,
        )
        cited = list(record.source.parents) or [record.record_id]
        occurrence = occurrence_id(
            record.source.message_id or record.record_id, cited, assertion_key
        )
        scope = Scope.from_namespace(record.namespace).to_owner_scope()
        expected_edge_key = edge_key(
            "projection",
            assertion_key.rel,
            edge.src,
            edge.dst,
            occurrence,
            scope.tenant,
            scope.owner,
        )
        expected_assertion = identity_digest(
            "an", [scope.tenant, scope.owner, assertion_key.digest(), occurrence]
        )
        if (
            assertion_key.rel != typing.predicate
            or props.get("edge_key") != expected_edge_key
            or props.get("assertion_id") != expected_assertion
            or props.get("occurrence_id") != occurrence
        ):
            continue
        reverse = edge.dst in focus_nodes and edge.src not in focus_nodes
        forward = edge.src in focus_nodes
        if not forward and not reverse:
            continue
        if reverse and not (spec.symmetric or spec.inverse_view):
            continue
        orientation = "reverse" if reverse else "forward"
        identity = (rid, str(props.get("edge_key")), orientation)
        if identity in seen:
            continue
        seen.add(identity)
        views.append(
            GraphReadView(
                claim_id=rid,
                record_id=rid,
                edge_key=str(props["edge_key"]),
                assertion_id=str(props["assertion_id"]),
                occurrence_id=str(props["occurrence_id"]),
                namespace=namespace,
                original_subject=subject,
                original_predicate=typing.predicate,
                original_object=object_,
                subject=object_ if reverse else subject,
                label=(spec.inverse_view or typing.predicate) if reverse else typing.predicate,
                object=subject if reverse else object_,
                focus=focus,
                direction=orientation,
                asserted=not reverse,
                subject_entity_type=(typing.object_entity_type if reverse else typing.subject_type),
                object_entity_type=(typing.subject_type if reverse else typing.object_entity_type),
                registry_digest=typing.registry_digest,
                predicate_version=typing.predicate_version,
                evidence_ids=tuple(raw_ids),
                qualifiers=q,
                role_bindings=tuple(claim.role_bindings),
            )
        )
    return tuple(sorted(views, key=lambda view: (view.claim_id, view.edge_key, view.direction)))
