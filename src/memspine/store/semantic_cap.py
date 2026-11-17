"""Content-free, immutable inputs for conditional semantic-cap erasure.

The record store uses these values at its native transaction boundary. A pin is
only a claim about an earlier snapshot: the store must compare current rows,
the committed event head, and the certified records cursor before accepting an
erasure manifest. No caller callback is part of the deletion authority.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import orjson

from memspine.schemas.durable.erasure import ErasureManifest
from memspine.schemas.durable.lineage import LineageEdge
from memspine.schemas.durable.semantic import SemanticEnvelope
from memspine.semantics.registry import QualifierValue, RoleBindingCheck, load_builtin_registry
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import MemoryRecord
from memspine.store.rule_source_snapshot import rule_input_snapshot
from memspine.store.source_binding import source_binding

SEMANTIC_CAP_LINEAGE_MAX_EDGES = 10_000
SEMANTIC_CAP_LINEAGE_MAX_DEPTH = 32


def _digest(value: object) -> str:
    return hashlib.sha256(orjson.dumps(value, option=orjson.OPT_SORT_KEYS)).hexdigest()


def record_digest(record: MemoryRecord) -> str:
    """Hash the complete current row, including governance, content and envelope.

    The digest is only compared; no record content is carried in a precondition.
    A same-version row rewrite therefore cannot retain old cap authority.
    """
    return _digest(record.model_dump(mode="json"))


def namespace_records_digest(records: Mapping[str, MemoryRecord]) -> str:
    """Pin the complete namespace row set, including newly added dependants."""
    return _digest(
        [(record_id, record_digest(record)) for record_id, record in sorted(records.items())]
    )


def lineage_closure_digest(edges: tuple[LineageEdge, ...]) -> str:
    """Pin every field of the actual stored lineage closure used by a plan."""
    return _digest(sorted((edge.model_dump(mode="json") for edge in edges), key=_digest))


@dataclass(frozen=True, slots=True)
class SemanticCapLineageSnapshot:
    edges: tuple[LineageEdge, ...]
    digest: str


def lineage_snapshot_from_rows(
    rows: Sequence[tuple[LineageEdge, str | None, int]],
    roots: tuple[str, ...],
    namespace: str,
) -> SemanticCapLineageSnapshot:
    """Pin the modeled closure and every persisted field of its actual rows."""
    if not namespace:
        raise ValueError("lineage snapshot requires a namespace")
    if len(rows) > SEMANTIC_CAP_LINEAGE_MAX_EDGES:
        raise ValueError("lineage snapshot exceeds its complete-read budget")
    closure = lineage_closure_from_edges(tuple(edge for edge, _, _ in rows), roots, strict=True)
    keys = {(edge.child, edge.parent, edge.role) for edge in closure}
    if any(
        row_namespace != namespace
        for edge, row_namespace, _ in rows
        if (edge.child, edge.parent, edge.role) in keys
    ):
        raise ValueError("lineage closure crosses the claim namespace")
    material = [
        (edge.model_dump(mode="json"), namespace, order)
        for edge, namespace, order in rows
        if (edge.child, edge.parent, edge.role) in keys
    ]
    if any(
        (namespace is not None and not isinstance(namespace, str)) or type(order) is not int
        for _, namespace, order in rows
    ):
        raise ValueError("lineage snapshot has invalid persisted metadata")
    return SemanticCapLineageSnapshot(closure, _digest(sorted(material, key=_digest)))


@dataclass(frozen=True, slots=True)
class SemanticCapRetainedCopy:
    operation_id: str
    revision: int
    state: str
    payload_digest: str
    copy_kind: Literal["source", "failed_target"]
    generation_id: str
    physical_scope_digest: str

    @classmethod
    def prepare(
        cls, operation: Mapping[str, object], physical_scope_digest: str | None
    ) -> SemanticCapRetainedCopy:
        operation_id = operation.get("operation_id")
        revision = operation.get("revision")
        state = operation.get("state")
        source = operation.get("source")
        if (
            not isinstance(operation_id, str)
            or not operation_id
            or type(revision) is not int
            or not isinstance(source, Mapping)
        ):
            raise ValueError("invalid retained graph operation")
        if state == "active":
            generation = source.get("generation_id")
            kind: Literal["source", "failed_target"] = "source"
        elif state in {"failed", "aborted"}:
            generation = operation.get("target_generation_id")
            kind = "failed_target"
        else:
            raise ValueError("retained graph copy is not in a quiescent state")
        if (
            not isinstance(generation, str)
            or not generation
            or not isinstance(physical_scope_digest, str)
            or len(physical_scope_digest) != 64
            or any(char not in "0123456789abcdef" for char in physical_scope_digest)
        ):
            raise ValueError("invalid retained graph generation")
        return cls(
            operation_id,
            revision,
            state,
            _digest(operation),
            kind,
            generation,
            physical_scope_digest,
        )


@dataclass(frozen=True, slots=True)
class SemanticCapGraphFence:
    """Content-free durable route and every retained copy at cap planning time."""

    deployment_id: str
    route_digest: str
    admission_generation_id: str
    admission_epoch: int
    admission_state: str
    admission_operation_id: str | None
    copies: tuple[SemanticCapRetainedCopy, ...]

    @classmethod
    def prepare(
        cls,
        route: Mapping[str, object],
        admission: Mapping[str, object],
        operations: Sequence[Mapping[str, object]] = (),
        *,
        physical_scope_digests: Mapping[str, str | None] | None = None,
    ) -> SemanticCapGraphFence:
        deployment = route.get("deployment_id")
        generation = admission.get("generation_id")
        epoch = admission.get("epoch")
        state = admission.get("state")
        admission_operation = admission.get("operation_id")
        if (
            not isinstance(deployment, str)
            or not deployment
            or admission.get("deployment_id") != deployment
            or not isinstance(generation, str)
            or not generation
            or type(epoch) is not int
            or state != "open"
            or admission_operation is not None
            or route.get("generation_id") != generation
            or route.get("epoch") != epoch
        ):
            raise ValueError("invalid graph cap fence")
        digests = physical_scope_digests or {}
        copies = tuple(
            sorted(
                (
                    SemanticCapRetainedCopy.prepare(
                        operation, digests.get(str(operation.get("operation_id")))
                    )
                    for operation in operations
                ),
                key=lambda copy: copy.operation_id,
            )
        )
        if (
            len({copy.operation_id for copy in copies}) != len(copies)
            or any(operation.get("deployment_id") != deployment for operation in operations)
            or set(digests) != {copy.operation_id for copy in copies}
        ):
            raise ValueError("retained graph copy inventory is inconsistent")
        return cls(
            deployment,
            _digest(route),
            generation,
            epoch,
            state,
            admission_operation,
            copies,
        )


def semantic_cap_graph_fence_current(
    fence: SemanticCapGraphFence | None,
    route: Mapping[str, object] | None,
    admission: Mapping[str, object] | None,
    operations: Sequence[Mapping[str, object]],
    *,
    retired_holders: Mapping[str, int] | None = None,
) -> bool:
    """Compare durable graph state under the provider's native acceptance guard."""
    if fence is None:
        return route is None and admission is None and not operations
    if route is None or admission is None:
        return False
    holders = retired_holders or {}
    if set(holders) != {copy.operation_id for copy in fence.copies} or any(holders.values()):
        return False
    try:
        current = SemanticCapGraphFence.prepare(
            route,
            admission,
            operations,
            physical_scope_digests={
                copy.operation_id: copy.physical_scope_digest for copy in fence.copies
            },
        )
    except (TypeError, ValueError):
        return False
    return current == fence


