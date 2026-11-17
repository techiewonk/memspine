"""RM59 property context: exact new bytes, absent legacy bytes and proof hashes."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import orjson
import pytest
from pydantic import ValidationError

from memspine.schemas.durable.semantic import PredicateTyping, SemanticEnvelope
from memspine.store.records import (
    MemoryRecord,
    RecordFingerprint,
    RestatementSupportProof,
    SourceInfo,
)
from memspine.store.source_binding import source_binding
from memspine.trust.restatement import claim_digest, valid_proof

FIXTURE = Path(__file__).parent / "fixtures" / "durable" / "rm59_legacy_property_envelope.json"
LEGACY_DIGEST = "35163c1c76795dec055c44ac7421853e47a33add0ba2f99a6cab4477d02fc2eb"


def _legacy() -> dict:
    return json.loads(FIXTURE.read_bytes())


def test_legacy_property_envelope_bytes_and_proof_digest_stay_equal() -> None:
    raw = _legacy()
    claim = SemanticEnvelope.model_validate(raw)
    assert claim.registry is not None and claim.registry.property_context is None
    dumped = claim.model_dump(mode="json", exclude_none=False)
    assert "property_context" not in dumped["registry"]
    assert orjson.dumps(dumped, option=orjson.OPT_SORT_KEYS) == orjson.dumps(
        raw, option=orjson.OPT_SORT_KEYS
    )
    assert "property_context" not in claim.model_dump(mode="python", exclude_none=False)["registry"]
    assert (
        "property_context" not in json.loads(claim.model_dump_json(exclude_none=False))["registry"]
    )
    assert claim_digest(raw) == claim_digest(dumped) == LEGACY_DIGEST

    record = MemoryRecord(
        namespace="tenant/alice",
        memory_type="semantic",
        content=claim.text,
        source=SourceInfo(role="derived", channel="extract_graph", parents=["source-1"]),
        fingerprint=RecordFingerprint(envelope=raw),
    )
    reopened = MemoryRecord.model_validate_json(record.model_dump_json())
    assert "property_context" not in reopened.fingerprint.envelope["registry"]
    assert claim_digest(reopened.fingerprint.envelope) == LEGACY_DIGEST


def test_new_property_context_changes_claim_digest_and_invalidates_prior_proof() -> None:
    legacy = _legacy()
    second = deepcopy(legacy["evidence"][0])
    second["turn"]["source_id"] = "source-2"
    restated = {
        **legacy,
        "evidence": [*legacy["evidence"], second],
        "parents": ["source-1", "source-2"],
    }
    assert claim_digest(restated) == LEGACY_DIGEST
    proof = RestatementSupportProof(claim_digest=LEGACY_DIGEST, source_ids=["source-1", "source-2"])

    def record(raw: dict) -> MemoryRecord:
        return MemoryRecord(
            namespace="tenant/alice",
            memory_type="semantic",
            content="claim",
            source=SourceInfo(
                role="derived", channel="extract_graph", parents=["source-1", "source-2"]
            ),
            fingerprint=RecordFingerprint(envelope=raw, restatement_support=proof),
        )

    assert valid_proof(record(restated)) == ("source-1", "source-2")
    books = deepcopy(restated)
    books["registry"]["property_context"] = {"count_scope": "books"}
    pens = deepcopy(restated)
    pens["registry"]["property_context"] = {"count_scope": "pens"}
    assert claim_digest(books) not in (None, LEGACY_DIGEST)
    assert claim_digest(pens) not in (None, LEGACY_DIGEST, claim_digest(books))
    assert valid_proof(record(books)) == ()
    assert valid_proof(record(pens)) == ()
    assert SemanticEnvelope.model_validate(books).model_dump(mode="json")["registry"][
        "property_context"
    ] == {"count_scope": "books"}


@pytest.mark.parametrize(
    "invalid",
    [
        {1: "books"},
        {"count_scope": 3},
        {"count_scope": True},
        {"count_scope": {"nested": "books"}},
    ],
)
def test_property_context_requires_strict_string_map(invalid: dict) -> None:
    raw = _legacy()["registry"]
    raw["property_context"] = invalid
    with pytest.raises(ValidationError):
        PredicateTyping.model_validate(raw)


def test_nonempty_property_context_requires_property_key() -> None:
    raw = _legacy()["registry"]
    raw["attribute_key"] = None
    raw["property_context"] = {"count_scope": "books"}
    with pytest.raises(ValidationError, match="property context requires an attribute key"):
        PredicateTyping.model_validate(raw)


def test_optional_context_does_not_change_source_binding_recipe() -> None:
    legacy = _legacy()
    present = deepcopy(legacy)
    present["registry"]["property_context"] = {"count_scope": "books"}
    base = MemoryRecord(
        record_id="source-1",
        namespace="tenant/alice",
        memory_type="episodic",
        content="I have 3 books.",
        source=SourceInfo(
            role="user",
            channel="messages",
            message={"message_id": "message-1", "sender": {"id": "alice"}},
        ),
    )
    old = base.model_copy(update={"fingerprint": RecordFingerprint(envelope=legacy)})
    new = base.model_copy(update={"fingerprint": RecordFingerprint(envelope=present)})
    assert source_binding(old) == source_binding(new)
