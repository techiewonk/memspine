"""Strict internal precondition for an ADR-089 subject pin WRITE.

The witness authorizes acceptance only. Once accepted, the incoming record is
independent support for the same opaque graph identity.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal

from memspine.config.constants import CUE_TAG
from memspine.exceptions import ConflictError, StorageError
from memspine.store.entity_resolution import MatchDecision, types_compatible
from memspine.store.events import EventKind, MemoryEvent, canonical_payload, fingerprint_payload
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.store.visibility_policy import VISIBILITY_PREFIX
from memspine.trust.visibility import participants_of, visible_to

PIN_PROOF_KEY = "entity_pin_precondition"
ENTITY_REF_TAG = "entity_ref:"
_SPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class PinWitness:
    record_id: str
    entity_id: str
    version: int
    digest: str
    link_seq: int

    def to_payload(self) -> dict[str, Any]:
        return dict(self.__dict__)

    @classmethod
    def from_payload(cls, raw: object) -> PinWitness:
        if not isinstance(raw, dict) or set(raw) != set(cls.__dataclass_fields__):
            raise PinPreconditionError("invalid entity pin precondition")
        if (
            not isinstance(raw["record_id"], str)
            or not isinstance(raw["entity_id"], str)
            or type(raw["version"]) is not int
            or not isinstance(raw["digest"], str)
            or type(raw["link_seq"]) is not int
        ):
            raise PinPreconditionError("invalid entity pin precondition")
        return cls(**raw)


PIN_INTENT_WITNESS: ContextVar[PinWitness | None] = ContextVar(
    "memspine_pin_intent_witness", default=None
)
PIN_INTENT_NEW_ID: ContextVar[str | None] = ContextVar("memspine_pin_intent_new_id", default=None)


def canonical_entity(name: str) -> str:
    return _SPACE.sub(" ", unicodedata.normalize("NFKC", name).casefold()).strip()


def name_fingerprint(canonical: str) -> str:
    return fingerprint_payload({"entity_name": canonical})


def entity_source_eligible(record: MemoryRecord) -> bool:
    """Policy-independent source gate shared by ordinary and native entity writes."""
    return record.trust > 0 and record.memory_type != "shared" and CUE_TAG not in record.tags


def parse_entity_node(node_id: str) -> tuple[str, str] | None:
    if not node_id.startswith("ent:"):
        return None
    namespace, sep, local = node_id[4:].partition(":")
    return (namespace, local) if sep and namespace and local and ":" not in local else None


def _entity_type(raw: object) -> str | None:
    value = canonical_entity(str(raw)) if raw is not None else ""
    return None if value in ("", "unknown", "none") else value


def entity_role_fillers(record: MemoryRecord) -> list[tuple[str, str, str | None]]:
    """Valid entity role sources in the canonical claim, in binding order."""
    envelope = record.fingerprint.envelope
    bindings = envelope.get("role_bindings") if isinstance(envelope, Mapping) else None
    if not isinstance(bindings, list):
        return []
    out: list[tuple[str, str, str | None]] = []
    for item in bindings:
        if not isinstance(item, Mapping) or item.get("value_kind") != "entity":
            continue
        role, value = item.get("role_name"), item.get("value")
        if isinstance(role, str) and role.strip() and isinstance(value, str) and value.strip():
            out.append((role, value, _entity_type(item.get("entity_type"))))
    return out


def subject_type(record: MemoryRecord) -> str | None:
    """The subject branch of ``entities.record_name_types`` without a layer import."""
    subject = canonical_entity(record.entity or "")
    tagged = next(
        (
            _entity_type(tag[len("entity_type:") :])
            for tag in record.tags
            if tag.startswith("entity_type:")
        ),
        None,
    )
    envelope = record.fingerprint.envelope
    registry = envelope.get("registry") if isinstance(envelope, Mapping) else None
    if isinstance(registry, Mapping):
        tagged = _entity_type(registry.get("subject_type"))
    if tagged is not None:
        return tagged
    for _, value, entity_type in entity_role_fillers(record):
        if canonical_entity(value) == subject and entity_type is not None:
            return entity_type
    if not isinstance(registry, Mapping):
        for mention in record.fingerprint.entity_mentions:
            if canonical_entity(mention.text) == subject:
                return _entity_type(mention.label)
    return None


def record_link_types(record: MemoryRecord, names: list[str]) -> dict[str, str | None]:
    """Types declared by the stored subject, destination and entity role sources."""
    subject = canonical_entity(record.entity or "")
    dsts = {canonical_entity(tag[4:]) for tag in record.tags if tag.startswith("dst:")}
    tagged_subject = next(
        (_entity_type(tag[12:]) for tag in record.tags if tag.startswith("entity_type:")),
        None,
    )
    tagged_dst = next(
        (_entity_type(tag[9:]) for tag in record.tags if tag.startswith("dst_type:")),
        None,
    )
    envelope = record.fingerprint.envelope
    raw_registry = envelope.get("registry") if isinstance(envelope, Mapping) else None
    registry = raw_registry if isinstance(raw_registry, Mapping) else None
    if registry is not None:
        tagged_subject = _entity_type(registry.get("subject_type"))
        tagged_dst = (
            _entity_type(registry.get("object_entity_type"))
            if registry.get("object_kind") == "entity"
            else None
        )
    labels: dict[str, str | None] = {}
    for _, value, entity_type in entity_role_fillers(record):
        if entity_type is not None:
            labels.setdefault(canonical_entity(value), entity_type)
    if registry is None:
        for mention in record.fingerprint.entity_mentions:
            labels.setdefault(canonical_entity(mention.text), _entity_type(mention.label))
    out: dict[str, str | None] = {}
    for name in names:
        if name == subject and tagged_subject is not None:
            out[name] = tagged_subject
        elif name in dsts and registry is not None and registry.get("object_kind") != "entity":
            out[name] = None
        elif name in dsts and tagged_dst is not None:
            out[name] = tagged_dst
        else:
            out[name] = labels.get(name)
    return out


def link_source_types(record: MemoryRecord) -> dict[str, tuple[str, str | None]]:
    """The record's possible subject/secondary link names and effective types."""
    raw_names = [record.entity or ""]
    raw_names.extend(tag[4:] for tag in record.tags if tag.startswith("dst:"))
    raw_names.extend(value for _, value, _ in entity_role_fillers(record))
    names = list(
        dict.fromkeys(
            canonical
            for raw in raw_names
            if len(canonical := canonical_entity(raw)) >= 2 and not canonical.isdigit()
        )
    )
    types = record_link_types(record, names)
    return {name_fingerprint(name): (name, types[name]) for name in names}