def lineage_closure_from_edges(
    edges: tuple[LineageEdge, ...],
    roots: tuple[str, ...],
    *,
    max_depth: int = SEMANTIC_CAP_LINEAGE_MAX_DEPTH,
    strict: bool = False,
) -> tuple[LineageEdge, ...]:
    """The same up/down bounded table closure as ``store.lineage.load_edges``."""
    seen: dict[tuple[str, str, str], LineageEdge] = {}
    frontier_up = frontier_down = set(roots)
    visited_up: set[str] = set()
    visited_down: set[str] = set()
    for _ in range(max_depth):
        next_up: set[str] = set()
        next_down: set[str] = set()
        for edge in edges:
            if edge.child in frontier_up - visited_up:
                seen[(edge.child, edge.parent, edge.role)] = edge
                next_up.add(edge.parent)
            if edge.parent in frontier_down - visited_down:
                seen[(edge.child, edge.parent, edge.role)] = edge
                next_down.add(edge.child)
        visited_up.update(frontier_up)
        visited_down.update(frontier_down)
        frontier_up = next_up - visited_up
        frontier_down = next_down - visited_down
        if not frontier_up and not frontier_down:
            break
    else:
        if strict and (frontier_up or frontier_down):
            raise ValueError("lineage closure exceeds the certified depth")
    return tuple(seen.values())


