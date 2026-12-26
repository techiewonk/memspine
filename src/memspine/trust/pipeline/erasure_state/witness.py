"""Proof of which write corrected which record, read from the events."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from memspine.config import constants
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.store.source_binding import source_binding
from memspine.trust.pipeline.erasure_state.markers import MARKER_MANIFEST


@dataclass(frozen=True)
class _CorrectionWitness:
    """Only the source identity needed to verify a predecessor restoration."""

    record_id: str
    namespace: str
    status: RecordStatus
    sender_id: str


def _correction_witness(record: MemoryRecord) -> _CorrectionWitness | None:
    sender = source_binding(record).sender_id
    if not sender or not sender.strip():
        return None
    return _CorrectionWitness(record.record_id, record.namespace, record.status, sender.strip())


def _correction_witness_from_write(
    snapshot: object, namespace: str, record_id: str
) -> _CorrectionWitness | None:
    """Read the canonical source identity without rebuilding its erased text or row."""
    if not isinstance(snapshot, dict):
        return None
    if snapshot.get("namespace") != namespace or snapshot.get("record_id") != record_id:
        return None
    source = snapshot.get("source")
    message = source.get("message") if isinstance(source, dict) else None
    sender = message.get("sender") if isinstance(message, dict) else None
    sender_id = sender.get("id") if isinstance(sender, dict) else None
    if not isinstance(sender_id, str) or not sender_id.strip():
        return None
    raw_status = snapshot.get("status")
    if not isinstance(raw_status, str):
        return None
    try:
        status = RecordStatus(raw_status)
    except ValueError:
        return None
    return _CorrectionWitness(record_id, namespace, status, sender_id.strip())


async def _erased_correction_witness(
    storage: Any, namespace: str, record_id: str
) -> _CorrectionWitness | None:
    """Use only a WRITE predating this identity's first irreversible manifest."""
    candidate: _CorrectionWitness | None = None
    after = 0
    while True:
        batch = await storage.read_events(after_seq=after, limit=1000)
        if not batch:
            return candidate
        for event in batch:
            if event.namespace != namespace:
                continue
            payload = event.payload
            if event.kind is EventKind.MARKER and payload.get("marker") == MARKER_MANIFEST:
                manifest = payload.get("manifest")
                ids = manifest.get("ids") if isinstance(manifest, dict) else None
                if isinstance(ids, dict) and record_id in (ids.get("record_ids") or []):
                    return candidate
            candidate = _advance_correction_witness(candidate, event, namespace, record_id)
        assert batch[-1].seq is not None
        after = batch[-1].seq


def _advance_correction_witness(
    candidate: _CorrectionWitness | None,
    event: MemoryEvent,
    namespace: str,
    record_id: str,
) -> _CorrectionWitness | None:
    payload = event.payload
    if event.kind is EventKind.WRITE:
        snapshot = payload.get("record")
        if isinstance(snapshot, dict) and snapshot.get("record_id") == record_id:
            # An invalid or scrubbed later snapshot must not borrow the
            # sender/status from an older valid WRITE.
            return (
                None
                if payload.get("redacted")
                else _correction_witness_from_write(snapshot, namespace, record_id)
            )
    elif event.kind is EventKind.DECAY_TRANSITION and payload.get("record_id") == record_id:
        delta = payload.get("set")
        if not isinstance(delta, dict) or set(delta) & {
            "status",
            "valid_to",
            "superseded_at",
            "evolve_to",
            "quarantined",
        }:
            # This recovery witness cannot prove a full current lifecycle from
            # a delta. A later full WRITE can establish it again.
            return None
    elif event.kind is EventKind.FORGET and payload.get("record_id") == record_id:
        return None
    return candidate


def _unmapped_message_claim(record: MemoryRecord | None) -> tuple[str, str] | None:
    """Only the public message ID and immutable write ID needed for an unmapped tombstone."""
    if record is None or not record.source.message:
        return None
    message_id = record.source.message.get("message_id")
    write_ids = [
        tag.removeprefix(constants.IDEM_TAG_PREFIX)
        for tag in record.tags
        if tag.startswith(constants.IDEM_TAG_PREFIX)
    ]
    if not isinstance(message_id, str) or not message_id or len(write_ids) != 1:
        return None
    return message_id, write_ids[0]


def _lifecycle_tuple(snapshot: dict[str, Any]) -> tuple[object, ...]:
    fingerprint = snapshot.get("fingerprint")
    envelope = fingerprint.get("envelope") if isinstance(fingerprint, dict) else None
    return (
        snapshot.get("status"),
        snapshot.get("evolve_to"),
        snapshot.get("valid_to"),
        snapshot.get("superseded_at"),
        envelope.get("status") if isinstance(envelope, dict) else None,
    )


def _restore_writes_preserve_lifecycle(
    writes: Sequence[tuple[int, dict[str, Any]]], restore_seq: int, current: dict[str, Any]
) -> bool:
    """Allow evidence/quote scrubs after restore, but no later lifecycle transition."""
    restored = next((snapshot for seq, snapshot in writes if seq == restore_seq), None)
    if restored is None:
        return False
    lifecycle = _lifecycle_tuple(restored)
    return _lifecycle_tuple(current) == lifecycle and all(
        _lifecycle_tuple(snapshot) == lifecycle for seq, snapshot in writes if seq > restore_seq
    )


def _record_evidence_sources(record: MemoryRecord) -> set[str]:
    """Source ids cited by a canonical semantic envelope plus persisted source parents."""
    cited = set(record.source.parents)
    raw = record.fingerprint.envelope
    if not isinstance(raw, dict):
        return cited
    collections: list[object] = [raw.get("evidence")]
    roles = raw.get("role_bindings")
    if isinstance(roles, list):
        collections.extend(role.get("evidence") for role in roles if isinstance(role, dict))
    for items in collections:
        if not isinstance(items, list):
            continue
        for evidence in items:
            if not isinstance(evidence, dict):
                continue
            turn = evidence.get("turn")
            source_id = turn.get("source_id") if isinstance(turn, dict) else None
            if isinstance(source_id, str) and source_id:
                cited.add(source_id)
    return cited
