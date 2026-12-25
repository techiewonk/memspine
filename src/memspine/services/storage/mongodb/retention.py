"""Accept an erasure caused by a semantic retention cap."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING, cast

from memspine.clients.mongodb.driver import DESCENDING, ReturnDocument
from memspine.exceptions import StorageError
from memspine.services.storage.mongodb.state import MongoState
from memspine.services.storage.mongodb.support import Doc
from memspine.services.storage.mongodb.views import _MongoRecordsTxView
from memspine.store.events import MemoryEvent
from memspine.store.semantic_cap import (
    SemanticCapAcceptance,
    SemanticCapAuditSidecar,
    SemanticCapCompletion,
    SemanticCapPolicyDecision,
    SemanticCapPrecondition,
    namespace_records_digest,
    semantic_cap_graph_fence_current,
    semantic_cap_precondition_current,
    validate_semantic_cap_audit_sidecar,
    validate_semantic_cap_marker,
)

if TYPE_CHECKING:
    from memspine.clients.mongodb.driver import AsyncClientSession
    from memspine.services.storage.mongodb import MongoRecordsStore


class RetentionPart(MongoState):
    """Accept an erasure caused by a semantic retention cap."""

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
            view = _MongoRecordsTxView(cast("MongoRecordsStore", self), session)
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