def semantic_cap_days(
    record: MemoryRecord, records_by_id: Mapping[str, MemoryRecord], caps: Mapping[str, int]
) -> int | None:
    """Return the shortest authorized cap on a current canonical rules claim."""
    if not caps or record.memory_type != "semantic":
        return None
    raw = record.fingerprint.envelope
    if not isinstance(raw, dict):
        return None
    try:
        # Durable envelopes are stored as JSON (including ISO datetime strings).
        # Pin the authority fields' raw types before the normal JSON parse.
        raw_typing = raw.get("registry")
        if (
            type(raw.get("schema_version")) is not int
            or not isinstance(raw_typing, dict)
            or type(raw_typing.get("predicate_version")) is not int
        ):
            return None
        env = SemanticEnvelope.model_validate(raw)
        typing = env.registry
        producer = env.producer
        registry = load_builtin_registry()
        if (
            typing is None
            or producer is None
            or producer.kind != "rules"
            or "non_generative" not in record.tags
            or (env.record_id is not None and env.record_id != record.record_id)
            or env.scope.owner != record.namespace
            or typing.registry_digest != registry.digest
            or typing.predicate != env.assertion_key.rel
            or typing.predicate != env.attribute
            or typing.predicate not in registry.predicates
        ):
            return None
        spec = registry.predicates[typing.predicate]
        if (
            typing.predicate_version != spec.version
            or typing.cardinality != spec.cardinality
            or any(not typing.cardinality_scope.get(key) for key in spec.cardinality_scope)
            or env.statement_kind != spec.statement_kind
            or registry.is_withdrawn("predicate", typing.predicate)
        ):
            return None
        registry.validate_compatibility(
            typing.predicate,
            subject_type=typing.subject_type,
            value_kind=typing.object_kind,
            object_entity_type=typing.object_entity_type,
            attribute_key=typing.attribute_key,
            unit=typing.unit,
            currency=typing.currency,
            amount=typing.amount,
            role_names=(binding.role_name for binding in env.role_bindings),
            context=typing.property_context,
            qualifiers={
                key: QualifierValue.model_validate(value.model_dump())
                for key, value in env.qualifiers.items()
            },
        )
        registry.validate_role_bindings(
            typing.predicate,
            [
                RoleBindingCheck(
                    role=binding.role_name,
                    value_kind=binding.value_kind,
                    entity_type=binding.entity_type,
                    evidence=(
                        "exact_span"
                        if any(
                            item.turn is not None and item.span is not None
                            for item in binding.evidence
                        )
                        else "envelope"
                        if any(item.turn is not None for item in binding.evidence)
                        else None
                    ),
                    unit=binding.unit,
                    amount=binding.amount,
                )
                for binding in env.role_bindings
            ],
        )
        for binding in env.role_bindings:
            if binding.role_version != registry.roles[binding.role_name].version:
                return None
        parents = set(record.source.parents)
        if (
            not parents
            or len(parents) != len(record.source.parents)
            or (env.parents and (parents != set(env.parents) or len(parents) != len(env.parents)))
        ):
            return None
        sources: dict[str, MemoryRecord] = {}
        for source_id in parents:
            source = records_by_id.get(source_id)
            if (
                source is None
                or source.namespace != record.namespace
                or source.quarantined
                or source.instruction_flag
            ):
                return None
            sources[source_id] = source
        snapshots = env.extras.get("rule_input_snapshots")
        if not isinstance(snapshots, dict) or set(snapshots) != parents:
            return None
        if any(
            rule_input_snapshot(source) != snapshots[source_id]
            for source_id, source in sources.items()
        ):
            return None
        cited: set[str] = set()
        supported: set[str] = set()
        for evidence in [
            *env.evidence,
            *(item for binding in env.role_bindings for item in binding.evidence),
        ]:
            if evidence.turn is None:
                if evidence.role == "context":
                    continue
                return None
            source = sources.get(evidence.turn.source_id)
            if source is None or source.version != evidence.turn.source_version:
                return None
            cited.add(source.record_id)
            if evidence.role == "support":
                supported.add(source.record_id)
            if evidence.span is not None:
                start, end, quote = (
                    evidence.span.start,
                    evidence.span.end,
                    evidence.span.quote,
                )
                if (
                    not 0 <= start < end <= len(source.content)
                    or not isinstance(quote, str)
                    or source.content[start:end] != quote
                ):
                    return None
        primary = env.provenance.source_id
        if (
            cited != parents
            or not supported
            or primary not in supported
            or env.source_binding_hash != source_binding(sources[primary]).binding_hash
            or env.assessment.binding != "bound"
        ):
            return None
        labels = registry.sensitivity_for(typing.predicate, typing.attribute_key)
        selected = [caps[label] for label in labels if label in caps]
        return min(selected) if selected else None
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