def checked_pin_links(
    record: MemoryRecord, links: object, subject_fp: str
) -> list[tuple[str, dict[str, Any]]]:
    """Constrain every proposed entity effect to a name and type in this record.

    Policy may exclude some of the record's names, so this is an allowed-source
    superset. Native storage additionally validates the current ADR-089 choice.
    A pin remains a subject-only request.
    """
    if not entity_source_eligible(record):
        raise PinPreconditionError("invalid entity pin links")
    if not isinstance(links, list):
        raise PinPreconditionError("invalid entity pin links")
    allowed = link_source_types(record)
    seen: set[str] = set()
    new_ids: set[str] = set()
    output: list[tuple[str, dict[str, Any]]] = []
    for link in links:
        if not isinstance(link, dict) or set(link) != {
            "name_fp",
            "entity_id",
            "new",
            "basis",
            "status",
            "type",
            "candidates",
        }:
            raise PinPreconditionError("invalid entity pin links")
        fp, entity_id = link["name_fp"], link["entity_id"]
        source = allowed.get(fp) if isinstance(fp, str) else None
        parsed = parse_entity_node(entity_id) if isinstance(entity_id, str) else None
        candidates = link["candidates"]
        if (
            source is None
            or fp in seen
            or parsed is None
            or parsed[0] != record.namespace
            or type(link["new"]) is not bool
            or link["type"] != source[1]
            or link["status"]
            not in (None, "confirmed", "provisional", "contested", "pending_merge")
            or not isinstance(candidates, list)
            or any(
                not isinstance(item, str)
                or (candidate := parse_entity_node(item)) is None
                or candidate[0] != record.namespace
                for item in candidates
            )
            or candidates != sorted(set(candidates))
        ):
            raise PinPreconditionError("invalid entity pin links")
        basis = link["basis"]
        if fp == subject_fp:
            if basis != "explicit" or link["status"] != "confirmed" or candidates:
                raise PinPreconditionError("invalid entity pin links")
        elif (
            basis == "explicit"
            or basis
            not in (
                None,
                "new",
                "deferred",
                "type_clash",
                "unique_name",
                "ambiguous",
            )
            or link["status"] not in (None, "provisional")
        ):
            raise PinPreconditionError("invalid entity pin links")
        if link["new"] and basis not in ("explicit", "new", "deferred", "type_clash", "ambiguous"):
            raise PinPreconditionError("invalid entity pin links")
        if link["new"]:
            if entity_id in new_ids:
                raise PinPreconditionError("invalid entity pin links")
            new_ids.add(entity_id)
        seen.add(fp)
        output.append((source[0], link))
    if subject_fp not in seen:
        raise PinPreconditionError("invalid entity pin links")
    return output


