"""Source snapshots, exclusions and claim tags of a window's messages (pure functions)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from memspine.core.window import Window
from memspine.schemas.durable.ingestion import AnnotationBatch, IngestionSourceSnapshot
from memspine.store.events import fingerprint_payload
from memspine.store.records import MemoryRecord


def _excluded(window: Window | None, member_ids: Sequence[str]) -> list[str]:
    """TI-1: the window's turns that were not live members (quarantined, role-blocked ...)."""
    if window is None:
        return []
    live = set(member_ids)
    return [t.record_id for t in window.turns if t.record_id not in live]


def _evidence_sources(envelope: Any) -> list[str]:
    """The distinct source records an envelope's evidence cites, in order."""
    return list(
        dict.fromkeys(
            evidence.turn.source_id for evidence in envelope.evidence if evidence.turn is not None
        )
    )


def _claim_object_tags(envelope: Any) -> list[str]:
    """ADR-088/089 (RM-22 F1): the graph-edge tags of a rules claim whose registry object is
    an entity (``rel:``, ``dst:``, ``dst_type:``, ``entity_type:``), so the entity index links
    the object and the edge compiler binds the object role from the claim. A text, number or
    temporal object, or a claim without registry typing, adds none."""
    typing = envelope.registry
    obj = envelope.object
    if typing is None or typing.object_kind != "entity" or obj is None or not obj.surface.strip():
        return []
    tags = [f"rel:{typing.predicate}", f"dst:{obj.surface}", f"entity_type:{typing.subject_type}"]
    if typing.object_entity_type is not None:
        tags.append(f"dst_type:{typing.object_entity_type}")
    return tags


def _known_horizon(records: Sequence[MemoryRecord]) -> int | None:
    """Inclusive maximum canonical WRITE seq among the source snapshots in one window."""
    values = [record.fingerprint.source_seq for record in records]
    if not values or any(value is None for value in values):
        return None
    return max(int(value) for value in values if value is not None)


def _known_batch_horizon(windows: Sequence[Sequence[MemoryRecord]]) -> tuple[int, bool]:
    """Safe shared cutoff for one batched prompt; unknown sources fail closed at zero."""
    horizons = [_known_horizon(records) for records in windows]
    if not horizons or any(value is None for value in horizons):
        return 0, True
    resolved = [int(value) for value in horizons if value is not None]
    return min(resolved), len(set(resolved)) > 1


def _snapshot_matches(snapshot: Mapping[str, Any] | None, record: MemoryRecord) -> bool:
    """Whether a live record is still exactly the version its membership snapshot pinned."""
    return snapshot is not None and (
        int(snapshot.get("source_version", -1)) == record.version
        and snapshot.get("content_hash") == fingerprint_payload({"content": record.content})
    )


def _generation(snapshots: Mapping[str, Mapping[str, Any]] | None, record_id: str) -> int:
    snapshot = snapshots.get(record_id) if snapshots is not None else None
    return int(snapshot.get("erasure_generation", 0)) if snapshot is not None else 0


def _source_snapshot(
    record: MemoryRecord, snapshots: Mapping[str, Mapping[str, Any]] | None
) -> IngestionSourceSnapshot:
    """The source fence of one live window input (the annotation batch's binding)."""
    message = record.source.message or {}
    sender = message.get("sender") if isinstance(message, dict) else None
    return IngestionSourceSnapshot(
        namespace=record.namespace,
        record_id=record.record_id,
        source_id=record.record_id,
        source_version=record.version,
        content_hash=fingerprint_payload({"content": record.content}),
        sender=sender.get("id") if isinstance(sender, dict) else None,
        role=record.source.role,
        source_at=record.source_at,
        erasure_generation=_generation(snapshots, record.record_id),
    )


def _excluded_batches(
    excluded: Sequence[str],
    snapshots: Mapping[str, Mapping[str, Any]] | None,
    producer_revision: str,
) -> list[AnnotationBatch]:
    """RM-143 (c): an explicit empty batch for every source of the item that is not a live
    input, so the batches cover exactly the effect identity's sources."""
    out: list[AnnotationBatch] = []
    for record_id in dict.fromkeys(excluded):
        snapshot = snapshots.get(record_id) if snapshots is not None else None
        if snapshot is None:
            continue  # no membership (no outbox): no effect identity to match
        out.append(
            AnnotationBatch(
                source=IngestionSourceSnapshot.model_validate(snapshot),
                producer_revision=producer_revision,
            )
        )
    return out


def _conversation_id(record: MemoryRecord) -> str | None:
    """Canonical conversation boundary, absent on pre-metadata/raw records."""
    message = record.source.message
    value = message.get("conversation_id") if isinstance(message, dict) else None
    return value if isinstance(value, str) and value else None


def _session_id(record: MemoryRecord) -> str | None:
    """A stored turn's session: the message envelope's, else the episodic session key."""
    message = record.source.message
    value = message.get("session_id") if isinstance(message, dict) else None
    if isinstance(value, str) and value:
        return value
    return record.source.message_id or None