@dataclass(frozen=True, slots=True)
class SemanticCapRecordPin:
    namespace: str
    record_id: str
    version: int
    digest: str

    @classmethod
    def of(cls, record: MemoryRecord) -> SemanticCapRecordPin:
        return cls(record.namespace, record.record_id, record.version, record_digest(record))

    def matches(self, record: MemoryRecord | None) -> bool:
        return (
            record is not None
            and record.namespace == self.namespace
            and record.record_id == self.record_id
            and record.version == self.version
            and record_digest(record) == self.digest
        )


@dataclass(frozen=True, slots=True)
class SemanticCapSourcePin:
    record: SemanticCapRecordPin
    binding_hash: str
    rule_input_snapshot: str

    @classmethod
    def of(cls, record: MemoryRecord, rule_input_snapshot: str) -> SemanticCapSourcePin:
        return cls(
            record=SemanticCapRecordPin.of(record),
            binding_hash=source_binding(record).binding_hash,
            rule_input_snapshot=rule_input_snapshot,
        )


@dataclass(frozen=True, slots=True)
class SemanticCapAttempt:
    """Planner's head-before-reads fence and the exact claim it selected."""

    target: SemanticCapRecordPin
    event_head_seq: int
    records_cursor: int
    planned_at: datetime


@dataclass(frozen=True, slots=True)
class SemanticCapPolicyDecision:
    """The current retention selection under one immutable engine config.

    The trust planner recomputes this from the current row and policy before
    native acceptance. A hold or a selected class deadline is explicit; the
    provider refuses any decision other than this exact cap expiry.
    """

    policy_digest: str
    selected_class: str | None
    expires_at: datetime | None
    held_reason: str | None

    def authorizes(self, cap_expires_at: datetime) -> bool:
        return (
            bool(self.policy_digest)
            and self.selected_class == "semantic_cap"
            and self.expires_at == cap_expires_at
            and self.held_reason is None
        )


@dataclass(frozen=True, slots=True)
class SemanticCapAuditAnchor:
    """Last certified audit link through a committed planning event head."""

    checked_event_head: int
    audit_seq: int
    audit_hash: str
    last_at: datetime | None

    def __post_init__(self) -> None:
        if (
            type(self.checked_event_head) is not int
            or self.checked_event_head < 0
            or type(self.audit_seq) is not int
            or self.audit_seq < 0
            or len(self.audit_hash) != 64
            or any(c not in "0123456789abcdef" for c in self.audit_hash)
            or (self.audit_seq == 0 and self.last_at is not None)
            or (self.audit_seq > 0 and self.last_at is None)
            or (self.audit_seq == 0 and self.audit_hash != "0" * 64)
        ):
            raise ValueError("invalid certified semantic cap audit anchor")


