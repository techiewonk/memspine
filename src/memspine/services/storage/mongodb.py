"""MongoDB ``records`` store (RM-112, ADR-081): the :class:`RecordsStore` port without SQL.

The adapter receives an open :class:`~memspine.clients.mongodb.MongoConnector` and never opens
a connection itself (``docs/CLIENT_ADAPTER_FACTORY_STANDARD.md``). It needs a replica set or a
sharded cluster: every log append is a multi-document transaction (the connector refuses a
standalone server). Contract text: ``docs/RECORDS_STORE_CONTRACT.md``.

Collections (``<prefix><name>``; schema version :data:`SCHEMA_REVISION` in ``meta``):

* ``events`` - the append-only log. ``_id`` is the ``seq``, taken from the ``events`` counter
  document by ``findOneAndUpdate($inc)`` INSIDE the append transaction, so two appenders
  conflict on the counter and serialise: seqs are dense, strictly increasing in commit order
  and never reused (an aborted append rolls the counter back with it). The payload is the
  canonical JSON bytes the fingerprint hashed (optionally zstd), so it round-trips exactly.
* ``outbox`` - outbox items, offset per ``(scope, stage)`` from a counter document in the
  same transaction as the event; a ``$jsonSchema`` validator is the store-side constraint.
* ``offsets`` - projector high-water marks (``$max`` upsert: advance-only, race-free).
* ``leases`` - epoch-fenced leases, judged by the server clock (``$$NOW``), on a sync client.
* ``records`` - the read model: the record as its pydantic JSON plus the indexed key fields.
* ``lineage`` - (child, parent, role) edges, unique, ordered by a counter-assigned ``order``.
* ``counters`` / ``meta`` - sequence counters, the schema version document and the deployment
  identity document (``_id: "deployment"``).
* ``projector_bindings`` - the provider target each projector checkpoint belongs to (RM-112).

Event-log modes: ``full`` and ``rolling``. ``ephemeral`` is refused: a cluster store that
persists nothing has no reason to exist, and an in-process seq is not shared by processes.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

import orjson
import zstandard

from memspine.clients.mongodb.driver import (
    ASCENDING,
    DESCENDING,
    CollectionInvalid,
    DuplicateKeyError,
    ObjectId,
    ReadConcern,
    ReadPreference,
    ReturnDocument,
    WriteConcern,
)
from memspine.config.constants import ZSTD_LEVEL
from memspine.derive.run.failure_ledger import FailureLedgerPort
from memspine.exceptions import ConfigError, RebuildUnavailableError, StorageError
from memspine.observability.logging import get_logger
from memspine.schemas.durable.lineage import LineageEdge
from memspine.services.base import CapabilityManifest, ServiceAdapter
from memspine.services.storage.graph_admission import current_graph_token
from memspine.services.storage.graph_rebuild_port import (
    GraphRouteCertificate,
    GraphRoutePort,
    initial_graph_route,
)
from memspine.services.storage.intake_port import (
    IntakeLedger,
    PinnedIntakeApplied,
    PinnedIntakeSettlement,
)
from memspine.services.storage.records_port import (
    EntityIndexAdvance,
    EntityIndexApplyBatch,
    EntityIndexApplyPurge,
    ProjectionTargetBinding,
    RecordsAdvance,
    RecordsProjectionView,
    binding_source_name,
    require_binding_match,
)
from memspine.store.entity_pin import (
    PinPreconditionError,
    PinProjectionLag,
    PinProof,
    checked_pin_links,
    multi_party_record,
    needs_pin_proof,
    seal_event,
    verify_current_pin,
    verify_fresh_secondary_decision,
    verify_secondary_continuity,
)
from memspine.store.entity_resolution import IncompleteEntityDecision, match_index
from memspine.store.events import EventKind, EventLogMode, MemoryEvent, canonical_payload
from memspine.store.leases import NamespaceLease
from memspine.store.pin_intake import (
    PinnedSourceLink,
    check_pinned_links,
    check_pinned_record,
    check_retained_acceptance,
)
from memspine.store.record_event_ids import affected_record_ids, validate_record_event_shape
from memspine.store.records import MemoryRecord
from memspine.store.semantic_cap import (
    SEMANTIC_CAP_LINEAGE_MAX_DEPTH,
    SEMANTIC_CAP_LINEAGE_MAX_EDGES,
    SemanticCapAcceptance,
    SemanticCapAuditSidecar,
    SemanticCapCompletion,
    SemanticCapLineageSnapshot,
    SemanticCapPolicyDecision,
    SemanticCapPrecondition,
    lineage_snapshot_from_rows,
    namespace_records_digest,
    semantic_cap_graph_fence_current,
    semantic_cap_precondition_current,
    validate_semantic_cap_audit_sidecar,
    validate_semantic_cap_marker,
)
from memspine.trust.erasure import redact_record, scrub_partition_nodes
from memspine.trust.privacy import current_principal

if TYPE_CHECKING:
    from memspine.clients.mongodb import MongoConnector
    from memspine.clients.mongodb.driver import (
        AsyncClientSession,
        AsyncCollection,
        AsyncDatabase,
        Collection,
        Database,
    )
    from memspine.schemas.durable.common import OwnerScope
    from memspine.services.storage.entity_index_tables import EntityIndexRow
    from memspine.services.storage.records_port import OutboxItem

__all__ = [
    "SCHEMA_REVISION",
    "SCHEMA_VERSION",
    "MongoLeaseTable",
    "MongoProjectionBindingStore",
    "MongoRecordsStore",
]

_log = get_logger(__name__)

#: Record statuses that count as live in :meth:`MongoRecordsStore.layer_counts` (as in SQL).
_LIVE_STATUSES = ("activated", "resolving")

_ENTITY_INDEX_KINDS = (
    EventKind.WRITE.value,
    EventKind.FORGET.value,
    EventKind.MARKER.value,
    EventKind.DECAY_TRANSITION.value,
    EventKind.REGISTRY_ERASURE_FENCE.value,
)

# Purge has no caller page size; cap its checkpoint scan independently of backlog size.
_ENTITY_INDEX_PURGE_PREFIX_PAGE = 2048

#: Current collection format; old stores are refused without adoption or mutation.
SCHEMA_VERSION = 3
SCHEMA_REVISION = f"mongodb-records-v{SCHEMA_VERSION}"

Doc = dict[str, Any]

_OUTBOX_VALIDATOR: Doc = {
    "$jsonSchema": {
        "bsonType": "object",
        "required": ["tenant", "owner", "owner_kind", "stage", "offset", "payload", "created_at"],
        "properties": {
            "tenant": {"bsonType": "string", "minLength": 1},
            "owner": {"bsonType": "string", "minLength": 1},
            "owner_kind": {"bsonType": "string"},
            "stage": {"bsonType": "string", "minLength": 1},
            "offset": {"bsonType": ["int", "long"], "minimum": 0},
            "payload": {"bsonType": "string"},
            "created_at": {"bsonType": "string"},
        },
    }
}

#: (collection, keys, options) - every index the store uses, created idempotently.
_INDEXES: tuple[tuple[str, list[tuple[str, int]], Doc], ...] = (
    ("events", [("event_id", ASCENDING)], {"unique": True, "name": "event_id_unique"}),
    ("events", [("namespace", ASCENDING), ("_id", ASCENDING)], {"name": "namespace_seq"}),
    ("events", [("ts_at", ASCENDING)], {"name": "ts_at"}),
    (
        "outbox",
        [("tenant", 1), ("owner", 1), ("owner_kind", 1), ("stage", 1), ("offset", 1)],
        {"unique": True, "name": "scope_stage_offset_unique"},
    ),
    ("records", [("namespace", 1), ("memory_type", 1), ("order", 1)], {"name": "ns_type"}),
    ("records", [("namespace", 1), ("group_id", 1)], {"name": "ns_group"}),
    (
        "records",
        [("namespace", 1), ("entity", 1), ("attribute", 1), ("recorded_key", -1)],
        {"name": "ns_fact_key"},
    ),
    (
        "records",
        [
            ("namespace", 1),
            ("entity", 1),
            ("attribute", 1),
            ("claim_group_key", 1),
            ("recorded_key", -1),
        ],
        {"name": "ns_untyped_fact"},
    ),
    ("records", [("namespace", 1), ("session_key", 1)], {"name": "ns_session"}),
    (
        "records",
        [("namespace", 1), ("claim_group_key", 1), ("_id", 1)],
        {"name": "claim_group_page"},
    ),
    ("records", [("namespace", 1), ("parents", 1)], {"name": "ns_parents"}),
    (
        "lineage",
        [("child", 1), ("parent", 1), ("role", 1)],
        {"unique": True, "name": "edge_unique"},
    ),
    ("lineage", [("parent", 1), ("order", 1)], {"name": "parent_order"}),
    ("lineage", [("child", 1), ("order", 1)], {"name": "child_order"}),
    ("records", [("namespace", 1), ("quarantined", 1), ("order", 1)], {"name": "ns_quarantine"}),
    (
        "intake_source",
        [("scope_key", 1), ("source_id", 1)],
        {"unique": True, "name": "scope_source"},
    ),
    ("intake_write", [("scope_key", 1), ("write_id", 1)], {"unique": True, "name": "scope_write"}),
    (
        "intake_intent",
        [("scope_key", 1), ("status", 1), ("created_at", 1), ("_id", 1)],
        {"name": "scope_status_created"},
    ),
    (
        "intake_message_identity",
        [("namespace", 1), ("message_id", 1)],
        {"unique": True, "name": "namespace_message"},
    ),
    (
        "intake_conversation_identity",
        [("namespace", 1), ("conversation_id", 1)],
        {"unique": True, "name": "namespace_conversation"},
    ),
    (
        "intake_derivation_discovery",
        [("intent_id", 1), ("stage", 1)],
        {"unique": True, "name": "intent_stage"},
    ),
    (
        "intake_derivation_policy",
        [("scope_key", 1), ("stage", 1)],
        {"unique": True, "name": "scope_stage"},
    ),
    ("outbox_job", [("seq", 1)], {"unique": True, "name": "seq_unique"}),
    ("outbox_job", [("state", 1), ("seq", 1)], {"name": "state_seq"}),
    (
        "outbox_job",
        [("tenant", 1), ("owner", 1), ("owner_kind", 1), ("stage", 1), ("state", 1), ("seq", 1)],
        {"name": "scope_stage_state"},
    ),
    (
        "outbox_job",
        [("tenant", 1), ("owner", 1), ("owner_kind", 1), ("stage", 1)],
        {"unique": True, "name": "running_key", "partialFilterExpression": {"state": "running"}},
    ),
    (
        "outbox_progress",
        [("tenant", 1), ("owner", 1), ("owner_kind", 1), ("job_kind", 1)],
        {"unique": True, "name": "scope_kind"},
    ),
    (
        "outbox_draft",
        [
            ("tenant", 1),
            ("owner", 1),
            ("owner_kind", 1),
            ("stage", 1),
            ("window_key", 1),
            ("record_id", 1),
        ],
        {"unique": True, "name": "scope_window_record"},
    ),
    (
        "outbox_draft",
        [("tenant", 1), ("owner", 1), ("owner_kind", 1), ("stage", 1), ("record_id", 1)],
        {"name": "scope_record"},
    ),
    ("outbox_effect", [("effect_id", 1)], {"unique": True, "name": "effect_id_unique"}),
    (
        "outbox",
        [("tenant", 1), ("owner", 1), ("owner_kind", 1), ("stage", 1), ("staging_id", 1)],
        {
            "unique": True,
            "name": "staging_identity",
            "partialFilterExpression": {"staging_id": {"$exists": True}},
        },
    ),
    (
        "outbox_effect",
        [("tenant", 1), ("owner", 1), ("owner_kind", 1), ("layer", 1)],
        {"name": "scope_layer"},
    ),
    ("outbox_effect", [("job_id", 1), ("item_offset", 1)], {"name": "job_offset"}),
    (
        "outbox_source_membership",
        [("tenant", 1), ("owner", 1), ("owner_kind", 1), ("stage", 1), ("record_id", 1)],
        {"unique": True, "name": "scope_stage_record"},
    ),
    ("dead_letters", [("ns", 1), ("_id", 1)], {"name": "namespace_id"}),
)

#: The server's clock in epoch seconds (aggregation expression, MongoDB >= 4.2).
_NOW_S: Doc = {"$divide": [{"$toLong": "$$NOW"}, 1000]}


def _iso(ts: datetime) -> str:
    return ts.astimezone(UTC).isoformat()


def _sort_key(ts: datetime) -> str:
    """A lexically sortable UTC timestamp (fixed width, microseconds)."""
    aware = ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
    return aware.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class MongoLeaseTable:
    """The :class:`~memspine.services.storage.records_port.LeasePort` on MongoDB.

    Synchronous (lease holders run in threads and processes). Each operation is one atomic
    single-document update; expiry is judged by the server clock (``$$NOW``), never the
    host's, so clock skew between processes cannot hand a live lease to a second holder."""

    def __init__(self, collection: Collection[Doc]) -> None:
        self._leases = collection

    @staticmethod
    def _lease(doc: Doc) -> NamespaceLease:
        return NamespaceLease(
            ns=str(doc["_id"]),
            owner=str(doc["owner"]),
            epoch=int(doc["epoch"]),
            job_id=str(doc["job_id"]),
            lease_until=float(doc["lease_until"]),
            heartbeat_at=float(doc["heartbeat_at"]),
        )

    def claim(self, ns: str, owner: str, job_id: str, ttl: float) -> NamespaceLease | None:
        """Take the lease when absent or expired (epoch + 1); None while another holds it.

        One atomic upsert with a conditional pipeline (``$expr`` is not allowed in an upsert
        filter): the document takes this claim's token only when it had no live holder, and
        the claim won when the returned token is its own. Of concurrent claims exactly one
        token lands."""
        token = ObjectId()

        def take(value: Any, keep: Any) -> Doc:
            return {"$cond": ["$_free", value, keep]}

        pipeline: list[Doc] = [
            {
                "$set": {
                    "_free": {
                        "$or": [
                            {"$eq": [{"$type": "$lease_until"}, "missing"]},
                            {"$lte": ["$lease_until", _NOW_S]},
                        ]
                    }
                }
            },
            {
                "$set": {
                    "owner": take({"$literal": owner}, "$owner"),
                    "job_id": take({"$literal": job_id}, "$job_id"),
                    "epoch": take({"$add": [{"$ifNull": ["$epoch", 0]}, 1]}, "$epoch"),
                    "lease_until": take({"$add": [_NOW_S, float(ttl)]}, "$lease_until"),
                    "heartbeat_at": take(_NOW_S, "$heartbeat_at"),
                    "token": take(token, "$token"),
                }
            },
            {"$unset": "_free"},
        ]
        doc: Doc | None = None
        for attempt in range(2):
            try:
                doc = self._leases.find_one_and_update(
                    {"_id": ns}, pipeline, upsert=True, return_document=ReturnDocument.AFTER
                )
                break
            except DuplicateKeyError:  # two first claims raced the insert: re-run on the doc
                if attempt:
                    raise
        if doc is None or doc.get("token") != token:
            return None
        return self._lease(doc)

    def heartbeat(self, lease: NamespaceLease, ttl: float) -> NamespaceLease | None:
        """Extend a current lease; None when a takeover has fenced it."""
        doc = self._leases.find_one_and_update(
            {"_id": lease.ns, "epoch": lease.epoch},
            [{"$set": {"lease_until": {"$add": [_NOW_S, float(ttl)]}, "heartbeat_at": _NOW_S}}],
            return_document=ReturnDocument.AFTER,
        )
        return None if doc is None else self._lease(doc)

    def release(self, lease: NamespaceLease) -> bool:
        """Free a current lease (the epoch stays, so the next claim bumps it)."""
        result = self._leases.update_one(
            {"_id": lease.ns, "epoch": lease.epoch}, {"$set": {"lease_until": 0.0}}
        )
        return result.matched_count == 1

    def get_lease(self, ns: str) -> NamespaceLease | None:
        doc = self._leases.find_one({"_id": ns})
        return None if doc is None else self._lease(doc)

    def close(self) -> None:
        """Nothing to release: the connector owns the sync client."""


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


