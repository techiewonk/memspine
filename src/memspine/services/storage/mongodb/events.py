"""Read, count and prune the event log, and keep projector offsets."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import orjson

from memspine.clients.mongodb.driver import ASCENDING, DESCENDING, DuplicateKeyError
from memspine.exceptions import StorageError
from memspine.services.storage.mongodb.state import MongoState
from memspine.services.storage.mongodb.support import Doc, _iso
from memspine.services.storage.records_port import binding_source_name
from memspine.store.events import EventKind, EventLogMode, MemoryEvent, canonical_payload

if TYPE_CHECKING:
    from memspine.clients.mongodb.driver import AsyncClientSession


class EventsPart(MongoState):
    """Read, count and prune the event log, and keep projector offsets."""

    # ---------------------------------------------------------------- event log
    def _event_doc(self, event: MemoryEvent, seq: int) -> Doc:
        payload = canonical_payload(event.payload)  # the bytes the fingerprint hashed
        if self._compress:
            payload = self._cctx.compress(payload)
        return {
            "_id": seq,
            "event_id": event.event_id,
            "kind": event.kind.value,
            "namespace": event.namespace,
            "ts": _iso(event.ts),
            "ts_at": event.ts,
            "actor": event.actor,
            "schema_version": event.schema_version,
            "payload": payload,
            "compressed": self._compress,
            "fingerprint": event.fingerprint,
        }

    def _decode_payload(self, doc: Doc) -> Any:
        raw = bytes(doc["payload"])
        if doc["compressed"]:
            raw = self._dctx.decompress(raw)
        return orjson.loads(raw)

    def _doc_to_event(self, doc: Doc) -> MemoryEvent:
        return MemoryEvent(
            event_id=doc["event_id"],
            seq=int(doc["_id"]),
            kind=EventKind(doc["kind"]),
            namespace=doc["namespace"],
            ts=datetime.fromisoformat(doc["ts"]),
            actor=doc["actor"],
            schema_version=doc["schema_version"],
            payload=self._decode_payload(doc),
            fingerprint=doc["fingerprint"],
        )

    @staticmethod
    def _fresh(event: MemoryEvent) -> None:
        if event.seq is not None:
            raise StorageError("event already has a seq — events pass the write door once")

    async def read_events(self, after_seq: int = 0, limit: int = 1000) -> list[MemoryEvent]:
        cursor = self._c("events").find(
            {"_id": {"$gt": after_seq}}, sort=[("_id", ASCENDING)], limit=limit
        )
        return [self._doc_to_event(doc) async for doc in cursor]

    async def event_head_seq(self) -> int:
        latest = await self._c("events").find_one({}, {"_id": 1}, sort=[("_id", DESCENDING)])
        return int(latest["_id"]) if latest is not None else 0

    async def read_scoped_events(
        self, namespace: str, kinds: Sequence[EventKind], *, after_seq: int, limit: int
    ) -> tuple[list[MemoryEvent], int]:
        """Bounded namespace/kind catch-up through a captured global event head."""
        latest = await self._c("events").find_one({}, {"_id": 1}, sort=[("_id", DESCENDING)])
        head = max(after_seq, int(latest["_id"]) if latest is not None else 0)
        if not kinds or limit <= 0 or head == after_seq:
            return [], head
        cursor = self._c("events").find(
            {
                "_id": {"$gt": after_seq, "$lte": head},
                "namespace": namespace,
                "kind": {"$in": [kind.value for kind in kinds]},
            },
            sort=[("_id", ASCENDING)],
            limit=limit,
        )
        return [self._doc_to_event(doc) async for doc in cursor], head

    async def prune_events(self, older_than: datetime) -> int:
        """Rolling mode only: delete events every projector applied and older than the
        cutoff; never past the slowest projector's mark. ``full`` keeps the log forever."""
        if self._mode is not EventLogMode.ROLLING:
            return 0

        async def body(session: AsyncClientSession) -> int:
            await self._graph_source_guard(session)
            # Reset and pruning conflict before the checkpoint read. Otherwise a prune
            # could use an old positive offset after reset has rewound it to zero.
            guard = await self._c("entity_index_state").update_one(
                {"_id": "reset"}, {"$inc": {"guard": 1}}, session=session
            )
            if guard.matched_count != 1:
                raise StorageError("entity index state is not set up: call start() first")
            slowest = await self._c("offsets").find_one(
                {}, sort=[("last_seq", ASCENDING)], session=session
            )
            if slowest is None:
                return 0
            query: Doc = {
                "_id": {"$lte": int(slowest["last_seq"])},
                "ts_at": {"$lt": older_than},
                "kind": {"$ne": EventKind.REGISTRY_ERASURE_FENCE.value},
                "$nor": [{"kind": EventKind.MARKER.value, "actor": "resolver_projection"}],
            }
            highest = await self._c("events").find_one(
                query, {"_id": 1}, sort=[("_id", DESCENDING)], session=session
            )
            result = await self._c("events").delete_many(query, session=session)
            if highest is not None and result.deleted_count:
                await self._c("entity_index_state").update_one(
                    {"_id": "reset"},
                    {"$max": {"pruned_through": int(highest["_id"])}},
                    session=session,
                )
            return int(result.deleted_count)

        return await self._transaction(body)

    # ---------------------------------------------------------------- offsets
    async def get_offset(self, projector_name: str) -> int:
        doc = await self._c("offsets").find_one({"_id": projector_name})
        return int(doc["last_seq"]) if doc is not None else 0

    async def set_offset(self, projector_name: str, seq: int) -> None:
        """Advance-only (``$max``): a lower or concurrent lower checkpoint never wins."""
        if projector_name == "entity_index":
            raise StorageError("entity index checkpoint requires the ordered projection door")
        if projector_name == "records":

            async def body(session: AsyncClientSession) -> None:
                reset, cursor = await self._records_guard(session)
                await self._records_register(session, reset, cursor)
                if seq > cursor:
                    raise StorageError("records checkpoint requires the ordered projection door")
                await self._c("offsets").update_one(
                    {"_id": "records"}, {"$max": {"last_seq": int(seq)}}, session=session
                )

            await self._transaction(body)
            return
        update = {"$max": {"last_seq": int(seq)}, "$set": {"updated_at": _iso(datetime.now(UTC))}}
        if projector_name == "graph":

            async def graph_body(session: AsyncClientSession) -> None:
                await self._graph_source_guard(session, require_holder=True)
                await self._c("offsets").update_one(
                    {"_id": "graph"}, update, upsert=True, session=session
                )

            await self._transaction(graph_body)
            return
        try:
            await self._c("offsets").update_one({"_id": projector_name}, update, upsert=True)
        except DuplicateKeyError:  # two first checkpoints raced the insert: now it exists
            await self._c("offsets").update_one({"_id": projector_name}, update)

    async def reset_offset(self, projector_name: str) -> None:
        if projector_name == "entity_index":
            await self.reset_entity_index()
            return
        if projector_name == "records":
            await self.reset_records_projection()
            return
        if projector_name == "graph":

            async def graph_body(session: AsyncClientSession) -> None:
                await self._graph_source_guard(session, require_holder=True)
                binding = await self._c("projector_bindings").find_one(
                    {"_id.projector": "graph"}, session=session
                )
                if binding is not None and binding_source_name(str(binding["provider"])) == "neo4j":
                    raise StorageError(
                        "bound Neo4j graph checkpoint cannot be reset; rebuild uses a private target"
                    )
                await self._c("offsets").delete_one({"_id": "graph"}, session=session)

            await self._transaction(graph_body)
            return
        await self._c("offsets").delete_one({"_id": projector_name})
