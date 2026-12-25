"""Advance, purge and reset the entity name index."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from memspine.exceptions import RebuildUnavailableError, StorageError
from memspine.services.storage.entity_index_tables import (
    EntityIndexRow,
    SqlEntityIndexStore,
    entity_index_namespaces,
    entity_index_state,
    entity_index_table,
)
from memspine.services.storage.records_port import (
    EntityIndexAdvance,
    EntityIndexApplyBatch,
    EntityIndexApplyPurge,
)
from memspine.services.storage.sql_base.state import SqlState
from memspine.services.storage.sql_base.support import (
    _ENTITY_GLOBAL_GATE,
    _ENTITY_KINDS,
    _ENTITY_PURGE_PREFIX_PAGE,
    _ENTITY_RESET_GATE,
    _iso,
)
from memspine.services.storage.sql_base.views import _SqlEntityIndexView
from memspine.services.storage.sqlite.schema import memory_events, projector_offsets
from memspine.store.events import EventLogMode

if TYPE_CHECKING:
    from memspine.services.storage.sql_base import SqlStorage


class EntityIndexPart(SqlState):
    """Advance, purge and reset the entity name index."""

    def entity_index_store(self) -> Any:
        """RM-130: the entity name index projection (the ``entity_index`` table)."""
        from memspine.services.storage.entity_index_tables import SqlEntityIndexStore

        store = self.__dict__.get("_entity_index_store")
        if store is None:
            store = self.__dict__["_entity_index_store"] = SqlEntityIndexStore(
                self._client.engine,
                owned_put=self._owned_entity_index_put,
                owned_delete=self._owned_entity_index_delete,
                owned_clear=self._owned_entity_index_clear,
            )
        return store

    async def _bump_owned_entity_revision(self, conn: AsyncConnection, namespace: str) -> None:
        scan, cursor, revision = await self._entity_namespace(conn, namespace)
        stmt = self._insert(entity_index_namespaces).values(
            namespace=namespace, scan_cursor=scan, cursor=cursor, revision=revision + 1
        )
        await conn.execute(
            stmt.on_conflict_do_update(
                index_elements=["namespace"],
                set_={"revision": revision + 1},
            )
        )

    async def _owned_entity_index_put(self, rows: Sequence[EntityIndexRow]) -> None:
        namespaces = sorted({row.namespace for row in rows})
        async with self._client.engine.begin() as conn:
            for namespace in namespaces:
                await self._source_then_entity_lock(conn, namespace)
            await self._entity_register(conn)
            index = cast(SqlEntityIndexStore, self.entity_index_store())
            await index.put_on(conn, rows, merge_locks=True)
            for namespace in namespaces:
                await self._bump_owned_entity_revision(conn, namespace)

    async def _owned_entity_index_delete(
        self,
        namespace: str,
        kind: str,
        *,
        key: str | None = None,
        entity_id: str | None = None,
        ref: str | None = None,
    ) -> None:
        async with self._client.engine.begin() as conn:
            await self._source_then_entity_lock(conn, namespace)
            await self._entity_register(conn)
            index = cast(SqlEntityIndexStore, self.entity_index_store())
            await index.delete_on(conn, namespace, kind, key=key, entity_id=entity_id, ref=ref)
            await self._bump_owned_entity_revision(conn, namespace)

    async def _owned_entity_index_clear(self) -> None:
        # Reset owns the exclusive reset/global-prefix gates and invalidates
        # every namespace certificate. Ephemeral mode refuses unreplayable clear.
        await self.reset_entity_index()

    async def _entity_lock(
        self, conn: AsyncConnection, namespace: str | None, *, exclusive: bool = False
    ) -> None:
        """Lock order: reset gate, namespace gate, then global-prefix gate."""
        if self._is_postgres:
            await conn.execute(
                text(
                    "SELECT pg_advisory_xact_lock(hashtext(:key))"
                    if exclusive
                    else "SELECT pg_advisory_xact_lock_shared(hashtext(:key))"
                ),
                {"key": _ENTITY_RESET_GATE},
            )
            if namespace is not None:
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                    {"key": f"entity_index:namespace:{namespace}"},
                )
        else:
            await self._reserve_sqlite_source_writer(conn)

    async def _entity_state(self, conn: AsyncConnection) -> int:
        stmt = self._insert(entity_index_state).values(id=1, epoch=0, pruned_seq=0)
        await conn.execute(stmt.on_conflict_do_nothing(index_elements=["id"]))
        epoch = await conn.scalar(
            select(entity_index_state.c.epoch).where(entity_index_state.c.id == 1)
        )
        assert epoch is not None
        return int(epoch)

    async def _entity_register(self, conn: AsyncConnection) -> int:
        epoch = await self._entity_state(conn)
        existing = await conn.scalar(
            select(projector_offsets.c.last_seq).where(
                projector_offsets.c.projector_name == "entity_index"
            )
        )
        if existing is None:
            pruned = await conn.scalar(
                select(entity_index_state.c.pruned_seq).where(entity_index_state.c.id == 1)
            )
            if int(pruned or 0) > 0:
                raise RebuildUnavailableError(
                    "entity index cannot initialize after event history was pruned (D-45)"
                )
            stmt = self._insert(projector_offsets).values(
                projector_name="entity_index", last_seq=0, updated_at=_iso(datetime.now(UTC))
            )
            await conn.execute(stmt.on_conflict_do_nothing(index_elements=["projector_name"]))
        return epoch

    async def initialize_entity_index(self) -> None:
        """Register an enabled entity projector before writes or rolling retention run."""
        if self._mode is EventLogMode.EPHEMERAL:
            return
        async with self._client.engine.begin() as conn:
            await self._source_then_entity_lock(conn, None, exclusive=True)
            await self._entity_register(conn)

    async def assert_full_event_history(self) -> None:
        """Refuse replay when an actual retention delete removed canonical history."""
        if self._mode is EventLogMode.EPHEMERAL:
            raise RebuildUnavailableError("ephemeral event log has no replayable history")
        async with self._client.engine.begin() as conn:
            await self._entity_lock(conn, None)
            pruned = await conn.scalar(
                select(entity_index_state.c.pruned_seq).where(entity_index_state.c.id == 1)
            )
            if int(pruned or 0) > 0:
                raise RebuildUnavailableError(
                    "event history was pruned (D-45); full replay is unavailable"
                )

    async def _entity_namespace(
        self, conn: AsyncConnection, namespace: str
    ) -> tuple[int, int, int]:
        row = (
            await conn.execute(
                select(
                    entity_index_namespaces.c.scan_cursor,
                    entity_index_namespaces.c.cursor,
                    entity_index_namespaces.c.revision,
                ).where(entity_index_namespaces.c.namespace == namespace)
            )
        ).first()
        return (
            (int(row.scan_cursor), int(row.cursor), int(row.revision))
            if row is not None
            else (0, 0, 0)
        )

    async def _entity_global_prefix(self, conn: AsyncConnection, limit: int) -> int:
        if self._is_postgres:
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": _ENTITY_GLOBAL_GATE},
            )
        offset = await conn.scalar(
            select(projector_offsets.c.last_seq).where(
                projector_offsets.c.projector_name == "entity_index"
            )
        )
        prefix = int(offset or 0)
        head = await conn.scalar(select(func.max(memory_events.c.seq)))
        if head is None or int(head) <= prefix:
            return prefix
        relevant = {kind.value for kind in _ENTITY_KINDS}
        rows = (
            await conn.execute(
                select(memory_events.c.seq, memory_events.c.namespace, memory_events.c.kind)
                .where(memory_events.c.seq > prefix, memory_events.c.seq <= int(head))
                .order_by(memory_events.c.seq)
                .limit(max(limit, 1))
            )
        ).all()
        cursors: dict[str, int] = {}
        for row in rows:
            if row.kind in relevant:
                if row.namespace not in cursors:
                    _, cursor, _ = await self._entity_namespace(conn, row.namespace)
                    cursors[row.namespace] = cursor
                if row.seq > cursors[row.namespace]:
                    break
            prefix = int(row.seq)
        if rows and len(rows) < max(limit, 1) and prefix == int(rows[-1].seq):
            prefix = int(head)  # committed sequence gaps have no events to project
        if prefix > int(offset or 0):
            await conn.execute(
                projector_offsets.update()
                .where(projector_offsets.c.projector_name == "entity_index")
                .values(last_seq=prefix, updated_at=_iso(datetime.now(UTC)))
            )
        return prefix

    async def advance_entity_index(
        self,
        namespace: str,
        target_seq: int,
        limit: int,
        apply_batch: EntityIndexApplyBatch,
    ) -> EntityIndexAdvance:
        if limit <= 0 or target_seq < 0:
            raise ValueError("entity-index limit must be positive and target nonnegative")
        async with self._client.engine.begin() as conn:
            await self._source_then_entity_lock(conn, namespace)
            epoch = await self._entity_register(conn)
            scan_cursor, cursor, revision = await self._entity_namespace(conn, namespace)
            head = await conn.scalar(select(func.max(memory_events.c.seq)))
            captured = max(scan_cursor, min(target_seq, int(head or 0)))
            rows = (
                await conn.execute(
                    select(memory_events)
                    .where(
                        memory_events.c.namespace == namespace,
                        memory_events.c.kind.in_([kind.value for kind in _ENTITY_KINDS]),
                        memory_events.c.seq > scan_cursor,
                        memory_events.c.seq <= captured,
                    )
                    .order_by(memory_events.c.seq)
                    .limit(limit + 1)
                )
            ).all()
            page_complete = len(rows) <= limit
            batch = [self._row_to_event(row._mapping) for row in rows[:limit]]
            view = _SqlEntityIndexView(
                cast("SqlStorage", self), conn, namespace, self.entity_index_store()
            )
            # The callback retries at most `limit` old pending markers through
            # view.pending_events(), then folds this at-most-limit new page.
            effects = await apply_batch(view, batch)
            new_scan = captured if page_complete else int(batch[-1].seq or scan_cursor)
            earliest_pending = await conn.scalar(
                select(func.min(entity_index_table.c.seq)).where(
                    entity_index_table.c.namespace == namespace,
                    entity_index_table.c.kind == "pending_positive",
                )
            )
            new_cursor = (
                min(new_scan, int(earliest_pending) - 1)
                if earliest_pending is not None
                else new_scan
            )
            if new_cursor < cursor:
                raise StorageError("entity-index pending marker regressed its certified cursor")
            complete = new_scan >= captured and new_cursor >= captured
            if effects.changed:
                revision += 1
            if new_scan != scan_cursor or new_cursor != cursor or effects.changed:
                stmt = self._insert(entity_index_namespaces).values(
                    namespace=namespace,
                    scan_cursor=new_scan,
                    cursor=new_cursor,
                    revision=revision,
                )
                await conn.execute(
                    stmt.on_conflict_do_update(
                        index_elements=["namespace"],
                        set_={
                            "scan_cursor": new_scan,
                            "cursor": new_cursor,
                            "revision": revision,
                        },
                    )
                )
            global_offset = await self._entity_global_prefix(conn, limit + 1)
            receipt = EntityIndexAdvance(
                epoch, new_cursor, revision, global_offset, complete, len(batch), effects
            )
        return receipt

    async def purge_entity_index(
        self,
        namespace: str,
        record_ids: Sequence[str],
        apply_purge: EntityIndexApplyPurge,
    ) -> EntityIndexAdvance:
        async with self._client.engine.begin() as conn:
            await self._source_then_entity_lock(conn, namespace)
            epoch = await self._entity_register(conn)
            scan_cursor, cursor, revision = await self._entity_namespace(conn, namespace)
            effects = await apply_purge(
                _SqlEntityIndexView(
                    cast("SqlStorage", self), conn, namespace, self.entity_index_store()
                ),
                record_ids,
            )
            earliest_pending = await conn.scalar(
                select(func.min(entity_index_table.c.seq)).where(
                    entity_index_table.c.namespace == namespace,
                    entity_index_table.c.kind == "pending_positive",
                )
            )
            new_cursor = (
                min(scan_cursor, int(earliest_pending) - 1)
                if earliest_pending is not None
                else scan_cursor
            )
            if new_cursor < cursor:
                raise StorageError("entity-index purge regressed its certified cursor")
            if effects.changed:
                revision += 1
            if effects.changed or new_cursor != cursor:
                stmt = self._insert(entity_index_namespaces).values(
                    namespace=namespace,
                    scan_cursor=scan_cursor,
                    cursor=new_cursor,
                    revision=revision,
                )
                await conn.execute(
                    stmt.on_conflict_do_update(
                        index_elements=["namespace"],
                        set_={"cursor": new_cursor, "revision": revision},
                    )
                )
            offset = await self._entity_global_prefix(conn, _ENTITY_PURGE_PREFIX_PAGE)
            receipt = EntityIndexAdvance(
                epoch, new_cursor, revision, offset, new_cursor >= scan_cursor, 0, effects
            )
        return receipt

    async def reset_entity_index(self) -> EntityIndexAdvance:
        if self._mode is EventLogMode.EPHEMERAL:
            raise RebuildUnavailableError("ephemeral event log has no replayable history")
        async with self._client.engine.begin() as conn:
            if self._is_postgres:
                await self._graph_source_guard_on(conn)
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                    {"key": _ENTITY_RESET_GATE},
                )
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                    {"key": _ENTITY_GLOBAL_GATE},
                )
            else:
                await self._reserve_sqlite_source_writer(conn)
            if not self._is_postgres:
                await self._graph_source_guard_on(conn)
            epoch = await self._entity_register(conn) + 1
            pruned = await conn.scalar(
                select(entity_index_state.c.pruned_seq).where(entity_index_state.c.id == 1)
            )
            if int(pruned or 0) > 0:
                raise RebuildUnavailableError(
                    "entity index cannot reset after event history was pruned (D-45)"
                )
            index = cast(SqlEntityIndexStore, self.entity_index_store())
            await index.clear_on(conn)
            await conn.execute(delete(entity_index_namespaces))
            await conn.execute(
                entity_index_state.update().where(entity_index_state.c.id == 1).values(epoch=epoch)
            )
            await conn.execute(
                projector_offsets.update()
                .where(projector_offsets.c.projector_name == "entity_index")
                .values(last_seq=0, updated_at=_iso(datetime.now(UTC)))
            )
            receipt = EntityIndexAdvance(epoch, 0, 0, 0, True, 0)
        return receipt

    async def entity_index_revision(self, namespace: str) -> tuple[int, int]:
        async with self._client.engine.begin() as conn:
            await self._entity_lock(conn, namespace)
            epoch = await self._entity_register(conn)
            _, _, revision = await self._entity_namespace(conn, namespace)
        return epoch, revision
