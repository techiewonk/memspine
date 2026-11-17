"""Immutable current-source evidence for atomic pinned intake settlement.

Admission has already accepted the historical witness. Settlement verifies the
pin's *own* current source and never repeats witness admission.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from memspine.store.entity_pin import (
    PinPreconditionError,
    PinProof,
    canonical_entity,
    entity_source_eligible,
    name_fingerprint,
    parse_entity_node,
    record_digest,
    subject_type,
)
from memspine.store.events import EventKind, EventLogMode, MemoryEvent
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.trust.visibility import visible_to


@dataclass(frozen=True, slots=True)
class PinnedSourceLink:
    namespace: str
    kind: str
    key: str
    entity_id: str
    ref: str
    match: str
    seq: int
    data_json: str

    @classmethod
    def from_fields(
        cls,
        *,
        namespace: str,
        kind: str,
        key: str,
        entity_id: str,
        ref: str,
        match: str,
        seq: int,
        data: dict[str, Any],
    ) -> PinnedSourceLink:
        return cls(
            namespace,
            kind,
            key,
            entity_id,
            ref,
            match,
            seq,
            json.dumps(data, sort_keys=True, separators=(",", ":")),
        )

    @property
    def data(self) -> dict[str, Any]:
        value = json.loads(self.data_json)
        if not isinstance(value, dict):
            raise PinPreconditionError("invalid current entity pin link")
        return value


@dataclass(frozen=True, slots=True)
class PinnedSourcePrecondition:
    namespace: str
    record_id: str
    write_event_id: str
    target_entity_id: str
    subject_fp: str
    subject_type: str | None
    mode: EventLogMode
    record_version: int
    current_digest: str
    viewer: str | None
    viewer_required: bool
    proof_kind: Literal["retained", "ephemeral"]
    pin_mode: Literal["new", "existing"]
    accepted_seq: int | None
    accepted_proof: PinProof | None
    reset_epoch: int | None
    namespace_revision: int | None
    certified_cursor: int | None
    subject_link: PinnedSourceLink


def check_pinned_record(
    record: MemoryRecord | None, proof: PinnedSourcePrecondition
) -> MemoryRecord:
    """Pure current-source gate shared by SQL and Mongo native owners."""
    if (
        record is None
        or record.namespace != proof.namespace
        or record.record_id != proof.record_id
        or record.memory_type != "episodic"
        or record.status is not RecordStatus.ACTIVATED
        or record.quarantined
        or not entity_source_eligible(record)
        or record.version != proof.record_version
        or record_digest(record) != proof.current_digest
        or name_fingerprint(canonical_entity(record.entity or "")) != proof.subject_fp
        or subject_type(record) != proof.subject_type
        or not visible_to(record, proof.viewer or "")
        or (proof.viewer_required and proof.viewer is None)
    ):
        raise PinPreconditionError("accepted entity pin source is unavailable")
    parsed = parse_entity_node(proof.target_entity_id)
    if parsed is None or parsed[0] != proof.namespace:
        raise PinPreconditionError("accepted entity pin target is invalid")
    expected_tag = (
        "entity_ref:new" if proof.pin_mode == "new" else f"entity_ref:{proof.target_entity_id}"
    )
    if expected_tag not in record.tags:
        raise PinPreconditionError("accepted entity pin source changed identity")
    return record


def check_pinned_link(link: PinnedSourceLink, proof: PinnedSourcePrecondition) -> None:
    """Require the exact authoritative current subject link, including seq and data."""
    data = link.data
    if (
        link != proof.subject_link
        or link.namespace != proof.namespace
        or link.kind != "link"
        or link.key != proof.record_id
        or link.entity_id != proof.target_entity_id
        or link.ref != proof.subject_fp
        or type(link.seq) is not int
        or link.seq <= 0
        or data.get("basis") != "explicit"
        or data.get("status") != "confirmed"
        or data.get("type") != proof.subject_type
    ):
        raise PinPreconditionError("accepted entity pin link is unavailable")


def check_pinned_links(links: Sequence[PinnedSourceLink], proof: PinnedSourcePrecondition) -> None:
    """Allow secondary links, but only one explicit subject authority."""
    own = [link for link in links if link.ref == proof.subject_fp]
    if len(own) != 1 or any(
        link.ref != proof.subject_fp and link.data.get("basis") == "explicit" for link in links
    ):
        raise PinPreconditionError("accepted entity pin subject link is ambiguous")
    check_pinned_link(own[0], proof)


def check_retained_acceptance(event: MemoryEvent, proof: PinnedSourcePrecondition) -> MemoryRecord:
    """Bind the source-owned canonical accepted event to the prepared pin."""
    if (
        proof.proof_kind != "retained"
        or proof.accepted_proof is None
        or proof.accepted_seq is None
        or event.kind is not EventKind.WRITE
        or event.event_id != proof.write_event_id
        or event.seq != proof.accepted_seq
        or event.namespace != proof.namespace
        or event.payload.get("redacted")
    ):
        raise PinPreconditionError("accepted entity pin event is unavailable")
    accepted = PinProof.from_event(event, accepted=True)
    if accepted != proof.accepted_proof:
        raise PinPreconditionError("accepted entity pin seal changed")
    record = accepted.check_event(event)
    if record.record_id != proof.record_id or accepted.entity_id != proof.target_entity_id:
        raise PinPreconditionError("accepted entity pin source identity changed")
    return record
