"""What a window may read: its source records and the claims that already hold."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from memspine.derive.information.extract.prompt_context import KnownEntity, KnownSource
from memspine.observability.logging import get_logger
from memspine.services.storage.records_port import RecordsStore
from memspine.store.records import MemoryRecord, RecordStatus

_log = get_logger(__name__)


async def _load_source_record(
    storage: RecordsStore, inflate: Any, record_id: str
) -> MemoryRecord | None:
    """Load a grounding source with reversible cold storage encoding removed."""
    record = await storage.get_record(record_id)
    return inflate.inflate(record) if record is not None else None


def _decide_change(eng: Any) -> Any:
    """ADR-103: ask the ``model.decider.change`` model whether the later sentence replaces the
    earlier one. None without a model, below its confidence floor or after a failure: the two
    facts then stay and are flagged. The sentences are never logged."""

    async def decide(earlier: str, later: str) -> tuple[bool, float, str] | None:
        configured = eng._change_decider()
        if configured is None:
            return None
        decider, floor = configured
        try:
            if getattr(decider, "remote", False) and await _withheld(eng, earlier, later):
                return None
            decision = await decider.decide("replaces", earlier, later)
        except Exception as exc:
            _log.warning("write.claim_change.decider_failed", error=type(exc).__name__)
            return None
        if decision.confidence is None or decision.confidence < floor:
            return None
        return decision.label == "replaces", decision.confidence, decision.adapter

    return decide


async def _withheld(eng: Any, *sentences: str) -> bool:
    """``consent.remote_llm_max_tier``: a sentence of a record above it never leaves."""
    texts = await eng._withheld_texts()
    return any(s in text or text in s for text in texts for s in sentences)


def _live_claims(eng: Any) -> Any:
    """RM-22 / RM-54: the live canonical claims of a namespace (active, not quarantined, not
    erased or hidden), the only targets a rules-path correction or cancellation may act on."""
    from memspine.trust.pipeline.erasure_state import visible_id

    async def claims(namespace: str) -> list[MemoryRecord]:
        storage = eng._require_started()
        return [
            r
            for r in await storage.list_records(namespace, "semantic")
            if r.fingerprint.envelope
            and r.status is RecordStatus.ACTIVATED
            and not r.quarantined
            and visible_id(eng, r.record_id)
        ]

    return claims


def _resolver_claims(eng: Any) -> Any:
    """Canonical claims with durable inline intent, including archived history."""
    from memspine.trust.pipeline.erasure_state import visible_id

    async def claims(namespace: str) -> list[MemoryRecord]:
        # Engine.start awaits inline recovery after the storage/projectors are
        # bound but before the public started flag is raised.
        storage = eng._storage
        if storage is None:
            raise RuntimeError("inline resolver recovery requires bound records storage")
        return [
            record
            for record in await storage.list_records(namespace, "semantic")
            if record.status in {RecordStatus.ACTIVATED, RecordStatus.ARCHIVED}
            and not record.quarantined
            and visible_id(eng, record.record_id)
            and isinstance(record.fingerprint.envelope, dict)
            and isinstance(record.fingerprint.envelope.get("extras"), dict)
            and "resolver_projection_inline" in record.fingerprint.envelope["extras"]
        ]

    return claims


def _known_from_store(eng: Any, cap: int) -> KnownSource:
    """KNOWN from the RM-130 entity index (W2-06b; DS-11): canonical names and evidence-cited
    aliases with their provenance and visibility, refreshed incrementally with a bounded
    cursor (DS-12; a capped or partly read set comes back deferred). The P-23 pre-pass (W2-13)
    and the online resolver (W2-09) plug in through the builder's ``prepass`` / ``resolver``
    hooks and are not read here."""
    from memspine.memories.associative.known_entities import KnownEntityCursor

    cursor = KnownEntityCursor(
        lambda: eng._storage,
        # RM-154: the index projector proves completeness (its per-namespace watermark) and
        # tells the cursor of every name removal (forget, erasure, reset).
        projector=lambda: getattr(eng, "_entity_index", None),
        limit=max(cap, 1),
    )

    async def source(ns: str, text: str, known_seq: int | None = None) -> Sequence[KnownEntity]:
        if getattr(eng, "_associative", None) is None:
            return []
        return await cursor(ns, text, known_seq)

    return source
