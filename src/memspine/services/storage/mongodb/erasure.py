"""Entity registry erasure and payload redaction in the event log."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from memspine.clients.mongodb.driver import ASCENDING, DESCENDING
from memspine.exceptions import StorageError
from memspine.services.storage.mongodb.state import MongoState
from memspine.store.events import EventKind, MemoryEvent, canonical_payload
from memspine.store.record_event_ids import affected_record_ids, validate_record_event_shape
from memspine.trust.erasure import redact_record, scrub_partition_nodes

if TYPE_CHECKING:
    from memspine.clients.mongodb.driver import AsyncClientSession


class ErasurePart(MongoState):
    """Entity registry erasure and payload redaction in the event log."""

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

    async def rewrite_event_payloads(
        self,
        change: Callable[[dict[str, Any]], bool],
        *,
        namespace: str,
        actor: Callable[[str], str] | None = None,
    ) -> list[int]:
        """As :meth:`SqlStorage.rewrite_event_payloads`."""
        if actor is not None:
            events = self._c("events")
            for name in await events.distinct("actor", {"namespace": namespace}):
                if name and (new := actor(name)) != name:
                    await events.update_many(
                        {"namespace": namespace, "actor": name}, {"$set": {"actor": new}}
                    )
        return await self._rewrite_events(change, namespace=namespace)