@dataclass(frozen=True, slots=True)
class SemanticCapAuditSidecar:
    """A sealed, content-free audit marker appended with the erasure manifest."""

    anchor: SemanticCapAuditAnchor
    event: MemoryEvent


@dataclass(frozen=True, slots=True)
class SemanticCapPrecondition:
    """One expiry decision pinned before any erasure side effect.

    ``event_head_seq`` is captured before planning reads. ``records_cursor``
    certifies every event through that head was already folded into the rows.
    ``affected`` pins every existing row the planned erasure would hide or
    delete. The native store checks all pins again after serializing with
    appends, then commits the existing manifest and its terminal fences in the
    same transaction as the records fold.
    """

    namespace: str
    target: SemanticCapRecordPin
    envelope_digest: str
    sources: tuple[SemanticCapSourcePin, ...]
    affected_ids: tuple[str, ...]
    affected: tuple[SemanticCapRecordPin, ...]
    namespace_records_digest: str
    lineage_seed_ids: tuple[str, ...]
    lineage_digest: str | None
    graph_fence: SemanticCapGraphFence | None
    event_head_seq: int
    records_cursor: int
    planned_at: datetime
    cap_days: int
    expires_at: datetime
    config_caps: tuple[tuple[str, int], ...]
    policy_holds: tuple[tuple[str, tuple[str, ...]], ...]
    policy_decision: SemanticCapPolicyDecision
    input_digest: str
    operation_id: str
    manifest_id: str

    @classmethod
    def prepare(
        cls,
        *,
        target: MemoryRecord,
        sources: tuple[SemanticCapSourcePin, ...],
        affected_ids: tuple[str, ...],
        affected: tuple[SemanticCapRecordPin, ...],
        namespace_records_digest: str,
        lineage_seed_ids: tuple[str, ...],
        lineage_digest: str | None,
        graph_fence: SemanticCapGraphFence | None = None,
        event_head_seq: int,
        records_cursor: int,
        planned_at: datetime,
        cap_days: int,
        config_caps: tuple[tuple[str, int], ...],
        policy_holds: tuple[tuple[str, tuple[str, ...]], ...],
        policy_decision: SemanticCapPolicyDecision,
    ) -> SemanticCapPrecondition:
        if (
            not isinstance(planned_at, datetime)
            or planned_at.tzinfo is None
            or planned_at.utcoffset() is None
            or type(cap_days) is not int
            or cap_days <= 0
            or type(event_head_seq) is not int
            or event_head_seq < 0
            or type(records_cursor) is not int
            or records_cursor < event_head_seq
            or not sources
            or not affected_ids
            or target.record_id not in affected_ids
            or len(namespace_records_digest) != 64
            or any(c not in "0123456789abcdef" for c in namespace_records_digest)
            or (lineage_digest is not None and not lineage_seed_ids)
            or (lineage_digest is None and lineage_seed_ids)
        ):
            raise ValueError("invalid semantic cap precondition")
        raw = target.fingerprint.envelope
        if not isinstance(raw, dict):
            raise ValueError("a semantic cap requires a canonical envelope")
        target_pin = SemanticCapRecordPin.of(target)
        expires_at = target.recorded_at + timedelta(days=cap_days)
        if not policy_decision.authorizes(expires_at):
            raise ValueError("semantic cap is not the selected retention deadline")
        selected_deadline = policy_decision.expires_at
        if selected_deadline is None:
            raise ValueError("semantic cap requires a selected deadline")
        material = {
            "namespace": target.namespace,
            "target": (
                target_pin.namespace,
                target_pin.record_id,
                target_pin.version,
                target_pin.digest,
            ),
            "envelope_digest": _digest(raw),
            "sources": [
                (
                    s.record.namespace,
                    s.record.record_id,
                    s.record.version,
                    s.record.digest,
                    s.binding_hash,
                    s.rule_input_snapshot,
                )
                for s in sources
            ],
            "affected_ids": affected_ids,
            "affected": [(p.namespace, p.record_id, p.version, p.digest) for p in affected],
            "namespace_records_digest": namespace_records_digest,
            "lineage_seed_ids": lineage_seed_ids,
            "lineage_digest": lineage_digest,
            "graph_fence": graph_fence,
            "event_head_seq": event_head_seq,
            "records_cursor": records_cursor,
            "planned_at": planned_at.astimezone(UTC).isoformat(),
            "cap_days": cap_days,
            "expires_at": expires_at.astimezone(UTC).isoformat(),
            "config_caps": config_caps,
            "policy_holds": policy_holds,
            "policy_decision": (
                policy_decision.policy_digest,
                policy_decision.selected_class,
                selected_deadline.astimezone(UTC).isoformat(),
                policy_decision.held_reason,
            ),
        }
        digest = _digest(material)
        return cls(
            namespace=target.namespace,
            target=target_pin,
            envelope_digest=_digest(raw),
            sources=sources,
            affected_ids=affected_ids,
            affected=affected,
            namespace_records_digest=namespace_records_digest,
            lineage_seed_ids=lineage_seed_ids,
            lineage_digest=lineage_digest,
            graph_fence=graph_fence,
            event_head_seq=event_head_seq,
            records_cursor=records_cursor,
            planned_at=planned_at.astimezone(UTC),
            cap_days=cap_days,
            expires_at=expires_at.astimezone(UTC),
            config_caps=config_caps,
            policy_holds=policy_holds,
            policy_decision=policy_decision,
            input_digest=digest,
            operation_id=f"semantic-cap:{digest}",
            manifest_id=f"erm-{digest[:16]}",
        )


