"""State, start-up checks and plumbing shared by every part of the SQL store."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import zstandard
from sqlalchemy import ColumnElement, func, inspect, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from memspine.config.constants import STORAGE_HEALTH_DEADLINE_S, ZSTD_LEVEL
from memspine.exceptions import StorageError
from memspine.services.base import CapabilityManifest, ServiceAdapter

# Imported for its table too: ``provider_deployment_identity`` joins ``metadata`` before any
# ``create_all`` (``:memory:``) runs.
from memspine.services.storage.provider_metadata import (
    SqlProjectionBindingStore,
    sql_claim_deployment_id,
)
from memspine.services.storage.records_port import EntityIndexAdvance
from memspine.services.storage.sql_base.support import SqlClient, _iso
from memspine.services.storage.sql_base.views import _SqlRecordsView
from memspine.services.storage.sqlite.schema import (
    memory_events,
    projector_offsets,
    records_projection_state,
)
from memspine.store.events import EventLogMode, MemoryEvent, canonical_payload
from memspine.store.records import MemoryRecord

if TYPE_CHECKING:
    from memspine.services.storage.graph_rebuild_port import GraphRoutePort
    from memspine.services.storage.provider_maintenance_sql import SqlMaintenanceStore
    from memspine.services.storage.records_port import LeasePort, ProjectionBindingPort


class SqlState(ServiceAdapter):
    """State, start-up checks and plumbing shared by every part of the SQL store."""

    def __init__(
        self,
        client: SqlClient,
        mode: EventLogMode = EventLogMode.FULL,
        compress: bool = False,
    ) -> None:
        self._client = client
        self._mode = mode
        self._compress = compress
        self._started = False
        # Ephemeral events have no retained history. Their current-state seq is
        # durable in records_projection_state across processes and reopen;
        # unrelated projector offsets remain volatile. Mode changes require
        # explicit migration rather than silently reusing these cursors.
        self._ephemeral_seq = 0
        self._ephemeral_records_lock = asyncio.Lock()
        self._ephemeral_offsets: dict[str, int] = {}
        self._cctx = zstandard.ZstdCompressor(level=ZSTD_LEVEL)
        self._dctx = zstandard.ZstdDecompressor()
        # RM-161: per namespace, record id -> (raw row, the record built from it), for listings
        # made while ``sharing_listed_records`` is on. An entry is reused only for an identical
        # row, so it can never serve stale data; writes and deletes here drop theirs at once.
        self._listed: dict[str, dict[str, tuple[tuple[Any, ...], MemoryRecord]]] = {}
        #: ADR-095 (in-process copies): ids hard-deleted from the read model. A listing that was
        #: already in flight when the delete ran never memoises them, so no erased record stays
        #: in this memory; the in-flight reader still gets the row it read before the erase.
        self._deleted_ids: set[str] = set()

    # ── dialect dispatch ─────────────────────────────────────────────────────

    @property
    def _is_postgres(self) -> bool:
        return self._client.engine.dialect.name == "postgresql"

    def _insert(self, table: Any) -> Any:
        """The upsert-capable INSERT for the bound dialect (D-36). Both the
        sqlite and postgresql constructs expose ``on_conflict_do_update``."""
        return pg_insert(table) if self._is_postgres else sqlite_insert(table)

    def _greatest(self, left: Any, right: Any) -> ColumnElement[Any]:
        """Two-arg maximum: Postgres ``greatest(a, b)`` vs SQLite scalar
        ``max(a, b)`` (SQLite's ``max`` is scalar with 2+ args; Postgres' is an
        aggregate, so the advance-only offset needs ``greatest`` there)."""
        return func.greatest(left, right) if self._is_postgres else func.max(left, right)

    # ── lifecycle (subclass-supplied) ────────────────────────────────────────

    async def start(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    async def _guard_event_log_mode_before_start(self) -> None:
        """Refuse incompatible retained/ephemeral state before schema migration mutates it."""
        async with self._client.engine.connect() as conn:
            present = await conn.run_sync(
                lambda sync: all(
                    inspect(sync).has_table(name)
                    for name in (
                        "memory_events",
                        "records_projection_state",
                        "projector_offsets",
                    )
                )
            )
            if not present:  # a fresh or incomplete schema follows normal bootstrap
                return
            head = int(await conn.scalar(select(func.max(memory_events.c.seq))) or 0)
            cursor = int(
                await conn.scalar(
                    select(records_projection_state.c.cursor).where(
                        records_projection_state.c.id == 1
                    )
                )
                or 0
            )
            records_offset = await conn.scalar(
                select(projector_offsets.c.last_seq).where(
                    projector_offsets.c.projector_name == "records"
                )
            )
            if self._mode is EventLogMode.EPHEMERAL:
                if head > 0 or int(records_offset or 0) > 0:
                    raise StorageError("retained event history cannot start in ephemeral mode")
            elif cursor > head and (records_offset is None or int(records_offset) != cursor):
                raise StorageError("ephemeral current state cannot start in retained log mode")

    @property
    def manifest(self) -> CapabilityManifest:  # pragma: no cover - overridden
        raise NotImplementedError

    async def stop(self) -> None:
        self._started = False

    async def health(self) -> bool:
        # RM-113: a real ``SELECT 1`` round trip through the connector.
        return self._started and await self._client.health(STORAGE_HEALTH_DEADLINE_S)

    @property
    def mode(self) -> EventLogMode:
        return self._mode

    @property
    def can_rebuild(self) -> bool:
        """Ephemeral never rebuilds; rolling rebuilds while its window is intact
        (the window check happens at rebuild time, where the log can be read)."""
        return self._mode is not EventLogMode.EPHEMERAL

    # ── event log: the single write door ─────────────────────────────────────

    def _event_insert(self, event: MemoryEvent) -> Any:
        """The ``memory_events`` INSERT of one event (canonical, optionally zstd payload)."""
        payload = canonical_payload(event.payload)  # same encoding the fingerprint hashed
        compressed = self._compress
        if compressed:
            payload = self._cctx.compress(payload)
        return self._insert(memory_events).values(
            event_id=event.event_id,
            kind=event.kind.value,
            namespace=event.namespace,
            ts=_iso(event.ts),
            actor=event.actor,
            schema_version=event.schema_version,
            payload=payload,
            compressed=compressed,
            fingerprint=event.fingerprint,
        )

    # ── records port (ADR-081): schema version, leases, lineage ─────────────

    async def schema_revision(self) -> str:
        """The applied Alembic revision, or ``metadata`` for a ``create_all`` schema."""

        def _revision(sync_conn: Any) -> str:
            if not inspect(sync_conn).has_table("alembic_version"):
                return "metadata"
            value = sync_conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
            return str(value) if value else "metadata"

        async with self._client.engine.connect() as conn:
            return await conn.run_sync(_revision)

    def leases(self) -> LeasePort:  # pragma: no cover - overridden
        """The lease table of this store (subclass-supplied: it needs a sync connection)."""
        raise NotImplementedError

    # ── records port (RM-112): provider metadata ─────────────────────────────

    async def claim_deployment_id(self, candidate: str) -> str:
        return await sql_claim_deployment_id(self._client.engine, candidate)

    def projection_bindings(self) -> ProjectionBindingPort:
        return SqlProjectionBindingStore(self._client.engine)

    def graph_routes(self) -> GraphRoutePort:
        from memspine.services.storage.provider_graph_route_sql import SqlGraphRouteStore

        return SqlGraphRouteStore(self._client.engine)

    def maintenance_admission(self) -> SqlMaintenanceStore:
        """Optional SQL-only records deployment admission capability."""
        from memspine.services.storage.provider_maintenance_sql import SqlMaintenanceStore

        return SqlMaintenanceStore(self._client.engine)

    if TYPE_CHECKING:
        # Provided by the other parts of the store; declared here for the type checker only.
        async def read_events(self, after_seq: int = 0, limit: int = 1000) -> list[MemoryEvent]: ...

        async def _guard_event_append(self, conn: AsyncConnection) -> None: ...

        async def _source_then_entity_lock(
            self, conn: AsyncConnection, namespace: str | None, *, exclusive: bool = False
        ) -> None: ...

        async def _reserve_sqlite_source_writer(self, conn: AsyncConnection) -> None: ...

        async def _graph_source_guard_on(
            self, conn: AsyncConnection, *, require_holder: bool = False
        ) -> None: ...

        async def _record_append_fence_on(
            self, conn: AsyncConnection, event: MemoryEvent, *, trusted_replay: bool = False
        ) -> None: ...

        async def _guard_pin_on(self, conn: AsyncConnection, event: MemoryEvent) -> MemoryEvent: ...

        def entity_index_store(self) -> Any: ...

        async def _entity_lock(
            self, conn: AsyncConnection, namespace: str | None, *, exclusive: bool = False
        ) -> None: ...

        async def _records_writer_lock(self, conn: AsyncConnection) -> None: ...

        async def _ephemeral_next_seq_on(self, conn: AsyncConnection) -> int: ...

        async def _entity_state(self, conn: AsyncConnection) -> int: ...

        async def _entity_namespace(
            self, conn: AsyncConnection, namespace: str
        ) -> tuple[int, int, int]: ...

        async def reset_entity_index(self) -> EntityIndexAdvance: ...

        async def _records_register(self, conn: AsyncConnection) -> int: ...

        def _records_committed(self, view: _SqlRecordsView) -> None: ...

        async def reset_records_projection(self) -> None: ...

        def _row_to_event(self, row: Any) -> MemoryEvent: ...

        def _forget_listed(self, record_id: str, namespace: str | None = None) -> None: ...

        def _row_to_record(self, row: Any) -> MemoryRecord: ...
