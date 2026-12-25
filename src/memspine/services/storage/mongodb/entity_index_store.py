"""The entity name index collection."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Any, Protocol

from memspine.clients.mongodb.driver import (
    DuplicateKeyError,
    ReadConcern,
    ReadPreference,
    WriteConcern,
)
from memspine.services.storage.mongodb.support import Doc

if TYPE_CHECKING:
    from memspine.clients.mongodb.driver import AsyncClientSession, AsyncCollection
    from memspine.services.storage.entity_index_tables import EntityIndexRow


class MongoEntityDeleteHandler(Protocol):
    def __call__(
        self,
        namespace: str,
        kind: str,
        *,
        key: str | None = None,
        entity_id: str | None = None,
        ref: str | None = None,
    ) -> Awaitable[None]: ...


class MongoEntityIndexStore:
    """RM-130: the entity name index (:mod:`~memspine.services.storage.entity_index_tables`) as one
    MongoDB collection, one document per row keyed by the row's primary key."""

    _COLS = ("namespace", "kind", "key", "entity_id", "ref")

    def __init__(
        self,
        rows: AsyncCollection[Doc],
        *,
        owned_put: Callable[[Sequence[EntityIndexRow]], Awaitable[None]] | None = None,
        owned_delete: MongoEntityDeleteHandler | None = None,
        owned_clear: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._rows = rows
        self._owned_put = owned_put
        self._owned_delete = owned_delete
        self._owned_clear = owned_clear

    async def put(self, rows: Sequence[EntityIndexRow]) -> None:
        if self._owned_put is not None:
            await self._owned_put(rows)
            return
        for row in rows:
            doc: Doc = {c: getattr(row, c) for c in self._COLS}
            if row.kind == "merge":
                await self._put_merge(row, doc)
                continue
            await self._rows.replace_one(
                {"_id": dict(doc)},
                {**doc, "match": row.match, "data": dict(row.data), "seq": int(row.seq)},
                upsert=True,
            )

    async def _put_merge(self, row: Any, doc: Doc) -> None:
        """Normalize all link candidates for one absorbed entity in one transaction."""
        async with self._rows.database.client.start_session() as session:
            await session.with_transaction(
                lambda active: self._put_merge_on(row, doc, active),
                read_concern=ReadConcern("snapshot"),
                write_concern=WriteConcern("majority"),
                read_preference=ReadPreference.PRIMARY,
            )

    async def _put_merge_on(
        self, row: EntityIndexRow, doc: Doc, session: AsyncClientSession
    ) -> None:
        guard: Doc = {
            "namespace": row.namespace,
            "kind": "merge_guard",
            "key": row.ref,
            "entity_id": "",
            "ref": "",
        }
        guard_id = dict(guard)
        await self._rows.update_one(
            {"_id": guard_id},
            {"$setOnInsert": {**guard, "match": "", "data": {}, "seq": 0, "version": 0}},
            upsert=True,
            session=session,
        )
        await self._rows.update_one({"_id": guard_id}, {"$inc": {"version": 1}}, session=session)
        key = {"_id": dict(doc)}
        if row.data.get("link"):
            try:
                await self._rows.update_one(
                    key,
                    {
                        "$min": {"seq": int(row.seq)},
                        "$setOnInsert": {**doc, "match": row.match, "data": dict(row.data)},
                    },
                    upsert=True,
                    session=session,
                )
            except DuplicateKeyError:
                await self._rows.update_one(key, {"$min": {"seq": int(row.seq)}}, session=session)
        else:
            await self._rows.replace_one(
                key,
                {**doc, "match": row.match, "data": dict(row.data), "seq": int(row.seq)},
                upsert=True,
                session=session,
            )
        related = [
            item
            async for item in self._rows.find(
                {"namespace": row.namespace, "kind": "merge", "ref": row.ref},
                session=session,
            )
        ]
        earliest = min(related, key=lambda item: (int(item["seq"]), str(item["key"])))
        for item in related:
            if item.get("data", {}).get("link") and item["_id"] != earliest["_id"]:
                await self._rows.delete_one({"_id": item["_id"]}, session=session)

    async def put_on(self, session: AsyncClientSession, rows: Sequence[EntityIndexRow]) -> None:
        for row in rows:
            doc: Doc = {c: getattr(row, c) for c in self._COLS}
            if row.kind == "merge":
                await self._put_merge_on(row, doc, session)
            else:
                await self._rows.replace_one(
                    {"_id": dict(doc)},
                    {**doc, "match": row.match, "data": dict(row.data), "seq": int(row.seq)},
                    upsert=True,
                    session=session,
                )

    async def delete_on(
        self,
        session: AsyncClientSession,
        namespace: str,
        kind: str,
        *,
        key: str | None = None,
        entity_id: str | None = None,
        ref: str | None = None,
    ) -> None:
        await self._rows.delete_many(
            self._filter(namespace, kind, key=key, entity_id=entity_id, ref=ref),
            session=session,
        )

    async def clear_on(self, session: AsyncClientSession) -> None:
        await self._rows.delete_many({}, session=session)

    @staticmethod
    def _filter(namespace: str, kind: str, **cols: str | None) -> Doc:
        out: Doc = {"namespace": namespace, "kind": kind}
        out.update({k: v for k, v in cols.items() if v is not None})
        return out

    async def select(
        self,
        namespace: str,
        kind: str,
        *,
        key: str | None = None,
        entity_id: str | None = None,
        ref: str | None = None,
        match: str | None = None,
    ) -> list[Any]:
        from memspine.services.storage.entity_index_tables import EntityIndexRow

        found = self._rows.find(
            self._filter(namespace, kind, key=key, entity_id=entity_id, ref=ref, match=match)
        )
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
        return sorted(rows, key=lambda r: r.pk)

    async def delete(
        self,
        namespace: str,
        kind: str,
        *,
        key: str | None = None,
        entity_id: str | None = None,
        ref: str | None = None,
    ) -> None:
        if self._owned_delete is not None:
            await self._owned_delete(namespace, kind, key=key, entity_id=entity_id, ref=ref)
            return
        await self._rows.delete_many(
            self._filter(namespace, kind, key=key, entity_id=entity_id, ref=ref)
        )

    async def clear(self) -> None:
        if self._owned_clear is not None:
            await self._owned_clear()
            return
        await self._rows.delete_many({})

    async def select_after(
        self, namespace: str, kind: str, *, after: tuple[int, str, str, str] | None, limit: int
    ) -> list[Any]:
        """DS-12: one keyset page in ``(seq, key, entity_id, ref)`` order."""
        from memspine.services.storage.entity_index_tables import EntityIndexRow

        if limit <= 0:
            return []
        query: Doc = {"namespace": namespace, "kind": kind}
        if after is not None:
            seq, key, entity_id, ref = after
            query["$or"] = [
                {"seq": {"$gt": seq}},
                {"seq": seq, "key": {"$gt": key}},
                {"seq": seq, "key": key, "entity_id": {"$gt": entity_id}},
                {"seq": seq, "key": key, "entity_id": entity_id, "ref": {"$gt": ref}},
            ]
        found = (
            self._rows.find(query)
            .sort([("seq", 1), ("key", 1), ("entity_id", 1), ("ref", 1)])
            .limit(limit)
        )
        return [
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
