"""Read-side classification of a stored canonical claim.

This is a projection gate, not an extraction rule. A typed claim is trusted only
when its pinned interpretation still agrees with the active semantic registry.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import ValidationError

from memspine.schemas.durable.semantic import SemanticEnvelope
from memspine.semantics.registry import (
    QualifierValue,
    RoleBindingCheck,
    SemanticRegistry,
    load_builtin_registry,
)
from memspine.store.records import MemoryRecord, RecordStatus


class ClaimClass(StrEnum):
    FACT = "fact"
    PROCEDURAL = "procedural"
    CONVERSATIONAL_EVIDENCE = "conversational_evidence"
    NONFACT_CLAIM = "nonfact_claim"
    INVALID_TYPED = "invalid_typed"


def canonical_claim_visible(record: MemoryRecord) -> bool:
    """A hidden canonical occurrence is suppressed regardless of claim kind.

    Untyped parent turns have independent visibility and remain available as
    attributed evidence when the parent record itself passes the read gates.
    """
    raw = record.fingerprint.envelope
    if raw is None:
        return True
    try:
        return SemanticEnvelope.model_validate(raw).status != "hidden"
    except (ValidationError, ValueError, TypeError):
        return False


def _evidence_kind(binding: object) -> Literal["exact_span", "envelope"] | None:
    evidence = getattr(binding, "evidence", ())
    if any(item.turn is not None and item.span is not None for item in evidence):
        return "exact_span"
    if any(item.turn is not None for item in evidence):
        return "envelope"
    return None


def classify_claim(record: MemoryRecord, *, registry: SemanticRegistry | None = None) -> ClaimClass:
    """Classify without reading surface words or promoting a directive to a fact.

    Untyped source turns remain evidence. A present but invalid canonical envelope
    is never treated as an untyped personal fact. The optional registry lets callers
    use an explicitly activated vocabulary; the built-in active registry is default.
    """
    raw = record.fingerprint.envelope
    if raw is None:
        return ClaimClass.CONVERSATIONAL_EVIDENCE
    if not isinstance(raw, dict):
        return ClaimClass.INVALID_TYPED
    try:
        claim = SemanticEnvelope.model_validate(raw)
    except (ValidationError, ValueError, TypeError):
        return ClaimClass.INVALID_TYPED
    if claim.scope.owner != record.namespace:
        return ClaimClass.INVALID_TYPED
    if claim.parents and set(claim.parents) != set(record.source.parents):
        return ClaimClass.INVALID_TYPED
    if claim.registry is None:
        return (
            (ClaimClass.FACT if claim.asserts_fact else ClaimClass.NONFACT_CLAIM)
            if claim.statement_kind is None and not claim.role_bindings and not claim.qualifiers
            else ClaimClass.INVALID_TYPED
        )

    registry = registry or load_builtin_registry()
    typing = claim.registry
    cited = {item.turn.source_id for item in claim.evidence if item.turn is not None}
    if not record.source.parents or not cited or not cited <= set(record.source.parents):
        return ClaimClass.INVALID_TYPED
    spec = registry.predicates.get(typing.predicate)
    if (
        spec is None
        or typing.registry_digest != registry.digest
        or typing.predicate_version != spec.version
        or claim.attribute != typing.predicate
        or record.attribute not in (None, typing.predicate)
        or claim.statement_kind not in (None, spec.statement_kind)
        or typing.cardinality != spec.cardinality
        or any(not typing.cardinality_scope.get(key) for key in spec.cardinality_scope)
        or registry.is_withdrawn("predicate", typing.predicate)
    ):
        return ClaimClass.INVALID_TYPED

    # The canonical door validates these at write time. Recheck the active
    # registry's entire compatibility contract on every typed read.
    try:
        qualifiers = {
            name: QualifierValue.model_validate(value.model_dump())
            for name, value in claim.qualifiers.items()
        }
        registry.validate_compatibility(
            typing.predicate,
            subject_type=typing.subject_type,
            value_kind=typing.object_kind,
            object_entity_type=typing.object_entity_type,
            attribute_key=typing.attribute_key,
            unit=typing.unit,
            currency=typing.currency,
            amount=typing.amount,
            role_names=(binding.role_name for binding in claim.role_bindings),
            context=typing.property_context,
            qualifiers=qualifiers,
        )
        registry.validate_role_bindings(
            typing.predicate,
            [
                RoleBindingCheck(
                    role=b.role_name,
                    value_kind=b.value_kind,
                    entity_type=b.entity_type,
                    evidence=_evidence_kind(b),
                    unit=b.unit,
                    amount=b.amount,
                )
                for b in claim.role_bindings
            ],
        )
        if any(
            binding.role_version != registry.roles[binding.role_name].version
            for binding in claim.role_bindings
        ):
            return ClaimClass.INVALID_TYPED
    except (KeyError, ValidationError, ValueError, TypeError):
        return ClaimClass.INVALID_TYPED

    if spec.statement_kind == "directive":
        return ClaimClass.PROCEDURAL
    if not claim.asserts_fact:
        return ClaimClass.NONFACT_CLAIM
    return ClaimClass.FACT


def classification_diagnostic(
    record: MemoryRecord, *, registry: SemanticRegistry | None = None
) -> str | None:
    """A stable reason when a typed claim cannot enter a factual read surface."""
    if classify_claim(record, registry=registry) is not ClaimClass.INVALID_TYPED:
        return None
    raw = record.fingerprint.envelope
    try:
        claim = SemanticEnvelope.model_validate(raw)
    except (ValidationError, ValueError, TypeError):
        return "invalid_semantic_envelope"
    typing = claim.registry
    if typing is not None:
        active = registry or load_builtin_registry()
        spec = active.predicates.get(typing.predicate)
        if spec is not None and typing.registry_digest == active.digest:
            prop = active.properties.get(typing.attribute_key or "")
            if prop is not None:
                missing = sorted(
                    key
                    for key in prop.context_requirements
                    if not (typing.property_context or {}).get(key)
                )
                if missing:
                    return f"missing_required_property_context:{','.join(missing)}"
    return "invalid_typed_content"


async def typed_sources_current(eng: Any, record: MemoryRecord) -> bool:
    """A typed claim cannot outlive its cited source snapshots or their consent.

    One exception: a source that was hard-erased is skipped when the claim carries a valid
    restatement proof naming it, its quotes are scrubbed, and another proven source is live.
    """
    from memspine.trust.restatement import valid_proof

    envelope = record.fingerprint.envelope
    if envelope is None or envelope.get("registry") is None:
        return True
    claim = SemanticEnvelope.model_validate(envelope)
    cited = [*claim.evidence, *(item for role in claim.role_bindings for item in role.evidence)]
    storage = eng._require_started()
    sources: dict[str, MemoryRecord] = {}
    proven = set(valid_proof(record))
    erased: set[str] = set()
    for source_id in record.source.parents:
        source = await storage.get_record(source_id)
        if source is None and source_id in proven:
            erased.add(source_id)
            continue
        if (
            source is None
            or source.namespace != record.namespace
            or source.status is not RecordStatus.ACTIVATED
            or source.quarantined
            or not eng._consent_ok(source)
        ):
            return False
        inflated = eng._inflate_all([source], record.namespace)
        if not inflated:
            return False
        sources[source_id] = inflated[0]
    if erased and not proven & sources.keys():
        return False
    seen: set[str] = set()
    for item in cited:
        turn = item.turn
        if turn is None:
            continue
        if turn.source_id in erased:
            if item.span is not None and item.span.quote is not None:
                return False
            seen.add(turn.source_id)
            continue
        source = sources.get(turn.source_id)
        if source is None or source.version != turn.source_version:
            return False
        seen.add(turn.source_id)
        span = item.span
        if span is not None and (
            span.quote is None
            or not 0 <= span.start < span.end <= len(source.content)
            or source.content[span.start : span.end] != span.quote
        ):
            return False
    return seen == set(record.source.parents)