class MongoProjectionBindingStore:
    """The :class:`~memspine.services.storage.records_port.ProjectionBindingPort` on MongoDB.

    One document per ``(deployment, projector)``; creation is an insert that loses to a
    concurrent first writer (the winner's binding is then checked), and a verified switch is
    a compare-and-swap on the old provider, target and generation. The offset it checks is the
    store's own ``offsets`` document, as on SQL."""

    def __init__(self, store: MongoRecordsStore) -> None:
        self._store = store
        self._bindings = store._c("projector_bindings")
        self._offsets = store._c("offsets")

    @staticmethod
    def _key(deployment_id: str, projector_name: str) -> Doc:
        return {"_id": {"deployment": deployment_id, "projector": projector_name}}

    async def _offset(self, projector_name: str) -> int:
        doc = await self._offsets.find_one({"_id": projector_name})
        return int(doc["last_seq"]) if doc is not None else 0

    async def bound_provider(self, deployment_id: str, projector_name: str) -> str | None:
        doc = await self._bindings.find_one(self._key(deployment_id, projector_name))
        return None if doc is None else binding_source_name(str(doc["provider"]))

    async def ensure(self, target: ProjectionTargetBinding) -> str:
        """As :meth:`SqlProjectionBindingStore.ensure` (same refusals, same messages)."""
        if target.projector_name == "graph":
            return await self._ensure_graph(target)
        key = self._key(target.deployment_id, target.projector_name)
        row = await self._bindings.find_one(key)
        if row is not None:
            provider, fingerprint, generation = (
                str(row["provider"]),
                str(row["target_fingerprint"]),
                str(row["generation_id"]),
            )
            if (provider, fingerprint, generation) == (
                target.provider,
                target.target_fingerprint,
                target.generation_id,
            ):
                return generation
            if target.source_provider is None:
                require_binding_match(target, provider, fingerprint)
                raise ConfigError(
                    f"projector {target.projector_name!r} is bound to generation "
                    f"{generation!r}, but the selected generation is "
                    f"{target.generation_id!r}; a verified projection switch is required"
                )
            source_matches = (
                binding_source_name(provider) == target.source_provider
                and fingerprint == target.source_target_fingerprint
                and generation == target.source_generation_id
            )
            if not source_matches:
                raise ConfigError(
                    f"projector {target.projector_name!r} no longer matches the verified "
                    "switch source; refusing to reuse or replace its offset"
                )
            if await self._offset(target.projector_name) != target.verified_checkpoint_seq:
                raise ConfigError(
                    f"projector {target.projector_name!r} offset does not match the "
                    "verified target checkpoint; startup is blocked"
                )
            result = await self._bindings.update_one(
                {
                    **key,
                    "provider": provider,
                    "target_fingerprint": fingerprint,
                    "generation_id": generation,
                },
                {
                    "$set": {
                        "provider": target.provider,
                        "target_fingerprint": target.target_fingerprint,
                        "generation_id": target.generation_id,
                        "updated_at": _iso(datetime.now(UTC)),
                    }
                },
            )
            if result.modified_count != 1:
                raise ConfigError("projector binding changed during verified activation")
            return target.generation_id

        if await self._offset(target.projector_name) > 0:
            raise ConfigError(
                f"projector {target.projector_name!r} has a non-zero unbound offset "
                "without a provider target binding; a verified projection rebuild or "
                "switch is required before startup"
            )
        if target.source_provider is not None:
            raise ConfigError(
                f"projector {target.projector_name!r} has no source binding for the verified "
                "switch; refusing to create a target binding"
            )
        with contextlib.suppress(DuplicateKeyError):  # a concurrent first binder won
            await self._bindings.insert_one(
                {
                    **key,
                    "provider": target.provider,
                    "target_fingerprint": target.target_fingerprint,
                    "generation_id": target.generation_id,
                    "updated_at": _iso(datetime.now(UTC)),
                }
            )
        saved = await self._bindings.find_one(key)
        assert saved is not None  # inserted above or by the concurrent winner
        require_binding_match(target, str(saved["provider"]), str(saved["target_fingerprint"]))
        return str(saved["generation_id"])

    async def _ensure_graph(self, target: ProjectionTargetBinding) -> str:
        """The graph binding, certificate, admission and checkpoint share one commit."""
        key = self._key(target.deployment_id, "graph")

        async def body(session: AsyncClientSession) -> str:
            row = await self._bindings.find_one(key, session=session)
            offset = await self._offsets.find_one({"_id": "graph"}, session=session)
            checkpoint = int(offset["last_seq"]) if offset is not None else 0
            if row is None:
                if checkpoint > 0:
                    raise ConfigError(
                        "projector 'graph' has a non-zero unbound offset without a provider "
                        "target binding; a verified projection rebuild or switch is required"
                    )
                if target.source_provider is not None:
                    raise ConfigError(
                        "projector 'graph' has no source binding for the verified switch"
                    )
                certificate = initial_graph_route(
                    target.deployment_id,
                    target.provider,
                    target.target_fingerprint,
                    target.generation_id,
                )
                await self._bindings.insert_one(
                    {
                        **key,
                        "provider": target.provider,
                        "target_fingerprint": target.target_fingerprint,
                        "generation_id": target.generation_id,
                        "route_certificate": asdict(certificate),
                        "updated_at": _iso(datetime.now(UTC)),
                    },
                    session=session,
                )
                await self._store._c("graph_admission").insert_one(
                    {
                        "_id": target.deployment_id,
                        "generation_id": target.generation_id,
                        "epoch": 0,
                        "state": "open",
                        "operation_id": None,
                        "revision": 1,
                    },
                    session=session,
                )
                if offset is None:
                    await self._offsets.insert_one({"_id": "graph", "last_seq": 0}, session=session)
                return target.generation_id
            raw = row.get("route_certificate")
            if not isinstance(raw, dict):
                raise ConfigError("graph binding lacks a versioned route certificate")
            try:
                route = GraphRouteCertificate.from_mapping(raw)
            except (TypeError, ValueError) as exc:
                raise ConfigError("graph route certificate is invalid") from exc
            if (
                route.deployment_id != target.deployment_id
                or route.provider != row["provider"]
                or route.target_fingerprint != row["target_fingerprint"]
                or route.generation_id != row["generation_id"]
                or checkpoint < route.checkpoint_seq
            ):
                raise ConfigError("graph route certificate disagrees with its binding or offset")
            admission = await self._store._c("graph_admission").find_one(
                {"_id": target.deployment_id}, session=session
            )
            if (
                admission is None
                or admission["generation_id"] != route.generation_id
                or admission["epoch"] != route.epoch
                or admission["state"] != "open"
            ):
                raise ConfigError("graph admission and binding disagree")
            if (
                row["provider"] == target.provider
                and row["target_fingerprint"] == target.target_fingerprint
                and row["generation_id"] == target.generation_id
            ):
                return target.generation_id
            if target.source_provider is None:
                require_binding_match(target, str(row["provider"]), str(row["target_fingerprint"]))
                raise ConfigError(
                    f"projector 'graph' is bound to generation {row['generation_id']!r}, "
                    f"but the selected generation is {target.generation_id!r}; "
                    "a verified projection switch is required"
                )
            # Mongo records do not yet persist the verified graph-switch
            # operation/manifest. A caller-supplied proof hash alone cannot
            # create a route certificate that restart can verify.
            raise ConfigError("Mongo graph provider switch lacks a durable verified operation")

        return await self._store._transaction(body)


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


