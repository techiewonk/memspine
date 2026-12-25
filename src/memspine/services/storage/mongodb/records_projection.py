"""Advance and reset the records projection."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from memspine.clients.mongodb.driver import ASCENDING, ReturnDocument
from memspine.exceptions import RebuildUnavailableError, StorageError
from memspine.services.storage.mongodb.state import MongoState
from memspine.services.storage.mongodb.support import Doc, _iso
from memspine.services.storage.mongodb.views import _MongoRecordsTxView
from memspine.services.storage.records_port import (
    EntityIndexApplyBatch,
    RecordsAdvance,
    RecordsProjectionView,
)
from memspine.store.events import MemoryEvent

if TYPE_CHECKING:
    from memspine.clients.mongodb.driver import AsyncClientSession
    from memspine.services.storage.mongodb import MongoRecordsStore


class RecordsProjectionPart(MongoState):
    """Advance and reset the records projection."""

    async def _records_guard(self, session: AsyncClientSession) -> tuple[Doc, int]:
        """Write the prune/reset gate, then the records writer, before reading state."""
        reset = await self._c("entity_index_state").find_one_and_update(
            {"_id": "reset"},
            {"$inc": {"guard": 1}},
            return_document=ReturnDocument.AFTER,
            session=session,
        )
        if reset is None:
            raise StorageError("records projection state is not set up: call start() first")
        writer = await self._c("records_projection_state").find_one_and_update(
            {"_id": "writer"},
            {"$inc": {"guard": 1}},
            return_document=ReturnDocument.AFTER,
            session=session,
        )
        if writer is None:
            raise StorageError("records projection state is not set up: call start() first")
        return reset, int(writer["cursor"])

    async def _records_register(self, session: AsyncClientSession, reset: Doc, cursor: int) -> None:
        offset = await self._c("offsets").find_one(
            {"_id": "records"}, {"last_seq": 1}, session=session
        )
        if offset is not None:
            if int(offset["last_seq"]) != cursor:
                raise StorageError("records checkpoint differs from its certified cursor")
            return
        if int(reset.get("pruned_through", 0)) > 0 or cursor > 0:
            raise RebuildUnavailableError(
                "records projection cannot initialize after event history was pruned (D-45)"
            )
        await self._c("offsets").update_one(
            {"_id": "records"},
            {"$setOnInsert": {"last_seq": 0}},
            upsert=True,
            session=session,
        )

    async def initialize_records_projection(self) -> None:
        async def body(session: AsyncClientSession) -> None:
            await self._graph_source_guard(session)
            reset, cursor = await self._records_guard(session)
            await self._records_register(session, reset, cursor)

        await self._transaction(body)

    async def advance_records(
        self,
        target_seq: int,
        limit: int,
        apply_batch: Callable[[RecordsProjectionView, Sequence[MemoryEvent]], Awaitable[None]],
    ) -> RecordsAdvance:
        if target_seq < 0 or limit <= 0:
            raise ValueError("records projection target must be nonnegative and limit positive")

        async def body(session: AsyncClientSession) -> RecordsAdvance:
            await self._graph_source_guard(session)
            reset, cursor = await self._records_guard(session)
            await self._records_register(session, reset, cursor)
            docs = [
                doc
                async for doc in self._c("events").find(
                    {"_id": {"$gt": cursor, "$lte": target_seq}},
                    sort=[("_id", ASCENDING)],
                    limit=limit + 1,
                    session=session,
                )
            ]
            events = [self._doc_to_event(doc) for doc in docs[:limit]]
            view = _MongoRecordsTxView(cast("MongoRecordsStore", self), session)
            try:
                await apply_batch(view, events)
            finally:
                view.close()
            next_cursor = int(events[-1].seq or cursor) if events else cursor
            if next_cursor > cursor:
                await self._c("records_projection_state").update_one(
                    {"_id": "writer"}, {"$set": {"cursor": next_cursor}}, session=session
                )
                await self._c("offsets").update_one(
                    {"_id": "records"}, {"$set": {"last_seq": next_cursor}}, session=session
                )
            return RecordsAdvance(next_cursor, len(events), next_cursor >= target_seq)

        return await self._transaction(body)

    async def append_ephemeral_records(
        self,
        event: MemoryEvent,
        apply_batch: Callable[[RecordsProjectionView, Sequence[MemoryEvent]], Awaitable[None]],
        entity_apply: EntityIndexApplyBatch | None = None,
    ) -> MemoryEvent:
        raise StorageError("MongoDB records store does not support ephemeral event logs")

    async def reset_records_projection(self) -> None:
        async def body(session: AsyncClientSession) -> None:
            await self._graph_source_guard(session)
            reset, cursor = await self._records_guard(session)
            if int(reset.get("pruned_through", 0)) > 0:
                raise RebuildUnavailableError(
                    "records projection cannot reset after event history was pruned (D-45)"
                )
            await self._records_register(session, reset, cursor)
            await self._c("records").delete_many({}, session=session)
            await self._c("records_projection_membership").delete_many({}, session=session)
            await self._c("records_projection_state").update_one(
                {"_id": "writer"}, {"$set": {"cursor": 0}}, session=session
            )
            await self._c("offsets").update_one(
                {"_id": "records"},
                {"$set": {"last_seq": 0, "updated_at": _iso(datetime.now(UTC))}},
                session=session,
            )

        await self._transaction(body)