def verify_secondary_continuity(
    link: Mapping[str, Any],
    *,
    name_fp: str,
    previous: MemoryRecord | None,
    prior_entity_id: str,
    prior_data: Mapping[str, Any],
    incoming: MemoryRecord,
    target_exists: bool,
    target_type: str | None,
) -> None:
    """Keep the exact prior same-record binding through a valid rewrite."""
    prior_source = link_source_types(previous).get(name_fp) if previous is not None else None
    if (
        previous is None
        or previous.record_id != incoming.record_id
        or previous.namespace != incoming.namespace
        or previous.memory_type != incoming.memory_type
        or previous.source.principal != incoming.source.principal
        or previous.status is RecordStatus.DELETED
        or (previous.status is RecordStatus.ARCHIVED and incoming.status is RecordStatus.ACTIVATED)
        or prior_source is None
        or not types_compatible(prior_source[1], link["type"])
        or link["new"]
        or link["entity_id"] != prior_entity_id
        or link["basis"] != prior_data.get("basis")
        or link["status"] != prior_data.get("status")
        or link["candidates"] != list(prior_data.get("candidates") or [])
        or not target_exists
        or not types_compatible(target_type, link["type"])
    ):
        raise PinPreconditionError("entity pin has inconsistent secondary links")


def verify_fresh_secondary_decision(
    link: Mapping[str, Any], decision: MatchDecision, *, target_exists: bool
) -> None:
    """Compare the complete fresh effect with the shared ADR-089 selector result."""
    basis = {
        "none": "new",
        "type_clash": "type_clash",
        "unique": "unique_name",
        "ambiguous": "ambiguous",
    }[decision.outcome]
    must_mint = decision.selected_id is None
    if (
        link["basis"] != basis
        or link["status"] != "provisional"
        or link["candidates"] != list(decision.candidates)
        or link["new"] is not must_mint
        or (must_mint and target_exists)
        or (not must_mint and (link["entity_id"] != decision.selected_id or not target_exists))
    ):
        raise PinSecondaryDecisionChanged("entity pin secondary decision changed")


def multi_party_record(record: MemoryRecord) -> bool:
    names = {canonical_entity(name) for name in participants_of(record)}
    return len(names) > 1 or any(tag.startswith(VISIBILITY_PREFIX) for tag in record.tags)


class PinPreconditionError(ConflictError):
    """Permanent, non-disclosing refusal of a stale or inconsistent subject pin."""


class PinProjectionLag(StorageError):
    """A native pin check needs a newer certified records/entity frontier."""


class PinSecondaryDecisionChanged(PinProjectionLag):
    """A fresh secondary choice changed; it may be re-prepared outside native locks."""


def record_digest(record: MemoryRecord) -> str:
    """Full current-version checksum; no source text is copied into the proof."""
    return hashlib.sha256(canonical_payload(record.model_dump(mode="json"))).hexdigest()


