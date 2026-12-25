"""Append events, with their guards and outbox items, in one transaction."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from memspine.exceptions import StorageError
from memspine.services.storage.entity_index_tables import (
    EntityIndexRow,
    SqlEntityIndexStore,
    entity_index_namespaces,
    entity_index_table,
)
from memspine.services.storage.graph_admission import current_graph_token
from memspine.services.storage.provider_tables import _graph_admission, _graph_holders
from memspine.services.storage.sql_base.state import SqlState
from memspine.services.storage.sql_base.support import (
    _EVENT_APPEND_LOCK,
    _append_erased_ids,
    _ephemeral_entity_event,
    _ephemeral_record_event,
    _iso,
)
from memspine.services.storage.sqlite.schema import (
    memory_events,
    memory_records,
    provider_projector_bindings,
    record_append_erasure_fence,
    record_append_identity,
    records_projection_state,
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
from memspine.store.events import EventKind, EventLogMode, MemoryEvent
from memspine.store.record_event_ids import affected_record_ids, validate_record_event_shape
from memspine.store.records import MemoryRecord
from memspine.trust.privacy import current_principal

if TYPE_CHECKING:
    from memspine.schemas.durable.common import OwnerScope
    from memspine.services.storage.records_port import OutboxItem


class AppendPart(SqlState):
    """Append events, with their guards and outbox items, in one transaction."""

    async def _guard_event_append(self, conn: AsyncConnection) -> None:
        """Serialize PostgreSQL sequence allocation through transaction completion."""
        await self._graph_source_guard_on(conn)
        if self._is_postgres:
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": _EVENT_APPEND_LOCK},
            )

    async def _source_then_entity_lock(
        self, conn: AsyncConnection, namespace: str | None, *, exclusive: bool = False
    ) -> None:
        """Reserve admission before advisory locks; reserve SQLite's writer first."""
        if self._is_postgres:
            await self._graph_source_guard_on(conn)
        await self._entity_lock(conn, namespace, exclusive=exclusive)
        if not self._is_postgres:
            await self._graph_source_guard_on(conn)

    async def _reserve_sqlite_source_writer(self, conn: AsyncConnection) -> None:
        """Take SQLite's writer reservation once per transaction, before a fence read."""
        if self._is_postgres:
            return
        transaction = conn.get_transaction()
        if conn.info.get("_memspine_source_writer_transaction") is transaction:
            return
        await conn.exec_driver_sql("BEGIN IMMEDIATE")
        conn.info["_memspine_source_writer_transaction"] = transaction

    async def _graph_source_guard_on(
        self, conn: AsyncConnection, *, require_holder: bool = False
    ) -> None:
        """Serialize a source mutation with graph drain/activation in this transaction."""
        from memspine.services.storage.provider_maintenance_sql import SqlMaintenanceStore

        await self._reserve_sqlite_source_writer(conn)
        await SqlMaintenanceStore(self._client.engine).source_guard(conn, None)
        state = (
            (await conn.execute(select(_graph_admission).with_for_update()))
            .mappings()
            .one_or_none()
        )
        if state is None:
            bound_graph = await conn.scalar(
                select(provider_projector_bindings.c.provider).where(
                    provider_projector_bindings.c.projector_name == "graph"
                )
            )
            if bound_graph is not None:
                raise StorageError("bound graph generation has no durable admission row")
            return  # no graph generation has been bound in this records store
        token = current_graph_token()
        if token is None:
            allowed = state["state"] == "open" and not require_holder
        else:
            holder = (
                await conn.execute(
                    select(_graph_holders.c.holder_id).where(
                        _graph_holders.c.holder_id == token.holder_id,
                        _graph_holders.c.owner_nonce == token.owner_nonce,
                        _graph_holders.c.deployment_id == token.deployment_id,
                        _graph_holders.c.generation_id == token.generation_id,
                        _graph_holders.c.epoch == token.epoch,
                        _graph_holders.c.kind == token.kind,
                        _graph_holders.c.operation_id == token.operation_id,
                    )
                )
            ).scalar_one_or_none()
            allowed = (
                holder is not None
                and state["deployment_id"] == token.deployment_id
                and state["generation_id"] == token.generation_id
                and (
                    (
                        token.kind == "mutation"
                        and (
                            (state["state"] == "open" and state["epoch"] == token.epoch)
                            or (state["state"] == "draining" and state["epoch"] == token.epoch + 1)
                        )
                    )
                    or (
                        token.kind == "coordinator"
                        and state["state"] == "draining"
                        and state["epoch"] == token.epoch
                        and state["operation_id"] is not None
                        and state["operation_id"] == token.operation_id
                    )
                )
            )
        if not allowed:
            raise StorageError("graph source mutation is fenced or has a stale holder")
        changed = await conn.execute(
            update(_graph_admission)
            .where(
                _graph_admission.c.deployment_id == state["deployment_id"],
                _graph_admission.c.revision == state["revision"],
            )
            .values(revision=int(state["revision"]) + 1)
        )
        if changed.rowcount != 1:
            raise StorageError("graph source admission changed during mutation")

    async def _record_append_fence_on(
        self, conn: AsyncConnection, event: MemoryEvent, *, trusted_replay: bool = False
    ) -> None:
        try:
            validate_record_event_shape(event)
        except ValueError as exc:
            raise StorageError(str(exc)) from exc
        erased = _append_erased_ids(event)
        snapshot = event.payload.get("record") if event.kind is EventKind.WRITE else None
        if event.kind is EventKind.WRITE:
            if not isinstance(snapshot, Mapping):
                raise StorageError("WRITE requires a canonical record snapshot")
            record_id = snapshot.get("record_id")
            if (
                not isinstance(record_id, str)
                or not record_id
                or snapshot.get("namespace") != event.namespace
            ):
                raise StorageError("WRITE record identity or namespace mismatches its event")
        else:
            record_id = None
        ids = list(dict.fromkeys((*affected_record_ids(event), *erased)))
        if not ids:
            return
        await self._records_writer_lock(conn)
        owned = (
            await conn.execute(
                select(
                    record_append_identity.c.record_id, record_append_identity.c.namespace
                ).where(record_append_identity.c.record_id.in_(ids))
            )
        ).all()
        if any(row.namespace != event.namespace for row in owned):
            raise StorageError("record id belongs to another namespace")
        owners = (
            await conn.execute(
                select(memory_records.c.record_id, memory_records.c.namespace).where(
                    memory_records.c.record_id.in_(ids)
                )
            )
        ).all()
        if any(row.namespace != event.namespace for row in owners):
            raise StorageError("record id belongs to another namespace")
        if record_id is not None and not trusted_replay:
            fenced = await conn.scalar(
                select(record_append_erasure_fence.c.record_id).where(
                    record_append_erasure_fence.c.record_id == record_id
                )
            )
            if fenced is not None:
                raise StorageError("record id is permanently erased")
        identity_ids = [*erased]
        if record_id is not None:
            identity_ids.insert(0, record_id)
        for owned_id in dict.fromkeys(identity_ids):
            stmt = self._insert(record_append_identity).values(
                record_id=owned_id, namespace=event.namespace
            )
            await conn.execute(stmt.on_conflict_do_nothing(index_elements=["record_id"]))
        for erased_id in erased:
            stmt = self._insert(record_append_erasure_fence).values(record_id=erased_id)
            await conn.execute(stmt.on_conflict_do_nothing(index_elements=["record_id"]))

    async def _guard_pin_on(self, conn: AsyncConnection, event: MemoryEvent) -> MemoryEvent:
        """Certify one pin under the existing source/entity/records write transaction."""
        if not needs_pin_proof(event):
            if event.payload.get("entity_pin_precondition") is not None:
                raise PinPreconditionError("invalid entity pin precondition")
            return event
        proof = PinProof.from_event(event, accepted=False)
        if proof is None:
            raise PinPreconditionError("invalid entity pin precondition")
        incoming = proof.check_event(event)
        if self._mode is not EventLogMode.EPHEMERAL:
            head = int(await conn.scalar(select(func.max(memory_events.c.seq))) or 0)
            records_cursor = int(
                await conn.scalar(
                    select(records_projection_state.c.cursor).where(
                        records_projection_state.c.id == 1
                    )
                )
                or 0
            )
            entity_cursor = int(
                await conn.scalar(
                    select(entity_index_namespaces.c.cursor).where(
                        entity_index_namespaces.c.namespace == proof.namespace
                    )
                )
                or 0
            )
            if records_cursor < head or entity_cursor < head:
                raise PinProjectionLag("entity pin needs a current certified projection")
        if proof.viewer_required and proof.viewer is None:
            scoped = (
                await conn.execute(
                    select(memory_records).where(memory_records.c.namespace == proof.namespace)
                )
            ).all()
            if any(multi_party_record(self._row_to_record(row._mapping)) for row in scoped):
                raise PinPreconditionError("no such entity in namespace")

        async def current_record(record_id: str | None) -> MemoryRecord | None:
            if record_id is None:
                return None
            row = (
                await conn.execute(
                    select(memory_records).where(memory_records.c.record_id == record_id)
                )
            ).first()
            return self._row_to_record(row._mapping) if row is not None else None

        previous = await current_record(proof.record_id)
        previous_link = (
            await conn.execute(
                select(entity_index_table).where(
                    entity_index_table.c.namespace == proof.namespace,
                    entity_index_table.c.kind == "link",
                    entity_index_table.c.key == proof.record_id,
                    entity_index_table.c.ref == proof.subject_fp,
                )
            )
        ).first()
        previous_basis = (
            json.loads(previous_link.data).get("basis") if previous_link is not None else None
        )
        entity_row = (
            await conn.execute(
                select(entity_index_table).where(
                    entity_index_table.c.namespace == proof.namespace,
                    entity_index_table.c.kind == "entity",
                    entity_index_table.c.key == proof.entity_id,
                )
            )
        ).first()
        witness = await current_record(proof.witness_id)
        witness_link = (
            (
                await conn.execute(
                    select(entity_index_table).where(
                        entity_index_table.c.namespace == proof.namespace,
                        entity_index_table.c.kind == "link",
                        entity_index_table.c.key == proof.witness_id,
                        entity_index_table.c.entity_id == proof.entity_id,
                    )
                )
            ).first()
            if proof.witness_id is not None
            else None
        )
        if proof.witness_id is not None:
            fenced = await conn.scalar(
                select(record_append_erasure_fence.c.record_id).where(
                    record_append_erasure_fence.c.record_id == proof.witness_id
                )
            )
            if fenced is not None:
                raise PinPreconditionError("no such entity in namespace")
        verify_current_pin(
            proof,
            incoming,
            principal=current_principal(),
            previous=previous,
            previous_entity=previous_link.entity_id if previous_link is not None else None,
            previous_basis=previous_basis,
            target_exists=entity_row is not None,
            target_type=json.loads(entity_row.data).get("type") if entity_row is not None else None,
            witness=witness,
            witness_entity=witness_link.entity_id if witness_link is not None else None,
            witness_link_seq=int(witness_link.seq) if witness_link is not None else None,
        )
        index = cast(SqlEntityIndexStore, self.entity_index_store())

        async def select_rows(
            namespace: str, kind: str, *, key: str | None = None, ref: str | None = None
        ) -> list[EntityIndexRow]:
            return await index.select_on(conn, namespace, kind, key=key, ref=ref)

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
        from memspine.store.registry_evidence import registry_control_marker

        if event.kind is EventKind.REGISTRY_ERASURE_FENCE or registry_control_marker(
            event.kind, event.payload
        ):
            raise StorageError("registry control events require their guarded append door")
        if event.seq is not None:
            raise StorageError("event already has a seq — events pass the write door once")

        if self._mode is EventLogMode.EPHEMERAL:
            if _ephemeral_record_event(event) or _ephemeral_entity_event(event):
                raise StorageError(
                    "record or entity-affecting ephemeral events require append_ephemeral_records"
                )
            async with self._ephemeral_records_lock:
                async with self._client.engine.begin() as conn:
                    await self._source_then_entity_lock(conn, None)
                    await self._guard_event_append(conn)
                    await self._records_writer_lock(conn)
                    seq = await self._ephemeral_next_seq_on(conn)
                self._ephemeral_seq = seq
                return event.model_copy(update={"seq": seq})

        # Both dialects return the generated identity via RETURNING (Postgres
        # natively; SQLite via SQLAlchemy's rowid fetch) in inserted_primary_key.
        async with self._client.engine.begin() as conn:
            await self._source_then_entity_lock(conn, None)
            await self._guard_event_append(conn)
            if needs_pin_proof(event):
                await self._entity_lock(conn, event.namespace)
            await self._record_append_fence_on(conn, event)
            event = await self._guard_pin_on(conn, event)
            result = await conn.execute(self._event_insert(event))
        pk = result.inserted_primary_key
        if pk is None:
            raise StorageError("insert into memory_events returned no primary key")
        return event.model_copy(update={"seq": int(pk[0])})

    async def _append_replayed_event(
        self,
        source: SqlState | MemoryEvent,
        source_seq: int | None = None,
        *,
        event_id: str | None = None,
        namespace: str | None = None,
        kind: EventKind | None = None,
        fingerprint: str | None = None,
        scrub_erased: set[str] | None = None,
    ) -> MemoryEvent:
        """Transfer an actual canonical source row; never accept a supplied historical event.

        A replayed WRITE may predate native pin seals, so only the storage-owned
        source reader can grant this path. Privacy scrubbing remains limited to
        marker payloads and cannot alter a WRITE binding.
        """
        from memspine.store.events import fingerprint_payload
        from memspine.store.registry_evidence import scrub_registry_marker

        if (
            not isinstance(source, SqlState)
            or source is self
            or source_seq is None
            or source_seq <= 0
            or not event_id
            or not namespace
            or kind is None
            or not fingerprint
        ):
            raise StorageError("replay requires a canonical source event")
        fetched = await source.read_events(after_seq=source_seq - 1, limit=1)
        if not fetched or fetched[0].seq != source_seq:
            raise StorageError("canonical replay source sequence is unavailable")
        original = fetched[0]
        if (
            original.event_id != event_id
            or original.namespace != namespace
            or original.kind is not kind
            or original.fingerprint != fingerprint
        ):
            raise StorageError("canonical replay source identity changed")
        if not original.payload.get("redacted") and original.fingerprint != fingerprint_payload(
            original.payload
        ):
            raise StorageError("canonical replay source fingerprint differs")
        if (
            original.kind is EventKind.WRITE
            and not original.payload.get("redacted")
            and needs_pin_proof(original)
            and original.payload.get("entity_pin_precondition") is not None
        ):
            proof = PinProof.from_event(original, accepted=True)
            if proof is None:
                raise StorageError("canonical replay pin seal is missing")
            proof.check_event(original)
        if original.kind is EventKind.WRITE and original.payload.get("redacted"):
            snapshot = original.payload.get("record")
            if not isinstance(snapshot, dict):
                raise StorageError("canonical redacted WRITE is malformed")
            record_id = snapshot.get("record_id")
            if (
                not isinstance(record_id, str)
                or snapshot.get("namespace") != original.namespace
                or snapshot.get("entity") is not None
                or snapshot.get("tags") != []
                or original.payload.get("entity_links", []) != []
            ):
                raise StorageError("canonical redacted WRITE is malformed")
            async with source._client.engine.connect() as source_conn:
                fenced = await source_conn.scalar(
                    select(record_append_erasure_fence.c.record_id).where(
                        record_append_erasure_fence.c.record_id == record_id
                    )
                )
            if fenced is None:
                raise StorageError("canonical redacted WRITE lacks an erasure fence")
            if original.payload.get("entity_pin_precondition") is not None:
                proof = PinProof.from_event(original, accepted=True)
                if proof is None or proof.record_id != record_id or proof.namespace != namespace:
                    raise StorageError("canonical redacted pin seal is malformed")
        payload = dict(original.payload)
        if scrub_erased:
            if original.kind is not EventKind.MARKER:
                raise StorageError("replay marker scrub cannot change a WRITE")
            scrub_registry_marker(payload, scrub_erased)
        event = original.model_copy(update={"seq": None, "payload": payload})
        if self._mode is EventLogMode.EPHEMERAL:
            raise StorageError("replay requires a fresh event and persisted target log")
        async with self._client.engine.begin() as conn:
            await self._source_then_entity_lock(conn, None)
            await self._guard_event_append(conn)
            await self._record_append_fence_on(conn, event, trusted_replay=True)
            if self._is_postgres and event.kind is EventKind.REGISTRY_ERASURE_FENCE:
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                    {"key": "registry:erasure-fence:global"},
                )
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                    {"key": f"registry:{event.namespace}"},
                )
            result = await conn.execute(self._event_insert(event))
        pk = result.inserted_primary_key
        if pk is None:
            raise StorageError("replay insert returned no primary key")
        return event.model_copy(update={"seq": int(pk[0])})

    # ── records port (ADR-081): atomic append-plus-outbox ────────────────────

    async def append_with_outbox(
        self, event: MemoryEvent, items: Sequence[OutboxItem]
    ) -> tuple[MemoryEvent, list[int]]:
        """Append ``event`` and queue ``items`` (``outbox_item`` rows, the table the outbox
        job book reads) in one transaction: a failure on any item rolls the event back.

        Item offsets continue each ``(scope, stage)`` log. On Postgres a transaction-scoped
        advisory lock per ``(scope, stage)`` serialises concurrent appenders (SQLite has one
        writer); a conflicting offset can therefore only fail the whole commit, never
        half-apply it."""
        from memspine.services.storage.outbox_tables import outbox_item

        if event.seq is not None:
            raise StorageError("event already has a seq — events pass the write door once")
        from memspine.store.registry_evidence import registry_control_marker

        if event.kind is EventKind.REGISTRY_ERASURE_FENCE or registry_control_marker(
            event.kind, event.payload
        ):
            raise StorageError("registry control events require their guarded append door")
        if self._mode is EventLogMode.EPHEMERAL:
            raise StorageError("append-plus-outbox needs a persisted event log (not ephemeral)")
        offsets: list[int] = []
        async with self._client.engine.begin() as conn:
            await self._source_then_entity_lock(conn, None)
            await self._guard_event_append(conn)
            if needs_pin_proof(event):
                await self._entity_lock(conn, event.namespace)
            await self._record_append_fence_on(conn, event)
            event = await self._guard_pin_on(conn, event)
            result = await conn.execute(self._event_insert(event))
            pk = result.inserted_primary_key
            if pk is None:
                raise StorageError("insert into memory_events returned no primary key")
            for item in items:
                # Encoded inside the transaction: an unencodable item rolls the event back.
                encoded = json.dumps(dict(item.payload), default=str)
                scope = item.scope
                if self._is_postgres:
                    key = (
                        f"outbox_item:{scope.tenant}:{scope.owner}:{scope.owner_kind}:{item.stage}"
                    )
                    await conn.execute(
                        text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": key}
                    )
                where = (
                    outbox_item.c.tenant == scope.tenant,
                    outbox_item.c.owner == scope.owner,
                    outbox_item.c.owner_kind == scope.owner_kind,
                    outbox_item.c.stage == item.stage,
                )
                top = await conn.scalar(select(func.max(outbox_item.c.item_offset)).where(*where))
                offset = 0 if top is None else int(top) + 1
                await conn.execute(
                    outbox_item.insert().values(
                        tenant=scope.tenant,
                        owner=scope.owner,
                        owner_kind=scope.owner_kind,
                        stage=item.stage,
                        item_offset=offset,
                        payload=encoded,
                        created_at=_iso(item.at or event.ts),
                    )
                )
                offsets.append(offset)
        return event.model_copy(update={"seq": int(pk[0])}), offsets

    async def outbox_items(
        self, scope: OwnerScope, stage: str, after: int = -1
    ) -> list[tuple[int, dict[str, Any]]]:
        """Queued items of ``(scope, stage)`` after offset ``after`` (ascending)."""
        from memspine.services.storage.outbox_tables import outbox_item

        stmt = (
            select(outbox_item.c.item_offset, outbox_item.c.payload)
            .where(
                outbox_item.c.tenant == scope.tenant,
                outbox_item.c.owner == scope.owner,
                outbox_item.c.owner_kind == scope.owner_kind,
                outbox_item.c.stage == stage,
                outbox_item.c.item_offset > after,
            )
            .order_by(outbox_item.c.item_offset)
        )
        async with self._client.engine.connect() as conn:
            rows = (await conn.execute(stmt)).all()
        return [(int(row[0]), dict(json.loads(row[1]))) for row in rows]
