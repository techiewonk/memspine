"""Append events, with their guards and outbox items, in one transaction."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from memspine.clients.mongodb.driver import ASCENDING
from memspine.exceptions import ConfigError, StorageError
from memspine.services.storage.graph_admission import current_graph_token
from memspine.services.storage.mongodb.state import MongoState
from memspine.services.storage.mongodb.support import _iso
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
from memspine.store.events import MemoryEvent
from memspine.trust.privacy import current_principal

if TYPE_CHECKING:
    from memspine.clients.mongodb.driver import AsyncClientSession
    from memspine.schemas.durable.common import OwnerScope
    from memspine.services.storage.entity_index_tables import EntityIndexRow
    from memspine.services.storage.records_port import OutboxItem


class AppendPart(MongoState):
    """Append events, with their guards and outbox items, in one transaction."""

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