def semantic_cap_precondition_current(
    precondition: SemanticCapPrecondition,
    records_by_id: Mapping[str, MemoryRecord],
    *,
    event_head_seq: int,
    records_cursor: int,
    config_caps: Mapping[str, int],
    policy_holds: tuple[tuple[str, tuple[str, ...]], ...],
    policy_decision: SemanticCapPolicyDecision,
    current_namespace_digest: str,
    current_lineage_digest: str | None,
) -> bool:
    """Re-evaluate cap and every row pin at the store's serialized boundary.

    The store must invoke this only after acquiring its native append and records
    writer guards. A True result authorizes only its transaction's existing
    erasure manifest; it is never a permit for a later independent append.
    """
    try:
        pre = precondition
        target = records_by_id.get(pre.target.record_id)
        if (
            event_head_seq != pre.event_head_seq
            or records_cursor != pre.records_cursor
            or records_cursor < event_head_seq
            or target is None
            or not pre.target.matches(target)
            or target.namespace != pre.namespace
            or target.layer == "L0"
            or tuple(sorted(config_caps.items())) != pre.config_caps
            or policy_holds != pre.policy_holds
            or policy_decision != pre.policy_decision
            or not policy_decision.authorizes(pre.expires_at)
            or current_namespace_digest != pre.namespace_records_digest
            or current_lineage_digest != pre.lineage_digest
            or not isinstance(target.fingerprint.envelope, dict)
            or _digest(target.fingerprint.envelope) != pre.envelope_digest
        ):
            return False
        source_ids = {pin.record.record_id for pin in pre.sources}
        if (
            len(source_ids) != len(pre.sources)
            or source_ids != set(target.source.parents)
            or len(source_ids) != len(target.source.parents)
        ):
            return False
        for pin in pre.sources:
            source = records_by_id.get(pin.record.record_id)
            if (
                source is None
                or not pin.record.matches(source)
                or source_binding(source).binding_hash != pin.binding_hash
                or rule_input_snapshot(source) != pin.rule_input_snapshot
            ):
                return False
        affected_pins = {pin.record_id: pin for pin in pre.affected}
        if (
            len(affected_pins) != len(pre.affected)
            or not affected_pins.keys() <= set(pre.affected_ids)
            or pre.target.record_id not in affected_pins
            or len(set(pre.affected_ids)) != len(pre.affected_ids)
        ):
            return False
        for record_id in pre.affected_ids:
            current = records_by_id.get(record_id)
            affected_pin = affected_pins.get(record_id)
            if (current is None) != (affected_pin is None):
                return False
            if affected_pin is not None and not affected_pin.matches(current):
                return False
        holds = dict(pre.policy_holds)
        if len(holds) != len(pre.policy_holds):
            return False
        for affected_pin in pre.affected:
            current = records_by_id[affected_pin.record_id]
            prefixes = holds.get(current.memory_type)
            if (
                prefixes is None
                or current.pii_tier.value == "regulated"
                or any(
                    current.namespace == ns or current.namespace.startswith(f"{ns}/")
                    for ns in prefixes
                )
            ):
                return False
        cap = semantic_cap_days(target, records_by_id, config_caps)
        if (
            cap is None
            or cap != pre.cap_days
            or target.recorded_at + timedelta(days=cap) != pre.expires_at
            or pre.expires_at > pre.planned_at
        ):
            return False
        reconstructed = SemanticCapPrecondition.prepare(
            target=target,
            sources=tuple(
                SemanticCapSourcePin.of(
                    records_by_id[pin.record.record_id],
                    rule_input_snapshot(records_by_id[pin.record.record_id]),
                )
                for pin in pre.sources
            ),
            affected_ids=pre.affected_ids,
            affected=tuple(
                SemanticCapRecordPin.of(records_by_id[pin.record_id]) for pin in pre.affected
            ),
            namespace_records_digest=current_namespace_digest,
            lineage_seed_ids=pre.lineage_seed_ids,
            lineage_digest=current_lineage_digest,
            graph_fence=pre.graph_fence,
            event_head_seq=event_head_seq,
            records_cursor=records_cursor,
            planned_at=pre.planned_at,
            cap_days=cap,
            config_caps=tuple(sorted(config_caps.items())),
            policy_holds=pre.policy_holds,
            policy_decision=policy_decision,
        )
        return reconstructed == pre
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return False