class MongoRecordsStore(ServiceAdapter):
    """Event log, outbox, offsets, leases, read model and lineage in one MongoDB database."""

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

    async def _graph_source_guard(
        self, session: AsyncClientSession, *, require_holder: bool = False
    ) -> None:
        """Serialize a source mutation against graph route fences and activation."""
        token = current_graph_token()
        claimed = await self._c("meta").find_one({"_id": "deployment"}, session=session)
        admission_rows = self._c("graph_admission").find(
            {"_id": claimed["deployment_id"]} if claimed is not None else {},
            limit=2,
            session=session,
        )
        states = [row async for row in admission_rows]
        if not states:
            graph_binding = await self._c("projector_bindings").find_one(
                {"_id.projector": "graph"}, session=session
            )
            if graph_binding is not None:
                raise StorageError("bound graph generation has no durable admission row")
            return  # no graph generation has been bound
        if len(states) != 1:
            raise StorageError("records database has ambiguous graph admission deployments")
        state = states[0]
        if token is None:
            if require_holder:
                raise ConfigError("graph checkpoint requires a durable writer holder")
            if state["state"] != "open":
                raise ConfigError("graph source mutation is blocked while the route drains")
        else:
            if token.kind == "read" or token.deployment_id != state["_id"]:
                raise ConfigError("graph source mutation lacks a matching writer holder")
            holder = await self._c("graph_holders").find_one(
                {
                    "_id": token.holder_id,
                    "owner_nonce": token.owner_nonce,
                    "deployment_id": token.deployment_id,
                    "generation_id": token.generation_id,
                    "epoch": token.epoch,
                    "kind": token.kind,
                    "operation_id": token.operation_id,
                },
                session=session,
            )
            if holder is None or token.generation_id != state["generation_id"]:
                raise ConfigError("graph source mutation holder is missing or stale")
            if token.kind == "mutation":
                permitted = (state["state"] == "open" and state["epoch"] == token.epoch) or (
                    state["state"] == "draining" and state["epoch"] == token.epoch + 1
                )
            else:
                permitted = (
                    token.kind == "coordinator"
                    and state["state"] == "draining"
                    and state["epoch"] == token.epoch
                    and state["operation_id"] == token.operation_id
                    and holder["operation_id"] == token.operation_id
                    and bool(token.operation_id)
                )
            if not permitted:
                raise ConfigError("graph source mutation holder is fenced or stale")
        changed = await self._c("graph_admission").update_one(
            {"_id": state["_id"], "revision": state["revision"]},
            {"$inc": {"revision": 1}},
            session=session,
        )
        if changed.modified_count != 1:
            raise ConfigError("graph source admission changed during mutation")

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
        return MongoProjectionBindingStore(self)

    def outbox_store(self) -> Any:
        """A connector-owned job book injected by the provider composition factory."""
        if self._outbox_factory is None:
            raise ConfigError("Mongo records provider has no durable outbox job book")
        book = self.__dict__.get("_outbox_store")
        if book is None:
            book = self.__dict__["_outbox_store"] = self._outbox_factory()
        return book

    def intake_ledger(self) -> IntakeLedger:
        """Borrow the current database's durable intake and identity adapter."""
        from memspine.services.storage.intake_mongo import MongoIntakeLedger

        ledger: IntakeLedger | None = self.__dict__.get("_intake_ledger")
        if ledger is None:
            ledger = self.__dict__["_intake_ledger"] = MongoIntakeLedger(self)
        return ledger

    async def _apply_pinned_intake(self, settlement: PinnedIntakeSettlement) -> PinnedIntakeApplied:
        """Recheck own-source predicates and settle intake in one majority session."""
        from memspine.services.storage.intake_mongo import MongoIntakeLedger

        ledger = self.intake_ledger()
        assert isinstance(ledger, MongoIntakeLedger)
        namespaces = sorted({proof.namespace for _, proof in settlement.sources})

        async def body(session: AsyncClientSession) -> PinnedIntakeApplied:
            await self._graph_source_guard(session)
            touched = await self._c("counters").update_one(
                {"_id": "events"}, {"$inc": {"registry_guard": 1}}, session=session
            )
            if touched.matched_count != 1:
                raise StorageError("event counter is not initialized")
            revisions: dict[str, tuple[int, int, int]] = {}
            for namespace in namespaces:
                epoch, _scan, cursor, revision = await self._entity_index_guard(session, namespace)
                revisions[namespace] = (epoch, cursor, revision)
            _reset, records_cursor = await self._records_guard(session)
            head_doc = await self._c("events").find_one(
                {}, {"_id": 1}, sort=[("_id", DESCENDING)], session=session
            )
            head = int(head_doc["_id"]) if head_doc is not None else 0
            verified: dict[str, MemoryRecord] = {}
            for wid, proof in settlement.sources:
                if proof.mode is not self._mode or proof.proof_kind != "retained":
                    raise PinPreconditionError("pinned source event mode changed")
                epoch, cursor, revision = revisions[proof.namespace]
                if (
                    epoch != proof.reset_epoch
                    or revision != proof.namespace_revision
                    or cursor < int(proof.certified_cursor or 0)
                    or cursor < head
                    or records_cursor < head
                ):
                    raise PinProjectionLag("pinned source projection changed before settlement")
                event_doc = await self._c("events").find_one(
                    {"event_id": proof.write_event_id}, session=session
                )
                if event_doc is None:
                    raise PinPreconditionError("accepted pinned source event is unavailable")
                accepted_source = check_retained_acceptance(self._doc_to_event(event_doc), proof)
                document = await self._c("records").find_one(
                    {"_id": proof.record_id}, session=session
                )
                record = check_pinned_record(
                    self._doc_to_record(document) if document is not None else None, proof
                )
                if record.model_dump(
                    mode="json", exclude={"fingerprint"}
                ) != accepted_source.model_dump(mode="json", exclude={"fingerprint"}):
                    raise PinPreconditionError("accepted pinned source has changed")
                if proof.record_id in await self._hidden_or_erased_ids(
                    session, proof.namespace, [proof.record_id]
                ):
                    raise PinPreconditionError("accepted pinned source is hidden or erased")
                owner = await self._c("records_append_identity").find_one(
                    {"_id": proof.record_id}, {"namespace": 1}, session=session
                )
                if owner is None or owner.get("namespace") != proof.namespace:
                    raise PinPreconditionError("accepted pinned source identity is unavailable")
                links = [
                    doc
                    async for doc in self._c("entity_index").find(
                        {
                            "namespace": proof.namespace,
                            "kind": "link",
                            "key": proof.record_id,
                        },
                        session=session,
                    )
                ]
                check_pinned_links(
                    tuple(
                        PinnedSourceLink.from_fields(
                            namespace=str(link["namespace"]),
                            kind=str(link["kind"]),
                            key=str(link["key"]),
                            entity_id=str(link["entity_id"]),
                            ref=str(link["ref"]),
                            match=str(link.get("match", "")),
                            seq=int(link.get("seq", 0)),
                            data=dict(link.get("data") or {}),
                        )
                        for link in links
                    ),
                    proof,
                )
                verified[wid] = record
            return await ledger.apply_pinned_intent_on(session, settlement, verified)

        return await ledger._write(body)

    def failure_ledger(self) -> FailureLedgerPort:
        """A worker-owned writer for the records database's durable dead-letter list."""
        from memspine.services.storage.failure_ledger_mongo import MongoFailureLedger

        return MongoFailureLedger(self._connector, self._prefix)

    def graph_routes(self) -> GraphRoutePort:
        from memspine.services.storage.provider_graph_route_mongo import MongoGraphRouteStore

        return MongoGraphRouteStore(self)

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
            effects = await apply_batch(_MongoEntityIndexTxView(self, session, namespace), batch)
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
            effects = await apply_purge(_MongoEntityIndexTxView(self, session, namespace), ids)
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

    async def _records_guard(self, session: AsyncClientSession) -> tuple[Doc, int]:
        """Write the prune/reset gate, then the records writer, before reading state."""
        reset = await self._c("entity_index_state").find_one_and_update(
            {"_id": "reset"},
            {"$inc": {"guard": 1}},
            return_document=ReturnDocument.AFTER,
            session=session,
        )
        if reset is None:
            raise StorageError("records projection state is not set up: call start() first")
        writer = await self._c("records_projection_state").find_one_and_update(
            {"_id": "writer"},
            {"$inc": {"guard": 1}},
            return_document=ReturnDocument.AFTER,
            session=session,
        )
        if writer is None:
            raise StorageError("records projection state is not set up: call start() first")
        return reset, int(writer["cursor"])

    async def _records_register(self, session: AsyncClientSession, reset: Doc, cursor: int) -> None:
        offset = await self._c("offsets").find_one(
            {"_id": "records"}, {"last_seq": 1}, session=session
        )
        if offset is not None:
            if int(offset["last_seq"]) != cursor:
                raise StorageError("records checkpoint differs from its certified cursor")
            return
        if int(reset.get("pruned_through", 0)) > 0 or cursor > 0:
            raise RebuildUnavailableError(
                "records projection cannot initialize after event history was pruned (D-45)"
            )
        await self._c("offsets").update_one(
            {"_id": "records"},
            {"$setOnInsert": {"last_seq": 0}},
            upsert=True,
            session=session,
        )

    async def initialize_records_projection(self) -> None:
        async def body(session: AsyncClientSession) -> None:
            await self._graph_source_guard(session)
            reset, cursor = await self._records_guard(session)
            await self._records_register(session, reset, cursor)

        await self._transaction(body)

    async def advance_records(
        self,
        target_seq: int,
        limit: int,
        apply_batch: Callable[[RecordsProjectionView, Sequence[MemoryEvent]], Awaitable[None]],
    ) -> RecordsAdvance:
        if target_seq < 0 or limit <= 0:
            raise ValueError("records projection target must be nonnegative and limit positive")

        async def body(session: AsyncClientSession) -> RecordsAdvance:
            await self._graph_source_guard(session)
            reset, cursor = await self._records_guard(session)
            await self._records_register(session, reset, cursor)
            docs = [
                doc
                async for doc in self._c("events").find(
                    {"_id": {"$gt": cursor, "$lte": target_seq}},
                    sort=[("_id", ASCENDING)],
                    limit=limit + 1,
                    session=session,
                )
            ]
            events = [self._doc_to_event(doc) for doc in docs[:limit]]
            view = _MongoRecordsTxView(self, session)
            try:
                await apply_batch(view, events)
            finally:
                view.close()
            next_cursor = int(events[-1].seq or cursor) if events else cursor
            if next_cursor > cursor:
                await self._c("records_projection_state").update_one(
                    {"_id": "writer"}, {"$set": {"cursor": next_cursor}}, session=session
                )
                await self._c("offsets").update_one(
                    {"_id": "records"}, {"$set": {"last_seq": next_cursor}}, session=session
                )
            return RecordsAdvance(next_cursor, len(events), next_cursor >= target_seq)

        return await self._transaction(body)

    async def append_ephemeral_records(
        self,
        event: MemoryEvent,
        apply_batch: Callable[[RecordsProjectionView, Sequence[MemoryEvent]], Awaitable[None]],
        entity_apply: EntityIndexApplyBatch | None = None,
    ) -> MemoryEvent:
        raise StorageError("MongoDB records store does not support ephemeral event logs")

    async def reset_records_projection(self) -> None:
        async def body(session: AsyncClientSession) -> None:
            await self._graph_source_guard(session)
            reset, cursor = await self._records_guard(session)
            if int(reset.get("pruned_through", 0)) > 0:
                raise RebuildUnavailableError(
                    "records projection cannot reset after event history was pruned (D-45)"
                )
            await self._records_register(session, reset, cursor)
            await self._c("records").delete_many({}, session=session)
            await self._c("records_projection_membership").delete_many({}, session=session)
            await self._c("records_projection_state").update_one(
                {"_id": "writer"}, {"$set": {"cursor": 0}}, session=session
            )
            await self._c("offsets").update_one(
                {"_id": "records"},
                {"$set": {"last_seq": 0, "updated_at": _iso(datetime.now(UTC))}},
                session=session,
            )

        await self._transaction(body)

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

    async def _guard_pin_on(
        self, session: AsyncClientSession, event: MemoryEvent, next_seq: int
    ) -> MemoryEvent:
        """Certify pin state in the source-guarded, counter-serialized append session."""
        if not needs_pin_proof(event):
            if event.payload.get("entity_pin_precondition") is not None:
                raise PinPreconditionError("invalid entity pin precondition")
            return event
        proof = PinProof.from_event(event, accepted=False)
        if proof is None:
            raise PinPreconditionError("invalid entity pin precondition")
        incoming = proof.check_event(event)
        head = next_seq - 1
        records_state = await self._c("records_projection_state").find_one(
            {"_id": "writer"}, {"cursor": 1}, session=session
        )
        entity_state = await self._c("entity_index_state").find_one(
            {"_id": f"ns:{proof.namespace}"}, {"cursor": 1}, session=session
        )
        if (
            int(records_state.get("cursor", 0) if records_state else 0) < head
            or int(entity_state.get("cursor", 0) if entity_state else 0) < head
        ):
            raise PinProjectionLag("entity pin needs a current certified projection")
        if proof.viewer_required and proof.viewer is None:
            scoped = self._c("records").find(
                {"namespace": proof.namespace}, {"doc": 1}, session=session
            )
            if any([multi_party_record(self._doc_to_record(doc)) async for doc in scoped]):
                raise PinPreconditionError("no such entity in namespace")
        rows = self._c("entity_index")

        def query(kind: str, **fields: str) -> dict[str, Any]:
            return {"namespace": proof.namespace, "kind": kind, **fields}

        prior_doc = await self._c("records").find_one(
            {"_id": proof.record_id}, {"doc": 1}, session=session
        )
        previous = self._doc_to_record(prior_doc) if prior_doc is not None else None
        previous_link = await rows.find_one(
            query("link", key=proof.record_id, ref=proof.subject_fp), session=session
        )
        entity_row = await rows.find_one(query("entity", key=proof.entity_id), session=session)
        witness_doc = (
            await self._c("records").find_one(
                {"_id": proof.witness_id}, {"doc": 1}, session=session
            )
            if proof.witness_id is not None
            else None
        )
        witness = self._doc_to_record(witness_doc) if witness_doc is not None else None
        witness_link = (
            await rows.find_one(
                query("link", key=proof.witness_id, entity_id=proof.entity_id),
                session=session,
            )
            if proof.witness_id is not None
            else None
        )
        if proof.witness_id is not None and await self._c("records_append_fence").find_one(
            {"_id": proof.witness_id}, {"_id": 1}, session=session
        ):
            raise PinPreconditionError("no such entity in namespace")
        verify_current_pin(
            proof,
            incoming,
            principal=current_principal(),
            previous=previous,
            previous_entity=str(previous_link["entity_id"]) if previous_link else None,
            previous_basis=(previous_link.get("data") or {}).get("basis")
            if previous_link
            else None,
            target_exists=entity_row is not None,
            target_type=(entity_row.get("data") or {}).get("type") if entity_row else None,
            witness=witness,
            witness_entity=str(witness_link["entity_id"]) if witness_link else None,
            witness_link_seq=int(witness_link["seq"]) if witness_link else None,
        )
        from memspine.services.storage.entity_index_tables import EntityIndexRow

        async def select_rows(
            namespace: str, kind: str, *, key: str | None = None, ref: str | None = None
        ) -> list[EntityIndexRow]:
            fields = {"namespace": namespace, "kind": kind}
            if key is not None:
                fields["key"] = key
            if ref is not None:
                fields["ref"] = ref
            cursor = rows.find(
                fields,
                sort=[("key", ASCENDING), ("entity_id", ASCENDING), ("ref", ASCENDING)],
                session=session,
            )
            return [
                EntityIndexRow(
                    namespace=str(doc["namespace"]),
                    kind=str(doc["kind"]),
                    key=str(doc["key"]),
                    entity_id=str(doc["entity_id"]),
                    ref=str(doc["ref"]),
                    match=str(doc.get("match", "")),
                    data=dict(doc.get("data") or {}),
                    seq=int(doc.get("seq", 0)),
                )
                async for doc in cursor
            ]

        for name, link in checked_pin_links(
            incoming, event.payload.get("entity_links"), proof.subject_fp
        ):
            if link["name_fp"] == proof.subject_fp:
                continue
            prior_rows = await select_rows(
                proof.namespace, "link", key=proof.record_id, ref=link["name_fp"]
            )
            if len(prior_rows) > 1:
                raise PinPreconditionError("entity pin has inconsistent secondary links")
            target_rows = await select_rows(proof.namespace, "entity", key=link["entity_id"])
            if prior_rows:
                verify_secondary_continuity(
                    link,
                    name_fp=link["name_fp"],
                    previous=previous,
                    prior_entity_id=prior_rows[0].entity_id,
                    prior_data=prior_rows[0].data,
                    incoming=incoming,
                    target_exists=bool(target_rows),
                    target_type=target_rows[0].data.get("type") if target_rows else None,
                )
                continue
            try:
                decision = await match_index(
                    select_rows, proof.namespace, name, link["type"], strict=True
                )
            except IncompleteEntityDecision as exc:
                raise PinProjectionLag("entity pin needs a complete current decision") from exc
            verify_fresh_secondary_decision(link, decision, target_exists=bool(target_rows))
        return seal_event(event, proof)

    async def append_event(self, event: MemoryEvent) -> MemoryEvent:
        self._reject_unfenced_registry_event(event)
        seq, _, accepted = await self._append(event, ())
        return accepted.model_copy(update={"seq": seq})

    async def accept_semantic_cap_erasure(
        self,
        precondition: SemanticCapPrecondition,
        event: MemoryEvent,
        completion: SemanticCapCompletion,
        audit: SemanticCapAuditSidecar | None = None,
        *,
        current_caps: Mapping[str, int],
        current_policy_holds: tuple[tuple[str, tuple[str, ...]], ...],
        current_policy_decision: SemanticCapPolicyDecision,
    ) -> SemanticCapAcceptance:
        """Accept one existing erasure manifest in a guarded native transaction.

        This fixed store operation rechecks canonical rows and the committed
        event head after serializing with appends. It folds the accepted marker
        and intake tombstones in that same transaction; no application callback
        runs inside the driver's retryable transaction body.
        """
        from memspine.services.storage.projector import fold_records

        validate_semantic_cap_marker(precondition, event, completion, audit)
        if audit is not None:
            validate_semantic_cap_audit_sidecar(precondition, audit)
            self._fresh(audit.event)
        self._fresh(event)

        class _StaleCap(Exception):
            pass

        events = self._c("events")

        def same_operation(doc: Doc) -> MemoryEvent:
            existing = self._doc_to_event(doc)
            if (
                existing.event_id != event.event_id
                or existing.kind is not event.kind
                or existing.namespace != event.namespace
                or existing.payload != event.payload
                or existing.fingerprint != event.fingerprint
            ):
                raise StorageError("semantic cap operation ID has a conflicting manifest")
            return existing

        async def same_audit(session: AsyncClientSession | None) -> MemoryEvent | None:
            if audit is None:
                return None
            prior_audit = await events.find_one({"event_id": audit.event.event_id}, session=session)
            if prior_audit is None:
                raise StorageError("semantic cap manifest is missing its audit sidecar")
            existing = self._doc_to_event(prior_audit)
            if (
                existing.event_id != audit.event.event_id
                or existing.kind is not audit.event.kind
                or existing.namespace != audit.event.namespace
                or existing.payload != audit.event.payload
                or existing.fingerprint != audit.event.fingerprint
            ):
                raise StorageError("semantic cap audit ID has a conflicting event")
            return existing

        async def body(session: AsyncClientSession) -> SemanticCapAcceptance:
            # Lookup precedes target validation: a committed marker remains a
            # valid receipt after its target row has been erased.
            prior = await events.find_one({"event_id": event.event_id}, session=session)
            if prior is not None:
                return SemanticCapAcceptance(
                    "already_accepted", same_operation(prior), await same_audit(session)
                )
            await self._graph_source_guard(session)
            counter = await self._c("counters").find_one_and_update(
                {"_id": "events"},
                {"$inc": {"semantic_cap_guard": 1}},
                return_document=ReturnDocument.AFTER,
                session=session,
            )
            if counter is None:
                raise StorageError("events counter is not initialized")
            reset, cursor = await self._records_guard(session)
            fence = precondition.graph_fence
            if fence is None:
                binding = await self._c("projector_bindings").find_one(
                    {"_id.projector": "graph"}, session=session
                )
                admission = await self._c("graph_admission").find_one({}, session=session)
                journal_query: dict[str, object] = {
                    "state": {"$nin": ["cleaned", "target_cleaned"]}
                }
            else:
                binding = await self._c("projector_bindings").find_one(
                    {"_id": {"deployment": fence.deployment_id, "projector": "graph"}},
                    session=session,
                )
                admission = await self._c("graph_admission").find_one(
                    {"_id": fence.deployment_id}, session=session
                )
                journal_query = {
                    "deployment_id": fence.deployment_id,
                    "state": {"$nin": ["cleaned", "target_cleaned"]},
                }
            journal_rows = [
                row async for row in self._c("graph_rebuilds").find(journal_query, session=session)
            ]
            if journal_rows:
                touched = await self._c("graph_rebuilds").update_many(
                    {"_id": {"$in": [row["_id"] for row in journal_rows]}},
                    {"$inc": {"semantic_cap_guard": 1}},
                    session=session,
                )
                if touched.modified_count != len(journal_rows):
                    raise _StaleCap
            operations = []
            for journal_row in journal_rows:
                payload = journal_row.get("payload")
                if (
                    not isinstance(payload, dict)
                    or journal_row.get("_id") != payload.get("operation_id")
                    or journal_row.get("deployment_id") != payload.get("deployment_id")
                    or journal_row.get("revision") != payload.get("revision")
                    or journal_row.get("state") != payload.get("state")
                ):
                    raise _StaleCap
                operations.append(payload)
            retired_holders: dict[str, int] = {}
            if fence is not None:
                for copy in fence.copies:
                    retired_holders[copy.operation_id] = await self._c(
                        "graph_holders"
                    ).count_documents(
                        {
                            "deployment_id": fence.deployment_id,
                            "generation_id": copy.generation_id,
                        },
                        session=session,
                    )
            normalized_admission = (
                None
                if admission is None
                else {
                    "deployment_id": admission.get("_id"),
                    "generation_id": admission.get("generation_id"),
                    "epoch": admission.get("epoch"),
                    "state": admission.get("state"),
                    "operation_id": admission.get("operation_id"),
                }
            )
            if not semantic_cap_graph_fence_current(
                fence,
                binding.get("route_certificate") if binding is not None else None,
                normalized_admission,
                operations,
                retired_holders=retired_holders,
            ):
                raise _StaleCap
            await self._records_register(session, reset, cursor)
            if audit is not None and int(reset.get("pruned_through", 0)) > 0:
                raise _StaleCap
            latest = await events.find_one(
                {}, {"_id": 1}, sort=[("_id", DESCENDING)], session=session
            )
            head = int(latest["_id"]) if latest is not None else 0
            ids = sorted(
                {precondition.target.record_id, *precondition.affected_ids}
                | {pin.record.record_id for pin in precondition.sources}
            )
            rows = [
                doc
                async for doc in self._c("records").find(
                    {"namespace": precondition.namespace}, session=session
                )
            ]
            # Force a write conflict with a concurrently committed row change,
            # including a same-version source rewrite after this snapshot.
            if rows:
                touched = await self._c("records").update_many(
                    {"_id": {"$in": [doc["_id"] for doc in rows]}},
                    {"$inc": {"semantic_cap_guard": 1}},
                    session=session,
                )
                if touched.modified_count != len(rows):
                    raise _StaleCap
            current = {str(doc["_id"]): self._doc_to_record(doc) for doc in rows}
            current_namespace_digest = namespace_records_digest(current)
            current_lineage_digest: str | None = None
            if precondition.lineage_digest is not None:
                await self._c("counters").find_one_and_update(
                    {"_id": "lineage"},
                    {"$inc": {"semantic_cap_guard": 1}},
                    upsert=True,
                    return_document=ReturnDocument.AFTER,
                    session=session,
                )
                try:
                    current_lineage_digest = (
                        await self._lineage_snapshot_on(
                            precondition.lineage_seed_ids, precondition.namespace, session
                        )
                    ).digest
                except ValueError as exc:
                    raise _StaleCap from exc
            membership = self._c("records_projection_membership").find(
                {
                    "namespace": precondition.namespace,
                    "record_id": {"$in": ids},
                    "kind": {"$in": ["erased", "hidden"]},
                },
                {"_id": 1},
                limit=1,
                session=session,
            )
            if await anext(membership, None) is not None:
                raise _StaleCap
            if await self._c("records_append_fence").find_one(
                {"_id": {"$in": ids}}, {"_id": 1}, session=session
            ):
                raise _StaleCap
            if not semantic_cap_precondition_current(
                precondition,
                current,
                event_head_seq=head,
                records_cursor=cursor,
                config_caps=current_caps,
                policy_holds=current_policy_holds,
                policy_decision=current_policy_decision,
                current_namespace_digest=current_namespace_digest,
                current_lineage_digest=current_lineage_digest,
            ):
                raise _StaleCap
            await self._records_event_fence(event, session)
            if completion.intake_record_ids:
                await self._c("intake_message_identity").update_many(
                    {"record_id": {"$in": list(completion.intake_record_ids)}},
                    {
                        "$set": {
                            "intent_id": None,
                            "write_id": None,
                            "record_id": None,
                            "data": json.dumps({"erased": True}, sort_keys=True),
                        }
                    },
                    session=session,
                )
            for message_id, write_id in completion.unmapped_messages:
                await self._c("intake_message_identity").update_one(
                    {
                        "_id": {"namespace": precondition.namespace, "message_id": message_id},
                        "write_id": write_id,
                        "record_id": None,
                    },
                    {
                        "$set": {
                            "intent_id": None,
                            "write_id": None,
                            "record_id": None,
                            "data": json.dumps({"erased": True}, sort_keys=True),
                        }
                    },
                    session=session,
                )
            seq = await self._next("events", session)
            committed = event.model_copy(update={"seq": seq})
            await events.insert_one(self._event_doc(committed, seq), session=session)
            committed_audit: MemoryEvent | None = None
            if audit is not None:
                audit_seq = await self._next("events", session)
                committed_audit = audit.event.model_copy(update={"seq": audit_seq})
                await events.insert_one(
                    self._event_doc(committed_audit, audit_seq), session=session
                )
            view = _MongoRecordsTxView(self, session)
            try:
                await fold_records(
                    view,
                    [committed, committed_audit] if committed_audit is not None else [committed],
                )
            finally:
                view.close()
            final_seq = committed_audit.seq if committed_audit is not None else seq
            await self._c("records_projection_state").update_one(
                {"_id": "writer"}, {"$set": {"cursor": final_seq}}, session=session
            )
            await self._c("offsets").update_one(
                {"_id": "records"}, {"$set": {"last_seq": final_seq}}, session=session
            )
            return SemanticCapAcceptance("accepted", committed, committed_audit)

        try:
            return await self._transaction(body)
        except _StaleCap:
            return SemanticCapAcceptance("stale")
        except Exception:
            # The driver can report an unknown commit result after the marker
            # and native fold have committed. Reconcile by the stable event ID;
            # a conflicting duplicate is still an error, never an acceptance.
            prior = await events.find_one({"event_id": event.event_id})
            if prior is not None:
                return SemanticCapAcceptance(
                    "already_accepted", same_operation(prior), await same_audit(None)
                )
            raise

    @staticmethod
    def _reject_unfenced_registry_event(event: MemoryEvent) -> None:
        from memspine.store.registry_evidence import registry_control_marker

        if event.kind is EventKind.REGISTRY_ERASURE_FENCE or registry_control_marker(
            event.kind, event.payload
        ):
            raise StorageError("registry control events require their guarded append door")

    async def _records_event_fence(self, event: MemoryEvent, session: AsyncClientSession) -> None:
        """Validate owners and terminal fences under the shared event-counter write."""
        try:
            validate_record_event_shape(event)
        except ValueError as exc:
            raise StorageError(str(exc)) from exc
        fences = self._c("records_append_fence")
        identities = self._c("records_append_identity")
        record_id: str | None = None
        if event.kind is EventKind.WRITE:
            raw = event.payload.get("record")
            if not isinstance(raw, Mapping):
                raise StorageError("WRITE requires a canonical record snapshot")
            record_id = raw.get("record_id")
            if (
                not isinstance(record_id, str)
                or not record_id
                or raw.get("namespace") != event.namespace
            ):
                raise StorageError("WRITE record identity or namespace mismatches its event")
        erased: list[str] = []
        if event.kind is EventKind.FORGET and bool(event.payload.get("hard")):
            rid = event.payload.get("record_id")
            if not isinstance(rid, str) or not rid:
                raise StorageError("hard FORGET requires a nonempty record_id")
            erased.append(rid)
        elif event.kind is EventKind.MARKER and event.payload.get("marker") == "erasure_manifest":
            manifest = event.payload.get("manifest")
            if manifest is not None and not isinstance(manifest, Mapping):
                raise StorageError("erasure manifest has invalid record ids")
            raw_ids = manifest.get("ids") if isinstance(manifest, Mapping) else None
            if raw_ids is not None and not isinstance(raw_ids, Mapping):
                raise StorageError("erasure manifest has invalid record ids")
            record_ids = raw_ids.get("record_ids") if isinstance(raw_ids, Mapping) else None
            if record_ids is not None:
                if not isinstance(record_ids, list) or any(
                    not isinstance(rid, str) or not rid for rid in record_ids
                ):
                    raise StorageError("erasure manifest has invalid record ids")
                erased.extend(record_ids)
        ids = tuple(dict.fromkeys((*affected_record_ids(event), *erased)))
        if ids:
            guard = await self._c("records_projection_state").update_one(
                {"_id": "writer"}, {"$inc": {"guard": 1}}, session=session
            )
            if guard.matched_count != 1:
                raise StorageError("records projection state is not set up: call start() first")
        for rid in ids:
            identity = await identities.find_one({"_id": rid}, {"namespace": 1}, session=session)
            if identity is not None and identity["namespace"] != event.namespace:
                raise StorageError("record id belongs to another namespace")
            existing = await fences.find_one({"_id": rid}, {"namespace": 1}, session=session)
            if existing is not None and existing["namespace"] != event.namespace:
                raise StorageError("record id belongs to another namespace")
            record = await self._c("records").find_one(
                {"_id": rid}, {"namespace": 1}, session=session
            )
            if record is not None and record["namespace"] != event.namespace:
                raise StorageError("record id belongs to another namespace")
        if record_id is not None:
            if await fences.find_one({"_id": record_id}, {"_id": 1}, session=session):
                raise StorageError("WRITE record identity was permanently erased")
            await identities.update_one(
                {"_id": record_id},
                {"$setOnInsert": {"namespace": event.namespace}},
                upsert=True,
                session=session,
            )
        for rid in dict.fromkeys(erased):
            await fences.update_one(
                {"_id": rid},
                {"$setOnInsert": {"namespace": event.namespace}},
                upsert=True,
                session=session,
            )

    async def begin_registry_erasure(self, namespace: str, source_ids: Sequence[str]) -> None:
        """Commit an ID-only canonical barrier before source deletion and log scrub."""
        ids = sorted(set(source_ids))
        if ids:
            await self._append(
                MemoryEvent(
                    kind=EventKind.REGISTRY_ERASURE_FENCE,
                    namespace=namespace,
                    actor="registry_erasure",
                    payload={"source_ids": ids},
                ),
                (),
            )

    async def registry_erasure_fences(self, after_seq: int = 0) -> list[tuple[int, str, list[str]]]:
        cursor = self._c("events").find(
            {"kind": EventKind.REGISTRY_ERASURE_FENCE.value, "_id": {"$gt": after_seq}},
            sort=[("_id", ASCENDING)],
        )
        fences: list[tuple[int, str, list[str]]] = []
        async for doc in cursor:
            payload = self._decode_payload(doc)
            ids = payload.get("source_ids") if isinstance(payload, dict) else None
            if not isinstance(ids, list) or not all(isinstance(rid, str) and rid for rid in ids):
                raise StorageError("malformed registry erasure fence")
            fences.append((int(doc["_id"]), str(doc["namespace"]), ids))
        return fences

    async def append_registry_marker(self, event: MemoryEvent) -> MemoryEvent:
        """Check all sources and append in one MongoDB transaction.

        The event counter write conflicts with an erasure barrier transaction;
        conditional writes to every source document conflict with concurrent
        version, status or quarantine updates.
        """
        from memspine.store.registry_evidence import (
            ENTITY_MARKERS,
            registry_marker_has_text,
            registry_marker_has_unattributed_text,
            valid_source_refs,
        )

        self._fresh(event)
        marker = event.payload.get("marker")
        if event.kind is not EventKind.MARKER or marker not in ENTITY_MARKERS:
            raise StorageError("registry append requires an entity marker")
        if registry_marker_has_unattributed_text(event.payload):
            raise StorageError("registry marker cannot carry unpinned text")
        if (
            marker in {"entity.create", "entity.alias"}
            and registry_marker_has_text(event.payload)
            and not valid_source_refs(event.payload)
        ):
            raise StorageError("registry append requires pinned raw source citations")
        refs = (
            dict(zip(event.payload["source_ids"], event.payload["source_versions"], strict=True))
            if marker in {"entity.create", "entity.alias"}
            and registry_marker_has_text(event.payload)
            else {}
        )

        async def body(session: AsyncClientSession) -> int:
            await self._graph_source_guard(session)
            seq = await self._next("events", session)
            await self._records_event_fence(event, session)
            predicates = [
                {
                    "_id": rid,
                    "namespace": event.namespace,
                    "memory_type": {"$in": ["episodic", "resource"]},
                    "version": version,
                    "status": {"$in": ["activated", "archived"]},
                    "quarantined": False,
                }
                for rid, version in refs.items()
            ]
            if predicates:
                result = await self._c("records").update_many(
                    {"$or": predicates}, {"$inc": {"registry_guard": 1}}, session=session
                )
                if result.modified_count != len(refs):
                    raise StorageError("registry source changed before marker append")
            cursor = self._c("events").find(
                {"namespace": event.namespace, "kind": EventKind.REGISTRY_ERASURE_FENCE.value},
                session=session,
            )
            async for doc in cursor:
                payload = self._decode_payload(doc)
                fence_ids = payload.get("source_ids") if isinstance(payload, dict) else None
                if (
                    not isinstance(fence_ids, list)
                    or not all(isinstance(rid, str) and rid for rid in fence_ids)
                    or set(refs) & set(fence_ids)
                ):
                    raise StorageError("registry source is being erased")
            await self._c("events").insert_one(self._event_doc(event, seq), session=session)
            return seq

        seq = await self._transaction(body)
        return event.model_copy(update={"seq": seq})

    async def append_registry_projection(self, event: MemoryEvent) -> MemoryEvent:
        """Guard and deduplicate one finalized, source-bound resolver marker."""
        from memspine.store.events import fingerprint_payload
        from memspine.store.registry_evidence import ENTITY_MARKERS
        from memspine.store.resolver_projection import (
            ResolverProjectionManifest,
            ResolverProjectionProof,
            inline_authorization_key,
            inline_source_rows,
            projection_event_id,
            validate_projection_marker,
        )

        self._fresh(event)
        if event.kind is not EventKind.MARKER or event.actor != "resolver_projection":
            raise StorageError("resolver projection requires a fresh marker")
        try:
            proof = ResolverProjectionProof.model_validate(event.payload.get("projection"))
        except Exception as exc:
            raise StorageError("resolver projection proof is malformed") from exc
        ids = [proof.claim.record_id, *(source.record_id for source in proof.claim.raw_sources)]
        if len(ids) != len(set(ids)):
            raise StorageError("resolver projection claim cannot cite itself")

        async def body(session: AsyncClientSession) -> MemoryEvent:
            await self._graph_source_guard(session)
            # All event appends update this same counter document before insert.
            # Touch it before the records writer so this snapshot cannot miss a
            # source correction that committed ahead of the projected rows.
            counter = await self._c("counters").update_one(
                {"_id": "events"}, {"$inc": {"registry_guard": 1}}, session=session
            )
            if counter.matched_count != 1:
                raise StorageError("resolver event counter is not initialized")
            reset, certified_cursor = await self._records_guard(session)
            await self._records_register(session, reset, certified_cursor)
            committed = await self._c("events").find_one(
                {}, {"_id": 1}, sort=[("_id", DESCENDING)], session=session
            )
            committed_head = int(committed["_id"]) if committed is not None else 0
            if int(reset.get("pruned_through", 0)) > certified_cursor:
                raise StorageError("resolver records cursor predates pruned events")

            async def fold_neutral_marker(target: int) -> None:
                nonlocal certified_cursor
                if target <= certified_cursor:
                    return
                changed = await self._c("records_projection_state").update_one(
                    {"_id": "writer", "cursor": certified_cursor},
                    {"$set": {"cursor": target}},
                    session=session,
                )
                checkpoint = await self._c("offsets").update_one(
                    {"_id": "records", "last_seq": certified_cursor},
                    {"$set": {"last_seq": target}},
                    session=session,
                )
                if changed.matched_count != 1 or checkpoint.matched_count != 1:
                    raise StorageError("resolver records cursor changed during marker fold")
                certified_cursor = target

            if committed_head > certified_cursor:
                suffix = [
                    row
                    async for row in self._c("events").find(
                        {"_id": {"$gt": certified_cursor, "$lte": committed_head}},
                        sort=[("_id", ASCENDING)],
                        limit=1025,
                        session=session,
                    )
                ]
                if len(suffix) > 1024:
                    raise StorageError("resolver records projection lags committed events")
                for row in suffix:
                    old = self._doc_to_event(row)
                    try:
                        old_proof = ResolverProjectionProof.model_validate(
                            old.payload.get("projection")
                        )
                        candidate = (
                            old.kind is EventKind.MARKER
                            and old.actor == "resolver_projection"
                            and old.payload.get("marker") in ENTITY_MARKERS
                            and old.event_id
                            == projection_event_id(
                                old_proof.authorization_key,
                                old_proof.claim.record_id,
                                old_proof.selector,
                            )
                        )
                        neutral = False
                        if candidate:
                            old_doc = await self._c("records").find_one(
                                {"_id": old_proof.claim.record_id}, session=session
                            )
                            if old_doc is not None:
                                old_claim = self._doc_to_record(old_doc)
                                old_envelope = old_claim.fingerprint.envelope
                                neutral = (
                                    old_claim.record_id == old_proof.claim.record_id
                                    and old_claim.namespace == old.namespace
                                    and old_claim.memory_type == "semantic"
                                    and old_claim.version == old_proof.claim.version
                                    and old_claim.status.value in {"activated", "archived"}
                                    and not old_claim.quarantined
                                    and isinstance(old_envelope, dict)
                                    and fingerprint_payload(old_envelope)
                                    == old_proof.claim.envelope_digest
                                )
                                if neutral and isinstance(old_envelope, dict):
                                    validate_projection_marker(
                                        old.event_id, old.namespace, old.payload, old_envelope
                                    )
                    except Exception:
                        neutral = False
                    if not neutral:
                        raise StorageError("resolver records projection lags committed events")
                await fold_neutral_marker(committed_head)
            cursor = self._c("records").find({"_id": {"$in": ids}}, session=session)
            docs = {str(doc["_id"]): doc async for doc in cursor}
            claim_doc = docs.get(proof.claim.record_id)
            if claim_doc is None:
                raise StorageError("resolver canonical claim is unavailable")
            claim = self._doc_to_record(claim_doc)
            if (
                claim.namespace != event.namespace
                or claim.memory_type != "semantic"
                or claim.version != proof.claim.version
                or claim.status.value not in {"activated", "archived"}
                or claim.quarantined
                or not isinstance(claim.fingerprint.envelope, dict)
                or fingerprint_payload(claim.fingerprint.envelope) != proof.claim.envelope_digest
            ):
                raise StorageError("resolver canonical claim changed")
            try:
                validate_projection_marker(
                    event.event_id, event.namespace, event.payload, claim.fingerprint.envelope
                )
            except Exception as exc:
                raise StorageError("resolver marker differs from canonical claim") from exc
            predicates = []
            for source in proof.claim.raw_sources:
                doc = docs.get(source.record_id)
                record = self._doc_to_record(doc) if doc is not None else None
                if (
                    record is None
                    or record.namespace != event.namespace
                    or record.memory_type not in {"episodic", "resource"}
                    or record.version != source.version
                    or record.content_fingerprint != source.content_hash
                    or record.status.value not in {"activated", "archived"}
                    or record.quarantined
                ):
                    raise StorageError("resolver raw source changed")
                predicates.append(
                    {
                        "_id": source.record_id,
                        "namespace": event.namespace,
                        "version": source.version,
                        "status": {"$in": ["activated", "archived"]},
                        "quarantined": False,
                    }
                )
            if await self._hidden_or_erased_ids(session, event.namespace, ids):
                raise StorageError("resolver claim or source is erased or hidden")
            fences = self._c("events").find(
                {"namespace": event.namespace, "kind": EventKind.REGISTRY_ERASURE_FENCE.value},
                session=session,
            )
            async for doc in fences:
                payload = self._decode_payload(doc)
                fence_ids = payload.get("source_ids") if isinstance(payload, dict) else None
                if not isinstance(fence_ids, list) or set(ids) & set(fence_ids):
                    raise StorageError("resolver source is being erased")
            if proof.mode == "outbox":
                effect = await self._c("outbox_effect").find_one(
                    {
                        "effect_id": proof.authorization_key,
                        "owner": event.namespace,
                        "layer": "facts",
                        "state": "complete",
                    },
                    session=session,
                )
                artifact = (
                    json.loads(effect["artifact"]) if effect and effect.get("artifact") else None
                )
                raw_manifest = (
                    artifact.get("resolver_projection") if isinstance(artifact, dict) else None
                )
                if (
                    raw_manifest is None
                    or proof.claim
                    not in ResolverProjectionManifest.model_validate(raw_manifest).claims
                ):
                    raise StorageError("resolver claim is absent from completed facts effect")
                membership_predicates = [
                    {
                        "tenant": "default",
                        "owner": event.namespace,
                        "owner_kind": "user",
                        "stage": "window",
                        "record_id": source.record_id,
                        "source_id": source.record_id,
                        "source_version": source.version,
                        "content_hash": source.content_hash,
                        "erasure_generation": source.erasure_generation,
                        "active": True,
                    }
                    for source in proof.claim.raw_sources
                ]
                membership = await self._c("outbox_source_membership").update_many(
                    {"$or": membership_predicates},
                    {"$inc": {"registry_guard": 1}},
                    session=session,
                )
                if membership.modified_count != len(membership_predicates):
                    raise StorageError("resolver outbox source membership changed")
            else:
                extras = claim.fingerprint.envelope.get("extras")
                intent = (
                    extras.get("resolver_projection_inline") if isinstance(extras, dict) else None
                )
                if (
                    proof.authorization_key != inline_authorization_key(proof.claim)
                    or not isinstance(intent, dict)
                    or intent.get("schema_version") != 1
                    or intent.get("resolver_revision") != "rm51-v1"
                    or proof.selector not in intent.get("selectors", ())
                    or intent.get("raw_sources") != inline_source_rows(proof.claim.raw_sources)
                ):
                    raise StorageError("resolver inline canonical intent differs")
            result = await self._c("records").update_many(
                {"$or": predicates}, {"$inc": {"registry_guard": 1}}, session=session
            )
            if result.modified_count != len(predicates):
                raise StorageError("resolver raw source changed during marker append")
            changed_claim = await self._c("records").update_one(
                {
                    "_id": proof.claim.record_id,
                    "namespace": event.namespace,
                    "version": proof.claim.version,
                    "status": {"$in": ["activated", "archived"]},
                    "quarantined": False,
                },
                {"$inc": {"registry_guard": 1}},
                session=session,
            )
            if changed_claim.modified_count != 1:
                raise StorageError("resolver claim changed during marker append")
            prior = await self._c("events").find_one({"event_id": event.event_id}, session=session)
            if prior is not None:
                original = self._doc_to_event(prior)
                if original.actor != "resolver_projection" or original.payload.get(
                    "projection"
                ) != event.payload.get("projection"):
                    raise StorageError("resolver projection key reused with changed input")
                return original
            seq = await self._next("events", session)
            await self._c("events").insert_one(self._event_doc(event, seq), session=session)
            await fold_neutral_marker(seq)
            return event.model_copy(update={"seq": seq})

        return await self._transaction(body)

    async def append_with_outbox(
        self, event: MemoryEvent, items: Sequence[OutboxItem]
    ) -> tuple[MemoryEvent, list[int]]:
        self._reject_unfenced_registry_event(event)
        seq, offsets, accepted = await self._append(event, items)
        return accepted.model_copy(update={"seq": seq}), offsets

    async def _append(
        self, event: MemoryEvent, items: Sequence[OutboxItem]
    ) -> tuple[int, list[int], MemoryEvent]:
        self._fresh(event)
        events, outbox = self._c("events"), self._c("outbox")

        async def body(session: AsyncClientSession) -> tuple[int, list[int], MemoryEvent]:
            await self._graph_source_guard(session)
            if needs_pin_proof(event):
                # Projection/purge use this same reset + namespace document guard.
                # Take it before records-state and event-counter writes so their
                # lock order stays aligned across writer and projector sessions.
                await self._entity_index_guard(session, event.namespace)
            seq = await self._next("events", session)
            await self._records_event_fence(event, session)
            accepted = await self._guard_pin_on(session, event, seq)
            await events.insert_one(self._event_doc(accepted, seq), session=session)
            offsets: list[int] = []
            for item in items:
                # Encoded inside the transaction: an unencodable item aborts the event too.
                encoded = json.dumps(dict(item.payload), default=str)
                scope = item.scope
                key = {
                    "outbox": True,
                    "tenant": scope.tenant,
                    "owner": scope.owner,
                    "owner_kind": scope.owner_kind,
                    "stage": item.stage,
                }
                offset = await self._next(key, session) - 1
                await outbox.insert_one(
                    {
                        "tenant": scope.tenant,
                        "owner": scope.owner,
                        "owner_kind": scope.owner_kind,
                        "stage": item.stage,
                        "offset": offset,
                        "payload": encoded,
                        "created_at": _iso(item.at or event.ts),
                    },
                    session=session,
                )
                offsets.append(offset)
            return seq, offsets, accepted

        return await self._transaction(body)

    async def outbox_items(
        self, scope: OwnerScope, stage: str, after: int = -1
    ) -> list[tuple[int, dict[str, Any]]]:
        cursor = self._c("outbox").find(
            {
                "tenant": scope.tenant,
                "owner": scope.owner,
                "owner_kind": scope.owner_kind,
                "stage": stage,
                "offset": {"$gt": after},
            },
            {"offset": 1, "payload": 1},
            sort=[("offset", ASCENDING)],
        )
        return [(int(d["offset"]), dict(json.loads(d["payload"]))) async for d in cursor]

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

    # ---------------------------------------------------------------- lineage
    async def add_lineage(self, edges: Sequence[LineageEdge], namespace: str | None = None) -> int:
        """Insert edges; an existing (child, parent, role) is left alone. Returns edges added."""
        if not edges:
            return 0

        async def body(session: AsyncClientSession) -> int:
            await self._graph_source_guard(session)
            # The same counter document is touched by conditional cap acceptance.
            # Order allocation and edge inserts now commit together, so a cap's
            # closure read cannot race a half-written lineage batch.
            top = await self._next("lineage", session, by=len(edges))
            added = 0
            for i, edge in enumerate(edges):
                result = await self._c("lineage").update_one(
                    {"child": edge.child, "parent": edge.parent, "role": edge.role},
                    {
                        "$setOnInsert": {
                            "namespace": namespace,
                            "order": top - len(edges) + i + 1,
                            "edge": edge.model_dump_json(),
                        }
                    },
                    upsert=True,
                    session=session,
                )
                added += result.upserted_id is not None
            return added

        return await self._transaction(body)

    async def _edges(
        self, field: str, ids: Sequence[str], roles: Sequence[str] | None
    ) -> dict[str, list[LineageEdge]]:
        query: Doc = {field: {"$in": list(ids)}}
        if roles is not None:
            query["role"] = {"$in": list(roles)}
        out: dict[str, list[LineageEdge]] = {}
        cursor = self._c("lineage").find(query, {"edge": 1, field: 1}, sort=[("order", 1)])
        async for doc in cursor:
            out.setdefault(str(doc[field]), []).append(LineageEdge.model_validate_json(doc["edge"]))
        return out

    async def lineage_parents(
        self, child_ids: Sequence[str], roles: Sequence[str] | None = None
    ) -> dict[str, list[LineageEdge]]:
        return await self._edges("child", child_ids, roles)

    async def lineage_snapshot(
        self, roots: tuple[str, ...], namespace: str
    ) -> SemanticCapLineageSnapshot:
        return await self._lineage_snapshot_on(roots, namespace, None)

    async def _lineage_snapshot_on(
        self, roots: tuple[str, ...], namespace: str, session: AsyncClientSession | None
    ) -> SemanticCapLineageSnapshot:
        """Read only the complete bounded up/down closure, including row metadata."""
        seen: dict[tuple[str, str, str], tuple[LineageEdge, str | None, int]] = {}
        frontier_up = frontier_down = set(roots)
        visited_up: set[str] = set()
        visited_down: set[str] = set()
        for _ in range(SEMANTIC_CAP_LINEAGE_MAX_DEPTH):
            todo_up = sorted(frontier_up - visited_up)
            todo_down = sorted(frontier_down - visited_down)
            if not todo_up and not todo_down:
                break
            next_up: set[str] = set()
            next_down: set[str] = set()
            for field, ids, next_ids, next_field in (
                ("child", todo_up, next_up, "parent"),
                ("parent", todo_down, next_down, "child"),
            ):
                for index in range(0, len(ids), 400):
                    cursor = (
                        self._c("lineage")
                        .find(
                            {field: {"$in": ids[index : index + 400]}},
                            {
                                "child": 1,
                                "parent": 1,
                                "role": 1,
                                "namespace": 1,
                                "order": 1,
                                "edge": 1,
                            },
                            session=session,
                        )
                        .limit(SEMANTIC_CAP_LINEAGE_MAX_EDGES + 1)
                    )
                    batch = [doc async for doc in cursor]
                    if len(batch) > SEMANTIC_CAP_LINEAGE_MAX_EDGES:
                        raise ValueError("lineage closure exceeds its complete-read budget")
                    for doc in batch:
                        edge = LineageEdge.model_validate_json(doc["edge"])
                        row_namespace = doc.get("namespace")
                        order = doc.get("order")
                        if row_namespace != namespace or type(order) is not int:
                            raise ValueError("lineage closure has foreign or invalid metadata")
                        key = (edge.child, edge.parent, edge.role)
                        if (
                            doc.get("child") != edge.child
                            or doc.get("parent") != edge.parent
                            or doc.get("role") != edge.role
                        ):
                            raise ValueError("lineage closure row disagrees with its edge")
                        seen[key] = (edge, row_namespace, order)
                        next_ids.add(str(doc[next_field]))
                    if len(seen) > SEMANTIC_CAP_LINEAGE_MAX_EDGES:
                        raise ValueError("lineage closure exceeds its complete-read budget")
            visited_up.update(todo_up)
            visited_down.update(todo_down)
            frontier_up = next_up - visited_up
            frontier_down = next_down - visited_down
            if not frontier_up and not frontier_down:
                break
        else:
            if frontier_up or frontier_down:
                raise ValueError("lineage closure exceeds the certified depth")
        return lineage_snapshot_from_rows(tuple(seen.values()), roots, namespace)

    async def lineage_children(
        self, parent_ids: Sequence[str], roles: Sequence[str] | None = None
    ) -> dict[str, list[LineageEdge]]:
        return await self._edges("parent", parent_ids, roles)

    async def delete_lineage(self, edges: Sequence[LineageEdge]) -> int:
        if not edges:
            return 0

        async def body(session: AsyncClientSession) -> int:
            await self._graph_source_guard(session)
            await self._c("counters").find_one_and_update(
                {"_id": "lineage"},
                {"$inc": {"semantic_cap_guard": 1}},
                upsert=True,
                session=session,
            )
            result = await self._c("lineage").delete_many(
                {"$or": [{"child": e.child, "parent": e.parent, "role": e.role} for e in edges]},
                session=session,
            )
            return int(result.deleted_count)

        return await self._transaction(body)

    # ---------------------------------------------------------------- erasure
    async def _rewrite_events(
        self,
        change: Callable[[Any], bool],
        *,
        namespace: str | None = None,
        kind: EventKind | None = None,
    ) -> list[int]:
        """Rewrite every event whose decoded payload ``change`` mutates (adding ``redacted``).

        Each changed event and the graph source fence update share one transaction.
        Repeated passes are idempotent; seq, kind and fingerprint never change."""
        events = self._c("events")
        rewritten: list[int] = []
        query = {"namespace": namespace} if namespace is not None else {}
        if kind is not None:
            query["kind"] = kind.value
        async for candidate in events.find(query, {"_id": 1}, sort=[("_id", ASCENDING)]):
            event_seq = int(candidate["_id"])

            async def body(session: AsyncClientSession, event_seq: int = event_seq) -> bool:
                await self._graph_source_guard(session)
                touched = await self._c("counters").update_one(
                    {"_id": "events"}, {"$inc": {"registry_guard": 1}}, session=session
                )
                if touched.matched_count != 1:
                    raise StorageError("event counter is not initialized")
                doc = await events.find_one({"_id": event_seq}, session=session)
                if doc is None:
                    return False
                payload = self._decode_payload(doc)
                if not change(payload):
                    return False
                payload["redacted"] = True
                encoded = canonical_payload(payload)
                if doc["compressed"]:
                    encoded = self._cctx.compress(encoded)
                result = await events.update_one(
                    {"_id": event_seq, "payload": doc["payload"]},
                    {"$set": {"payload": encoded}},
                    session=session,
                )
                return result.modified_count == 1

            if await self._transaction(body):
                rewritten.append(event_seq)
        return rewritten

    async def redact_event_payloads(
        self, record_id: str | Sequence[str], node_renames: Mapping[str, str] | None = None
    ) -> list[int]:
        """M7 erasure, the one sanctioned log mutation (see ``SqlStorage``)."""
        record_ids = [record_id] if isinstance(record_id, str) else list(record_id)

        def change(payload: Any) -> bool:
            changed = False
            for rid in record_ids:
                changed |= redact_record(payload, rid)
            if node_renames:
                changed |= scrub_partition_nodes(payload, node_renames)
            return changed

        return await self._rewrite_events(change)

    async def scrub_marker_payloads(
        self, marker: str, scrub: Callable[[dict[str, Any]], bool], *, namespace: str
    ) -> list[int]:
        """FU-CLOSE marker scrub, as :meth:`SqlStorage.scrub_marker_payloads`."""

        def change(payload: Any) -> bool:
            return isinstance(payload, dict) and payload.get("marker") == marker and scrub(payload)

        return await self._rewrite_events(change, namespace=namespace, kind=EventKind.MARKER)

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
