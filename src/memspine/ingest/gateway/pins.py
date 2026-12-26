"""Settling writes whose subject is pinned to one entity."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from memspine.ingest import intake_store as store
from memspine.ingest.discovery import discover_committed_derivations
from memspine.ingest.gateway.helpers import _progress
from memspine.ingest.gateway.state import GatewayState
from memspine.ingest.gateway.types import _WRITE_RESULTS, _LandedPinOutcome
from memspine.observability import tap
from memspine.observability.logging import get_logger
from memspine.schemas.durable.ingestion import RequiredDerivation
from memspine.schemas.public.receipt import Readiness, Receipt
from memspine.services.storage.entity_index_tables import entity_index_store_of
from memspine.services.storage.intake_port import IntakeLedger, PinnedIntakeApplied
from memspine.services.storage.records_port import RecordsStore
from memspine.store.entity_pin import (
    PinPreconditionError,
    PinProjectionLag,
    PinProof,
    PinWitness,
    canonical_entity,
    entity_source_eligible,
    multi_party_record,
    name_fingerprint,
    parse_entity_node,
    record_digest,
    subject_type,
)
from memspine.store.events import EventKind, EventLogMode
from memspine.store.pin_intake import PinnedSourceLink, PinnedSourcePrecondition
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.store.replay import catch_up
from memspine.trust.visibility import visible_to

_log = get_logger(__name__)


class PinSettlement(GatewayState):
    """Settles a write whose subject the caller pinned to one entity."""

    async def _finalize_pin(
        self,
        db: IntakeLedger,
        intent_id: str,
        payload: dict[str, Any],
        outcome: _LandedPinOutcome,
        *,
        resume: bool,
    ) -> tuple[Receipt, dict[str, str]]:
        """Settle one accepted pin with its current source in the native owner."""
        if (
            len(payload["fresh"]) != 1
            or outcome.subject_link is None
            or outcome.entity_revision is None
        ):
            raise PinProjectionLag("accepted entity pin has no complete current certificate")
        wid = payload["fresh"][0]["wid"]
        record = outcome.record
        link = outcome.subject_link
        mode = self.eng._config().event_log.mode
        retained = mode is not EventLogMode.EPHEMERAL
        if retained and (
            outcome.accepted_proof is None
            or outcome.accepted_seq is None
            or outcome.write_event_id is None
        ):
            raise PinProjectionLag("accepted entity pin has no retained seal")
        target = (
            payload["args"].get("_pin_new_id")
            or PinWitness.from_payload(payload["args"]["_pin_witness"]).entity_id
        )
        source = PinnedSourcePrecondition(
            namespace=payload["namespace"],
            record_id=record.record_id,
            write_event_id=outcome.write_event_id or f"evt-{wid}",
            target_entity_id=target,
            subject_fp=name_fingerprint(canonical_entity(record.entity or "")),
            subject_type=subject_type(record),
            mode=mode,
            record_version=record.version,
            current_digest=record_digest(record),
            viewer=outcome.viewer,
            viewer_required=multi_party_record(record),
            proof_kind="retained" if retained else "ephemeral",
            pin_mode="new" if payload["args"].get("_pin_new_id") is not None else "existing",
            accepted_seq=outcome.accepted_seq,
            accepted_proof=outcome.accepted_proof,
            reset_epoch=outcome.entity_revision[0],
            namespace_revision=outcome.entity_revision[1],
            certified_cursor=outcome.accepted_seq if retained else link.seq,
            subject_link=PinnedSourceLink.from_fields(
                namespace=link.namespace,
                kind=link.kind,
                key=link.key,
                entity_id=link.entity_id,
                ref=link.ref,
                match=link.match,
                seq=link.seq,
                data=link.data,
            ),
        )
        skey = payload["skey"]
        row = (await store.intents_by_id(db, [intent_id]))[intent_id]
        known = await store.record_ids(db, skey, [w for w in payload["order"] if w != wid])
        real = {**known, wid: record.record_id}
        receipt = Receipt.model_validate_json(row["receipt"])
        readiness = _progress(
            intent_id, Readiness.model_validate_json(row["readiness"]), {"raw_search": "ready"}
        )
        manifest = RequiredDerivation.model_validate_json(row["required_derivation"])
        receipt = receipt.model_copy(
            update={
                "record_ids": [real[w] for w in payload["order"] if w in real],
                "readiness": readiness,
            }
        )
        manifest = manifest.model_copy(
            update={
                "source_record_ids": tuple(real[w] for w in manifest.source_write_ids if w in real)
            }
        )
        self._boundary("pre_mark")
        async with self.eng._write_locks.setdefault(payload["namespace"], asyncio.Lock()):
            applied = await store.applied_pinned_intent(
                db,
                intent_id=intent_id,
                skey=skey,
                source_id=payload["source_id"],
                real_ids={wid: record.record_id},
                sources={wid: source},
                receipt=receipt,
                readiness=readiness,
                required_derivation=manifest,
            )
            current = dict(applied.records).get(wid)
            if current is None or current.record_id != record.record_id:
                raise PinPreconditionError("pinned settlement returned a different source")
            self._publish_pin_result(wid, _LandedPinOutcome(current))
            self.last_receipt = applied.receipt
        await self._after_pin_applied(db, intent_id, skey, resume, applied)
        return applied.receipt, {wid: current.record_id}

    async def _after_pin_applied(
        self,
        db: IntakeLedger,
        intent_id: str,
        skey: str,
        resume: bool,
        applied: PinnedIntakeApplied,
    ) -> None:
        """Run retryable discovery only after the native commit and lifecycle lock."""
        pipeline = getattr(self.eng, "_windows", None)
        if pipeline is not None and getattr(pipeline, "_outbox", None) is not None:
            try:
                await discover_committed_derivations(
                    db,
                    scope_key=skey,
                    stage="window.discovery",
                    discovered_at=datetime.now(UTC),
                    intent_ids=(intent_id,),
                )
            except Exception as exc:
                _log.warning(
                    "memory.write",
                    step="intake.discovery_deferred",
                    intent_id=intent_id,
                    error=type(exc).__name__,
                )
        tap.event(
            "write.intake.applied",
            intent_id=intent_id,
            records=len(applied.records),
            resumed=resume,
            raw_search=applied.receipt.readiness.raw_search,
        )
        self._boundary("post_mark")

    @staticmethod
    def _publish_pin_result(wid: str, outcome: _LandedPinOutcome) -> None:
        results = _WRITE_RESULTS.get()
        if results is not None:
            results[wid] = (outcome.record, outcome.action)

    async def _landed_pin_outcome(self, payload: dict[str, Any]) -> _LandedPinOutcome | None:
        """Verify one fixed direct-write pin against its accepted intent and current source."""
        if payload["adapter"] != "write" or len(payload["fresh"]) != 1:
            return None
        args = payload["args"]
        namespace = payload["namespace"]
        record_id = args["record_id"]
        witness_raw = args.get("_pin_witness")
        new_id = args.get("_pin_new_id")
        if (witness_raw is None) == (new_id is None):
            return None
        witness = PinWitness.from_payload(witness_raw) if witness_raw is not None else None
        target = witness.entity_id if witness is not None else new_id
        storage = self.eng._require_started()
        if self.eng._config().event_log.mode is EventLogMode.EPHEMERAL:
            return await self._ephemeral_pin_outcome(storage, payload, target)
        revision_before = await storage.entity_index_revision(namespace)
        current_before = await storage.get_record(record_id)

        # Capture the source-owned canonical WRITE, never a request clone or a
        # projection row alone. A rolling-pruned seal cannot prove acceptance.
        after = 0
        source: MemoryRecord | None = None
        accepted_viewer: str | None = None
        accepted_event_id: str | None = None
        accepted_seq: int | None = None
        accepted_proof: PinProof | None = None
        fixed_head: int | None = None
        while True:
            events, head = await storage.read_scoped_events(
                namespace, (EventKind.WRITE,), after_seq=after, limit=256
            )
            if fixed_head is None:
                fixed_head = head
            for event in events:
                if int(event.seq or 0) > fixed_head:
                    break
                raw = event.payload.get("record")
                if not isinstance(raw, dict) or raw.get("record_id") != record_id:
                    continue
                if event.payload.get("redacted"):
                    raise PinPreconditionError("accepted entity pin source was redacted")
                proof = PinProof.from_event(event, accepted=True)
                if proof is None:
                    raise PinPreconditionError("accepted entity pin seal is missing")
                candidate = proof.check_event(event)
                if (
                    proof.mode != ("existing" if witness is not None else "new")
                    or proof.entity_id != target
                    or proof.namespace != namespace
                    or proof.record_id != record_id
                    or proof.subject_fp
                    != name_fingerprint(canonical_entity(args.get("entity") or ""))
                    or candidate.memory_type != "episodic"
                    or candidate.content != args["content"]
                    or candidate.entity != args.get("entity")
                    or candidate.attribute != args.get("attribute")
                    or candidate.group_id != args.get("group_id")
                    or candidate.pii_tier.value != args["pii_tier"]
                    or any(tag not in candidate.tags for tag in args.get("tags") or ())
                    or (
                        witness is not None
                        and (
                            proof.witness_id != witness.record_id
                            or proof.witness_version != witness.version
                            or proof.witness_digest != witness.digest
                            or proof.witness_link_seq != witness.link_seq
                        )
                    )
                ):
                    raise PinPreconditionError("accepted entity pin differs from intent")
                if source is not None:
                    raise PinPreconditionError("duplicate accepted entity pin source")
                source = candidate
                accepted_viewer = proof.viewer
                accepted_event_id = event.event_id
                accepted_seq = event.seq
                accepted_proof = proof
            if not events or int(events[-1].seq or 0) >= fixed_head:
                break
            after = int(events[-1].seq or after)
        if source is None:
            if current_before is not None:
                raise PinPreconditionError("entity pin source has no retained seal")
            if self.eng._config().event_log.mode is EventLogMode.ROLLING:
                await storage.assert_full_event_history()
            return None
        if current_before is None:
            await catch_up(storage, list(self.eng._projectors))
            current_before = await storage.get_record(record_id)
            revision_before = await storage.entity_index_revision(namespace)
        outcome = await self._current_pin_outcome(
            storage, namespace, record_id, source, current_before, revision_before, accepted_viewer
        )
        if accepted_proof is None:
            raise PinPreconditionError("accepted entity pin seal is unavailable")
        links = await entity_index_store_of(storage).select(namespace, "link", key=record_id)
        revision_after = await storage.entity_index_revision(namespace)
        subject_links = [link for link in links if link.ref == accepted_proof.subject_fp]
        if (
            len(subject_links) != 1
            or any(
                link.ref != accepted_proof.subject_fp and link.data.get("basis") == "explicit"
                for link in links
            )
            or revision_after != revision_before
        ):
            raise PinProjectionLag("accepted entity pin link changed during recovery")
        link = subject_links[0]
        if (
            link.entity_id != target
            or accepted_proof is None
            or link.ref != accepted_proof.subject_fp
            or link.data.get("basis") != "explicit"
            or link.data.get("status") != "confirmed"
            or link.data.get("type") != subject_type(outcome.record)
        ):
            raise PinPreconditionError("accepted entity pin subject link is unavailable")
        return _LandedPinOutcome(
            outcome.record,
            subject_link=link,
            entity_revision=revision_before,
            write_event_id=accepted_event_id,
            accepted_seq=accepted_seq,
            accepted_proof=accepted_proof,
            viewer=accepted_viewer,
        )

    async def _current_pin_outcome(
        self,
        storage: RecordsStore,
        namespace: str,
        record_id: str,
        source: MemoryRecord,
        current: MemoryRecord | None,
        revision_before: tuple[int, int],
        viewer: str | None,
    ) -> _LandedPinOutcome:
        if (
            current is None
            or current.record_id != record_id
            or current.namespace != namespace
            or current.memory_type != "episodic"
            or current.status is not RecordStatus.ACTIVATED
            or current.quarantined
            or not entity_source_eligible(current)
            or current.model_dump(mode="json", exclude={"fingerprint"})
            != source.model_dump(mode="json", exclude={"fingerprint"})
            or subject_type(current) != subject_type(source)
            or not visible_to(current, viewer or "")
            or record_id in await storage.hidden_or_erased_record_ids(namespace, [record_id])
        ):
            raise PinPreconditionError("accepted entity pin source is no longer eligible")
        current_after = await storage.get_record(record_id)
        revision_after = await storage.entity_index_revision(namespace)
        if current_after != current or revision_after != revision_before:
            raise PinProjectionLag("accepted entity pin source changed during recovery")
        return _LandedPinOutcome(current)

    async def _ephemeral_pin_outcome(
        self,
        storage: RecordsStore,
        payload: dict[str, Any],
        target: str,
    ) -> _LandedPinOutcome | None:
        """Certify the current atomic records/link fold without inventing an event seal."""
        args = payload["args"]
        namespace = payload["namespace"]
        record_id = args["record_id"]
        subject_fp = name_fingerprint(canonical_entity(args.get("entity") or ""))
        witness_raw = args.get("_pin_witness")
        expected_tag = f"entity_ref:{target}" if witness_raw is not None else "entity_ref:new"
        projector = self.eng._entity_index
        if projector is None:
            raise PinProjectionLag("ephemeral entity index certificate unavailable")
        parsed_target = parse_entity_node(target) if isinstance(target, str) else None
        if parsed_target is None or parsed_target[0] != namespace:
            raise PinProjectionLag("ephemeral entity pin target is invalid")
        expected_source = args.get("source")
        for _attempt in range(2):
            revision_before = await storage.entity_index_revision(namespace)
            current = await storage.get_record(record_id)
            links = await entity_index_store_of(storage).select(namespace, "link", key=record_id)
            subject_links = [link for link in links if link.ref == subject_fp]
            hidden_before = record_id in await storage.hidden_or_erased_record_ids(
                namespace, [record_id]
            )
            if current is None and not links and not hidden_before:
                return None
            if (
                current is None
                or current.record_id != record_id
                or current.namespace != namespace
                or current.memory_type != "episodic"
                or current.status is not RecordStatus.ACTIVATED
                or current.quarantined
                or not entity_source_eligible(current)
                or hidden_before
                or current.content != args["content"]
                or current.entity != args.get("entity")
                or current.attribute != args.get("attribute")
                or current.group_id != args.get("group_id")
                or current.pii_tier.value != args["pii_tier"]
                or any(tag not in current.tags for tag in args.get("tags") or ())
                or current.source.role
                != (expected_source["role"] if expected_source is not None else args["actor"])
                or (
                    expected_source is not None
                    and current.source.model_dump(mode="json") != expected_source
                )
                or expected_tag not in current.tags
                or not visible_to(current, current.source.principal or "")
                or len(subject_links) != 1
                or any(
                    link.ref != subject_fp and link.data.get("basis") == "explicit"
                    for link in links
                )
            ):
                raise PinProjectionLag("ephemeral entity pin current source is unverified")
            link = subject_links[0]
            if (
                link.ref != subject_fp
                or link.entity_id != target
                or link.data.get("basis") != "explicit"
                or link.data.get("status") != "confirmed"
                or link.data.get("type") != subject_type(current)
                or type(link.seq) is not int
                or link.seq <= 0
            ):
                raise PinProjectionLag("ephemeral entity pin subject link is unverified")
            digest = record_digest(current)
            receipt = await projector.advance_to(namespace, link.seq)
            if (
                not receipt.complete
                or receipt.namespace_cursor < link.seq
                or (receipt.epoch, receipt.namespace_mutation_revision) != revision_before
            ):
                continue
            current_after = await storage.get_record(record_id)
            links_after = await entity_index_store_of(storage).select(
                namespace, "link", key=record_id
            )
            hidden_after = record_id in await storage.hidden_or_erased_record_ids(
                namespace, [record_id]
            )
            revision_after = await storage.entity_index_revision(namespace)
            if (
                current_after is not None
                and record_digest(current_after) == digest
                and current_after.version == current.version
                and links_after == links
                and not hidden_after
                and revision_after == revision_before
            ):
                # Native append_ephemeral_records folded record and link in one
                # transaction; its certified link seq covers that current pair.
                return _LandedPinOutcome(
                    current_after,
                    subject_link=link,
                    entity_revision=revision_before,
                    viewer=current_after.source.principal,
                )
        raise PinProjectionLag("ephemeral entity pin changed during recovery")
