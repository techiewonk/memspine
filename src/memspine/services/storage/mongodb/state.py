"""State, start-up, collections and plumbing shared by every part of the MongoDB store."""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import zstandard

from memspine.clients.mongodb.driver import (
    CollectionInvalid,
    DuplicateKeyError,
    ReadConcern,
    ReadPreference,
    ReturnDocument,
    WriteConcern,
)
from memspine.config.constants import ZSTD_LEVEL
from memspine.derive.run.failure_ledger import FailureLedgerPort
from memspine.exceptions import ConfigError, StorageError
from memspine.services.base import CapabilityManifest, ServiceAdapter
from memspine.services.storage.graph_rebuild_port import GraphRoutePort
from memspine.services.storage.mongodb.bindings import MongoProjectionBindingStore
from memspine.services.storage.mongodb.leases import MongoLeaseTable
from memspine.services.storage.mongodb.support import (
    _INDEXES,
    _OUTBOX_VALIDATOR,
    SCHEMA_REVISION,
    SCHEMA_VERSION,
    Doc,
    _iso,
)
from memspine.services.storage.records_port import EntityIndexAdvance
from memspine.store.events import EventLogMode, MemoryEvent
from memspine.store.records import MemoryRecord
from memspine.store.semantic_cap import SemanticCapLineageSnapshot

if TYPE_CHECKING:
    from memspine.clients.mongodb import MongoConnector
    from memspine.clients.mongodb.driver import (
        AsyncClientSession,
        AsyncCollection,
        AsyncDatabase,
        Database,
    )
    from memspine.services.storage.mongodb import MongoRecordsStore
    from memspine.services.storage.records_port import OutboxItem