@dataclass(frozen=True)
class PinProof:
    mode: Literal["new", "existing", "preserve"]
    namespace: str
    record_id: str
    subject_fp: str
    subject_type: str | None
    entity_id: str
    input_digest: str
    viewer: str | None
    viewer_required: bool = False
    witness_id: str | None = None
    witness_version: int | None = None
    witness_digest: str | None = None
    witness_link_seq: int | None = None
    previous_digest: str | None = None
    accepted: bool = False

    def to_payload(self) -> dict[str, Any]:
        return dict(self.__dict__)

    @classmethod
    def from_event(cls, event: MemoryEvent, *, accepted: bool | None = None) -> PinProof | None:
        raw = event.payload.get(PIN_PROOF_KEY)
        if raw is None:
            return None
        if not isinstance(raw, dict) or set(raw) != set(cls.__dataclass_fields__):
            raise PinPreconditionError("invalid entity pin precondition")
        try:
            proof = cls(**raw)
        except (TypeError, ValueError) as exc:
            raise PinPreconditionError("invalid entity pin precondition") from exc
        if (
            proof.mode not in ("new", "existing", "preserve")
            or not isinstance(proof.namespace, str)
            or not isinstance(proof.record_id, str)
            or not isinstance(proof.subject_fp, str)
            or not isinstance(proof.entity_id, str)
            or not isinstance(proof.input_digest, str)
            or (proof.subject_type is not None and not isinstance(proof.subject_type, str))
            or (proof.viewer is not None and not isinstance(proof.viewer, str))
            or type(proof.viewer_required) is not bool
            or type(proof.accepted) is not bool
            or (accepted is not None and proof.accepted is not accepted)
        ):
            raise PinPreconditionError("invalid entity pin precondition")
        if proof.mode == "existing":
            if (
                not isinstance(proof.witness_id, str)
                or type(proof.witness_version) is not int
                or not isinstance(proof.witness_digest, str)
                or type(proof.witness_link_seq) is not int
                or proof.previous_digest is not None
            ):
                raise PinPreconditionError("invalid entity pin precondition")
        elif proof.mode == "preserve":
            if not isinstance(proof.previous_digest, str) or any(
                x is not None
                for x in (
                    proof.witness_id,
                    proof.witness_version,
                    proof.witness_digest,
                    proof.witness_link_seq,
                )
            ):
                raise PinPreconditionError("invalid entity pin precondition")
        elif any(
            x is not None
            for x in (
                proof.witness_id,
                proof.witness_version,
                proof.witness_digest,
                proof.witness_link_seq,
                proof.previous_digest,
            )
        ):
            raise PinPreconditionError("invalid entity pin precondition")
        return proof

    def check_event(self, event: MemoryEvent) -> MemoryRecord:
        if event.kind is not EventKind.WRITE or event.namespace != self.namespace:
            raise PinPreconditionError("invalid entity pin precondition")
        raw = event.payload.get("record")
        if not isinstance(raw, dict):
            raise PinPreconditionError("invalid entity pin precondition")
        record = MemoryRecord.model_validate(raw)
        if not entity_source_eligible(record):
            raise PinPreconditionError("invalid entity pin precondition")
        parsed = parse_entity_node(self.entity_id)
        if (
            record.namespace != self.namespace
            or record.record_id != self.record_id
            or name_fingerprint(canonical_entity(record.entity or "")) != self.subject_fp
            or record_digest(record) != self.input_digest
            or parsed is None
            or parsed[0] != self.namespace
        ):
            raise PinPreconditionError("invalid entity pin precondition")
        if subject_type(record) != self.subject_type:
            raise PinPreconditionError("invalid entity pin precondition")
        pins = [
            tag[len(ENTITY_REF_TAG) :].strip()
            for tag in record.tags
            if tag.startswith(ENTITY_REF_TAG)
        ]
        if (
            "entity_ref" in record.tags
            or len(pins) > 1
            or (self.mode == "new" and pins != ["new"])
            or (self.mode == "existing" and pins != [self.entity_id])
            or (self.mode == "preserve" and pins not in ([], ["new"], [self.entity_id]))
        ):
            raise PinPreconditionError("invalid entity pin precondition")
        links = event.payload.get("entity_links")
        subject_links = (
            [
                link
                for link in links
                if isinstance(link, dict) and link.get("name_fp") == self.subject_fp
            ]
            if isinstance(links, list)
            else []
        )
        if (
            len(subject_links) != 1
            or subject_links[0].get("entity_id") != self.entity_id
            or subject_links[0].get("basis") != "explicit"
            or subject_links[0].get("new") is not (self.mode == "new")
        ):
            raise PinPreconditionError("invalid entity pin precondition")
        checked_pin_links(record, links, self.subject_fp)
        if event.fingerprint != fingerprint_payload(event.payload):
            raise PinPreconditionError("invalid entity pin precondition")
        return record


