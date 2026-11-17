"""Explicit, source-pinned goal fulfilment relationships (RM60).

The trusted host attests the meaning of relationship citations. This module
checks their identity, current visibility and canonical endpoint types; it does
not classify natural language or treat lexical overlap as achievement.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from memspine.exceptions import ConflictError
from memspine.schemas.durable.assessment import Assessment, Support
from memspine.schemas.durable.common import Provenance
from memspine.schemas.durable.evidence import Evidence, Span, TurnRef
from memspine.schemas.durable.identity import AssertionKey, occurrence_id, write_id
from memspine.schemas.durable.semantic import SemanticEnvelope
from memspine.schemas.durable.temporal import TimeAxes
from memspine.semantics.lifecycle import LifecycleState
from memspine.semantics.registry import QualifierValue, RoleBindingCheck, load_builtin_registry
from memspine.store.events import canonical_payload
from memspine.store.goal_contracts import (
    ClaimEndpointRef,
    GoalFulfilmentProof,
    RelationshipCitation,
    SourceSnapshotRef,
)
from memspine.store.records import MemoryRecord, RecordFingerprint, RecordStatus, SourceInfo
from memspine.store.scope import validate_namespace
from memspine.store.source_binding import source_binding
from memspine.trust.pipeline.erasure_state import visible_id
from memspine.trust.privacy import current_principal
from memspine.trust.visibility import visible_to

_MISSING = "missing or ineligible goal fulfilment source"
_CONTENT = "Explicit goal fulfilment"


class GoalStateView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    goal_record_id: str
    goal_occurrence_id: str
    achieved: bool
    lifecycle: LifecycleState | None
    fulfilment_record_ids: tuple[str, ...]
    event_record_ids: tuple[str, ...]
    relation_known_at: datetime | None
    reason: Literal["not_achieved", "explicit_fulfilment"]


def _sha(payload: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_payload(payload)).hexdigest()


def _envelope(record: MemoryRecord) -> SemanticEnvelope | None:
    raw = record.fingerprint.envelope
    if not isinstance(raw, dict):
        return None
    try:
        return SemanticEnvelope.model_validate(raw)
    except ValueError:
        return None


def _snapshot(record: MemoryRecord) -> SourceSnapshotRef:
    envelope = _envelope(record)
    return SourceSnapshotRef(
        namespace=record.namespace,
        record_id=record.record_id,
        version=record.version,
        source_binding_hash=source_binding(record).binding_hash,
        envelope_sha256=_sha(envelope.model_dump(mode="json")) if envelope else None,
    )


def _endpoint(record: MemoryRecord) -> ClaimEndpointRef:
    env = _envelope(record)
    if env is None:
        raise ConflictError(_MISSING)
    return ClaimEndpointRef(
        **_snapshot(record).model_dump(mode="python"),
        occurrence_id=env.occurrence_id,
        assertion_key_digest=env.assertion_key.digest(),
    )


async def _fresh(eng: Any, storage: Any) -> bool:
    """Fail closed when another Engine committed a change not yet projected."""
    offset = await storage.get_offset("records")
    head = await storage.event_head_seq()
    return isinstance(offset, int) and isinstance(head, int) and offset >= head


async def _eligible(eng: Any, storage: Any, record_id: str, ns: str) -> MemoryRecord:
    record = await storage.get_record(record_id)
    if (
        not isinstance(record, MemoryRecord)
        or record.namespace != ns
        or record.status is not RecordStatus.ACTIVATED
    ):
        raise ConflictError(_MISSING)
    if record.quarantined or record.instruction_flag or not visible_id(eng, record_id):
        raise ConflictError(_MISSING)
    if record.valid_to is not None and record.valid_to <= datetime.now(UTC):
        raise ConflictError(_MISSING)
    if not eng._consent_ok(record) or await eng._live_view(record) is None:
        raise ConflictError(_MISSING)
    if eng._config().isolation.viewer_required:
        viewer = current_principal()
        if viewer is None or not visible_to(record, viewer):
            raise ConflictError(_MISSING)
    return record


async def _pinned(eng: Any, storage: Any, ref: SourceSnapshotRef, ns: str) -> MemoryRecord:
    if ref.namespace != ns:
        raise ConflictError(_MISSING)
    record = await _eligible(eng, storage, ref.record_id, ns)
    if _snapshot(record) != SourceSnapshotRef(
        **ref.model_dump(mode="python", include=set(SourceSnapshotRef.model_fields))
    ):
        raise ConflictError(_MISSING)
    return record


def _claim_valid(record: MemoryRecord, env: SemanticEnvelope, ns: str) -> None:
    if env.scope.owner != ns:
        raise ConflictError(_MISSING)
    if env.record_id not in (None, record.record_id):
        raise ConflictError(_MISSING)
    if env.status != "active" or env.assessment.binding != "bound":
        raise ConflictError(_MISSING)
    if env.assessment.time_precision != env.time.event_precision:
        raise ConflictError(_MISSING)


def _registry_valid(env: SemanticEnvelope) -> Any:
    typing = env.registry
    registry = load_builtin_registry()
    if typing is None or typing.registry_digest != registry.digest:
        raise ConflictError(_MISSING)
    spec = registry.predicates.get(typing.predicate)
    if (
        spec is None
        or typing.predicate_version != spec.version
        or env.attribute != typing.predicate
        or env.assertion_key.rel != typing.predicate
    ):
        raise ConflictError(_MISSING)
    if env.statement_kind != spec.statement_kind:
        raise ConflictError(_MISSING)
    if any(
        (registered := registry.roles.get(binding.role_name)) is None
        or binding.role_version != registered.version
        for binding in env.role_bindings
    ):
        raise ConflictError(_MISSING)
    try:
        registry.validate_compatibility(
            typing.predicate,
            subject_type=typing.subject_type,
            value_kind=typing.object_kind,
            object_entity_type=typing.object_entity_type,
            attribute_key=typing.attribute_key,
            unit=typing.unit,
            currency=typing.currency,
            amount=typing.amount,
            role_names=[b.role_name for b in env.role_bindings],
            context=getattr(typing, "property_context", None),
            qualifiers={
                key: QualifierValue(
                    kind=value.kind, text=value.text, amount=value.amount, flag=value.flag
                )
                for key, value in env.qualifiers.items()
            },
        )
        # Role checks are performed by the registry against the typed slot and
        # evidence role; the source walker below checks each pinned citation.
        registry.validate_role_bindings(
            typing.predicate,
            [
                RoleBindingCheck(
                    role=b.role_name,
                    value_kind=b.value_kind,
                    entity_type=b.entity_type,
                    evidence=next(
                        "exact_span" if item.span is not None else "envelope"
                        for item in b.evidence
                        if item.counts_as_evidence
                    ),
                    unit=b.unit,
                    amount=b.amount,
                )
                for b in env.role_bindings
            ],
        )
    except (ValueError, KeyError, TypeError, StopIteration) as exc:
        raise ConflictError(_MISSING) from exc
    return spec


def _validate_endpoint(
    record: MemoryRecord, ref: ClaimEndpointRef, ns: str, kind: str
) -> SemanticEnvelope:
    if _endpoint(record) != ref:
        raise ConflictError(_MISSING)
    env = _envelope(record)
    assert env is not None
    _claim_valid(record, env, ns)
    spec = _registry_valid(env)
    if not any(e.role == "support" and e.turn is not None for e in env.evidence):
        raise ConflictError(_MISSING)
    if kind == "goal":
        if (
            env.attribute not in {"has_goal", "wishes", "intends"}
            or env.assessment.modality != "planned"
            or env.assessment.negated
            or env.outcome != "none"
        ):
            raise ConflictError(_MISSING)
    elif (
        spec.semantics != "event"
        or env.assessment.modality != "asserted"
        or env.assessment.negated
        or env.outcome in {"missed", "failed", "declined"}
    ):
        raise ConflictError(_MISSING)
    return env


async def _closure(
    eng: Any, storage: Any, roots: Sequence[MemoryRecord], ns: str
) -> dict[str, SourceSnapshotRef]:
    found: dict[str, SourceSnapshotRef] = {}
    visiting: set[str] = set()

    async def walk(record: MemoryRecord, depth: int) -> None:
        if depth > 64 or record.record_id in visiting:
            raise ConflictError(_MISSING)
        ref = _snapshot(record)
        old = found.get(record.record_id)
        if old is not None:
            if old != ref:
                raise ConflictError(_MISSING)
            return
        visiting.add(record.record_id)
        env = _envelope(record)
        premises = set(record.source.parents)
        cited_sources: list[MemoryRecord] = []
        if env is not None:
            premises.update(env.parents)
            for ev in [*env.evidence, *(ev for role in env.role_bindings for ev in role.evidence)]:
                if ev.counts_as_evidence and ev.turn is not None:
                    if ev.turn.seg_index != 0:
                        raise ConflictError(_MISSING)
                    parent = await _eligible(eng, storage, ev.turn.source_id, ns)
                    if parent.version != ev.turn.source_version:
                        raise ConflictError(_MISSING)
                    if ev.span is not None:
                        if (
                            ev.span.start < 0
                            or ev.span.end <= ev.span.start
                            or ev.span.end > len(parent.content)
                        ):
                            raise ConflictError(_MISSING)
                        if (
                            ev.span.quote is not None
                            and ev.span.quote != parent.content[ev.span.start : ev.span.end]
                        ):
                            raise ConflictError(_MISSING)
                    premises.add(parent.record_id)
                    cited_sources.append(parent)
            if env.source_binding_hash is not None and not any(
                source_binding(parent).binding_hash == env.source_binding_hash
                for parent in cited_sources
            ):
                raise ConflictError(_MISSING)
        for parent_id in sorted(premises):
            await walk(await _eligible(eng, storage, parent_id, ns), depth + 1)
        visiting.remove(record.record_id)
        found[record.record_id] = ref

    for root in roots:
        await walk(root, 0)
    return found


async def _inputs(
    eng: Any,
    storage: Any,
    ns: str,
    goal: ClaimEndpointRef,
    event: ClaimEndpointRef,
    citations: Sequence[RelationshipCitation],
) -> tuple[
    MemoryRecord,
    MemoryRecord,
    tuple[RelationshipCitation, ...],
    tuple[SourceSnapshotRef, ...],
    float,
]:
    if not await _fresh(eng, storage):
        raise ConflictError("records projection is behind committed source head")
    g = await _pinned(eng, storage, goal, ns)
    e = await _pinned(eng, storage, event, ns)
    _validate_endpoint(g, goal, ns, "goal")
    _validate_endpoint(e, event, ns, "event")
    ordered = tuple(
        sorted(
            set(citations),
            key=lambda c: (
                c.source.namespace,
                c.source.record_id,
                c.source.version,
                c.start,
                c.end,
            ),
        )
    )
    if not ordered:
        raise ConflictError("an explicit relationship citation is required")
    raw: list[MemoryRecord] = []
    for citation in ordered:
        item = await _pinned(eng, storage, citation.source, ns)
        if (
            item.record_id in {g.record_id, e.record_id}
            or item.fingerprint.envelope is not None
            or item.source.parents
        ):
            raise ConflictError(_MISSING)
        if citation.end > len(item.content):
            raise ConflictError(_MISSING)
        raw.append(item)
    closure = await _closure(eng, storage, [g, e, *raw], ns)
    deps = tuple(
        ref for _, ref in sorted(closure.items()) if ref.record_id not in {g.record_id, e.record_id}
    )
    trust = min(
        [
            g.trust,
            e.trust,
            *[item.trust for item in raw],
            *[(await _eligible(eng, storage, item_id, ns)).trust for item_id in closure],
        ]
    )
    return g, e, ordered, deps, trust


async def _watch_goal_held(engine: Any, storage: Any, ref: ClaimEndpointRef, ns: str) -> None:
    if not await _fresh(engine, storage):
        raise ConflictError("records projection is behind committed source head")
    goal = await _pinned(engine, storage, ref, ns)
    _validate_endpoint(goal, ref, ns, "goal")
    await _closure(engine, storage, [goal], ns)


async def claim_reference(engine: Any, record_id: str, *, namespace: str) -> ClaimEndpointRef:
    async with engine._operation_hold("read"):
        storage = engine._require_started()
        ns = validate_namespace(namespace)
        if not await _fresh(engine, storage):
            raise ConflictError("records projection is behind committed source head")
        return _endpoint(await _eligible(engine, storage, record_id, ns))


async def source_reference(engine: Any, record_id: str, *, namespace: str) -> SourceSnapshotRef:
    async with engine._operation_hold("read"):
        storage = engine._require_started()
        ns = validate_namespace(namespace)
        if not await _fresh(engine, storage):
            raise ConflictError("records projection is behind committed source head")
        return _snapshot(await _eligible(engine, storage, record_id, ns))


async def record_fulfilment(
    engine: Any,
    *,
    namespace: str,
    goal: ClaimEndpointRef,
    event: ClaimEndpointRef,
    relationship_support: Sequence[RelationshipCitation],
    actor: str,
) -> MemoryRecord:
    if (
        not isinstance(actor, str)
        or not actor.strip()
        or actor.strip().casefold() in {"system", "assistant"}
        or not isinstance(goal, ClaimEndpointRef)
        or not isinstance(event, ClaimEndpointRef)
        or not isinstance(relationship_support, Sequence)
        or isinstance(relationship_support, str | bytes)
        or not all(isinstance(item, RelationshipCitation) for item in relationship_support)
    ):
        raise ConflictError("a trusted host principal must assert goal fulfilment")
    actor = actor.strip()
    async with engine._operation_hold("mutation"):
        storage = engine._require_started()
        engine._require_prospective()
        ns = validate_namespace(namespace)
        async with engine._write_locks.setdefault(ns, asyncio.Lock()):
            g, e, citations, deps, trust = await _inputs(
                engine, storage, ns, goal, event, relationship_support
            )
            material = {
                "domain": "memspine.goal_fulfilment.request.v1",
                "namespace": ns,
                "goal": goal.model_dump(mode="json"),
                "event": event.model_dump(mode="json"),
                "relationship_support": [c.model_dump(mode="json") for c in citations],
                "dependencies": [d.model_dump(mode="json") for d in deps],
                "asserted_by": actor,
            }
            request_digest = _sha(material)
            carrier_id = "gf_" + request_digest
            existing = await storage.get_record(carrier_id)
            if existing is not None or not visible_id(engine, carrier_id):
                if (
                    isinstance(existing, MemoryRecord)
                    and await _proof_valid(engine, storage, existing, ns, goal)
                    and (existing_proof := existing.fingerprint.goal_fulfilment) is not None
                    and existing_proof.request_digest == request_digest
                ):
                    return existing
                raise ConflictError("goal fulfilment identity already used or erased")
            now = engine._clock().astimezone(UTC)
            parent_ids = sorted({g.record_id, e.record_id, *[d.record_id for d in deps]})
            key = AssertionKey(
                src=goal.occurrence_id,
                rel="goal_fulfilment",
                dst=event.occurrence_id,
                kind="goal_fulfilment",
            )
            goal_envelope = _envelope(g)
            if goal_envelope is None:
                raise ConflictError(_MISSING)
            scope = goal_envelope.scope
            evidence = [
                Evidence(
                    role="support",
                    turn=TurnRef(
                        source_id=c.source.record_id, source_version=c.source.version, seg_index=0
                    ),
                    span=Span(start=c.start, end=c.end),
                    source_family=(await storage.get_record(c.source.record_id)).source.principal
                    or actor,
                )
                for c in citations
            ]
            for p in [goal, event, *deps]:
                premise = await storage.get_record(p.record_id)
                evidence.append(
                    Evidence(
                        role="binding",
                        turn=TurnRef(source_id=p.record_id, source_version=p.version, seg_index=0),
                        source_family=premise.source.principal or premise.source.role or actor,
                    )
                )
            env = SemanticEnvelope(
                write_id=write_id(scope, request_digest, 0, _CONTENT),
                assertion_key=key,
                occurrence_id=occurrence_id(request_digest, parent_ids, key),
                record_id=carrier_id,
                scope=scope,
                provenance=Provenance(principal=actor),
                text=_CONTENT,
                kind="goal_fulfilment",
                attribute="goal_fulfilment",
                time=TimeAxes(recorded_at=now),
                known_at=now,
                evidence=evidence,
                assessment=Assessment(
                    source_trust=trust, support=Support(), binding="bound", modality="asserted"
                ),
                outcome="done",
                src_class="derived",
                parents=parent_ids,
                status="active",
            )
            env_json = env.model_dump(mode="json")
            proof_material = {
                "kind": "explicit_goal_fulfilment",
                "format_version": 1,
                "goal": goal,
                "event": event,
                "relationship_support": citations,
                "dependencies": deps,
                "asserted_by": actor,
                "request_digest": request_digest,
                "carrier_record_id": carrier_id,
                "carrier_envelope_sha256": _sha(env_json),
            }
            proof_data = {
                k: [v.model_dump(mode="json") for v in v]
                if isinstance(v, tuple)
                else v.model_dump(mode="json")
                if isinstance(v, BaseModel)
                else v
                for k, v in proof_material.items()
            }
            proof = GoalFulfilmentProof(
                kind="explicit_goal_fulfilment",
                format_version=1,
                goal=goal,
                event=event,
                relationship_support=citations,
                dependencies=deps,
                asserted_by=actor,
                request_digest=request_digest,
                carrier_record_id=carrier_id,
                carrier_envelope_sha256=_sha(env_json),
                proof_digest=_sha({"domain": "memspine.goal_fulfilment.proof.v1", **proof_data}),
            )
            record = MemoryRecord(
                record_id=carrier_id,
                namespace=ns,
                memory_type="prospective",
                content=_CONTENT,
                recorded_at=now,
                valid_from=now,
                source=SourceInfo(
                    role="derived", channel="goal_fulfilment", principal=actor, parents=parent_ids
                ),
                fingerprint=RecordFingerprint(envelope=env_json, goal_fulfilment=proof),
                trust=trust,
            )
            written = await engine._write_derived(
                storage,
                ns,
                record,
                "summary",
                actor,
                parents=parent_ids,
                trust_cap=[trust],
                site="goal_fulfilment",
            )
            stored = await storage.get_record(written.record_id)
            return stored if isinstance(stored, MemoryRecord) else written


async def _proof_valid(
    eng: Any,
    storage: Any,
    carrier: MemoryRecord,
    ns: str,
    goal: ClaimEndpointRef | None = None,
) -> bool:
    proof = carrier.fingerprint.goal_fulfilment
    env = _envelope(carrier)
    if (
        proof is None
        or carrier.fingerprint.goal_watch is not None
        or carrier.namespace != ns
        or carrier.memory_type != "prospective"
        or carrier.source.channel != "goal_fulfilment"
        or carrier.content != _CONTENT
        or carrier.entity is not None
        or carrier.attribute is not None
        or carrier.source.role != "derived"
        or carrier.source.principal != proof.asserted_by
        or env is None
        or env.kind != "goal_fulfilment"
        or env.status != "active"
        or env.outcome != "done"
        or env.attribute != "goal_fulfilment"
        or env.registry is not None
        or env.statement_kind is not None
        or env.subject is not None
        or env.object is not None
        or env.src_class != "derived"
        or env.assessment.binding != "bound"
        or env.assessment.modality != "asserted"
        or env.assessment.negated
        or env.time.event is not None
        or env.time.source_time is not None
        or env.known_at is None
        or env.known_at != carrier.recorded_at
        or env.time.recorded_at != carrier.recorded_at
        or carrier.valid_from != carrier.recorded_at
        or env.provenance.principal != proof.asserted_by
        or env.record_id != carrier.record_id
        or carrier.record_id != proof.carrier_record_id
        or _sha(env.model_dump(mode="json")) != proof.carrier_envelope_sha256
        or (goal is not None and proof.goal != goal)
    ):
        return False
    data = proof.model_dump(mode="json", exclude={"proof_digest"})
    if _sha({"domain": "memspine.goal_fulfilment.proof.v1", **data}) != proof.proof_digest:
        return False
    material = {
        "domain": "memspine.goal_fulfilment.request.v1",
        "namespace": ns,
        "goal": proof.goal.model_dump(mode="json"),
        "event": proof.event.model_dump(mode="json"),
        "relationship_support": [c.model_dump(mode="json") for c in proof.relationship_support],
        "dependencies": [d.model_dump(mode="json") for d in proof.dependencies],
        "asserted_by": proof.asserted_by,
    }
    if _sha(material) != proof.request_digest or carrier.record_id != "gf_" + proof.request_digest:
        return False
    try:
        await _eligible(eng, storage, carrier.record_id, ns)
        g, e, citations, deps, trust = await _inputs(
            eng, storage, ns, proof.goal, proof.event, proof.relationship_support
        )
        if tuple(citations) != proof.relationship_support or deps != proof.dependencies:
            return False
        parents = sorted({g.record_id, e.record_id, *[d.record_id for d in deps]})
        if sorted(carrier.source.parents) != parents or sorted(env.parents) != parents:
            return False
        goal_env = _envelope(g)
        if (
            goal_env is None
            or env.scope != goal_env.scope
            or env.write_id != write_id(env.scope, proof.request_digest, 0, _CONTENT)
            or env.occurrence_id != occurrence_id(proof.request_digest, parents, env.assertion_key)
        ):
            return False
        expected_support = {
            (c.source.record_id, c.source.version, c.start, c.end)
            for c in proof.relationship_support
        }
        actual_support = {
            (item.turn.source_id, item.turn.source_version, item.span.start, item.span.end)
            for item in env.evidence
            if item.role == "support" and item.turn is not None and item.span is not None
        }
        expected_binding = {
            (r.record_id, r.version) for r in [proof.goal, proof.event, *proof.dependencies]
        }
        actual_binding = {
            (item.turn.source_id, item.turn.source_version)
            for item in env.evidence
            if item.role == "binding" and item.turn is not None
        }
        if (
            actual_support != expected_support
            or actual_binding != expected_binding
            or len(env.evidence) != len(expected_support) + len(expected_binding)
        ):
            return False
        if carrier.trust > trust or env.assessment.source_trust > trust:
            return False
        return env.assertion_key == AssertionKey(
            src=proof.goal.occurrence_id,
            rel="goal_fulfilment",
            dst=proof.event.occurrence_id,
            kind="goal_fulfilment",
        )
    except (ConflictError, ValueError):
        return False


async def _goal_state_held(engine: Any, goal_record_id: str, ns: str) -> GoalStateView:
    storage = engine._require_started()
    if not await _fresh(engine, storage):
        raise ConflictError("records projection is behind committed source head")
    goal = await _eligible(engine, storage, goal_record_id, ns)
    ref = _endpoint(goal)
    _validate_endpoint(goal, ref, ns, "goal")
    await _closure(engine, storage, [goal], ns)
    relations = await storage.list_records(ns, "prospective")
    valid = []
    for relation in relations:
        proof = relation.fingerprint.goal_fulfilment
        if (
            proof is not None
            and proof.goal == ref
            and await _proof_valid(engine, storage, relation, ns, ref)
        ):
            valid.append(relation)
    valid.sort(key=lambda r: (r.recorded_at, r.record_id))
    ids = tuple(r.record_id for r in valid)
    events = tuple(
        sorted(
            {
                proof.event.record_id
                for relation in valid
                if (proof := relation.fingerprint.goal_fulfilment) is not None
            }
        )
    )
    known_times = [
        env.known_at
        for relation in valid
        if (env := _envelope(relation)) is not None and env.known_at is not None
    ]
    return GoalStateView(
        goal_record_id=goal_record_id,
        goal_occurrence_id=ref.occurrence_id,
        achieved=bool(valid),
        lifecycle=LifecycleState(status="closed", outcome="done", evidence_ids=ids)
        if valid
        else None,
        fulfilment_record_ids=ids,
        event_record_ids=events,
        relation_known_at=min(known_times, default=None),
        reason="explicit_fulfilment" if valid else "not_achieved",
    )


async def goal_state(engine: Any, goal_record_id: str, *, namespace: str) -> GoalStateView:
    async with engine._operation_hold("read"):
        engine._require_prospective()
        return await _goal_state_held(engine, goal_record_id, validate_namespace(namespace))
