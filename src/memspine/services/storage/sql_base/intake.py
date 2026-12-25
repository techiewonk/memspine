"""Apply pinned message intake with the event that settles it."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from sqlalchemy import func, or_, select

from memspine.services.storage.entity_index_tables import (
    SqlEntityIndexStore,
    entity_index_namespaces,
    entity_index_state,
)
from memspine.services.storage.intake_port import PinnedIntakeApplied, PinnedIntakeSettlement
from memspine.services.storage.sql_base.state import SqlState
from memspine.services.storage.sqlite.schema import (
    memory_events,
    memory_records,
    record_append_erasure_fence,
    record_append_identity,
    record_projection_visibility,
    records_projection_state,
)
from memspine.store.entity_pin import PinPreconditionError, PinProjectionLag
from memspine.store.events import EventLogMode
from memspine.store.pin_intake import (
    PinnedSourceLink,
    check_pinned_links,
    check_pinned_record,
    check_retained_acceptance,
)
from memspine.store.records import MemoryRecord

if TYPE_CHECKING:
    from memspine.services.storage.intake_port import IntakeLedger


class IntakePart(SqlState):
    """Apply pinned message intake with the event that settles it."""

    def intake_ledger(self) -> IntakeLedger:
        """RM-137: the intake ledger, message identity index and derivation discovery
        (:class:`~memspine.services.storage.intake_port.IntakeLedger`) of this database."""
        from memspine.services.storage.intake_sql import SqlIntakeLedger

        ledger: IntakeLedger | None = self.__dict__.get("_intake_ledger")
        if ledger is None:
            ledger = self.__dict__["_intake_ledger"] = SqlIntakeLedger(
                self._client.engine, pinned_settlement=self._apply_pinned_intake
            )
        return ledger

    async def _apply_pinned_intake(self, settlement: PinnedIntakeSettlement) -> PinnedIntakeApplied:
        """Validate own-source predicates and settle intake on one guarded connection."""
        from memspine.services.storage.intake_sql import SqlIntakeLedger

        namespaces = sorted({proof.namespace for _, proof in settlement.sources})
        verified: dict[str, MemoryRecord] = {}
        async with self._client.engine.begin() as conn:
            for namespace in namespaces:
                await self._source_then_entity_lock(conn, namespace)
            await self._guard_event_append(conn)
            await self._records_writer_lock(conn)
            head = int(await conn.scalar(select(func.max(memory_events.c.seq))) or 0)
            records_cursor = int(
                await conn.scalar(
                    select(records_projection_state.c.cursor).where(
                        records_projection_state.c.id == 1
                    )
                )
                or 0
            )
            index = cast(SqlEntityIndexStore, self.entity_index_store())
            for wid, proof in settlement.sources:
                if proof.mode is not self._mode:
                    raise PinPreconditionError("pinned source event mode changed")
                state_epoch = int(
                    await conn.scalar(
                        select(entity_index_state.c.epoch).where(entity_index_state.c.id == 1)
                    )
                    or 0
                )
                ns_row = (
                    await conn.execute(
                        select(
                            entity_index_namespaces.c.cursor,
                            entity_index_namespaces.c.revision,
                        ).where(entity_index_namespaces.c.namespace == proof.namespace)
                    )
                ).first()
                entity_cursor = int(ns_row.cursor) if ns_row is not None else 0
                revision = int(ns_row.revision) if ns_row is not None else 0
                if (
                    state_epoch != proof.reset_epoch
                    or revision != proof.namespace_revision
                    or entity_cursor < int(proof.certified_cursor or 0)
                    or records_cursor < int(proof.certified_cursor or 0)
                ):
                    raise PinProjectionLag("pinned source projection changed before settlement")
                accepted_source: MemoryRecord | None = None
                if self._mode is not EventLogMode.EPHEMERAL:
                    if records_cursor < head or entity_cursor < head:
                        raise PinProjectionLag(
                            "pinned source projection is behind committed events"
                        )
                    event_row = (
                        await conn.execute(
                            select(memory_events)
                            .where(memory_events.c.event_id == proof.write_event_id)
                            .with_for_update()
                        )
                    ).first()
                    if event_row is None:
                        raise PinPreconditionError("accepted pinned source event is unavailable")
                    accepted_source = check_retained_acceptance(
                        self._row_to_event(event_row._mapping), proof
                    )
                else:
                    if proof.proof_kind != "ephemeral" or proof.accepted_proof is not None:
                        raise PinPreconditionError("ephemeral pinned source proof is invalid")
                row = (
                    await conn.execute(
                        select(memory_records)
                        .where(memory_records.c.record_id == proof.record_id)
                        .with_for_update()
                    )
                ).first()
                record = self._row_to_record(row._mapping) if row is not None else None
                fenced = await conn.scalar(
                    select(record_append_erasure_fence.c.record_id).where(
                        record_append_erasure_fence.c.record_id == proof.record_id
                    )
                )
                hidden = (
                    await conn.execute(
                        select(record_projection_visibility.c.record_id).where(
                            record_projection_visibility.c.namespace == proof.namespace,
                            record_projection_visibility.c.record_id == proof.record_id,
                            or_(
                                record_projection_visibility.c.erased.is_(True),
                                record_projection_visibility.c.hidden.is_(True),
                            ),
                        )
                    )
                ).first()
                if fenced is not None or hidden is not None:
                    raise PinPreconditionError("accepted pinned source is hidden or erased")
                record = check_pinned_record(record, proof)
                if accepted_source is not None and record.model_dump(
                    mode="json", exclude={"fingerprint"}
                ) != accepted_source.model_dump(mode="json", exclude={"fingerprint"}):
                    raise PinPreconditionError("accepted pinned source has changed")
                owner = await conn.scalar(
                    select(record_append_identity.c.namespace).where(
                        record_append_identity.c.record_id == proof.record_id
                    )
                )
                if owner != proof.namespace:
                    raise PinPreconditionError("accepted pinned source identity is unavailable")
                links = await index.select_on(conn, proof.namespace, "link", key=proof.record_id)
                check_pinned_links(
                    tuple(
                        PinnedSourceLink.from_fields(
                            namespace=link.namespace,
                            kind=link.kind,
                            key=link.key,
                            entity_id=link.entity_id,
                            ref=link.ref,
                            match=link.match,
                            seq=link.seq,
                            data=link.data,
                        )
                        for link in links
                    ),
                    proof,
                )
                verified[wid] = record
            ledger = cast(SqlIntakeLedger, self.intake_ledger())
            return await ledger.apply_pinned_intent_on(conn, settlement, verified)
