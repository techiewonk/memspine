"""MongoDB implementation of the durable intake ledger.

Every multi-document transition uses the records store's majority transaction.  The
adapter borrows its collections and counter; it never owns a client or a database.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, TypeVar, cast

import orjson

from memspine.clients.mongodb.driver import DuplicateKeyError, OperationFailure, ReturnDocument
from memspine.config.constants import (
    DISCOVERY_NO_WORK_OFFSET,
    INTAKE_DISCOVERY_ATTEMPTS,
    INTAKE_DISCOVERY_RETRY_S,
    OUTBOX_CANCELLED_KEY,
)
from memspine.exceptions import StorageError
from memspine.schemas.durable.common import OwnerScope
from memspine.schemas.durable.ingestion import RequiredDerivation
from memspine.schemas.public.receipt import Readiness, Receipt
from memspine.services.storage.intake_port import (
    IntakeSlice,
    MessageClaim,
    PinnedIntakeApplied,
    PinnedIntakeSettlement,
    UnresolvedReplay,
    derivation_payload,
    derivation_queue_scope,
)
from memspine.store.entity_pin import PinPreconditionError
from memspine.store.records import MemoryRecord

if TYPE_CHECKING:
    from memspine.clients.mongodb.driver import AsyncClientSession
    from memspine.services.storage.mongodb import MongoRecordsStore

__all__ = ["MongoIntakeLedger"]

T = TypeVar("T")

_BACKFILL_FIELDS = (
    "message_id",
    "conversation_id",
    "session_id",
    "sender",
    "created_at",
    "updated_at",
    "metadata",
    "reply_to",
    "ingested_at",
    "created_at_generated",
    "session_generated",
    "conversation_generated",
    "input_fingerprints",
)


def _id(**parts: str) -> dict[str, str]:
    """Use BSON subdocuments, never ambiguous concatenated user identifiers."""
    return parts


def _scope(scope: OwnerScope, stage: str) -> dict[str, str]:
    return {
        "tenant": scope.tenant,
        "owner": scope.owner,
        "owner_kind": scope.owner_kind,
        "stage": stage,
    }


def _outbox_key(scope: OwnerScope, stage: str) -> dict[str, object]:
    return {"outbox": True, **_scope(scope, stage)}


def _plain(row: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in row.items() if key != "_id"}


def _fingerprint(parts: object) -> str:
    return hashlib.sha256(
        json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class MongoIntakeLedger:
    """Transactional intake state on the same MongoDB database as raw records."""

    def __init__(self, store: MongoRecordsStore) -> None:
        self._store = store

    def _c(self, name: str) -> Any:
        return self._store._c(name)

    async def ensure_schema(self) -> None:
        # MongoRecordsStore.start owns current-only collections, validators and indexes.
        if not self._store._started:
            await self._store.start()

    async def _write(self, body: Callable[[AsyncClientSession], Awaitable[T]]) -> T:
        for attempt in range(1, INTAKE_DISCOVERY_ATTEMPTS + 1):
            try:
                return await self._store._transaction(body)
            except (DuplicateKeyError, OperationFailure) as exc:
                retryable = isinstance(exc, DuplicateKeyError) or any(
                    exc.has_error_label(label)
                    for label in ("TransientTransactionError", "UnknownTransactionCommitResult")
                )
                if not retryable or attempt == INTAKE_DISCOVERY_ATTEMPTS:
                    raise
                await asyncio.sleep(INTAKE_DISCOVERY_RETRY_S * attempt)
        raise AssertionError("unreachable")

    async def _source_reservation(
        self, session: AsyncClientSession, scope_key: str, source_id: str
    ) -> str | None:
        source = self._c("intake_source")
        previous = await source.find_one_and_update(
            {"_id": _id(scope_key=scope_key, source_id=source_id)},
            {
                "$inc": {"revision": 1},
                "$setOnInsert": {"scope_key": scope_key, "source_id": source_id},
            },
            upsert=True,
            return_document=ReturnDocument.BEFORE,
            session=session,
        )
        return None if previous is None else str(previous["state"])

    async def _discovery_reservation(
        self, session: AsyncClientSession, scope_key: str, stage: str
    ) -> dict[str, Any] | None:
        row = await self._c("intake_derivation_policy").find_one_and_update(
            {"_id": _id(scope_key=scope_key, stage=stage)},
            {
                "$inc": {"guard_revision": 1},
                "$setOnInsert": {"scope_key": scope_key, "stage": stage},
            },
            upsert=True,
            return_document=ReturnDocument.BEFORE,
            session=session,
        )
        return cast("dict[str, Any] | None", row)

    async def _reserve_outbox_fence(
        self, session: AsyncClientSession, scope: OwnerScope, stage: str
    ) -> None:
        """Share the job book's scope/stage source and item write barrier."""
        await self._c("counters").update_one(
            {"_id": {"outbox_fence": True, **_scope(scope, stage)}},
            {"$inc": {"revision": 1}},
            upsert=True,
            session=session,
        )

    async def load_slice(
        self,
        scope_key: str,
        source_id: str,
        write_ids: Sequence[str],
        intent_ids_of: Callable[[str | None, Mapping[str, str]], Iterable[str]],
    ) -> IntakeSlice:
        async def body(session: AsyncClientSession) -> IntakeSlice:
            source = await self._c("intake_source").find_one(
                {"_id": _id(scope_key=scope_key, source_id=source_id)}, session=session
            )
            state = None if source is None else str(source["state"])
            writes: dict[str, str] = {}
            if write_ids:
                rows = self._c("intake_write").find(
                    {"scope_key": scope_key, "write_id": {"$in": list(set(write_ids))}},
                    session=session,
                )
                async for row in rows:
                    writes[str(row["write_id"])] = str(row["data"])
            wanted = sorted(set(intent_ids_of(state, writes)))
            intents: dict[str, tuple[str, str]] = {}
            if wanted:
                rows = self._c("intake_intent").find({"_id": {"$in": wanted}}, session=session)
                async for row in rows:
                    intents[str(row["_id"])] = (str(row["receipt"]), str(row["readiness"]))
            return IntakeSlice(state, writes, intents)

        return await self._store._transaction(body)

    async def intents_by_id(self, intent_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        wanted = sorted(set(intent_ids))
        if not wanted:
            return {}
        rows = self._c("intake_intent").find({"_id": {"$in": wanted}})
        return {str(row["intent_id"]): _plain(row) async for row in rows}

    async def pending_intents(self) -> list[dict[str, Any]]:
        rows = self._c("intake_intent").find(
            {"status": "accepted"}, sort=[("created_at", 1), ("_id", 1)]
        )
        return [_plain(row) async for row in rows]

    async def applied_scope_keys(self) -> list[str]:
        scopes = await self._c("intake_intent").distinct(
            "scope_key", {"status": {"$in": ["applied", "failed"]}}
        )
        return sorted(str(scope) for scope in scopes)

    async def record_ids(self, scope_key: str, write_ids: Sequence[str]) -> dict[str, str]:
        if not write_ids:
            return {}
        rows = self._c("intake_write").find(
            {
                "scope_key": scope_key,
                "write_id": {"$in": list(set(write_ids))},
                "record_id": {"$ne": None},
            }
        )
        return {str(row["write_id"]): str(row["record_id"]) async for row in rows}

    async def record_intent(
        self,
        *,
        scope_key: str,
        source_id: str,
        merge_state: Callable[[str | None], str],
        new_writes: Sequence[tuple[str, str]],
        intent_id: str,
        namespace: str,
        receipt: Receipt,
        readiness: Readiness,
        required_derivation: RequiredDerivation,
        apply_payload: str,
        created_at: str,
        messages: Sequence[MessageClaim],
    ) -> None:
        receipt_json = receipt.model_dump_json()
        readiness_json = readiness.model_dump_json()
        derivation_json = required_derivation.model_dump_json()
        acceptance_sha256 = _fingerprint(
            {
                "scope_key": scope_key,
                "source_id": source_id,
                "intent_id": intent_id,
                "namespace": namespace,
                "writes": list(new_writes),
                "receipt": receipt_json,
                "readiness": readiness_json,
                "required_derivation": derivation_json,
                "apply": apply_payload,
                "created_at": created_at,
                "messages": [
                    {
                        "message_id": claim.message_id,
                        "conversation_id": claim.conversation_id,
                        "session_id": claim.session_id,
                        "write_id": claim.write_id,
                        "data": claim.data,
                    }
                    for claim in messages
                ],
            }
        )

        async def committed() -> bool:
            row = await self._c("intake_intent").find_one({"_id": intent_id})
            if row is None:
                return False
            if row.get("acceptance_sha256") != acceptance_sha256:
                raise ValueError("intake intent identity conflict")
            return True

        if await committed():
            return

        async def body(session: AsyncClientSession) -> None:
            await self._store._graph_source_guard(session)
            await self._store._records_guard(session)
            existing = await self._c("intake_intent").find_one({"_id": intent_id}, session=session)
            if existing is not None:
                if existing.get("acceptance_sha256") == acceptance_sha256:
                    return
                raise ValueError("intake intent identity conflict")
            previous = await self._source_reservation(session, scope_key, source_id)
            state = merge_state(previous)
            await self._c("intake_source").update_one(
                {"_id": _id(scope_key=scope_key, source_id=source_id)},
                {"$set": {"state": state}},
                session=session,
            )
            for write_id, data in new_writes:
                await self._c("intake_write").insert_one(
                    {
                        "_id": _id(scope_key=scope_key, write_id=write_id),
                        "scope_key": scope_key,
                        "write_id": write_id,
                        "source_id": source_id,
                        "record_id": None,
                        "data": data,
                    },
                    session=session,
                )
            await self._c("intake_intent").insert_one(
                {
                    "_id": intent_id,
                    "intent_id": intent_id,
                    "scope_key": scope_key,
                    "namespace": namespace,
                    "source_id": source_id,
                    "status": "accepted",
                    "receipt": receipt_json,
                    "readiness": readiness_json,
                    "required_derivation": derivation_json,
                    "apply": apply_payload,
                    "created_at": created_at,
                    "acceptance_sha256": acceptance_sha256,
                },
                session=session,
            )
            for claim in messages:
                mid, cid, sid = claim.message_id, claim.conversation_id, claim.session_id
                old = await self._c("intake_message_identity").find_one(
                    {"_id": _id(namespace=namespace, message_id=mid)}, session=session
                )
                if old is not None:
                    if json.loads(old["data"]).get("erased") is True:
                        raise ValueError(f"message_id {mid!r} was erased and cannot be reused")
                    if (
                        old.get("intent_id") == intent_id
                        and old.get("conversation_id") == cid
                        and old.get("session_id") == sid
                    ):
                        continue
                    raise ValueError(
                        f"message_id identity conflict for {mid!r} in namespace {namespace!r}"
                    )
                conv_id = _id(namespace=namespace, conversation_id=cid)
                conversation = await self._c("intake_conversation_identity").find_one(
                    {"_id": conv_id}, session=session
                )
                if conversation is not None and conversation["session_id"] != sid:
                    raise ValueError(
                        f"conversation_id {cid!r} is already assigned to session_id "
                        f"{conversation['session_id']!r}"
                    )
                if conversation is None:
                    await self._c("intake_conversation_identity").insert_one(
                        {
                            "_id": conv_id,
                            "namespace": namespace,
                            "conversation_id": cid,
                            "session_id": sid,
                            "intent_id": intent_id,
                        },
                        session=session,
                    )
                await self._c("intake_message_identity").insert_one(
                    {
                        "_id": _id(namespace=namespace, message_id=mid),
                        "namespace": namespace,
                        "message_id": mid,
                        "conversation_id": cid,
                        "session_id": sid,
                        "intent_id": intent_id,
                        "write_id": claim.write_id,
                        "record_id": None,
                        "data": claim.data,
                    },
                    session=session,
                )

        try:
            await self._write(body)
        except DuplicateKeyError as exc:
            if await committed():
                return
            raise ValueError("message or conversation identity conflict in namespace") from exc
        except OperationFailure:
            if await committed():
                return
            raise

    async def apply_intent(
        self,
        *,
        intent_id: str,
        scope_key: str,
        source_id: str,
        real_ids: Mapping[str, str],
        relink_state: Callable[[str], str],
        receipt: Receipt,
        readiness: Readiness,
        required_derivation: RequiredDerivation,
    ) -> None:
        await self._settle_intent(
            "applied",
            intent_id,
            scope_key,
            source_id,
            real_ids,
            relink_state,
            receipt,
            readiness,
            required_derivation,
        )

    async def apply_pinned_intent(self, settlement: PinnedIntakeSettlement) -> PinnedIntakeApplied:
        return await self._store._apply_pinned_intake(settlement)

    async def apply_pinned_intent_on(
        self,
        session: AsyncClientSession,
        settlement: PinnedIntakeSettlement,
        verified_records: Mapping[str, MemoryRecord],
    ) -> PinnedIntakeApplied:
        """Settle only after the owner validated all sources in this session."""
        mappings = dict(settlement.real_ids)
        if set(verified_records) != set(mappings):
            raise PinPreconditionError("pinned settlement source set differs")
        proposed_receipt = Receipt.model_validate_json(settlement.receipt_json)
        proposed_readiness = Readiness.model_validate_json(settlement.readiness_json)
        proposed_manifest = RequiredDerivation.model_validate_json(
            settlement.required_derivation_json
        )
        row = await self._c("intake_intent").find_one(
            {"_id": settlement.intent_id}, session=session
        )
        if (
            row is None
            or row.get("scope_key") != settlement.scope_key
            or row.get("source_id") != settlement.source_id
            or row.get("namespace") not in {proof.namespace for _, proof in settlement.sources}
            or proposed_receipt.intent_id != settlement.intent_id
            or proposed_manifest.intent_id != settlement.intent_id
        ):
            raise PinPreconditionError("pinned settlement intent identity differs")
        durable_receipt = Receipt.model_validate_json(row["receipt"])
        durable_manifest = RequiredDerivation.model_validate_json(row["required_derivation"])
        if (
            len(mappings) != 1
            or proposed_receipt.source_id != settlement.source_id
            or proposed_receipt.event_ids != durable_receipt.event_ids
            or proposed_receipt.source_version != durable_receipt.source_version
            or proposed_receipt.durability != durable_receipt.durability
            or proposed_manifest.model_copy(
                update={"source_record_ids": durable_manifest.source_record_ids}
            )
            != durable_manifest
        ):
            raise PinPreconditionError("pinned settlement immutable receipt differs")
        ordered = [event.removeprefix("evt-") for event in proposed_receipt.event_ids]
        if (
            len(ordered) != len(mappings)
            or set(ordered) != set(mappings)
            or set(proposed_manifest.source_write_ids) != set(mappings)
            or proposed_receipt.record_ids != [mappings[wid] for wid in ordered]
            or tuple(proposed_manifest.source_record_ids)
            != tuple(mappings[wid] for wid in proposed_manifest.source_write_ids)
        ):
            raise PinPreconditionError("pinned settlement receipt identity differs")
        for wid, rid in mappings.items():
            write = await self._c("intake_write").find_one(
                {"_id": _id(scope_key=settlement.scope_key, write_id=wid)}, session=session
            )
            if (
                write is None
                or write.get("source_id") != settlement.source_id
                or write.get("record_id") not in (None, rid)
            ):
                raise PinPreconditionError("pinned settlement write identity differs")
        if row["status"] == "applied":
            if durable_receipt.record_ids != proposed_receipt.record_ids or not isinstance(
                row.get("settlement_sha256"), str
            ):
                raise PinPreconditionError("applied pinned intent identity differs")
            return PinnedIntakeApplied(
                durable_receipt.model_copy(
                    update={"readiness": Readiness.model_validate_json(row["readiness"])}
                ),
                tuple((wid, verified_records[wid]) for wid in ordered),
                False,
            )
        if row["status"] != "accepted" or row.get("apply") is None:
            raise PinPreconditionError("pinned intent is no longer accepted")
        accepted = json.loads(row["apply"])
        if (
            accepted.get("adapter") != "write"
            or accepted.get("namespace") != row["namespace"]
            or accepted.get("source_id") != settlement.source_id
            or {f["wid"] for f in accepted.get("fresh", ())} != set(mappings)
            or len(mappings) != 1
            or accepted.get("args", {}).get("record_id") != next(iter(mappings.values()))
        ):
            raise PinPreconditionError("pinned settlement differs from accepted apply")
        changed = await self._c("intake_intent").update_one(
            {"_id": settlement.intent_id, "status": "accepted"},
            {"$inc": {"revision": 1}},
            session=session,
        )
        if changed.matched_count != 1:
            raise PinPreconditionError("pinned intake changed before settlement")
        for wid, rid in mappings.items():
            await self._c("intake_write").update_one(
                {"_id": _id(scope_key=settlement.scope_key, write_id=wid)},
                {"$set": {"record_id": rid}},
                session=session,
            )
            await self._c("intake_message_identity").update_many(
                {"intent_id": settlement.intent_id, "write_id": wid},
                {"$set": {"record_id": rid}},
                session=session,
            )
        source = await self._c("intake_source").find_one_and_update(
            {"_id": _id(scope_key=settlement.scope_key, source_id=settlement.source_id)},
            {"$inc": {"revision": 1}},
            return_document=ReturnDocument.BEFORE,
            session=session,
        )
        if source is None:
            raise PinPreconditionError("pinned intake source is missing")
        await self._c("intake_source").update_one(
            {"_id": source["_id"]},
            {"$set": {"state": settlement.relink_state(str(source["state"]))}},
            session=session,
        )
        values = {
            "status": "applied",
            "apply": None,
            "receipt": proposed_receipt.model_dump_json(),
            "readiness": proposed_readiness.model_dump_json(),
            "required_derivation": proposed_manifest.model_dump_json(),
        }
        values["settlement_sha256"] = _fingerprint(
            {
                "status": "applied",
                "scope_key": settlement.scope_key,
                "source_id": settlement.source_id,
                "real_ids": sorted(mappings.items()),
                **values,
            }
        )
        await self._c("intake_intent").update_one(
            {"_id": settlement.intent_id}, {"$set": values}, session=session
        )
        return PinnedIntakeApplied(
            proposed_receipt,
            tuple((wid, verified_records[wid]) for wid in ordered),
            True,
        )

    async def fail_intent(
        self,
        *,
        intent_id: str,
        scope_key: str,
        source_id: str,
        real_ids: Mapping[str, str],
        relink_state: Callable[[str], str],
        receipt: Receipt,
        readiness: Readiness,
        required_derivation: RequiredDerivation,
    ) -> None:
        await self._settle_intent(
            "failed",
            intent_id,
            scope_key,
            source_id,
            real_ids,
            relink_state,
            receipt,
            readiness,
            required_derivation,
        )

    async def _settle_intent(
        self,
        status: str,
        intent_id: str,
        scope_key: str,
        source_id: str,
        real_ids: Mapping[str, str],
        relink_state: Callable[[str], str],
        receipt: Receipt,
        readiness: Readiness,
        required_derivation: RequiredDerivation,
    ) -> None:
        values = {
            "status": status,
            "apply": None,
            "receipt": receipt.model_dump_json(),
            "readiness": readiness.model_dump_json(),
            "required_derivation": required_derivation.model_dump_json(),
        }
        values["settlement_sha256"] = _fingerprint(
            {
                "status": status,
                "scope_key": scope_key,
                "source_id": source_id,
                "real_ids": sorted(real_ids.items()),
                **values,
            }
        )

        async def committed() -> bool:
            row = await self._c("intake_intent").find_one({"_id": intent_id})
            return bool(
                row is not None
                and row.get("status") == status
                and row.get("settlement_sha256") == values["settlement_sha256"]
            )

        if await committed():
            return

        async def body(session: AsyncClientSession) -> None:
            await self._store._graph_source_guard(session)
            await self._store._records_guard(session)
            row = await self._c("intake_intent").find_one_and_update(
                {"_id": intent_id, "status": "accepted"},
                {"$inc": {"revision": 1}},
                return_document=ReturnDocument.BEFORE,
                session=session,
            )
            if row is None:
                existing = await self._c("intake_intent").find_one(
                    {"_id": intent_id}, session=session
                )
                if existing is None:
                    raise ValueError("unknown intake intent")
                if existing["status"] == status and all(
                    existing.get(k) == v for k, v in values.items()
                ):
                    return
                raise ValueError(f"only an accepted intake intent can be {status}")
            if row["scope_key"] != scope_key or row["source_id"] != source_id:
                raise ValueError("intake intent source identity conflict")
            for write_id, record_id in real_ids.items():
                await self._c("intake_write").update_one(
                    {"_id": _id(scope_key=scope_key, write_id=write_id)},
                    {"$set": {"record_id": record_id}},
                    session=session,
                )
                await self._c("intake_message_identity").update_many(
                    {
                        "intent_id": intent_id,
                        "write_id": write_id,
                    },
                    {"$set": {"record_id": record_id}},
                    session=session,
                )
            source = await self._c("intake_source").find_one_and_update(
                {"_id": _id(scope_key=scope_key, source_id=source_id)},
                {"$inc": {"revision": 1}},
                return_document=ReturnDocument.BEFORE,
                session=session,
            )
            if source is not None and (real_ids or status == "failed"):
                await self._c("intake_source").update_one(
                    {"_id": source["_id"]},
                    {"$set": {"state": relink_state(str(source["state"]))}},
                    session=session,
                )
            await self._c("intake_intent").update_one(
                {"_id": intent_id},
                {"$set": values},
                session=session,
            )

        try:
            await self._write(body)
        except OperationFailure:
            if await committed():
                return
            raise

    async def set_readiness(self, intent_id: str, readiness: Readiness) -> None:
        async def body(session: AsyncClientSession) -> None:
            await self._c("intake_intent").update_one(
                {"_id": intent_id},
                {"$set": {"readiness": readiness.model_dump_json()}},
                session=session,
            )

        await self._write(body)

    async def forget_intent(self, intent_id: str) -> None:
        async def body(session: AsyncClientSession) -> None:
            await self._c("intake_intent").delete_one({"_id": intent_id}, session=session)

        await self._write(body)

    async def discovery_offset(self, intent_id: str, stage: str) -> int | None:
        row = await self._c("intake_derivation_discovery").find_one(
            {"_id": _id(intent_id=intent_id, stage=stage)}, {"item_offset": 1}
        )
        if row is None:
            return None
        value = row.get("item_offset")
        if type(value) is not int or value < DISCOVERY_NO_WORK_OFFSET:
            raise ValueError("invalid persisted derivation discovery offset")
        return value

    async def discover_committed(
        self,
        *,
        scope_key: str,
        stage: str,
        discovered_at: datetime,
        fault: Callable[[str], None] | None = None,
        intent_ids: Sequence[str] | None = None,
    ) -> int:
        async def body(session: AsyncClientSession) -> int:
            active_policy = await self._discovery_reservation(session, scope_key, stage)
            query: dict[str, Any] = {
                "scope_key": scope_key,
                "status": {"$in": ["applied", "failed"]},
            }
            if intent_ids is not None:
                if not intent_ids:
                    return 0
                query["intent_id"] = {"$in": list(set(intent_ids))}
            intents = self._c("intake_intent").find(
                query,
                sort=[("created_at", 1), ("_id", 1)],
                session=session,
            )
            inserted = 0
            async for intent in intents:
                identity = _id(intent_id=str(intent["intent_id"]), stage=stage)
                if (
                    await self._c("intake_derivation_discovery").find_one(
                        {"_id": identity},
                        {"_id": 1},
                        session=session,
                    )
                    is not None
                ):
                    continue
                manifest = RequiredDerivation.model_validate_json(intent["required_derivation"])
                if intent["status"] == "failed" and not manifest.source_record_ids:
                    continue
                if active_policy is not None and active_policy.get("policy_revision") is not None:
                    manifest = manifest.model_copy(
                        update={
                            "policy_revision": active_policy["policy_revision"],
                            "registry_digest": active_policy.get("registry_digest"),
                            "activated_at": datetime.fromisoformat(active_policy["activated_at"]),
                        }
                    )
                offset = DISCOVERY_NO_WORK_OFFSET
                if manifest.source_record_ids:
                    queue_scope = derivation_queue_scope(manifest, stage)
                    await self._reserve_outbox_fence(session, queue_scope, stage)
                    offset = await self._store._next(_outbox_key(queue_scope, stage), session) - 1
                    await self._c("outbox").insert_one(
                        {
                            **_scope(queue_scope, stage),
                            "offset": offset,
                            "payload": json.dumps(derivation_payload(manifest), sort_keys=True),
                            "created_at": discovered_at.isoformat(),
                        },
                        session=session,
                    )
                    if fault is not None:
                        fault("after_outbox_insert")
                    inserted += 1
                await self._c("intake_derivation_discovery").insert_one(
                    {
                        "_id": identity,
                        "intent_id": manifest.intent_id,
                        "stage": stage,
                        "item_offset": offset,
                        "discovered_at": discovered_at.isoformat(),
                    },
                    session=session,
                )
            return inserted

        return await self._write(body)

    async def activate_policy(
        self,
        *,
        scope_key: str,
        stage: str,
        policy_revision: str,
        registry_digest: str | None,
        activated_at: datetime,
        unresolved_namespace: str | None = None,
        unresolved_replays: Sequence[UnresolvedReplay] = (),
    ) -> int:
        async def body(session: AsyncClientSession) -> int:
            active = await self._discovery_reservation(session, scope_key, stage)
            if (
                active is not None
                and active.get("policy_revision") == policy_revision
                and active.get("registry_digest") == registry_digest
            ):
                return 0
            await self._c("intake_derivation_policy").update_one(
                {"_id": _id(scope_key=scope_key, stage=stage)},
                {
                    "$set": {
                        "policy_revision": policy_revision,
                        "registry_digest": registry_digest,
                        "activated_at": activated_at.isoformat(),
                    }
                },
                session=session,
            )
            intents = self._c("intake_intent").find(
                {"scope_key": scope_key, "status": {"$in": ["applied", "failed"]}},
                session=session,
            )
            requeued = 0
            async for intent in intents:
                discovered = await self._c("intake_derivation_discovery").find_one(
                    {"_id": _id(intent_id=str(intent["intent_id"]), stage=stage)},
                    session=session,
                )
                if discovered is None:
                    continue
                manifest = RequiredDerivation.model_validate_json(intent["required_derivation"])
                queue_scope = derivation_queue_scope(manifest, stage)
                await self._reserve_outbox_fence(session, queue_scope, stage)
                scope_filter = _scope(queue_scope, stage)
                old_offset = int(discovered["item_offset"])
                progress = await self._c("outbox_progress").find_one(
                    {
                        "tenant": queue_scope.tenant,
                        "owner": queue_scope.owner,
                        "owner_kind": queue_scope.owner_kind,
                        "job_kind": stage,
                    },
                    session=session,
                )
                retryable = progress is None or old_offset > int(progress["watermark"])
                if progress is not None and not retryable:
                    holes = progress.get("holes", [])
                    retryable = any(
                        int(hole.get("offset", -1)) == old_offset
                        and not hole.get("waived", False)
                        and hole.get("reason") not in ("budget_exhausted", "source_missing")
                        for hole in holes
                    )
                if not retryable:
                    continue
                old = await self._c("outbox").find_one(
                    {**scope_filter, "offset": old_offset},
                    session=session,
                )
                if old is None:
                    continue
                old_payload = json.loads(old["payload"])
                if any(old_payload.get(flag) for flag in ("erased", "excluded", "revoked")):
                    continue
                queued_manifest = old_payload.get("manifest")
                if isinstance(queued_manifest, dict) and (
                    queued_manifest.get("policy_revision") == policy_revision
                    and queued_manifest.get("registry_digest") == registry_digest
                ):
                    continue
                await self._c("outbox").update_one(
                    {"_id": old["_id"]},
                    {
                        "$set": {
                            "payload": json.dumps(
                                {**old_payload, OUTBOX_CANCELLED_KEY: policy_revision},
                                sort_keys=True,
                            )
                        }
                    },
                    session=session,
                )
                new_manifest = manifest.model_copy(
                    update={
                        "policy_revision": policy_revision,
                        "registry_digest": registry_digest,
                        "activated_at": activated_at,
                    }
                )
                offset = await self._store._next(_outbox_key(queue_scope, stage), session) - 1
                await self._c("outbox").insert_one(
                    {
                        **scope_filter,
                        "offset": offset,
                        "payload": json.dumps(
                            {
                                **derivation_payload(new_manifest),
                                "supersedes_offset": old_offset,
                            },
                            sort_keys=True,
                        ),
                        "created_at": activated_at.isoformat(),
                    },
                    session=session,
                )
                await self._c("intake_derivation_discovery").update_one(
                    {"_id": discovered["_id"]},
                    {"$set": {"item_offset": offset}},
                    session=session,
                )
                requeued += 1
            if unresolved_namespace is not None:
                requeued += await self._queue_unresolved_replays(
                    session,
                    stage,
                    policy_revision,
                    registry_digest,
                    activated_at,
                    unresolved_namespace,
                    unresolved_replays,
                )
            return requeued

        return await self._write(body)

    async def _queue_unresolved_replays(
        self,
        session: AsyncClientSession,
        stage: str,
        policy_revision: str,
        registry_digest: str | None,
        activated_at: datetime,
        namespace: str,
        candidates: Sequence[UnresolvedReplay],
    ) -> int:
        if stage != "window.discovery":
            raise ValueError("unresolved replay requires window.discovery activation")
        if any(candidate.namespace != namespace for candidate in candidates):
            raise ValueError("unresolved candidate namespace differs from activation namespace")
        scope = OwnerScope(tenant="default", owner=namespace)
        await self._reserve_outbox_fence(session, scope, "window")
        member_filter = {
            **_scope(scope, "window"),
            "record_id": {"$in": sorted({candidate.record_id for candidate in candidates})},
            "active": True,
        }
        live: dict[str, dict[str, Any]] = {}
        # A write on every selected membership is a conflict barrier with erasure.
        members = self._c("outbox_source_membership").find(member_filter, session=session)
        async for member in members:
            await self._c("outbox_source_membership").update_one(
                {"_id": member["_id"], "active": True},
                {"$inc": {"guard_revision": 1}},
                session=session,
            )
            live[str(member["record_id"])] = member
        groups: dict[int, list[tuple[UnresolvedReplay, dict[str, Any]]]] = {}
        for candidate in candidates:
            member = live.get(candidate.record_id)
            if (
                member is None
                or member.get("source_id") != candidate.record_id
                or int(member["source_version"]) != candidate.source_version
                or member.get("content_hash") != candidate.content_hash
            ):
                continue
            groups.setdefault(candidate.effect_offset, []).append((candidate, member))
        item_scope = _scope(scope, "window")
        progress = await self._c("outbox_progress").find_one(
            {
                "tenant": scope.tenant,
                "owner": scope.owner,
                "owner_kind": scope.owner_kind,
                "job_kind": "window",
            },
            session=session,
        )
        watermark = -1 if progress is None else int(progress["watermark"])
        holes = progress.get("holes", []) if progress is not None else []
        open_holes = {
            int(hole["offset"])
            for hole in holes
            if isinstance(hole, dict)
            and isinstance(hole.get("offset"), int)
            and not hole.get("waived", False)
        }
        pending = self._c("outbox").find(
            {
                **item_scope,
                "$or": [{"offset": {"$gt": watermark}}, {"offset": {"$in": list(open_holes)}}],
            },
            session=session,
        )
        async for old in pending:
            payload = json.loads(old["payload"])
            identity = payload.get("activation")
            if not isinstance(identity, dict) or (
                identity.get("policy_revision") == policy_revision
                and identity.get("registry_digest") == registry_digest
            ):
                continue
            await self._c("outbox").update_one(
                {"_id": old["_id"]},
                {
                    "$set": {
                        "payload": json.dumps(
                            {**payload, OUTBOX_CANCELLED_KEY: policy_revision}, sort_keys=True
                        )
                    }
                },
                session=session,
            )
        if not groups:
            return 0
        latest = await self._c("outbox").find_one(
            item_scope,
            sort=[("offset", -1)],
            session=session,
        )
        jobs = self._c("outbox_job").find(item_scope, session=session)
        job_target = max([int(job["target_offset"]) async for job in jobs], default=-1)
        highest = max(
            -1 if latest is None else int(latest["offset"]),
            watermark,
            -1
            if progress is None or progress.get("target_offset") is None
            else int(progress["target_offset"]),
            job_target,
        )
        # The counter is shared with ordinary append and discovery. Bump it to at
        # least the historical target before the next allocation.
        counter_key = _outbox_key(scope, "window")
        counter = self._c("counters")
        await counter.update_one(
            {"_id": counter_key},
            {"$max": {"value": highest + 1}},
            upsert=True,
            session=session,
        )
        queued = 0
        for effect_offset, group in sorted(groups.items()):
            first = group[0][0]
            snapshots = [
                {
                    "record_id": candidate.record_id,
                    "source_id": member["source_id"],
                    "source_version": int(member["source_version"]),
                    "content_hash": member["content_hash"],
                    "erasure_generation": int(member["erasure_generation"]),
                }
                for candidate, member in group
            ]
            payload = {
                "kind": "window",
                "reason": "reresolve",
                "window_key": first.window_key,
                "session": first.session,
                "conversation_id": first.conversation_id,
                "record_ids": [snapshot["record_id"] for snapshot in snapshots],
                "source_snapshots": snapshots,
                "survivor_sources": snapshots,
                "activation": {
                    "policy_revision": policy_revision,
                    "registry_digest": registry_digest,
                    "effect_offset": effect_offset,
                },
            }
            offset = await self._store._next(counter_key, session) - 1
            await self._c("outbox").insert_one(
                {
                    **item_scope,
                    "offset": offset,
                    "payload": json.dumps(payload, sort_keys=True),
                    "created_at": activated_at.isoformat(),
                },
                session=session,
            )
            queued += len(snapshots)
        return queued

    async def lookup_messages(
        self, namespace: str, message_ids: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        wanted = list(dict.fromkeys(message_ids))
        if not wanted:
            return {}

        async def body(session: AsyncClientSession) -> dict[str, dict[str, Any]]:
            result: dict[str, dict[str, Any]] = {}
            rows = self._c("intake_message_identity").find(
                {"namespace": namespace, "message_id": {"$in": wanted}},
                session=session,
            )
            async for row in rows:
                intent = (
                    await self._c("intake_intent").find_one(
                        {"_id": row["intent_id"]},
                        {"status": 1},
                        session=session,
                    )
                    if row.get("intent_id") is not None
                    else None
                )
                result[str(row["message_id"])] = {
                    **json.loads(row["data"]),
                    "message_id": row["message_id"],
                    "conversation_id": row["conversation_id"],
                    "session_id": row["session_id"],
                    "intent_id": row.get("intent_id"),
                    "record_id": row.get("record_id"),
                    "intent_status": None if intent is None else intent["status"],
                }
            return result

        return await self._store._transaction(body)

    async def lookup_conversations(
        self, namespace: str, conversation_ids: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        wanted = list(dict.fromkeys(conversation_ids))
        if not wanted:
            return {}
        rows = self._c("intake_conversation_identity").find(
            {"namespace": namespace, "conversation_id": {"$in": wanted}}
        )
        return {
            str(row["conversation_id"]): {
                "conversation_id": row["conversation_id"],
                "session_id": row["session_id"],
                "intent_id": row.get("intent_id"),
            }
            async for row in rows
        }

    async def tombstone_records(self, record_ids: Sequence[str]) -> int:
        wanted = list(dict.fromkeys(record_ids))
        if not wanted:
            return 0

        async def body(session: AsyncClientSession) -> int:
            await self._store._graph_source_guard(session)
            await self._store._records_guard(session)
            result = await self._c("intake_message_identity").update_many(
                {"record_id": {"$in": wanted}},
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
            return int(result.modified_count)

        return await self._write(body)

    async def rewrite_message_identities(
        self, namespace: str, change: Callable[[dict[str, Any]], bool]
    ) -> int:
        rows = self._c("intake_message_identity")
        found = [row async for row in rows.find({"_id.namespace": namespace}, {"data": 1})]
        count = 0
        for row in found:
            data = json.loads(row["data"])
            if not isinstance(data, dict) or not change(data):
                continue
            clean = json.dumps(data, sort_keys=True)

            async def body(session: AsyncClientSession, row: Any = row, clean: str = clean) -> int:
                await self._store._graph_source_guard(session)
                await self._store._records_guard(session)
                done = await rows.update_one(
                    {"_id": row["_id"], "data": row["data"]},
                    {"$set": {"data": clean}},
                    session=session,
                )
                if done.matched_count != 1:
                    raise StorageError("a message identity changed during an erase; repeat it")
                return 1

            count += await self._write(body)
        return count

    async def move_message(
        self, namespace: str, message_id: str, record_id: str, data: dict[str, Any]
    ) -> bool:
        async def body(session: AsyncClientSession) -> bool:
            await self._store._graph_source_guard(session)
            await self._store._records_guard(session)
            done = await self._c("intake_message_identity").update_one(
                {
                    "_id.namespace": namespace,
                    "_id.message_id": message_id,
                    "record_id": {"$ne": None},
                },
                {"$set": {"record_id": record_id, "data": json.dumps(data, sort_keys=True)}},
                session=session,
            )
            return bool(done.matched_count)

        return await self._write(body)

    async def tombstone_unmapped_messages(
        self, namespace: str, claims: Sequence[tuple[str, str]]
    ) -> int:
        if not claims:
            return 0

        async def body(session: AsyncClientSession) -> int:
            await self._store._graph_source_guard(session)
            await self._store._records_guard(session)
            count = 0
            for message_id, write_id in set(claims):
                changed = await self._c("intake_message_identity").update_one(
                    {
                        "_id": _id(namespace=namespace, message_id=message_id),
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
                count += int(changed.modified_count)
            return count

        return await self._write(body)

    async def backfill_message_identities(self) -> int:
        """Index only source envelope metadata; never persist record content here."""
        found: list[tuple[str, str, dict[str, Any]]] = []
        rows = self._c("records").find(
            {"memory_type": "episodic"}, {"_id": 1, "namespace": 1, "doc": 1}
        )
        async for row in rows:
            # Existing Mongo rows keep the source envelope inside the lossless record JSON.
            # Parse that field locally and retain only the public metadata keys.
            record = orjson.loads(row["doc"])
            source = record.get("source") if isinstance(record, dict) else None
            meta = source.get("message") if isinstance(source, dict) else None
            if not isinstance(meta, dict):
                continue
            mid, cid, sid = (
                meta.get("message_id"),
                meta.get("conversation_id"),
                meta.get("session_id"),
            )
            if all(isinstance(value, str) and value for value in (mid, cid, sid)):
                public = {key: meta[key] for key in _BACKFILL_FIELDS if key in meta}
                found.append((str(row["_id"]), str(row["namespace"]), public))

        async def body(session: AsyncClientSession) -> int:
            await self._store._graph_source_guard(session)
            await self._store._records_guard(session)
            inserted = 0
            for record_id, namespace, meta in found:
                current = await self._c("records").find_one(
                    {"_id": record_id, "namespace": namespace, "memory_type": "episodic"},
                    {"doc": 1},
                    session=session,
                )
                if current is None:
                    continue
                current_doc = orjson.loads(current["doc"])
                current_source = (
                    current_doc.get("source") if isinstance(current_doc, dict) else None
                )
                current_meta = (
                    current_source.get("message") if isinstance(current_source, dict) else None
                )
                if not isinstance(current_meta, dict) or any(
                    current_meta.get(key) != meta[key]
                    for key in ("message_id", "conversation_id", "session_id")
                ):
                    continue
                mid, cid, sid = (
                    str(meta["message_id"]),
                    str(meta["conversation_id"]),
                    str(meta["session_id"]),
                )
                if (
                    await self._c("intake_message_identity").find_one(
                        {"_id": _id(namespace=namespace, message_id=mid)},
                        {"_id": 1},
                        session=session,
                    )
                    is not None
                ):
                    continue  # includes erased reservations
                conv_key = _id(namespace=namespace, conversation_id=cid)
                conversation = await self._c("intake_conversation_identity").find_one(
                    {"_id": conv_key},
                    session=session,
                )
                if conversation is not None and conversation["session_id"] != sid:
                    raise ValueError(
                        f"conversation_id {cid!r} maps to multiple sessions "
                        f"in namespace {namespace!r}"
                    )
                if conversation is None:
                    await self._c("intake_conversation_identity").insert_one(
                        {
                            "_id": conv_key,
                            "namespace": namespace,
                            "conversation_id": cid,
                            "session_id": sid,
                            "intent_id": None,
                        },
                        session=session,
                    )
                await self._c("intake_message_identity").insert_one(
                    {
                        "_id": _id(namespace=namespace, message_id=mid),
                        "namespace": namespace,
                        "message_id": mid,
                        "conversation_id": cid,
                        "session_id": sid,
                        "intent_id": None,
                        "write_id": None,
                        "record_id": record_id,
                        "data": json.dumps(meta, sort_keys=True),
                    },
                    session=session,
                )
                inserted += 1
            return inserted

        return await self._write(body)
