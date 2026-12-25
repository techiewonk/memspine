"""Apply pinned message intake with the event that settles it."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from memspine.clients.mongodb.driver import DESCENDING
from memspine.exceptions import StorageError
from memspine.services.storage.intake_port import (
    IntakeLedger,
    PinnedIntakeApplied,
    PinnedIntakeSettlement,
)
from memspine.services.storage.mongodb.state import MongoState
from memspine.store.entity_pin import PinPreconditionError, PinProjectionLag
from memspine.store.pin_intake import (
    PinnedSourceLink,
    check_pinned_links,
    check_pinned_record,
    check_retained_acceptance,
)
from memspine.store.records import MemoryRecord

if TYPE_CHECKING:
    from memspine.clients.mongodb.driver import AsyncClientSession
    from memspine.services.storage.mongodb import MongoRecordsStore


class IntakePart(MongoState):
    """Apply pinned message intake with the event that settles it."""

    def intake_ledger(self) -> IntakeLedger:
        """Borrow the current database's durable intake and identity adapter."""
        from memspine.services.storage.intake_mongo import MongoIntakeLedger

        ledger: IntakeLedger | None = self.__dict__.get("_intake_ledger")
        if ledger is None:
            ledger = self.__dict__["_intake_ledger"] = MongoIntakeLedger(
                cast("MongoRecordsStore", self)
            )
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
