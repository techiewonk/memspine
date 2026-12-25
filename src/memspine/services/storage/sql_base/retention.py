"""Accept an erasure caused by a semantic retention cap."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection

from memspine.exceptions import StorageError
from memspine.services.storage.entity_index_tables import entity_index_state
from memspine.services.storage.intake_tables import message_identity
from memspine.services.storage.provider_tables import (
    _graph_admission,
    _graph_holders,
    _graph_rebuilds,
)
from memspine.services.storage.sql_base.state import SqlState
from memspine.services.storage.sql_base.support import _iso
from memspine.services.storage.sql_base.views import _SqlRecordsView
from memspine.services.storage.sqlite.schema import (
    memory_events,
    memory_records,
    projector_offsets,
    provider_projector_bindings,
    record_append_erasure_fence,
    record_projection_visibility,
    records_projection_state,
)
from memspine.store import lineage as lineage_store
from memspine.store.events import EventLogMode, MemoryEvent
from memspine.store.semantic_cap import (
    SemanticCapAcceptance,
    SemanticCapAuditSidecar,
    SemanticCapCompletion,
    SemanticCapPolicyDecision,
    SemanticCapPrecondition,
    namespace_records_digest,
    semantic_cap_graph_fence_current,
    semantic_cap_precondition_current,
    validate_semantic_cap_marker,
)

if TYPE_CHECKING:
    from memspine.services.storage.sql_base import SqlStorage


class RetentionPart(SqlState):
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
        """Commit an eligible cap manifest, optional audit and record fold atomically."""
        from memspine.services.storage.projector import fold_records

        validate_semantic_cap_marker(precondition, event, completion, audit)
        if self._mode is EventLogMode.EPHEMERAL:
            raise StorageError("semantic cap erasure requires a durable canonical manifest")

        class _StaleCap(Exception):
            pass

        async def same_operation(conn: AsyncConnection) -> SemanticCapAcceptance | None:
            row = (
                await conn.execute(
                    select(memory_events).where(memory_events.c.event_id == event.event_id)
                )
            ).first()
            if row is None:
                return None
            prior = self._row_to_event(row._mapping)
            if (
                prior.kind is not event.kind
                or prior.namespace != event.namespace
                or prior.payload != event.payload
                or prior.fingerprint != event.fingerprint
            ):
                raise StorageError("semantic cap operation ID has a conflicting manifest")
            prior_audit: MemoryEvent | None = None
            if audit is not None:
                audit_row = (
                    await conn.execute(
                        select(memory_events).where(
                            memory_events.c.event_id == audit.event.event_id
                        )
                    )
                ).first()
                if audit_row is None:
                    raise StorageError("semantic cap manifest is missing its audit sidecar")
                prior_audit = self._row_to_event(audit_row._mapping)
                if (
                    prior_audit.kind is not audit.event.kind
                    or prior_audit.namespace != audit.event.namespace
                    or prior_audit.payload != audit.event.payload
                    or prior_audit.fingerprint != audit.event.fingerprint
                ):
                    raise StorageError("semantic cap audit ID has a conflicting event")
            return SemanticCapAcceptance("already_accepted", prior, prior_audit)

        view: _SqlRecordsView | None = None
        try:
            async with self._client.engine.begin() as conn:
                await self._source_then_entity_lock(conn, None)
                await self._guard_event_append(conn)
                # A committed prior marker is a valid receipt even after its
                # target row and intake identity were deleted.
                prior = await same_operation(conn)
                if prior is not None:
                    return prior
                await self._records_writer_lock(conn)
                fence = precondition.graph_fence
                graph_binding = (
                    (
                        await conn.execute(
                            select(provider_projector_bindings).where(
                                provider_projector_bindings.c.projector_name == "graph"
                            )
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                graph_admission = (
                    (await conn.execute(select(_graph_admission))).mappings().one_or_none()
                )
                deployment_id = fence.deployment_id if fence is not None else None
                graph_rows = (
                    (
                        await conn.execute(
                            select(_graph_rebuilds)
                            .where(
                                _graph_rebuilds.c.state.notin_(("cleaned", "target_cleaned")),
                                *(
                                    []
                                    if deployment_id is None
                                    else [_graph_rebuilds.c.deployment_id == deployment_id]
                                ),
                            )
                            .with_for_update()
                        )
                    )
                    .mappings()
                    .all()
                )
                operations = []
                for graph_row in graph_rows:
                    payload = graph_row["payload"]
                    if (
                        not isinstance(payload, dict)
                        or graph_row["operation_id"] != payload.get("operation_id")
                        or graph_row["deployment_id"] != payload.get("deployment_id")
                        or graph_row["revision"] != payload.get("revision")
                        or graph_row["state"] != payload.get("state")
                    ):
                        raise _StaleCap
                    operations.append(payload)
                holders: dict[str, int] = {}
                if fence is not None:
                    for copy in fence.copies:
                        holders[copy.operation_id] = int(
                            await conn.scalar(
                                select(func.count())
                                .select_from(_graph_holders)
                                .where(
                                    _graph_holders.c.deployment_id == fence.deployment_id,
                                    _graph_holders.c.generation_id == copy.generation_id,
                                )
                            )
                            or 0
                        )
                if not semantic_cap_graph_fence_current(
                    fence,
                    graph_binding["route_certificate"] if graph_binding is not None else None,
                    dict(graph_admission) if graph_admission is not None else None,
                    operations,
                    retired_holders=holders,
                ):
                    raise _StaleCap
                cursor = await self._records_register(conn)
                if audit is not None:
                    pruned = await conn.scalar(
                        select(entity_index_state.c.pruned_seq).where(entity_index_state.c.id == 1)
                    )
                    if int(pruned or 0) > 0:
                        raise _StaleCap
                head = await conn.scalar(select(func.max(memory_events.c.seq)))
                rows = (
                    await conn.execute(
                        select(memory_records).where(
                            memory_records.c.namespace == precondition.namespace
                        )
                    )
                ).all()
                current = {
                    str(row._mapping["record_id"]): self._row_to_record(row._mapping)
                    for row in rows
                }
                ids = tuple(
                    sorted(
                        {precondition.target.record_id, *precondition.affected_ids}
                        | {pin.record.record_id for pin in precondition.sources}
                    )
                )
                visible = (
                    await conn.execute(
                        select(record_projection_visibility.c.record_id).where(
                            record_projection_visibility.c.namespace == precondition.namespace,
                            record_projection_visibility.c.record_id.in_(ids),
                            or_(
                                record_projection_visibility.c.erased.is_(True),
                                record_projection_visibility.c.hidden.is_(True),
                            ),
                        )
                    )
                ).first()
                fenced = (
                    await conn.execute(
                        select(record_append_erasure_fence.c.record_id).where(
                            record_append_erasure_fence.c.record_id.in_(ids)
                        )
                    )
                ).first()
                if visible is not None or fenced is not None:
                    raise _StaleCap
                current_lineage_digest: str | None = None
                if precondition.lineage_digest is not None:
                    await lineage_store.lineage_writer_guard_on(conn)
                    try:
                        closure = await lineage_store.lineage_snapshot_on(
                            conn, precondition.lineage_seed_ids, precondition.namespace
                        )
                    except ValueError as exc:
                        raise _StaleCap from exc
                    current_lineage_digest = closure.digest
                if not semantic_cap_precondition_current(
                    precondition,
                    current,
                    event_head_seq=int(head or 0),
                    records_cursor=cursor,
                    config_caps=current_caps,
                    policy_holds=current_policy_holds,
                    policy_decision=current_policy_decision,
                    current_namespace_digest=namespace_records_digest(current),
                    current_lineage_digest=current_lineage_digest,
                ):
                    raise _StaleCap
                await self._record_append_fence_on(conn, event)
                result = await conn.execute(self._event_insert(event))
                pk = result.inserted_primary_key
                if pk is None:
                    raise StorageError("semantic cap manifest insert returned no sequence")
                committed = event.model_copy(update={"seq": int(pk[0])})
                committed_audit: MemoryEvent | None = None
                if audit is not None:
                    result = await conn.execute(self._event_insert(audit.event))
                    audit_pk = result.inserted_primary_key
                    if audit_pk is None:
                        raise StorageError("semantic cap audit insert returned no sequence")
                    committed_audit = audit.event.model_copy(update={"seq": int(audit_pk[0])})
                view = _SqlRecordsView(cast("SqlStorage", self), conn)
                try:
                    await fold_records(
                        view,
                        [committed, committed_audit]
                        if committed_audit is not None
                        else [committed],
                    )
                finally:
                    view.close()
                final_seq = committed_audit.seq if committed_audit is not None else committed.seq
                assert final_seq is not None
                await conn.execute(
                    records_projection_state.update()
                    .where(records_projection_state.c.id == 1)
                    .values(cursor=final_seq)
                )
                await conn.execute(
                    projector_offsets.update()
                    .where(projector_offsets.c.projector_name == "records")
                    .values(last_seq=final_seq, updated_at=_iso(datetime.now(UTC)))
                )
                if completion.intake_record_ids:
                    await conn.execute(
                        message_identity.update()
                        .where(message_identity.c.record_id.in_(completion.intake_record_ids))
                        .values(
                            intent_id=None,
                            write_id=None,
                            record_id=None,
                            data=json.dumps({"erased": True}, sort_keys=True),
                        )
                    )
                for message_id, write_id in completion.unmapped_messages:
                    await conn.execute(
                        message_identity.update()
                        .where(
                            message_identity.c.namespace == precondition.namespace,
                            message_identity.c.message_id == message_id,
                            message_identity.c.write_id == write_id,
                            message_identity.c.record_id.is_(None),
                        )
                        .values(
                            intent_id=None,
                            write_id=None,
                            record_id=None,
                            data=json.dumps({"erased": True}, sort_keys=True),
                        )
                    )
                receipt = SemanticCapAcceptance("accepted", committed, committed_audit)
            if view is not None:
                self._records_committed(view)
            return receipt
        except _StaleCap:
            return SemanticCapAcceptance("stale")
        except Exception:
            # A lost commit response is reconciled against exact operation IDs.
            async with self._client.engine.connect() as conn:
                prior = await same_operation(conn)
            if prior is not None:
                return prior
            raise