def needs_pin_proof(event: MemoryEvent) -> bool:
    if event.kind is not EventKind.WRITE:
        return False
    raw = event.payload.get("record")
    tags = raw.get("tags") if isinstance(raw, dict) else None
    links = event.payload.get("entity_links")
    return (
        isinstance(tags, list)
        and any(
            isinstance(tag, str) and (tag == "entity_ref" or tag.startswith(ENTITY_REF_TAG))
            for tag in tags
        )
    ) or (
        isinstance(links, list)
        and any(isinstance(link, dict) and link.get("basis") == "explicit" for link in links)
    )


def seal_event(event: MemoryEvent, proof: PinProof) -> MemoryEvent:
    """Native guard's accepted event, with the final fingerprint covering the seal."""
    sealed = {**proof.to_payload(), "accepted": True}
    payload = {**event.payload, PIN_PROOF_KEY: sealed}
    return event.model_copy(
        update={"payload": payload, "fingerprint": fingerprint_payload(payload)}
    )


def verify_current_pin(
    proof: PinProof,
    incoming: MemoryRecord,
    *,
    principal: str | None,
    previous: MemoryRecord | None,
    previous_entity: str | None,
    previous_basis: str | None,
    target_exists: bool,
    target_type: str | None,
    witness: MemoryRecord | None,
    witness_entity: str | None,
    witness_link_seq: int | None,
) -> None:
    """Compare native current rows with the precondition; callers certify frontier first."""
    if principal != proof.viewer:
        raise PinPreconditionError("no such entity in namespace")
    if proof.mode == "preserve":
        prior_pins = (
            [tag for tag in previous.tags if tag.startswith(ENTITY_REF_TAG)]
            if previous is not None
            else []
        )
        current_pins = [tag for tag in incoming.tags if tag.startswith(ENTITY_REF_TAG)]
        if (
            previous is None
            or record_digest(previous) != proof.previous_digest
            or previous.namespace != proof.namespace
            or canonical_entity(previous.entity or "") != canonical_entity(incoming.entity or "")
            or previous_entity != proof.entity_id
            or previous_basis != "explicit"
            or subject_type(previous) != proof.subject_type
            or previous.memory_type != incoming.memory_type
            or previous.source.principal != incoming.source.principal
            or (current_pins and current_pins != prior_pins)
            or previous.status is RecordStatus.DELETED
            or (
                previous.status is RecordStatus.ARCHIVED
                and incoming.status is RecordStatus.ACTIVATED
            )
        ):
            raise PinPreconditionError("entity_ref conflicts with the existing subject link")
        return
    if previous_entity is not None and previous_entity != proof.entity_id:
        raise PinPreconditionError("entity_ref conflicts with the existing subject link")
    if incoming.status is not RecordStatus.ACTIVATED or incoming.quarantined or incoming.trust <= 0:
        raise PinPreconditionError("entity_ref needs an eligible subject entity")
    if proof.mode == "new":
        if previous is not None or previous_entity is not None or target_exists:
            raise PinPreconditionError("entity_ref conflicts with the existing subject link")
        return
    if (
        witness is None
        or witness.namespace != proof.namespace
        or witness.record_id != proof.witness_id
        or witness.version != proof.witness_version
        or record_digest(witness) != proof.witness_digest
        or witness.status is not RecordStatus.ACTIVATED
        or witness.quarantined
        or (principal is not None and not visible_to(witness, principal))
        or witness_entity != proof.entity_id
        or witness_link_seq != proof.witness_link_seq
        or not target_exists
        or not types_compatible(target_type, proof.subject_type)
    ):
        raise PinPreconditionError("no such entity in namespace")
