"""The read model: store, find and list memory records."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

import orjson

from memspine.clients.mongodb.driver import ASCENDING, DESCENDING, ObjectId
from memspine.exceptions import StorageError
from memspine.services.storage.mongodb.state import MongoState
from memspine.services.storage.mongodb.support import _LIVE_STATUSES, Doc, _sort_key
from memspine.store.records import MemoryRecord

if TYPE_CHECKING:
    from memspine.clients.mongodb.driver import AsyncClientSession


class RecordsPart(MongoState):
    """The read model: store, find and list memory records."""

    # ---------------------------------------------------------------- read model
    @staticmethod
    def _record_fields(record: MemoryRecord) -> Doc:
        from memspine.store.claim_cardinality import group_key, record_group_of

        group = record_group_of(record)
        return {
            "namespace": record.namespace,
            "claim_group_key": group_key(group) if group is not None else None,
            "memory_type": record.memory_type,
            "group_id": record.group_id,
            "entity": record.entity,
            "attribute": record.attribute,
            "open": record.valid_to is None,
            "status": record.status.value,
            "version": record.version,
            "quarantined": bool(record.quarantined),
            "layer": record.layer,
            "recorded_key": _sort_key(record.recorded_at),
            "session_key": record.source.message_id,
            "source_role": record.source.role,
            "parents": [str(p) for p in (record.source.parents or [])],
            # The whole record as its own JSON (bytes as base64, big ints exact): lossless.
            "doc": record.model_dump_json(),
        }

    @staticmethod
    def _doc_to_record(doc: Doc) -> MemoryRecord:
        return MemoryRecord.model_validate_json(doc["doc"])

    async def upsert_record(self, record: MemoryRecord) -> None:
        async def body(session: AsyncClientSession) -> None:
            await self._graph_source_guard(session)
            await self._records_guard(session)
            if await self._c("records_append_fence").find_one(
                {"_id": record.record_id}, {"_id": 1}, session=session
            ):
                raise StorageError("record id is permanently erased")
            owner = await self._c("records_append_identity").find_one(
                {"_id": record.record_id}, {"namespace": 1}, session=session
            )
            if owner is not None and owner["namespace"] != record.namespace:
                raise StorageError("record id belongs to another namespace")
            existing = await self._c("records").find_one(
                {"_id": record.record_id}, {"namespace": 1}, session=session
            )
            if existing is not None and existing["namespace"] != record.namespace:
                raise StorageError("record id belongs to another namespace")
            await self._c("records").update_one(
                {"_id": record.record_id},
                {"$set": self._record_fields(record), "$setOnInsert": {"order": ObjectId()}},
                upsert=True,
                session=session,
            )

        await self._transaction(body)

    async def get_record(self, record_id: str) -> MemoryRecord | None:
        doc = await self._c("records").find_one({"_id": record_id}, {"doc": 1})
        return self._doc_to_record(doc) if doc is not None else None

    async def get_records(self, record_ids: Sequence[str]) -> dict[str, MemoryRecord]:
        """RM-115: one ``$in`` query (missing ids absent; duplicates read once)."""
        ids = list(dict.fromkeys(str(r) for r in record_ids if r))
        if not ids:
            return {}
        cursor = self._c("records").find({"_id": {"$in": ids}}, {"doc": 1})
        return {str(doc["_id"]): self._doc_to_record(doc) async for doc in cursor}

    async def claim_group_page(
        self, namespace: str, group_key: str, *, after_id: str | None, limit: int
    ) -> list[MemoryRecord]:
        """One indexed current-claim page for the public visibility overlay."""
        if limit <= 0:
            return []
        query: Doc = {"namespace": namespace, "claim_group_key": group_key}
        if after_id is not None:
            query["_id"] = {"$gt": after_id}
        found = self._c("records").find(query, {"doc": 1}, sort=[("_id", ASCENDING)], limit=limit)
        return [self._doc_to_record(doc) async for doc in found]

    async def claim_group_snapshot(self, namespace: str, group_key: str) -> list[MemoryRecord]:
        """Read one complete indexed, currently visible group from one snapshot."""

        async def body(session: AsyncClientSession) -> list[MemoryRecord]:
            found = self._c("records").find(
                {"namespace": namespace, "claim_group_key": group_key},
                {"_id": 1, "doc": 1},
                sort=[("_id", ASCENDING)],
                session=session,
            )
            rows = [doc async for doc in found]
            if not rows:
                return []
            ids = [str(doc["_id"]) for doc in rows]
            excluded = await self._hidden_or_erased_ids(session, namespace, ids)
            return [self._doc_to_record(doc) for doc in rows if str(doc["_id"]) not in excluded]

        return await self._transaction(body)

    async def _hidden_or_erased_ids(
        self, session: AsyncClientSession, namespace: str, record_ids: Sequence[str]
    ) -> set[str]:
        found: set[str] = set()
        unique = list(dict.fromkeys(str(rid) for rid in record_ids if rid))
        for start in range(0, len(unique), 512):
            ids = unique[start : start + 512]
            membership = self._c("records_projection_membership").find(
                {
                    "namespace": namespace,
                    "record_id": {"$in": ids},
                    "kind": {"$in": ["erased", "hidden"]},
                },
                {"record_id": 1},
                session=session,
            )
            async for doc in membership:
                found.add(str(doc["record_id"]))
            fences = self._c("records_append_fence").find(
                {"_id": {"$in": ids}}, {"_id": 1}, session=session
            )
            async for doc in fences:
                found.add(str(doc["_id"]))
        return found

    async def hidden_or_erased_record_ids(
        self, namespace: str, record_ids: Sequence[str]
    ) -> set[str]:
        """ID-only negative membership for a historical population in one snapshot."""
        if not namespace:
            raise ValueError("record visibility namespace must be nonempty")

        async def body(session: AsyncClientSession) -> set[str]:
            return await self._hidden_or_erased_ids(session, namespace, record_ids)

        return await self._transaction(body)

    async def _find_records(self, query: Doc) -> list[MemoryRecord]:
        cursor = self._c("records").find(query, {"doc": 1}, sort=[("order", ASCENDING)])
        return [self._doc_to_record(doc) async for doc in cursor]

    async def list_records(
        self, namespace: str, memory_type: str | None = None, group_id: str | None = None
    ) -> list[MemoryRecord]:
        query: Doc = {"namespace": namespace}
        if memory_type is not None:
            query["memory_type"] = memory_type
        if group_id is not None:
            query["group_id"] = group_id
        return await self._find_records(query)

    async def list_namespaces(self) -> list[str]:
        return sorted(str(ns) for ns in await self._c("records").distinct("namespace"))

    async def find_active_fact(
        self, namespace: str, entity: str, attribute: str
    ) -> MemoryRecord | None:
        """Semantic only, open validity, not deleted, not quarantined, latest recorded."""
        doc = await self._c("records").find_one(
            {
                "namespace": namespace,
                "memory_type": "semantic",
                "entity": entity,
                "attribute": attribute,
                "open": True,
                "status": {"$ne": "deleted"},
                "quarantined": False,
            },
            {"doc": 1},
            sort=[("recorded_key", DESCENDING)],
        )
        return self._doc_to_record(doc) if doc is not None else None

    async def find_active_untyped_fact(
        self, namespace: str, entity: str, attribute: str
    ) -> MemoryRecord | None:
        """The latest keyed semantic incumbent outside a comparable claim group."""
        doc = await self._c("records").find_one(
            {
                "namespace": namespace,
                "memory_type": "semantic",
                "entity": entity,
                "attribute": attribute,
                "claim_group_key": None,  # Mongo matches both null and missing legacy rows.
                "open": True,
                "status": {"$ne": "deleted"},
                "quarantined": False,
            },
            {"doc": 1},
            sort=[("recorded_key", DESCENDING)],
        )
        return self._doc_to_record(doc) if doc is not None else None

    async def list_session_records(
        self, namespace: str, session_key: str, roles: Sequence[str] | None = None
    ) -> list[MemoryRecord]:
        query: Doc = {"namespace": namespace, "session_key": session_key}
        if roles is not None:
            query["source_role"] = {"$in": list(roles)}
        return await self._find_records(query)

    async def delete_all_records(self) -> None:
        async def body(session: AsyncClientSession) -> None:
            await self._graph_source_guard(session)
            await self._records_guard(session)
            await self._c("records").delete_many({}, session=session)

        await self._transaction(body)

    async def quarantined_ids(self, record_ids: Sequence[str]) -> set[str]:
        ids = list(dict.fromkeys(str(r) for r in record_ids if r))
        if not ids:
            return set()
        cursor = self._c("records").find({"_id": {"$in": ids}, "quarantined": True}, {"_id": 1})
        return {str(doc["_id"]) async for doc in cursor}

    async def recent_contents(self, namespace: str, limit: int) -> list[str]:
        """The newest ``limit`` live contents, oldest first (ties in insertion order)."""
        if limit <= 0:
            return []
        cursor = self._c("records").find(
            {"namespace": namespace, "quarantined": False},
            {"doc": 1},
            sort=[("recorded_key", DESCENDING), ("order", DESCENDING)],
            limit=limit,
        )
        newest = [str(orjson.loads(doc["doc"])["content"]) async for doc in cursor]
        return newest[::-1]

    async def layer_counts(self, namespace: str) -> dict[str, int]:
        live: Doc = {
            "namespace": namespace,
            "status": {"$in": list(_LIVE_STATUSES)},
            "quarantined": False,
        }
        records = self._c("records")
        cursor = await records.aggregate(
            [
                {"$match": {**live, "layer": {"$type": "string"}}},
                {"$group": {"_id": "$layer", "n": {"$sum": 1}}},
            ]
        )
        counts = {str(doc["_id"]): int(doc["n"]) async for doc in cursor}
        # A document written before the layer field existed counts on the layer it hydrates to.
        async for doc in records.find({**live, "layer": {"$exists": False}}, {"doc": 1}):
            layer = self._doc_to_record(doc).layer
            counts[layer] = counts.get(layer, 0) + 1
        return counts

    async def count_quarantined(self, namespace: str) -> int:
        return int(
            await self._c("records").count_documents({"namespace": namespace, "quarantined": True})
        )

    async def list_quarantined(self, namespace: str) -> list[MemoryRecord]:
        return await self._find_records({"namespace": namespace, "quarantined": True})

    async def delete_record(self, record_id: str) -> None:
        async def body(session: AsyncClientSession) -> None:
            await self._graph_source_guard(session)
            await self._records_guard(session)
            await self._c("records").delete_one({"_id": record_id}, session=session)

        await self._transaction(body)

    async def list_children(self, namespace: str, parent_ids: Sequence[str]) -> list[MemoryRecord]:
        if not parent_ids:
            return []
        return await self._find_records(
            {"namespace": namespace, "parents": {"$in": [str(p) for p in parent_ids]}}
        )
