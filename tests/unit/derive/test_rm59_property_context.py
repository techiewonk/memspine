"""RM59: canonical property context survives the validated producer boundary."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from memspine.core.claim_classification import ClaimClass, classify_claim
from memspine.derive.information.extract.non_generative_facts import (
    CompiledFactStage,
    FactStageResult,
    GroundedFactCandidate,
    compile_grounded_facts,
)
from memspine.schemas.durable import Evidence, OwnerScope, SemanticEnvelope, Span, TurnRef
from memspine.store.records import MemoryRecord, RecordFingerprint, SourceInfo

NS = "tenant/alice"
SCOPE = OwnerScope(tenant="tenant", owner=NS)


def _attempt(
    predicate: str,
    key: str,
    amount: str,
    *,
    unit: str | None = None,
    context: dict[str, str] | None = None,
) -> tuple[CompiledFactStage, MemoryRecord, dict[str, str], GroundedFactCandidate]:
    content = f"I have {amount} {unit or ''} {key}."
    source = MemoryRecord(
        record_id="source-1",
        namespace=NS,
        memory_type="episodic",
        content=content,
        valid_from=datetime(2026, 1, 1, tzinfo=UTC),
        recorded_at=datetime(2026, 1, 1, tzinfo=UTC),
        source=SourceInfo(
            role="user",
            channel="messages",
            message={"message_id": "message-1", "sender": {"id": "alice"}},
        ),
    )
    evidence = Evidence(
        role="support",
        turn=TurnRef(source_id=source.record_id, source_version=source.version, seg_index=0),
        span=Span(start=0, end=len(content), quote=content),
        source_family="alice",
    )
    interpreted = context or {}
    candidate = GroundedFactCandidate(
        scope=SCOPE,
        subject="alice",
        predicate=predicate,
        object=amount,
        object_kind="number",
        modality="asserted",
        assertion_owner="alice",
        evidence=evidence,
        attribute_key=key,
        amount=Decimal(amount),
        unit=unit,
        context=interpreted,
        cardinality_scope={"valid_time": "now", "context": "source"},
        producer_revision="rm59-fixture:1",
    )
    out = compile_grounded_facts(FactStageResult(facts=(candidate,)), [source], SCOPE)
    return out, source, interpreted, candidate


def _compile(
    predicate: str,
    key: str,
    amount: str,
    *,
    unit: str | None = None,
    context: dict[str, str] | None = None,
) -> tuple[SemanticEnvelope, MemoryRecord, dict[str, str]]:
    out, source, interpreted, _candidate = _attempt(
        predicate, key, amount, unit=unit, context=context
    )
    assert not out.unresolved and len(out.envelopes) == 1, out
    return out.envelopes[0], source, interpreted


def test_valid_count_property_context_is_persisted_and_factual() -> None:
    claim, source, interpreted = _compile(
        "has_quantity", "item_count", "3", context={"count_scope": "books"}
    )
    assert claim.registry is not None
    assert claim.registry.property_context == {"count_scope": "books"}
    interpreted["count_scope"] = "changed after compilation"
    assert claim.registry.property_context == {"count_scope": "books"}
    record = MemoryRecord(
        namespace=NS,
        memory_type="semantic",
        content=claim.text,
        entity="alice",
        attribute="has_quantity",
        source=SourceInfo(role="derived", channel="extract_graph", parents=[source.record_id]),
        fingerprint=RecordFingerprint(envelope=claim.model_dump(mode="json")),
    )
    reopened = MemoryRecord.model_validate_json(record.model_dump_json())
    assert reopened.fingerprint.envelope["registry"]["property_context"] == {"count_scope": "books"}
    assert classify_claim(reopened) is ClaimClass.FACT


def test_producer_copies_validated_candidate_context() -> None:
    out, _source, _interpreted, candidate = _attempt(
        "has_quantity", "item_count", "3", context={"count_scope": "books"}
    )
    assert len(out.envelopes) == 1 and out.envelopes[0].registry is not None
    assert isinstance(candidate.context, dict)
    candidate.context["count_scope"] = "pens"
    assert out.envelopes[0].registry.property_context == {"count_scope": "books"}


@pytest.mark.parametrize("unit,capacity_kind", [("L", "volume"), ("GB", "data")])
def test_valid_capacity_context_compiles_and_reopens_as_fact(unit: str, capacity_kind: str) -> None:
    claim, source, _ = _compile(
        "has_measurement",
        "capacity",
        "10",
        unit=unit,
        context={"capacity_kind": capacity_kind},
    )
    assert claim.registry is not None
    assert claim.registry.property_context == {"capacity_kind": capacity_kind}
    record = MemoryRecord(
        namespace=NS,
        memory_type="semantic",
        content=claim.text,
        entity="alice",
        attribute="has_measurement",
        source=SourceInfo(role="derived", channel="extract_graph", parents=[source.record_id]),
        fingerprint=RecordFingerprint(envelope=claim.model_dump(mode="json")),
    )
    assert (
        classify_claim(MemoryRecord.model_validate_json(record.model_dump_json()))
        is ClaimClass.FACT
    )


@pytest.mark.parametrize(
    "predicate,key,amount,unit,context",
    [
        ("has_quantity", "item_count", "-3", None, {"count_scope": "books"}),
        ("has_quantity", "item_count", "3.5", None, {"count_scope": "books"}),
        ("has_quantity", "item_count", "3", None, {}),
        ("has_measurement", "capacity", "10", "L", {"capacity_kind": "data"}),
        ("has_measurement", "capacity", "10", "L", {}),
    ],
)
def test_invalid_property_context_or_value_stays_unresolved_at_writer(
    predicate: str, key: str, amount: str, unit: str | None, context: dict[str, str]
) -> None:
    out, _source, _, _candidate = _attempt(predicate, key, amount, unit=unit, context=context)
    assert not out.envelopes
    assert out.unresolved[0].reason == "semantic_validation_failed"
