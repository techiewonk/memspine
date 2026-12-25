"""The built-in rule miner reports only an actual empty extraction attempt."""

from __future__ import annotations

import pytest

from memspine.derive.information.extract.non_generative_facts import (
    FactStageResult,
    UnresolvedAnnotation,
    mine_grounded_facts,
)
from memspine.schemas.durable.common import OwnerScope
from memspine.schemas.durable.ingestion import IngestionSourceSnapshot
from memspine.store.records import MemoryRecord, SourceInfo

SCOPE = OwnerScope(tenant="tenant", owner="tenant/alice")


def _record(content: str, *, role: str = "user") -> MemoryRecord:
    return MemoryRecord(
        record_id="record-1",
        namespace="tenant/alice",
        memory_type="episodic",
        content=content,
        source=SourceInfo(
            role=role,
            channel="messages",
            message={"message_id": "message-1", "sender": {"id": "alice"}},
        ),
    )


def test_assessment_requires_eligible_nonempty_attempt_without_candidate() -> None:
    assert mine_grounded_facts(_record("Eu moro em Lisboa."), SCOPE).extraction_assessment == (
        "no_supported_rule"
    )
    assert mine_grounded_facts(_record("Hello, how are you?"), SCOPE).extraction_assessment == (
        "no_supported_rule"
    )
    for record in (
        _record(""),
        _record("   "),
        _record("I live in Lisbon."),
        _record("I grew up in Porto."),
        _record("Eu moro em Lisboa.", role="assistant"),
        _record("I work for Acme—correction, I meant Contoso."),
    ):
        assert mine_grounded_facts(record, SCOPE).extraction_assessment == "unknown"
    assert FactStageResult().extraction_assessment == "unknown"


def _source() -> IngestionSourceSnapshot:
    return IngestionSourceSnapshot(
        namespace="tenant/alice",
        record_id="record-1",
        source_id="record-1",
        source_version=1,
        content_hash="hash",
        sender="alice",
        role="user",
    )


def test_attempt_variant_cannot_contain_semantic_candidate_fields() -> None:
    source = _source()
    report = UnresolvedAnnotation.no_supported_rule(
        source, content_length=len("Olá 🙂"), policy_revision="policy:1"
    )
    assert report.span is not None
    assert report.span.end == len("Olá 🙂")
    assert report.attribute is None and report.value is None and report.span.quote is None
    assert UnresolvedAnnotation.model_validate(report.model_dump()).kind == "extraction_attempt"
    with pytest.raises(ValueError, match="without a claim"):
        UnresolvedAnnotation.model_validate({**report.model_dump(), "value": "Lisboa"})
    with pytest.raises(ValueError, match="extraction attempt"):
        UnresolvedAnnotation.model_validate({**report.model_dump(), "kind": "candidate"})


@pytest.mark.parametrize(
    "span",
    [
        {"start": 0, "end": 5, "quote": "Olá 🙂"},
        {"start": 0, "end": 5, "quote": ""},
        {"start": 2, "end": 5, "quote": None},
        {"start": 0, "end": 0, "quote": None},
        {"start": 0, "end": -1, "quote": None},
    ],
)
def test_malformed_attempt_span_is_rejected_on_construction_and_read(
    span: dict[str, object],
) -> None:
    valid = UnresolvedAnnotation.no_supported_rule(
        _source(), content_length=len("Olá 🙂"), policy_revision="policy:1"
    )
    payload = {**valid.model_dump(), "span": span}
    with pytest.raises(ValueError):
        UnresolvedAnnotation(**payload)
    with pytest.raises(ValueError):
        UnresolvedAnnotation.model_validate(payload)


def test_legacy_candidate_span_keeps_its_quote_and_offset() -> None:
    legacy = UnresolvedAnnotation(
        source=_source(),
        reason="unsupported_predicate",
        attribute="origin",
        value="Porto",
        span={"start": 2, "end": 7, "quote": "Porto"},
        producer_revision="personal-rules:1",
    )
    assert legacy.kind == "candidate"
    assert UnresolvedAnnotation.model_validate(legacy.model_dump()) == legacy
