"""Episodic memory package (M13.2): timeline + session reads.

Writes need no special path — episodic records flow through the ordinary
write door (Engine.write / working-memory page-outs). This package owns the
*reads* that make episodic episodic: chronological timelines and derived
sessions. Consolidation (M2) consumes both from the pipelines.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import ClassVar, Protocol

from memspine.config.constants import SESSION_GAP_MINUTES
from memspine.memories.base import BaseMemory
from memspine.memories.episodic.sessions import Session, detect_sessions
from memspine.memories.episodic.timeops import sort_timeline, within
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.trust.visibility import visible_to

__all__ = ["EpisodicMemory"]


class EpisodicStore(Protocol):
    """The storage slice episodic reads need (ports & adapters, D-22)."""

    async def list_records(
        self, namespace: str, memory_type: str | None = None
    ) -> list[MemoryRecord]: ...


class EpisodicMemory(BaseMemory):
    name: ClassVar[str] = "episodic"

    def __init__(self, storage: EpisodicStore) -> None:
        self._storage = storage

    async def _active(self, namespace: str) -> list[MemoryRecord]:
        """Timelines and sessions expose only live episodes — DELETED and
        QUARANTINED (E1) records never reach a narrative-building caller,
        matching the search()/assemble() quarantine gate."""
        records = await self._storage.list_records(namespace, "episodic")
        return [
            record
            for record in records
            if record.status is not RecordStatus.DELETED and not record.quarantined
        ]

    async def timeline(
        self,
        namespace: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[MemoryRecord]:
        """Chronological (event-time) episodic records, optionally windowed."""
        return sort_timeline(within(await self._active(namespace), start, end))

    async def sessions(
        self, namespace: str, gap_minutes: int = SESSION_GAP_MINUTES, viewer: str | None = None
    ) -> list[Session]:
        """Derived session boundaries over the namespace's episodic timeline."""
        turns = await self._active(namespace)
        if viewer is not None:
            turns = [r for r in turns if visible_to(r, viewer)]
        return detect_sessions(turns, timedelta(minutes=gap_minutes))