@dataclass(frozen=True, slots=True)
class SemanticCapAcceptance:
    status: Literal["accepted", "already_accepted", "stale"]
    event: MemoryEvent | None = None
    audit_event: MemoryEvent | None = None

    def __post_init__(self) -> None:
        if (
            (self.status == "stale") != (self.event is None)
            or (self.status == "stale" and self.audit_event is not None)
            or (self.event is not None and self.event.seq is None)
            or (self.audit_event is not None and self.audit_event.seq is None)
            or (
                self.event is not None
                and self.audit_event is not None
                and self.event.seq is not None
                and self.audit_event.seq is not None
                and (
                    self.audit_event.seq <= self.event.seq
                    or self.audit_event.namespace != self.event.namespace
                )
            )
        ):
            raise ValueError("stale acceptance has no event; accepted has a committed marker")


@dataclass(frozen=True, slots=True)
class SemanticCapCompletion:
    """Only immutable intake identities needed beside a committed manifest.

    The existing marker carries these IDs for recovery; the native store
    tombstones colocated intake rows in the acceptance transaction.
    """

    intake_record_ids: tuple[str, ...] = ()
    unmapped_messages: tuple[tuple[str, str], ...] = ()
    unlinked_record_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if any(
            not isinstance(record_id, str) or not record_id for record_id in self.intake_record_ids
        ):
            raise ValueError("intake record IDs must be nonempty")
        if any(
            not isinstance(message_id, str)
            or not message_id
            or not isinstance(write_id, str)
            or not write_id
            for message_id, write_id in self.unmapped_messages
        ):
            raise ValueError("unmapped message identities must be nonempty")
        if any(
            not isinstance(record_id, str) or not record_id
            for record_id in self.unlinked_record_ids
        ):
            raise ValueError("unlinked record IDs must be nonempty")
        if not set(self.unlinked_record_ids) <= set(self.intake_record_ids):
            raise ValueError("unlinked records must be hard-forgotten by the manifest")


