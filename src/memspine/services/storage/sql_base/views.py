"""Views a projection callback gets inside the open transaction."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from memspine.exceptions import StorageError
from memspine.services.storage.entity_index_tables import (
    EntityIndexRow,
    SqlEntityIndexStore,
    entity_index_table,
)
from memspine.services.storage.sqlite.schema import (
    memory_events,
    memory_records,
    record_append_erasure_fence,
    record_projection_visibility,
)
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import MemoryRecord

if TYPE_CHECKING:
    from memspine.services.storage.sql_base import SqlStorage


class _SqlEntityIndexView:
    """A projection callback's only SQL view, bound to its writer transaction."""

    def __init__(
        self, storage: SqlStorage, conn: AsyncConnection, namespace: str, index: SqlEntityIndexStore
    ) -> None:
        self._storage = storage
        self._conn = conn
        self._namespace = namespace
        self._index = index

    def _check(self, namespace: str) -> None:
        if namespace != self._namespace:
            raise StorageError("entity-index callback crossed its namespace")

    async def put(self, rows: Sequence[EntityIndexRow]) -> None:
        for row in rows:
            self._check(row.namespace)
        await self._index.put_on(self._conn, rows)

    async def select(
        self,
        namespace: str,
        kind: str,
        *,
        key: str | None = None,
        entity_id: str | None = None,
        ref: str | None = None,
        match: str | None = None,
    ) -> list[EntityIndexRow]:
        self._check(namespace)
        return await self._index.select_on(
            self._conn, namespace, kind, key=key, entity_id=entity_id, ref=ref, match=match
        )

    async def delete(
        self,
        namespace: str,
        kind: str,
        *,
        key: str | None = None,
        entity_id: str | None = None,
        ref: str | None = None,
    ) -> None:
        self._check(namespace)
        await self._index.delete_on(
            self._conn, namespace, kind, key=key, entity_id=entity_id, ref=ref
        )

    async def get_record(self, record_id: str) -> MemoryRecord | None:
        row = (
            await self._conn.execute(
                select(memory_records).where(
                    memory_records.c.record_id == record_id,
                    memory_records.c.namespace == self._namespace,
                )
            )
        ).first()
        return self._storage._row_to_record(row._mapping) if row is not None else None

    async def pending_events(self, limit: int) -> list[MemoryEvent]:
        if limit <= 0:
            return []
        pending = (
            await self._conn.execute(
                select(entity_index_table.c.seq)
                .where(
                    entity_index_table.c.namespace == self._namespace,
                    entity_index_table.c.kind == "pending_positive",
                )
                .order_by(entity_index_table.c.seq, entity_index_table.c.key)
                .limit(limit)
            )
        ).all()
        if not pending:
            return []
        seqs = [int(row.seq) for row in pending]
        rows = (
            await self._conn.execute(
                select(memory_events)
                .where(
                    memory_events.c.seq.in_(seqs),
                    memory_events.c.namespace == self._namespace,
                    memory_events.c.kind == EventKind.MARKER.value,
                )
                .order_by(memory_events.c.seq)
            )
        ).all()
        by_seq = {int(row.seq): self._storage._row_to_event(row._mapping) for row in rows}
        if any(seq < 1 or seq not in by_seq for seq in seqs):
            raise StorageError("pending entity-index canonical event is missing")
        return [by_seq[seq] for seq in seqs]


class _SqlRecordsView:
    """Record reducer operations on the exact cursor/event transaction."""

    def __init__(self, storage: SqlStorage, conn: AsyncConnection) -> None:
        self._storage = storage
        self._conn = conn
        self._active = True
        self.record_presence: dict[str, bool] = {}

    def close(self) -> None:
        self._active = False

    def _check(self) -> None:
        if not self._active:
            raise StorageError("records projection view outlived its transaction")

    async def get_record(self, record_id: str) -> MemoryRecord | None:
        self._check()
        row = (
            await self._conn.execute(
                select(memory_records).where(memory_records.c.record_id == record_id)
            )
        ).first()
        return self._storage._row_to_record(row._mapping) if row is not None else None

    async def put_record(self, record: MemoryRecord) -> None:
        self._check()
        await self._storage._put_record_on(self._conn, record)
        self.record_presence[record.record_id] = True

    async def delete_record(self, record_id: str) -> None:
        self._check()
        await self._storage._delete_record_on(self._conn, record_id)
        self.record_presence[record_id] = False

    async def group_page(
        self, namespace: str, group_key: str, *, after_id: str | None, limit: int
    ) -> list[MemoryRecord]:
        self._check()
        if limit <= 0:
            return []
        stmt = select(memory_records).where(
            memory_records.c.namespace == namespace,
            memory_records.c.claim_group_key == group_key,
        )
        if after_id is not None:
            stmt = stmt.where(memory_records.c.record_id > after_id)
        rows = (
            await self._conn.execute(stmt.order_by(memory_records.c.record_id).limit(limit))
        ).all()
        return [self._storage._row_to_record(row._mapping) for row in rows]

    async def erasure_state(self, namespace: str, record_id: str) -> tuple[bool, bool]:
        self._check()
        row = (
            await self._conn.execute(
                select(
                    record_projection_visibility.c.erased, record_projection_visibility.c.hidden
                ).where(
                    record_projection_visibility.c.namespace == namespace,
                    record_projection_visibility.c.record_id == record_id,
                )
            )
        ).first()
        fence = await self._conn.scalar(
            select(record_append_erasure_fence.c.record_id).where(
                record_append_erasure_fence.c.record_id == record_id
            )
        )
        erased = fence is not None or (bool(row.erased) if row is not None else False)
        hidden = bool(row.hidden) if row is not None else False
        return erased, hidden

    async def mark_erased(self, namespace: str, record_id: str) -> None:
        self._check()
        stmt = self._storage._insert(record_projection_visibility).values(
            namespace=namespace, record_id=record_id, erased=True, hidden=False
        )
        await self._conn.execute(
            stmt.on_conflict_do_update(
                index_elements=["namespace", "record_id"], set_={"erased": True}
            )
        )

    async def mark_hidden(self, namespace: str, record_id: str) -> None:
        self._check()
        stmt = self._storage._insert(record_projection_visibility).values(
            namespace=namespace, record_id=record_id, erased=False, hidden=True
        )
        await self._conn.execute(
            stmt.on_conflict_do_update(
                index_elements=["namespace", "record_id"], set_={"hidden": True}
            )
        )

    async def release_hidden(self, namespace: str, record_id: str) -> None:
        self._check()
        await self._conn.execute(
            record_projection_visibility.update()
            .where(
                record_projection_visibility.c.namespace == namespace,
                record_projection_visibility.c.record_id == record_id,
            )
            .values(hidden=False)
        )
