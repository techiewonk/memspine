"""Advance, purge and reset the entity name index."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from memspine.clients.mongodb.driver import ASCENDING, DESCENDING, ReturnDocument
from memspine.exceptions import RebuildUnavailableError, StorageError
from memspine.services.storage.mongodb.entity_index_store import MongoEntityIndexStore
from memspine.services.storage.mongodb.state import MongoState
from memspine.services.storage.mongodb.support import (
    _ENTITY_INDEX_KINDS,
    _ENTITY_INDEX_PURGE_PREFIX_PAGE,
    Doc,
    _iso,
)
from memspine.services.storage.mongodb.views import _MongoEntityIndexTxView
from memspine.services.storage.records_port import (
    EntityIndexAdvance,
    EntityIndexApplyBatch,
    EntityIndexApplyPurge,
)

if TYPE_CHECKING:
    from memspine.clients.mongodb.driver import AsyncClientSession
    from memspine.services.storage.entity_index_tables import EntityIndexRow
    from memspine.services.storage.mongodb import MongoRecordsStore


class EntityIndexPart(MongoState):
    """Advance, purge and reset the entity name index."""

    def entity_index_store(self) -> MongoEntityIndexStore:
        """RM-130: the entity name index projection (``entity_index`` collection)."""
        store = self.__dict__.get("_entity_index_store")
        if store is None:
            store = self.__dict__["_entity_index_store"] = MongoEntityIndexStore(
                self._c("entity_index"),
                owned_put=self._owned_entity_index_put,
                owned_delete=self._owned_entity_index_delete,
                owned_clear=self._owned_entity_index_clear,
            )
        return store

    async def _owned_entity_index_put(self, rows: Sequence[EntityIndexRow]) -> None:
        namespaces = sorted({row.namespace for row in rows})

        async def body(session: AsyncClientSession) -> None:
            await self._graph_source_guard(session)
            for namespace in namespaces:
                await self._entity_index_guard(session, namespace)
            await self.entity_index_store().put_on(session, rows)
            for namespace in namespaces:
                await self._c("entity_index_state").update_one(
                    {"_id": f"ns:{namespace}"}, {"$inc": {"revision": 1}}, session=session
                )

        await self._transaction(body)

    async def _owned_entity_index_delete(
        self,
        namespace: str,
        kind: str,
        *,
        key: str | None = None,
        entity_id: str | None = None,
        ref: str | None = None,
    ) -> None:
        async def body(session: AsyncClientSession) -> None:
            await self._graph_source_guard(session)
            await self._entity_index_guard(session, namespace)
            await self.entity_index_store().delete_on(
                session, namespace, kind, key=key, entity_id=entity_id, ref=ref
            )
            await self._c("entity_index_state").update_one(
                {"_id": f"ns:{namespace}"}, {"$inc": {"revision": 1}}, session=session
            )

        await self._transaction(body)

    async def _owned_entity_index_clear(self) -> None:
        await self.reset_entity_index()

    async def initialize_entity_index(self) -> None:
        """Pin rolling history when the entity projector is enabled, before its first read."""

        async def body(session: AsyncClientSession) -> None:
            await self._graph_source_guard(session)
            reset = await self._c("entity_index_state").find_one_and_update(
                {"_id": "reset"},
                {"$inc": {"guard": 1}},
                return_document=ReturnDocument.AFTER,
                session=session,
            )
            if reset is None:
                raise StorageError("entity index state is not set up: call start() first")
            await self._entity_index_register(session, reset)

        await self._transaction(body)

    async def assert_full_event_history(self) -> None:
        """Refuse full replay once retention has actually removed canonical events."""

        async def body(session: AsyncClientSession) -> None:
            reset = await self._c("entity_index_state").find_one_and_update(
                {"_id": "reset"},
                {"$inc": {"guard": 1}},
                return_document=ReturnDocument.AFTER,
                session=session,
            )
            if reset is None:
                raise StorageError("entity index state is not set up: call start() first")
            if int(reset.get("pruned_through", 0)) > 0:
                raise RebuildUnavailableError(
                    "event history was pruned (D-45); full replay is unavailable"
                )

        await self._transaction(body)

    async def _entity_index_register(self, session: AsyncClientSession, reset: Doc) -> None:
        """Refuse first use after actual pruning, then retain the zero checkpoint."""
        existing = await self._c("offsets").find_one(
            {"_id": "entity_index"}, {"_id": 1}, session=session
        )
        if existing is not None:
            return
        if int(reset.get("pruned_through", 0)) > 0:
            raise RebuildUnavailableError(
                "entity index cannot initialize after event history was pruned (D-45)"
            )
        await self._c("offsets").update_one(
            {"_id": "entity_index"},
            {"$setOnInsert": {"last_seq": 0}},
            upsert=True,
            session=session,
        )

    async def _entity_index_guard(
        self, session: AsyncClientSession, namespace: str
    ) -> tuple[int, int, int, int]:
        """Write both guards before any snapshot read of projection state or events."""
        state = self._c("entity_index_state")
        reset = await state.find_one_and_update(
            {"_id": "reset"},
            {"$inc": {"guard": 1}},
            return_document=ReturnDocument.AFTER,
            session=session,
        )
        if reset is None:
            raise StorageError("entity index state is not set up: call start() first")
        await self._entity_index_register(session, reset)
        ns = await state.find_one_and_update(
            {"_id": f"ns:{namespace}"},
            {
                "$inc": {"guard": 1},
                "$setOnInsert": {"scan_cursor": 0, "cursor": 0, "revision": 0},
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
            session=session,
        )
        assert ns is not None
        return (
            int(reset["epoch"]),
            int(ns["scan_cursor"] if "scan_cursor" in ns else ns["cursor"]),
            int(ns["cursor"]),
            int(ns["revision"]),
        )

    async def _entity_index_offset(self, session: AsyncClientSession) -> int:
        doc = await self._c("offsets").find_one(
            {"_id": "entity_index"}, {"last_seq": 1}, session=session
        )
        return int(doc["last_seq"]) if doc is not None else 0

    async def _entity_index_prefix(
        self,
        session: AsyncClientSession,
        target: int,
        own_namespace: str,
        own_cursor: int,
        limit: int,
    ) -> int:
        """Advance a bounded global prefix only through covered relevant events."""
        prior = await self._entity_index_offset(session)
        if target <= prior:
            return prior
        docs = [
            doc
            async for doc in self._c("events").find(
                {"_id": {"$gt": prior, "$lte": target}},
                {"_id": 1, "kind": 1, "namespace": 1},
                sort=[("_id", ASCENDING)],
                limit=limit + 1,
                session=session,
            )
        ]
        page = docs[:limit]
        cursors: dict[str, int] = {own_namespace: own_cursor}
        prefix = prior
        for doc in page:
            seq = int(doc["_id"])
            if doc["kind"] in _ENTITY_INDEX_KINDS:
                ns = str(doc["namespace"])
                if ns not in cursors:
                    row = await self._c("entity_index_state").find_one(
                        {"_id": f"ns:{ns}"}, {"cursor": 1}, session=session
                    )
                    cursors[ns] = int(row["cursor"]) if row is not None else 0
                if cursors[ns] < seq:
                    prefix = seq - 1
                    break
            prefix = seq
        else:
            if len(docs) <= limit:
                prefix = target
        if prefix > prior:
            await self._c("offsets").update_one(
                {"_id": "entity_index"},
                {"$set": {"last_seq": prefix, "updated_at": _iso(datetime.now(UTC))}},
                upsert=True,
                session=session,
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
            raise ValueError("entity index limit must be positive and target nonnegative")

        async def body(session: AsyncClientSession) -> EntityIndexAdvance:
            await self._graph_source_guard(session)
            epoch, scan_cursor, cursor, revision = await self._entity_index_guard(
                session, namespace
            )
            head = await self._c("events").find_one(
                {}, {"_id": 1}, sort=[("_id", DESCENDING)], session=session
            )
            target = max(
                scan_cursor,
                min(max(0, int(target_seq)), int(head["_id"]) if head else 0),
            )
            events = [
                self._doc_to_event(doc)
                async for doc in self._c("events").find(
                    {
                        "_id": {"$gt": scan_cursor, "$lte": target},
                        "namespace": namespace,
                        "kind": {"$in": _ENTITY_INDEX_KINDS},
                    },
                    sort=[("_id", ASCENDING)],
                    limit=limit + 1,
                    session=session,
                )
            ]
            batch = events[:limit]
            effects = await apply_batch(
                _MongoEntityIndexTxView(cast("MongoRecordsStore", self), session, namespace), batch
            )
            next_scan = max(
                scan_cursor, target if len(events) <= limit else int(batch[-1].seq or 0)
            )
            earliest = await self._c("entity_index").find_one(
                {"namespace": namespace, "kind": "pending_positive"},
                {"seq": 1},
                sort=[("seq", ASCENDING)],
                session=session,
            )
            next_cursor = min(next_scan, int(earliest["seq"]) - 1) if earliest else next_scan
            if next_cursor < cursor:
                raise StorageError("entity index pending marker regressed its certified cursor")
            complete = next_scan >= target and next_cursor >= target
            next_revision = revision + int(effects.changed)
            if next_scan != scan_cursor or next_cursor != cursor or next_revision != revision:
                await self._c("entity_index_state").update_one(
                    {"_id": f"ns:{namespace}"},
                    {
                        "$set": {
                            "scan_cursor": next_scan,
                            "cursor": next_cursor,
                            "revision": next_revision,
                        }
                    },
                    session=session,
                )
            global_offset = await self._entity_index_prefix(
                session, target, namespace, next_cursor, limit
            )
            return EntityIndexAdvance(
                epoch,
                next_cursor,
                next_revision,
                global_offset,
                complete,
                len(batch),
                effects,
            )

        return await self._transaction(body)

    async def purge_entity_index(
        self,
        namespace: str,
        record_ids: Sequence[str],
        apply_purge: EntityIndexApplyPurge,
    ) -> EntityIndexAdvance:
        ids = tuple(dict.fromkeys(str(rid) for rid in record_ids if rid))

        async def body(session: AsyncClientSession) -> EntityIndexAdvance:
            await self._graph_source_guard(session)
            epoch, scan, cursor, revision = await self._entity_index_guard(session, namespace)
            effects = await apply_purge(
                _MongoEntityIndexTxView(cast("MongoRecordsStore", self), session, namespace), ids
            )
            earliest = await self._c("entity_index").find_one(
                {"namespace": namespace, "kind": "pending_positive"},
                {"seq": 1},
                sort=[("seq", ASCENDING)],
                session=session,
            )
            next_cursor = min(scan, int(earliest["seq"]) - 1) if earliest else scan
            if next_cursor < cursor:
                raise StorageError("entity index purge regressed its certified cursor")
            if effects.changed:
                revision += 1
            if effects.changed or next_cursor != cursor:
                await self._c("entity_index_state").update_one(
                    {"_id": f"ns:{namespace}"},
                    {"$set": {"cursor": next_cursor, "revision": revision}},
                    session=session,
                )
            head = await self._c("events").find_one(
                {}, {"_id": 1}, sort=[("_id", DESCENDING)], session=session
            )
            global_offset = await self._entity_index_prefix(
                session,
                int(head["_id"]) if head is not None else 0,
                namespace,
                next_cursor,
                _ENTITY_INDEX_PURGE_PREFIX_PAGE,
            )
            return EntityIndexAdvance(
                epoch,
                next_cursor,
                revision,
                global_offset,
                next_cursor >= scan,
                0,
                effects,
            )

        return await self._transaction(body)

    async def reset_entity_index(self) -> EntityIndexAdvance:
        async def body(session: AsyncClientSession) -> EntityIndexAdvance:
            await self._graph_source_guard(session)
            state = self._c("entity_index_state")
            reset = await state.find_one_and_update(
                {"_id": "reset"},
                {"$inc": {"epoch": 1, "guard": 1}},
                return_document=ReturnDocument.AFTER,
                session=session,
            )
            if reset is None:
                raise StorageError("entity index state is not set up: call start() first")
            if int(reset.get("pruned_through", 0)) > 0:
                raise RebuildUnavailableError(
                    "entity index cannot reset after event history was pruned (D-45)"
                )
            await self._c("entity_index").delete_many({}, session=session)
            await state.delete_many({"_id": {"$ne": "reset"}}, session=session)
            await self._c("offsets").update_one(
                {"_id": "entity_index"},
                {"$set": {"last_seq": 0, "updated_at": _iso(datetime.now(UTC))}},
                upsert=True,
                session=session,
            )
            return EntityIndexAdvance(int(reset["epoch"]), 0, 0, 0, True, 0)

        return await self._transaction(body)

    async def entity_index_revision(self, namespace: str) -> tuple[int, int]:
        async def body(session: AsyncClientSession) -> tuple[int, int]:
            state = self._c("entity_index_state")
            reset = await state.find_one({"_id": "reset"}, {"epoch": 1}, session=session)
            ns = await state.find_one({"_id": f"ns:{namespace}"}, {"revision": 1}, session=session)
            return (int(reset["epoch"]) if reset else 0, int(ns["revision"]) if ns else 0)

        return await self._transaction(body)
