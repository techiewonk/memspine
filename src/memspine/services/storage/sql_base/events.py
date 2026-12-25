"""Read, count and prune the event log, and keep projector offsets."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import orjson
from sqlalchemy import delete, func, or_, select

from memspine.exceptions import StorageError
from memspine.services.storage.entity_index_tables import entity_index_state
from memspine.services.storage.sql_base.state import SqlState
from memspine.services.storage.sql_base.support import _iso, _parse_ts
from memspine.services.storage.sqlite.schema import (
    memory_events,
    projector_offsets,
    provider_projector_bindings,
)
from memspine.store.events import EventKind, EventLogMode, MemoryEvent


class EventsPart(SqlState):
    """Read, count and prune the event log, and keep projector offsets."""

    async def read_events(self, after_seq: int = 0, limit: int = 1000) -> list[MemoryEvent]:
        if self._mode is EventLogMode.EPHEMERAL:
            return []
        stmt = (
            select(memory_events)
            .where(memory_events.c.seq > after_seq)
            .order_by(memory_events.c.seq)
            .limit(limit)
        )
        async with self._client.engine.connect() as conn:
            rows = (await conn.execute(stmt)).all()
        return [self._row_to_event(row._mapping) for row in rows]

    async def event_head_seq(self) -> int:
        if self._mode is EventLogMode.EPHEMERAL:
            return 0
        async with self._client.engine.connect() as conn:
            head = await conn.scalar(select(func.max(memory_events.c.seq)))
        return int(head or 0)

    async def read_scoped_events(
        self, namespace: str, kinds: Sequence[EventKind], *, after_seq: int, limit: int
    ) -> tuple[list[MemoryEvent], int]:
        """Bounded namespace/kind catch-up with the global head captured first."""
        if self._mode is EventLogMode.EPHEMERAL:
            return [], after_seq
        async with self._client.engine.connect() as conn:
            latest = await conn.scalar(select(func.max(memory_events.c.seq)))
            head = max(after_seq, int(latest or 0))
            if not kinds or limit <= 0 or head == after_seq:
                return [], head
            stmt = (
                select(memory_events)
                .where(
                    memory_events.c.namespace == namespace,
                    memory_events.c.kind.in_([kind.value for kind in kinds]),
                    memory_events.c.seq > after_seq,
                    memory_events.c.seq <= head,
                )
                .order_by(memory_events.c.seq)
                .limit(limit)
            )
            rows = (await conn.execute(stmt)).all()
        return [self._row_to_event(row._mapping) for row in rows], head

    def _row_to_event(self, row: Any) -> MemoryEvent:
        raw: bytes = row["payload"]
        if row["compressed"]:
            raw = self._dctx.decompress(raw)
        return MemoryEvent(
            event_id=row["event_id"],
            seq=row["seq"],
            kind=EventKind(row["kind"]),
            namespace=row["namespace"],
            ts=_parse_ts(row["ts"]),
            actor=row["actor"],
            schema_version=row["schema_version"],
            payload=orjson.loads(raw),
            fingerprint=row["fingerprint"],
        )

    # ── projector offsets ────────────────────────────────────────────────────

    async def get_offset(self, projector_name: str) -> int:
        if self._mode is EventLogMode.EPHEMERAL:
            return self._ephemeral_offsets.get(projector_name, 0)
        stmt = select(projector_offsets.c.last_seq).where(
            projector_offsets.c.projector_name == projector_name
        )
        async with self._client.engine.connect() as conn:
            row = (await conn.execute(stmt)).first()
        return int(row[0]) if row is not None else 0

    async def set_offset(self, projector_name: str, seq: int) -> None:
        """Advance-only, atomic upsert: concurrent checkpoints can neither race
        the insert nor move a high-water mark backwards."""
        if projector_name in {"entity_index", "records"}:
            raise StorageError(f"{projector_name} owns its ordered checkpoint")
        if self._mode is EventLogMode.EPHEMERAL:
            current = self._ephemeral_offsets.get(projector_name, 0)
            self._ephemeral_offsets[projector_name] = max(current, seq)
            return
        now = _iso(datetime.now(UTC))
        stmt = self._insert(projector_offsets).values(
            projector_name=projector_name, last_seq=seq, updated_at=now
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["projector_name"],
            set_={
                "last_seq": self._greatest(stmt.excluded.last_seq, projector_offsets.c.last_seq),
                "updated_at": now,
            },
        )
        async with self._client.engine.begin() as conn:
            if projector_name == "graph":
                await self._graph_source_guard_on(conn, require_holder=True)
            await conn.execute(stmt)

    async def reset_offset(self, projector_name: str) -> None:
        """Rebuild support: the one sanctioned way to move a high-water mark back."""
        if projector_name == "entity_index":
            await self.reset_entity_index()
            return
        if projector_name == "records":
            await self.reset_records_projection()
            return
        if self._mode is EventLogMode.EPHEMERAL:
            self._ephemeral_offsets.pop(projector_name, None)
            return
        async with self._client.engine.begin() as conn:
            if projector_name == "graph":
                await self._graph_source_guard_on(conn, require_holder=True)
                provider = await conn.scalar(
                    select(provider_projector_bindings.c.provider).where(
                        provider_projector_bindings.c.projector_name == "graph"
                    )
                )
                if provider is not None and str(provider).startswith("graph:neo4j:"):
                    raise StorageError(
                        "active Neo4j graph offset cannot be reset; rebuild an isolated generation"
                    )
            await conn.execute(
                delete(projector_offsets).where(
                    projector_offsets.c.projector_name == projector_name
                )
            )

    # ── retention (D-45) ─────────────────────────────────────────────────────

    async def prune_events(self, older_than: datetime) -> int:
        """Delete events all projectors have applied and older than the cutoff.

        Only meaningful in ``rolling`` mode; a no-op in ``full`` (audit log is
        sacred) and ``ephemeral`` (nothing persisted). Never deletes past the
        slowest projector's high-water mark, so catch-up can always finish.
        """
        if self._mode is not EventLogMode.ROLLING:
            return 0
        async with self._client.engine.begin() as conn:
            # A reset moves the entity-index offset back to zero.  Retention must
            # observe that reset under the same gate before it chooses a cutoff.
            await self._source_then_entity_lock(conn, None, exclusive=True)
            # Sequence allocation and retention's deletion set must be ordered;
            # the durable watermark records rows actually removed, not gaps from
            # PostgreSQL transactions that rolled back after allocating a seq.
            await self._guard_event_append(conn)
            min_applied = (
                await conn.execute(select(func.min(projector_offsets.c.last_seq)))
            ).scalar()
            if min_applied is None:
                return 0  # no projector has checkpointed yet — keep everything
            eligible = (
                memory_events.c.seq <= int(min_applied),
                memory_events.c.ts < _iso(older_than),
                memory_events.c.kind != EventKind.REGISTRY_ERASURE_FENCE.value,
                or_(
                    memory_events.c.kind != EventKind.MARKER.value,
                    memory_events.c.actor != "resolver_projection",
                ),
            )
            highest = await conn.scalar(select(func.max(memory_events.c.seq)).where(*eligible))
            result = await conn.execute(delete(memory_events).where(*eligible))
            if result.rowcount and highest is not None:
                await self._entity_state(conn)
                await conn.execute(
                    entity_index_state.update()
                    .where(entity_index_state.c.id == 1)
                    .values(
                        pruned_seq=self._greatest(entity_index_state.c.pruned_seq, int(highest))
                    )
                )
        return int(result.rowcount or 0)