class MongoState(ServiceAdapter):
    """State, start-up, collections and plumbing shared by every part of the MongoDB store."""

    def __init__(
        self,
        connector: MongoConnector,
        mode: EventLogMode = EventLogMode.FULL,
        compress: bool = False,
        collection_prefix: str = "",
        outbox_factory: Callable[[], Any] | None = None,
    ) -> None:
        if mode is EventLogMode.EPHEMERAL:
            raise StorageError(
                "the MongoDB records store persists the log: use event_log.mode full or rolling"
            )
        self._connector = connector
        self._mode = mode
        self._compress = compress
        self._prefix = collection_prefix
        self._outbox_factory = outbox_factory
        self._started = False
        self._leases: MongoLeaseTable | None = None
        self._cctx = zstandard.ZstdCompressor(level=ZSTD_LEVEL)
        self._dctx = zstandard.ZstdDecompressor()

    # ---------------------------------------------------------------- plumbing
    @property
    def _db(self) -> AsyncDatabase[Doc]:
        return self._connector.database

    def _c(self, name: str) -> AsyncCollection[Doc]:
        return self._db[self._prefix + name]

    async def _transaction[T](self, body: Callable[[AsyncClientSession], Awaitable[T]]) -> T:
        """Run ``body`` in one snapshot transaction, retried on transient conflicts by the
        driver (``body`` must rebuild its local state on every attempt)."""
        async with self._connector.handle.start_session() as session:
            return await session.with_transaction(
                body,
                read_concern=ReadConcern("snapshot"),
                write_concern=WriteConcern("majority"),
                read_preference=ReadPreference.PRIMARY,
            )

    async def _next(
        self, counter: Any, session: AsyncClientSession | None = None, by: int = 1
    ) -> int:
        """Advance a counter document and return its new value."""
        doc = await self._c("counters").find_one_and_update(
            {"_id": counter},
            {"$inc": {"value": by}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
            session=session,
        )
        assert doc is not None  # upsert + AFTER always returns the document
        return int(doc["value"])

    # ---------------------------------------------------------------- lifecycle
    @property
    def manifest(self) -> CapabilityManifest:
        return CapabilityManifest(
            name="mongodb",
            capability="storage",
            extra="mongodb",
            provides=(
                "event_log",
                "records",
                "projector_offsets",
                "outbox",
                "leases",
                "durable_outbox",
                "intake_ledger",
                "failure_ledger",
            ),
        )

    @property
    def mode(self) -> EventLogMode:
        return self._mode

    @property
    def can_rebuild(self) -> bool:
        return True  # full or rolling (ephemeral is refused at construction)

    async def start(self) -> None:
        """Create collections, the outbox validator, indexes and counters; record the version.

        Idempotent. A database set up by a NEWER store version is refused, never downgraded."""
        meta = self._c("meta")
        current = await meta.find_one({"_id": "schema"})
        if current is not None and int(current.get("version", 0)) > SCHEMA_VERSION:
            raise StorageError(
                f"MongoDB records schema is version {current['version']}, newer than this "
                f"memspine ({SCHEMA_VERSION}); upgrade memspine"
            )
        if current is not None and int(current.get("version", 0)) < SCHEMA_VERSION:
            raise StorageError(
                "MongoDB records store has an unsupported old schema; recreate the records "
                "database with the current memspine version"
            )
        existing = set(await self._db.list_collection_names())
        if current is None and any(name.startswith(self._prefix) for name in existing):
            raise StorageError(
                "MongoDB records store has collections without current schema metadata; "
                "recreate the records database"
            )
        if current is not None and current.get("revision") != SCHEMA_REVISION:
            raise StorageError("MongoDB records schema revision is not the current format")
        for name in (
            "events",
            "outbox",
            "outbox_job",
            "outbox_progress",
            "outbox_log",
            "outbox_draft",
            "outbox_effect",
            "outbox_source_membership",
            "intake_source",
            "intake_write",
            "intake_intent",
            "intake_message_identity",
            "intake_conversation_identity",
            "intake_derivation_discovery",
            "intake_derivation_policy",
            "dead_letters",
            "offsets",
            "leases",
            "records",
            "lineage",
            "counters",
            "projector_bindings",
            "graph_admission",
            "graph_holders",
            "graph_rebuilds",
            "entity_index",
            "entity_index_state",
            "records_projection_state",
            "records_projection_membership",
            "records_append_fence",
            "records_append_identity",
        ):
            full = self._prefix + name
            options: Doc = {"validator": _OUTBOX_VALIDATOR} if name == "outbox" else {}
            if full not in existing:
                with contextlib.suppress(CollectionInvalid):  # another process was first
                    await self._db.create_collection(full, **options)
            if name == "outbox":
                await self._db.command("collMod", full, validator=_OUTBOX_VALIDATOR)
        for name, keys, opts in _INDEXES:
            await self._c(name).create_index(keys, **opts)
        await self._c("graph_holders").create_index(
            [("deployment_id", 1), ("kind", 1)], name="deployment_kind"
        )
        await self._c("graph_rebuilds").create_index(
            [("deployment_id", 1), ("state", 1)], name="deployment_state"
        )
        await self._c("graph_rebuilds").create_index(
            [("deployment_id", 1), ("_id", 1)], name="deployment_operation"
        )
        for counter in (
            "events",
            "lineage",
            "dead_letters",
        ):  # pre-created: transactions never insert them
            with contextlib.suppress(DuplicateKeyError):
                await self._c("counters").update_one(
                    {"_id": counter}, {"$setOnInsert": {"value": 0}}, upsert=True
                )
        with contextlib.suppress(DuplicateKeyError):
            await self._c("entity_index_state").update_one(
                {"_id": "reset"},
                {"$setOnInsert": {"epoch": 0, "guard": 0}},
                upsert=True,
            )
        with contextlib.suppress(DuplicateKeyError):
            await self._c("records_projection_state").update_one(
                {"_id": "writer"},
                {"$setOnInsert": {"cursor": 0, "guard": 0}},
                upsert=True,
            )
        await meta.update_one(
            {"_id": "schema"},
            {
                "$set": {"version": SCHEMA_VERSION, "revision": SCHEMA_REVISION},
                "$setOnInsert": {"created_at": _iso(datetime.now(UTC))},
            },
            upsert=True,
        )
        self._started = True

    async def schema_revision(self) -> str:
        doc = await self._c("meta").find_one({"_id": "schema"})
        if doc is None:
            raise StorageError("MongoDB records store is not set up: call start() first")
        return str(doc["revision"])

    async def stop(self) -> None:
        if self._leases is not None:
            self._leases.close()
            self._leases = None
        self._started = False

    async def health(self) -> bool:
        return self._started and await self._connector.health()

    def leases(self) -> MongoLeaseTable:
        if self._leases is None:
            sync_db: Database[Doc] = self._connector.sync_database()
            self._leases = MongoLeaseTable(sync_db[self._prefix + "leases"])
        return self._leases

    # ---------------------------------------------------------------- provider metadata
    async def claim_deployment_id(self, candidate: str) -> str:
        """First writer wins: ``$setOnInsert`` on the ``meta`` deployment document."""
        meta = self._c("meta")
        with contextlib.suppress(DuplicateKeyError):  # two first claims raced the insert
            await meta.update_one(
                {"_id": "deployment"},
                {
                    "$setOnInsert": {
                        "deployment_id": candidate,
                        "created_at": _iso(datetime.now(UTC)),
                    }
                },
                upsert=True,
            )
        doc = await meta.find_one({"_id": "deployment"})
        assert doc is not None  # upserted above or by the concurrent winner
        return str(doc["deployment_id"])

    def projection_bindings(self) -> MongoProjectionBindingStore:
        return MongoProjectionBindingStore(cast("MongoRecordsStore", self))

    def outbox_store(self) -> Any:
        """A connector-owned job book injected by the provider composition factory."""
        if self._outbox_factory is None:
            raise ConfigError("Mongo records provider has no durable outbox job book")
        book = self.__dict__.get("_outbox_store")
        if book is None:
            book = self.__dict__["_outbox_store"] = self._outbox_factory()
        return book

    def failure_ledger(self) -> FailureLedgerPort:
        """A worker-owned writer for the records database's durable dead-letter list."""
        from memspine.services.storage.failure_ledger_mongo import MongoFailureLedger

        return MongoFailureLedger(self._connector, self._prefix)

    def graph_routes(self) -> GraphRoutePort:
        from memspine.services.storage.provider_graph_route_mongo import MongoGraphRouteStore

        return MongoGraphRouteStore(cast("MongoRecordsStore", self))

    if TYPE_CHECKING:
        # Provided by the other parts of the store; declared here for the type checker only.
        async def _graph_source_guard(
            self, session: AsyncClientSession, *, require_holder: bool = False
        ) -> None: ...

        async def _entity_index_guard(
            self, session: AsyncClientSession, namespace: str
        ) -> tuple[int, int, int, int]: ...

        async def reset_entity_index(self) -> EntityIndexAdvance: ...

        async def _records_guard(self, session: AsyncClientSession) -> tuple[Doc, int]: ...

        async def _records_register(
            self, session: AsyncClientSession, reset: Doc, cursor: int
        ) -> None: ...

        async def reset_records_projection(self) -> None: ...

        def _event_doc(self, event: MemoryEvent, seq: int) -> Doc: ...

        def _decode_payload(self, doc: Doc) -> Any: ...

        def _doc_to_event(self, doc: Doc) -> MemoryEvent: ...

        @staticmethod
        def _fresh(event: MemoryEvent) -> None: ...

        @staticmethod
        def _reject_unfenced_registry_event(event: MemoryEvent) -> None: ...

        async def _records_event_fence(
            self, event: MemoryEvent, session: AsyncClientSession
        ) -> None: ...

        async def _append(
            self, event: MemoryEvent, items: Sequence[OutboxItem]
        ) -> tuple[int, list[int], MemoryEvent]: ...

        @staticmethod
        def _doc_to_record(doc: Doc) -> MemoryRecord: ...

        async def _hidden_or_erased_ids(
            self, session: AsyncClientSession, namespace: str, record_ids: Sequence[str]
        ) -> set[str]: ...

        async def _lineage_snapshot_on(
            self, roots: tuple[str, ...], namespace: str, session: AsyncClientSession | None
        ) -> SemanticCapLineageSnapshot: ...
