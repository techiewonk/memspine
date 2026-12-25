"""Views a projection callback gets inside the open transaction."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from memspine.clients.mongodb.driver import ASCENDING, ObjectId
from memspine.exceptions import StorageError
from memspine.services.storage.mongodb.entity_index_store import MongoEntityIndexStore
from memspine.services.storage.mongodb.support import Doc
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import MemoryRecord

if TYPE_CHECKING:
    from memspine.clients.mongodb.driver import AsyncClientSession
    from memspine.services.storage.entity_index_tables import EntityIndexRow
    from memspine.services.storage.mongodb import MongoRecordsStore


class _MongoEntityIndexTxView:
    """Index and record operations on the caller's one snapshot transaction."""

    def __init__(
        self, store: MongoRecordsStore, session: AsyncClientSession, namespace: str
    ) -> None:
        self._store = store
        self._session = session
        self._namespace = namespace
        self._rows = store._c("entity_index")

    def _require_namespace(self, namespace: str) -> None:
        if namespace != self._namespace:
            raise StorageError("entity index transaction cannot cross namespaces")

    async def put(self, rows: Sequence[EntityIndexRow]) -> None:
        for row in rows:
            self._require_namespace(row.namespace)
            doc: Doc = {c: getattr(row, c) for c in MongoEntityIndexStore._COLS}
            await self._rows.replace_one(
                {"_id": dict(doc)},
                {**doc, "match": row.match, "data": dict(row.data), "seq": int(row.seq)},
                upsert=True,
                session=self._session,
            )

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
        from memspine.services.storage.entity_index_tables import EntityIndexRow

        self._require_namespace(namespace)
        query = MongoEntityIndexStore._filter(
            namespace, kind, key=key, entity_id=entity_id, ref=ref, match=match
        )
        found = self._rows.find(query, session=self._session)
        rows = [
            EntityIndexRow(
                namespace=str(d["namespace"]),
                kind=str(d["kind"]),
                key=str(d["key"]),
                entity_id=str(d["entity_id"]),
                ref=str(d["ref"]),
                match=str(d.get("match", "")),
                data=dict(d.get("data") or {}),
                seq=int(d.get("seq", 0)),
            )
            async for d in found
        ]
        return sorted(rows, key=lambda row: row.pk)

    async def delete(
        self,
        namespace: str,
        kind: str,
        *,
        key: str | None = None,
        entity_id: str | None = None,
        ref: str | None = None,
    ) -> None:
        self._require_namespace(namespace)
        await self._rows.delete_many(
            MongoEntityIndexStore._filter(namespace, kind, key=key, entity_id=entity_id, ref=ref),
            session=self._session,
        )

    async def get_record(self, record_id: str) -> MemoryRecord | None:
        doc = await self._store._c("records").find_one(
            {"_id": record_id, "namespace": self._namespace},
            {"doc": 1},
            session=self._session,
        )
        return self._store._doc_to_record(doc) if doc is not None else None

    async def pending_events(self, limit: int) -> list[MemoryEvent]:
        if limit <= 0:
            return []
        rows = self._rows.find(
            {"namespace": self._namespace, "kind": "pending_positive"},
            {"seq": 1},
            sort=[("seq", ASCENDING)],
            limit=limit,
            session=self._session,
        )
        events: list[MemoryEvent] = []
        async for row in rows:
            seq = int(row["seq"])
            if seq < 1:
                raise StorageError("entity index pending canonical event is missing")
            doc = await self._store._c("events").find_one(
                {
                    "_id": seq,
                    "namespace": self._namespace,
                    "kind": EventKind.MARKER.value,
                },
                session=self._session,
            )
            if doc is None:
                raise StorageError("entity index pending canonical event is missing")
            events.append(self._store._doc_to_event(doc))
        return events


class _MongoRecordsTxView:
    """The records projector's one-session view, invalid after its callback returns."""

    def __init__(self, store: MongoRecordsStore, session: AsyncClientSession) -> None:
        self._store = store
        self._session = session
        self._active = True

    def _check(self) -> None:
        if not self._active:
            raise StorageError("records projection transaction view has expired")

    def close(self) -> None:
        self._active = False

    async def get_record(self, record_id: str) -> MemoryRecord | None:
        self._check()
        doc = await self._store._c("records").find_one(
            {"_id": record_id}, {"doc": 1}, session=self._session
        )
        return self._store._doc_to_record(doc) if doc is not None else None

    async def put_record(self, record: MemoryRecord) -> None:
        self._check()
        await self._store._c("records").update_one(
            {"_id": record.record_id},
            {
                "$set": self._store._record_fields(record),
                "$setOnInsert": {"order": ObjectId()},
            },
            upsert=True,
            session=self._session,
        )

    async def delete_record(self, record_id: str) -> None:
        self._check()
        await self._store._c("records").delete_one({"_id": record_id}, session=self._session)

    async def group_page(
        self, namespace: str, group_key: str, *, after_id: str | None, limit: int
    ) -> list[MemoryRecord]:
        self._check()
        if limit <= 0:
            return []
        query: Doc = {"namespace": namespace, "claim_group_key": group_key}
        if after_id is not None:
            query["_id"] = {"$gt": after_id}
        found = self._store._c("records").find(
            query,
            {"doc": 1},
            sort=[("_id", ASCENDING)],
            limit=limit,
            session=self._session,
        )
        return [self._store._doc_to_record(doc) async for doc in found]

    async def erasure_state(self, namespace: str, record_id: str) -> tuple[bool, bool]:
        self._check()
        fenced = await self._store._c("records_append_fence").find_one(
            {"_id": record_id}, {"_id": 1}, session=self._session
        )
        found = self._store._c("records_projection_membership").find(
            {"namespace": namespace, "record_id": record_id},
            {"kind": 1},
            session=self._session,
        )
        kinds = {str(doc["kind"]) async for doc in found}
        return fenced is not None or "erased" in kinds, "hidden" in kinds

    async def _mark(self, namespace: str, record_id: str, kind: str) -> None:
        self._check()
        await self._store._c("records_projection_membership").update_one(
            {"_id": {"namespace": namespace, "record_id": record_id, "kind": kind}},
            {"$setOnInsert": {"namespace": namespace, "record_id": record_id, "kind": kind}},
            upsert=True,
            session=self._session,
        )

    async def mark_erased(self, namespace: str, record_id: str) -> None:
        await self._mark(namespace, record_id, "erased")

    async def mark_hidden(self, namespace: str, record_id: str) -> None:
        await self._mark(namespace, record_id, "hidden")

    async def release_hidden(self, namespace: str, record_id: str) -> None:
        self._check()
        await self._store._c("records_projection_membership").delete_one(
            {"_id": {"namespace": namespace, "record_id": record_id, "kind": "hidden"}},
            session=self._session,
        )
