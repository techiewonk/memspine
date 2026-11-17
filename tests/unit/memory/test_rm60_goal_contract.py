"""RM60 explicit goal relationship contract."""

from datetime import UTC, datetime
from hashlib import sha256

import pytest

from memspine.memories.prospective.watches import make_watch_record
from memspine.store.events import canonical_payload
from memspine.store.goal_contracts import ClaimEndpointRef, GoalWatchTrigger, SourceSnapshotRef
from memspine.store.records import MemoryRecord, RecordFingerprint, SourceInfo
from memspine.store.source_binding import source_binding


def test_goal_watch_is_typed_and_never_due_by_age() -> None:
    ref = ClaimEndpointRef(
        namespace="tenant",
        record_id="goal",
        version=1,
        source_binding_hash="0" * 16,
        envelope_sha256="1" * 64,
        occurrence_id="occ",
        assertion_key_digest="ak",
    )
    watch = make_watch_record(
        "tenant",
        "Tell me when achieved",
        goal=ref,
    )
    assert watch.fingerprint.goal_watch == GoalWatchTrigger(goal=ref)
    assert (
        GoalWatchTrigger.model_validate_json(watch.fingerprint.goal_watch.model_dump_json())
        == watch.fingerprint.goal_watch
    )
    from memspine.memories.prospective.triggers import due_watches

    assert due_watches([watch], datetime.max.replace(tzinfo=UTC)) == []
    with pytest.raises(ValueError, match="unkeyed prospective"):
        MemoryRecord(
            namespace="tenant",
            memory_type="semantic",
            content="bad",
            fingerprint=RecordFingerprint(goal_watch=GoalWatchTrigger(goal=ref)),
        )
    from memspine.exceptions import ConflictError

    with pytest.raises(ConflictError, match="ONE trigger"):
        make_watch_record("tenant", "ambiguous", goal=ref, due_at=datetime.now(UTC))


def test_legacy_fingerprint_serialization_has_no_new_nulls() -> None:
    record = MemoryRecord(
        record_id="legacy-1",
        namespace="ns",
        memory_type="episodic",
        content="A simple source",
        valid_from=datetime(2026, 1, 1, tzinfo=UTC),
        recorded_at=datetime(2026, 1, 1, tzinfo=UTC),
        source=SourceInfo(role="user", message_id="m1"),
        fingerprint=RecordFingerprint(content="fixed"),
    )
    fp = record.model_dump(mode="json")["fingerprint"]
    assert "goal_watch" not in fp
    assert "goal_fulfilment" not in fp
    # Pinned by the e406 baseline probe, including every serialized byte.
    assert sha256(canonical_payload(record.model_dump(mode="json"))).hexdigest() == (
        "e271f3d2ab0926b91f4e50f552563ca16f7a05edbfc17650d7568224feab8b8f"
    )
    assert source_binding(record).binding_hash == "86c08c147b9bb263"


def test_legacy_watch_keeps_fingerprint_unset() -> None:
    when = datetime(2026, 1, 1, tzinfo=UTC)
    watch = make_watch_record("tenant", "Remind me", due_at=when, recorded_at=when)
    assert "fingerprint" not in watch.model_fields_set
    assert "fingerprint" not in watch.model_dump(mode="json", exclude_unset=True)
    expected = MemoryRecord(
        namespace="tenant",
        memory_type="prospective",
        content="Remind me",
        entity=None,
        attribute=None,
        valid_from=when,
        recorded_at=when,
        source=SourceInfo(role="user"),
    )
    assert canonical_payload(watch.model_dump(mode="json", exclude_unset=True)) == (
        canonical_payload(expected.model_dump(mode="json", exclude_unset=True))
    )


def test_raw_source_ref_round_trips() -> None:
    ref = SourceSnapshotRef(
        namespace="tenant",
        record_id="source",
        version=1,
        source_binding_hash="0" * 16,
        envelope_sha256=None,
    )
    assert SourceSnapshotRef.model_validate_json(ref.model_dump_json()) == ref
