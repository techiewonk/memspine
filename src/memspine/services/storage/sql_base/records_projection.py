"""Advance and reset the records projection."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from memspine.exceptions import RebuildUnavailableError, StorageError
from memspine.services.storage.entity_index_tables import (
    entity_index_namespaces,
    entity_index_state,
    entity_index_table,
)
from memspine.services.storage.records_port import (
    EntityIndexApplyBatch,
    RecordsAdvance,
    RecordsProjectionView,
)
from memspine.services.storage.sql_base.state import SqlState
from memspine.services.storage.sql_base.support import _RECORDS_WRITER_LOCK, _iso
from memspine.services.storage.sql_base.views import _SqlEntityIndexView, _SqlRecordsView
from memspine.services.storage.sqlite.schema import (
    memory_events,
    memory_records,
    projector_offsets,
    record_projection_visibility,
    records_projection_state,
)
from memspine.store.entity_pin import PinPreconditionError, needs_pin_proof
from memspine.store.events import EventLogMode, MemoryEvent

if TYPE_CHECKING:
    from memspine.services.storage.sql_base import SqlStorage


class RecordsProjectionPart(SqlState):
    """Advance and reset the records projection."""

    async def _records_writer_lock(self, conn: AsyncConnection) -> None:
        """Called after the reset gate (and append guard for ordered folds)."""
        if self._is_postgres:
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": _RECORDS_WRITER_LOCK},
            )

    async def _ephemeral_next_seq_on(self, conn: AsyncConnection) -> int:
        """Reserve one durable current-state seq under the existing native writer lock."""
        stmt = self._insert(records_projection_state).values(id=1, cursor=0)
        await conn.execute(stmt.on_conflict_do_nothing(index_elements=["id"]))
        current = await conn.scalar(
            select(records_projection_state.c.cursor)
            .where(records_projection_state.c.id == 1)
            .with_for_update()
        )
        assert current is not None
        next_seq = int(current) + 1
        await conn.execute(
            records_projection_state.update()
            .where(records_projection_state.c.id == 1)
            .values(cursor=next_seq)
        )
        return next_seq

    async def _records_register(self, conn: AsyncConnection) -> int:
        stmt = self._insert(records_projection_state).values(id=1, cursor=0)
        await conn.execute(stmt.on_conflict_do_nothing(index_elements=["id"]))
        cursor = await conn.scalar(
            select(records_projection_state.c.cursor).where(records_projection_state.c.id == 1)
        )
        assert cursor is not None
        offset = await conn.scalar(
            select(projector_offsets.c.last_seq).where(
                projector_offsets.c.projector_name == "records"
            )
        )
        if offset is None:
            pruned = await conn.scalar(
                select(entity_index_state.c.pruned_seq).where(entity_index_state.c.id == 1)
            )
            if int(pruned or 0) > 0 or int(cursor) > 0:
                raise RebuildUnavailableError(
                    "records projection cannot initialize after event history was pruned (D-45)"
                )
            offset_stmt = self._insert(projector_offsets).values(
                projector_name="records", last_seq=0, updated_at=_iso(datetime.now(UTC))
            )
            await conn.execute(
                offset_stmt.on_conflict_do_nothing(index_elements=["projector_name"])
            )
        elif int(offset) != int(cursor):
            raise StorageError("records checkpoint differs from its certified cursor")
        return int(cursor)

    async def initialize_records_projection(self) -> None:
        if self._mode is EventLogMode.EPHEMERAL:
            return
        async with self._client.engine.begin() as conn:
            await self._source_then_entity_lock(conn, None, exclusive=True)
            await self._records_writer_lock(conn)
            await self._records_register(conn)

    def _records_committed(self, view: _SqlRecordsView) -> None:
        for record_id, present in view.record_presence.items():
            self._forget_listed(record_id)
            if present:
                self._deleted_ids.discard(record_id)
            else:
                self._deleted_ids.add(record_id)

    async def advance_records(
        self,
        target_seq: int,
        limit: int,
        apply_batch: Callable[[RecordsProjectionView, Sequence[MemoryEvent]], Awaitable[None]],
    ) -> RecordsAdvance:
        if self._mode is EventLogMode.EPHEMERAL:
            raise StorageError("ephemeral records use append_ephemeral_records")
        if target_seq < 0 or limit <= 0:
            raise ValueError("records projection target must be nonnegative and limit positive")
        async with self._client.engine.begin() as conn:
            await self._source_then_entity_lock(conn, None)
            await self._records_writer_lock(conn)
            cursor = await self._records_register(conn)
            rows = (
                await conn.execute(
                    select(memory_events)
                    .where(memory_events.c.seq > cursor, memory_events.c.seq <= target_seq)
                    .order_by(memory_events.c.seq)
                    .limit(limit + 1)
                )
            ).all()
            batch = [self._row_to_event(row._mapping) for row in rows[:limit]]
            view = _SqlRecordsView(cast("SqlStorage", self), conn)
            try:
                await apply_batch(view, batch)
            finally:
                view.close()
            next_cursor = int(batch[-1].seq or cursor) if batch else cursor
            if next_cursor > cursor:
                await conn.execute(
                    records_projection_state.update()
                    .where(records_projection_state.c.id == 1)
                    .values(cursor=next_cursor)
                )
                await conn.execute(
                    projector_offsets.update()
                    .where(projector_offsets.c.projector_name == "records")
                    .values(last_seq=next_cursor, updated_at=_iso(datetime.now(UTC)))
                )
            receipt = RecordsAdvance(next_cursor, len(batch), next_cursor >= target_seq)
        self._records_committed(view)
        return receipt

    async def append_ephemeral_records(
        self,
        event: MemoryEvent,
        apply_batch: Callable[[RecordsProjectionView, Sequence[MemoryEvent]], Awaitable[None]],
        entity_apply: EntityIndexApplyBatch | None = None,
    ) -> MemoryEvent:
        if self._mode is not EventLogMode.EPHEMERAL or event.seq is not None:
            raise StorageError("ephemeral records door requires a fresh event in ephemeral mode")
        if needs_pin_proof(event) and entity_apply is None:
            raise PinPreconditionError("entity pin requires atomic entity projection")
        async with self._ephemeral_records_lock:
            async with self._client.engine.begin() as conn:
                await self._source_then_entity_lock(conn, None)
                await self._guard_event_append(conn)
                if entity_apply is not None:
                    await self._entity_lock(conn, event.namespace)
                await self._records_writer_lock(conn)
                projected = event.model_copy(
                    update={"seq": await self._ephemeral_next_seq_on(conn)}
                )
                assert projected.seq is not None
                await self._record_append_fence_on(conn, projected)
                projected = await self._guard_pin_on(conn, projected)
                assert projected.seq is not None
                view = _SqlRecordsView(cast("SqlStorage", self), conn)
                try:
                    await apply_batch(view, [projected])
                finally:
                    view.close()
                if entity_apply is not None:
                    entity_view = _SqlEntityIndexView(
                        cast("SqlStorage", self),
                        conn,
                        projected.namespace,
                        self.entity_index_store(),
                    )
                    effects = await entity_apply(entity_view, [projected])
                    scan, cursor, revision = await self._entity_namespace(conn, projected.namespace)
                    if scan > projected.seq or cursor > projected.seq:
                        raise StorageError("ephemeral entity cursor exceeds accepted sequence")
                    pending = await conn.scalar(
                        select(func.min(entity_index_table.c.seq)).where(
                            entity_index_table.c.namespace == projected.namespace,
                            entity_index_table.c.kind == "pending_positive",
                        )
                    )
                    if pending is not None:
                        raise StorageError("ephemeral entity fold left an unbacked positive")
                    stmt = self._insert(entity_index_namespaces).values(
                        namespace=projected.namespace,
                        scan_cursor=projected.seq,
                        cursor=projected.seq,
                        revision=revision + int(effects.changed),
                    )
                    await conn.execute(
                        stmt.on_conflict_do_update(
                            index_elements=["namespace"],
                            set_={
                                "scan_cursor": projected.seq,
                                "cursor": projected.seq,
                                "revision": revision + int(effects.changed),
                            },
                        )
                    )
            self._ephemeral_seq = projected.seq
            self._records_committed(view)
            return projected

    async def reset_records_projection(self) -> None:
        if self._mode is EventLogMode.EPHEMERAL:
            raise RebuildUnavailableError("ephemeral event log has no replayable history")
        async with self._client.engine.begin() as conn:
            await self._source_then_entity_lock(conn, None, exclusive=True)
            await self._records_writer_lock(conn)
            pruned = await conn.scalar(
                select(entity_index_state.c.pruned_seq).where(entity_index_state.c.id == 1)
            )
            if int(pruned or 0) > 0:
                raise RebuildUnavailableError(
                    "records projection cannot reset after event history was pruned (D-45)"
                )
            await self._records_register(conn)
            await conn.execute(delete(memory_records))
            await conn.execute(delete(record_projection_visibility))
            await conn.execute(
                records_projection_state.update()
                .where(records_projection_state.c.id == 1)
                .values(cursor=0)
            )
            await conn.execute(
                projector_offsets.update()
                .where(projector_offsets.c.projector_name == "records")
                .values(last_seq=0, updated_at=_iso(datetime.now(UTC)))
            )
        self._listed.clear()
        self._deleted_ids.clear()
