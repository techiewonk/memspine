"""ADR-106: a fact corrected by hand keeps its typed form, so a later change still finds it."""

from __future__ import annotations

from memspine.schemas.durable import SemanticEnvelope
from memspine.schemas.durable.assessment import Support
from memspine.schemas.durable.evidence import Evidence, Span, TurnRef
from memspine.schemas.durable.identity import occurrence_id, write_id
from memspine.schemas.durable.semantic import ClaimProducer, Mention
from memspine.schemas.durable.temporal import TimeAxes
from memspine.store.records import MemoryRecord
from memspine.store.source_binding import source_binding

__all__ = ["corrected_claim"]

_OBJECT_TAG = "dst:"


def _new_value(claim: SemanticEnvelope, before: str, after: str) -> str | None:
    """The value ``after`` states in the words of ``before`` ("ana resides_in " + value)."""
    old = claim.object.surface if claim.object is not None else ""
    if not old or not before.casefold().endswith(old.casefold()):
        return None
    frame = before[: len(before) - len(old)]
    if not frame.strip() or not after.casefold().startswith(frame.casefold()):
        return None
    return after[len(frame) :].strip() or None


def corrected_claim(existing: MemoryRecord, incoming: MemoryRecord) -> MemoryRecord:
    """``incoming`` with the claim of ``existing`` restated for the corrected value.

    The correction is its own evidence: it cites the new record, never the message it corrects,
    so erasing that message does not keep or remove the correction by accident. Free text that
    does not follow the wording of the fact stays untyped, as before."""
    raw = existing.fingerprint.envelope
    if raw is None:
        return incoming
    claim = SemanticEnvelope.model_validate(raw)
    if claim.registry is None or claim.registry.object_kind != "entity":
        return incoming
    value = _new_value(claim, existing.content, incoming.content)
    if value is None:
        return incoming
    rid, at = incoming.record_id, incoming.recorded_at
    key = claim.assertion_key.model_copy(update={"dst": value.casefold()})
    family = incoming.source.role
    corrected = SemanticEnvelope(
        write_id=write_id(claim.scope, rid, at, incoming.content),
        assertion_key=key,
        occurrence_id=occurrence_id(rid, [rid], key),
        scope=claim.scope,
        provenance=claim.provenance.model_copy(
            update={"source_id": rid, "source_version": incoming.version, "session_id": None}
        ),
        text=incoming.content,
        kind=claim.kind,
        subject=claim.subject,
        object=Mention(surface=value, mention_id=f"m_{rid}"),
        attribute=claim.attribute,
        speaker=claim.speaker,
        time=TimeAxes(source_time=at, recorded_at=at),
        known_at=at,
        source_binding_hash=source_binding(incoming).binding_hash,
        evidence=[
            Evidence(
                role="support",
                turn=TurnRef(source_id=rid, source_version=incoming.version, seg_index=0),
                span=Span(start=0, end=len(incoming.content), quote=incoming.content),
                source_family=family,
            )
        ],
        assessment=claim.assessment.model_copy(
            update={
                "source_trust": incoming.trust,
                "support": Support(independent=1, families=[family]),
                "time_precision": "unknown",
            }
        ),
        registry=claim.registry,
        statement_kind=claim.statement_kind,
        producer=ClaimProducer(kind="record", revision=f"record:{incoming.version}"),
        src_class="user_stated",
    )
    tags = [f"{_OBJECT_TAG}{value}" if t.startswith(_OBJECT_TAG) else t for t in incoming.tags]
    fingerprint = incoming.fingerprint.model_copy(
        update={"envelope": corrected.model_dump(mode="json")}
    )
    return incoming.model_copy(update={"tags": tags, "fingerprint": fingerprint})
