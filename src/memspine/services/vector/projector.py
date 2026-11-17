"""Vector projector: embeds WRITE events into the vector store (D0.1).

A projection like any other — rebuild re-embeds the full log (the E3 embedding
cache makes that cheap when content is unchanged).
"""

from __future__ import annotations

from collections.abc import Sequence

from memspine.services.embedding.base import EmbeddingService
from memspine.services.vector.base import VectorStore
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.projections.projector import Projector
from memspine.store.records import MemoryRecord

__all__ = ["VectorProjector"]


class VectorProjector(Projector):
    name = "vectors"

    def __init__(self, store: VectorStore, embedder: EmbeddingService) -> None:
        self._store = store
        self._embedder = embedder

    async def apply(self, event: MemoryEvent) -> None:
        if event.kind is EventKind.WRITE:
            record = MemoryRecord.model_validate(event.payload["record"])
            # R14-INDEXVIEW: an index text (write.index_view) is embedded; absent = the content
            text = event.payload.get("index_text")
            body = text if isinstance(text, str) and text else record.content
            [vector] = await self._embedder.embed([body])
            await self._store.upsert(
                record.record_id, record.namespace, self._embedder.embedder_id, vector
            )
        elif event.kind is EventKind.FORGET:
            # A forgotten memory must stop being retrievable (delete is
            # idempotent, so replay is safe).
            await self._store.delete(str(event.payload["record_id"]))

    async def reset(self) -> None:
        await self._store.delete_all()

    async def apply_replay_batch(self, events: Sequence[MemoryEvent]) -> None:
        scope_factory = getattr(self._store, "replay_scope", None)
        if scope_factory is not None:
            await self._apply_scoped_replay_batch(events, scope_factory)
            return
        # Old defer_writes/flush hooks have no ownership contract. In particular
        # we cannot end a pre-existing opaque hold and then acknowledge its rows.
        if getattr(self._store, "defer_writes", None) is not None:
            raise RuntimeError(
                "Vector store has legacy deferral hooks without replay_scope; "
                "provide an owned durable scope or a guarded immediate scope"
            )
        await super().apply_replay_batch(events)

    def begin_batch(self) -> None:
        # RM-160: stores that can hold their rows until a read or flush() (LanceDB) write
        # the batch in one table write; any other store writes per apply as before.
        defer = getattr(self._store, "defer_writes", None)
        if defer is not None:
            defer()

    async def flush(self) -> None:
        if getattr(self._store, "defer_writes", None) is None:
            return
        flush = getattr(self._store, "flush", None)
        if flush is not None:
            await flush()