def validate_semantic_cap_marker(
    precondition: SemanticCapPrecondition,
    event: MemoryEvent,
    completion: SemanticCapCompletion,
    audit: SemanticCapAuditSidecar | None = None,
) -> None:
    """Reject a conditional marker with a foreign or broader erasure payload."""
    payload = event.payload
    manifest = payload.get("manifest")
    ids = manifest.get("ids") if isinstance(manifest, dict) else None
    erased = ids.get("record_ids") if isinstance(ids, dict) else None
    hidden = payload.get("hidden")
    queued = payload.get("queue", [])
    authority = payload.get("conditional_semantic_cap")
    affected = set(precondition.affected_ids)
    try:
        parsed = ErasureManifest.model_validate(manifest)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid conditional semantic cap manifest") from exc
    if (
        event.seq is not None
        or event.kind is not EventKind.MARKER
        or event.namespace != precondition.namespace
        or event.event_id != precondition.operation_id
        or payload.get("marker") != "erasure_manifest"
        or set(payload) != {"marker", "manifest", "hidden", "queue", "conditional_semantic_cap"}
        or not isinstance(manifest, dict)
        or manifest.get("manifest_id") != precondition.manifest_id
        or parsed.scope.tenant != precondition.namespace
        or parsed.scope.owner != precondition.namespace
        or parsed.reason_code != "retention"
        or parsed.ids.event_ids
        or parsed.ids.source_ids
        or parsed.ids.entity_ids
        or erased != [precondition.target.record_id]
        or not isinstance(hidden, list)
        or any(not isinstance(item, str) or item not in affected for item in hidden)
        or len(hidden) != len(set(hidden))
        or set(hidden) | set(erased) != affected
        or not isinstance(queued, list)
        or any(
            not isinstance(item, dict)
            or not set(item)
            <= {
                "record_id",
                "action",
                "remaining_sources",
                "manifest_id",
                "state",
            }
            or not isinstance(item.get("record_id"), str)
            or item["record_id"] not in affected
            or not isinstance(item.get("action"), str)
            or item.get("manifest_id") != precondition.manifest_id
            or not isinstance(item.get("remaining_sources"), list)
            or any(not isinstance(source, str) for source in item["remaining_sources"])
            for item in queued
        )
        or authority
        != {
            "operation_id": precondition.operation_id,
            "input_digest": precondition.input_digest,
            "event_head_seq": precondition.event_head_seq,
            "intake_record_ids": list(completion.intake_record_ids),
            "unmapped_messages": [list(item) for item in completion.unmapped_messages],
            "unlinked_record_ids": list(completion.unlinked_record_ids),
            **({"audit_event_id": audit.event.event_id} if audit is not None else {}),
        }
        or not set(completion.intake_record_ids) <= affected
    ):
        raise ValueError("conditional semantic cap manifest does not match its precondition")
    if audit is not None:
        validate_semantic_cap_audit_sidecar(precondition, audit)


def validate_semantic_cap_audit_sidecar(
    precondition: SemanticCapPrecondition, audit: SemanticCapAuditSidecar
) -> None:
    """Check the sidecar's deterministic identity and certified link shape."""
    event = audit.event
    record = event.payload.get("record")
    if (
        audit.anchor.checked_event_head != precondition.event_head_seq
        or event.seq is not None
        or event.event_id != f"{precondition.operation_id}:audit"
        or event.namespace != precondition.namespace
        or event.kind is not EventKind.MARKER
        or event.payload.get("marker") != "audit_chain"
        or set(event.payload) != {"marker", "record"}
        or not isinstance(record, dict)
        or record.get("seq") != audit.anchor.audit_seq + 1
        or record.get("prev_hash") != audit.anchor.audit_hash
        or record.get("tenant") != precondition.namespace
        or record.get("action") != "erase"
        or record.get("op") != "forget"
        or record.get("actor") != "system"
        or record.get("reason") != "retention:semantic_cap"
        or record.get("ids") != list(precondition.affected_ids)
    ):
        raise ValueError("semantic cap audit sidecar does not match its certified anchor")
