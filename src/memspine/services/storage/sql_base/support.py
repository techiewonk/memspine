"""Constants and small helpers shared by the store's parts."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncEngine

from memspine.exceptions import StorageError
from memspine.store.events import EventKind, MemoryEvent

# PostgreSQL sequences allocate before commit. Every event insert takes this
# transaction-scoped guard first, so no lower sequence can commit after a reader
# has certified a higher committed head. Rollback may leave a harmless gap.
_EVENT_APPEND_LOCK = "memory_events:append:global"


_ENTITY_RESET_GATE = "entity_index:reset_gate"


_ENTITY_GLOBAL_GATE = "entity_index:global_offset"


# Purge has no caller page budget; one fixed global page keeps the transaction
# bounded while allowing a newly certified pending marker to release retention.
_ENTITY_PURGE_PREFIX_PAGE = 1024


_RECORDS_WRITER_LOCK = "records:projection:writer"


_RECORD_EPHEMERAL_KINDS = frozenset(
    {
        EventKind.WRITE,
        EventKind.FORGET,
        EventKind.DECAY_TRANSITION,
        EventKind.RETRIEVE,
        EventKind.FEEDBACK,
        EventKind.SESSION,
    }
)


def _ephemeral_record_event(event: MemoryEvent) -> bool:
    return event.kind in _RECORD_EPHEMERAL_KINDS or (
        event.kind is EventKind.MARKER
        and event.payload.get("marker") in {"erasure_manifest", "erasure_release"}
    )


def _ephemeral_entity_event(event: MemoryEvent) -> bool:
    return event.kind is EventKind.MARKER and event.payload.get("marker") in {
        "entity_index.merge",
        "entity_index.alias",
        "entity_index.link",
    }


def _append_erased_ids(event: MemoryEvent) -> tuple[str, ...]:
    """Canonical ID-only tombstones installed beside an irreversible append."""
    if event.kind is EventKind.FORGET and bool(event.payload.get("hard")):
        record_id = event.payload.get("record_id")
        if not isinstance(record_id, str) or not record_id:
            raise StorageError("hard FORGET requires a nonempty record_id")
        return (record_id,)
    if event.kind is not EventKind.MARKER or event.payload.get("marker") != "erasure_manifest":
        return ()
    manifest = event.payload.get("manifest")
    ids = manifest.get("ids") if isinstance(manifest, Mapping) else None
    raw = ids.get("record_ids") if isinstance(ids, Mapping) else None
    if raw is None:
        return ()
    if not isinstance(raw, list) or any(not isinstance(item, str) or not item for item in raw):
        raise StorageError("erasure manifest has invalid record ids")
    return tuple(dict.fromkeys(raw))


_ENTITY_KINDS = (
    EventKind.WRITE,
    EventKind.FORGET,
    EventKind.MARKER,
    EventKind.DECAY_TRANSITION,
    EventKind.REGISTRY_ERASURE_FENCE,
)


def _iso(ts: datetime) -> str:
    return ts.astimezone(UTC).isoformat()


def _parse_ts(raw: str) -> datetime:
    return datetime.fromisoformat(raw)


class SqlClient(Protocol):
    """The one capability the storage base needs from its client (D-24)."""

    @property
    def engine(self) -> AsyncEngine: ...

    async def health(self, deadline_s: float) -> bool: ...
