"""Write-time linking: which entity a name in a record means."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from memspine.memories.associative.entities import (
    EntityPolicy,
    canonical_entity,
    name_fingerprint,
    new_entity_id,
    record_entity_names,
    record_name_types,
    subject_pin,
)
from memspine.memories.associative.entity_index.events import entity_link_event
from memspine.memories.associative.entity_index.freshness import _index_complete
from memspine.memories.associative.entity_index.names import _RELINKABLE, _entity_row, _store
from memspine.memories.associative.entity_index.pins import _pin_witness, validate_subject_pin
from memspine.memories.associative.entity_index.projector import EntityIndexProjector
from memspine.services.storage.entity_index_tables import EntityIndexStore
from memspine.store.entity_pin import (
    PIN_INTENT_NEW_ID,
    PIN_PROOF_KEY,
    PinPreconditionError,
    PinProof,
    parse_entity_node,
    record_digest,
)
from memspine.store.entity_resolution import match_index
from memspine.store.events import EventKind, MemoryEvent, fingerprint_payload
from memspine.store.records import MemoryRecord
from memspine.trust.erasure import LINKS_KEY
from memspine.trust.privacy import current_principal


def _new_link(
    namespace: str,
    name: str,
    etype: str | None,
    basis: str,
    candidates: Iterable[str] = (),
    status: str = "provisional",
    entity_id: str | None = None,
) -> dict[str, Any]:
    return {
        "name_fp": name_fingerprint(name),
        "entity_id": entity_id if entity_id is not None else new_entity_id(namespace),
        "new": True,
        "basis": basis,
        "status": status,
        "type": etype,
        "candidates": sorted(set(candidates)),
    }


async def _resolve_one(
    store: EntityIndexStore,
    namespace: str,
    name: str,
    etype: str | None,
    *,
    complete: bool,
    pin: str | None,
) -> dict[str, Any]:
    if pin == "new":
        chosen = PIN_INTENT_NEW_ID.get()
        if chosen is not None:
            parsed = parse_entity_node(chosen)
            if parsed is None or parsed[0] != namespace:
                raise PinPreconditionError("invalid entity pin precondition")
        return _new_link(namespace, name, etype, "explicit", status="confirmed", entity_id=chosen)
    if pin is not None:
        return {
            "name_fp": name_fingerprint(name),
            "entity_id": pin,
            "new": False,
            "basis": "explicit",
            "status": "confirmed",
            "type": etype,
            "candidates": [],
        }
    if not complete:
        return _new_link(namespace, name, etype, "deferred")
    outcome, entity_id, candidates = await _match(store, namespace, name, etype)
    if outcome == "none":
        return _new_link(namespace, name, etype, "new")
    if outcome == "type_clash":
        return _new_link(namespace, name, etype, "type_clash", candidates)
    if outcome == "unique":
        assert entity_id is not None
        return {
            "name_fp": name_fingerprint(name),
            "entity_id": entity_id,
            "new": False,
            "basis": "unique_name",
            "status": "provisional",
            "type": etype,
            "candidates": [],
        }
    if entity_id is not None:  # join the name's ambiguity placeholder
        return {
            "name_fp": name_fingerprint(name),
            "entity_id": entity_id,
            "new": False,
            "basis": "ambiguous",
            "status": "provisional",
            "type": etype,
            "candidates": candidates,
        }
    return _new_link(namespace, name, etype, "ambiguous", candidates)


async def _match(
    store: EntityIndexStore,
    namespace: str,
    name: str,
    etype: str | None,
    *,
    before_seq: int | None = None,
    exclude: str | None = None,
) -> tuple[str, str | None, list[str]]:
    """The auto-link rule against the index: ``(outcome, entity id, candidates)``.

    ``outcome`` is ``none`` (no entity has the name), ``type_clash`` (only clashing types; the
    candidates are they), ``unique`` (one real compatible group, or only the name's placeholder:
    the entity id), or ``ambiguous`` (two or more real groups: the candidates, and the name's
    placeholder to join when there is one). ``before_seq`` counts only name rows projected
    before it (the index as a write at that sequence saw it); ``exclude`` drops that entity's
    own group (the resolution pass asks what an entity should have linked to)."""
    decision = await match_index(
        store.select, namespace, name, etype, before_seq=before_seq, exclude=exclude
    )
    return decision.outcome, decision.selected_id, list(decision.candidates)


async def resolve_record_links(
    storage: Any,
    record: MemoryRecord,
    policy: EntityPolicy,
    *,
    projector: EntityIndexProjector | None = None,
    viewer_required: bool = False,
) -> list[dict[str, Any]]:
    """The entity links of one record about to be written (ids minted here, once).

    ``projector``: this process's index projector, which catches the namespace up before the
    uniqueness check (without one, any pending event of the namespace defers the links)."""
    pin = await validate_subject_pin(storage, record, policy, viewer_required=viewer_required)
    if record.trust <= 0:
        return []
    names = record_entity_names(record, policy)
    if not names:
        return []
    store = _store(storage)
    complete = await _index_complete(storage, record.namespace, projector)
    types = record_name_types(record, names)
    subject = canonical_entity(record.entity or "")
    # A re-written record (an update of the same record id) keeps the links it already has.
    kept = {r.ref: r for r in await store.select(record.namespace, "link", key=record.record_id)}
    return [
        {
            "name_fp": name_fingerprint(name),
            "entity_id": kept[name_fingerprint(name)].entity_id,
            "new": False,
            "basis": kept[name_fingerprint(name)].data.get("basis"),
            "status": kept[name_fingerprint(name)].data.get("status"),
            "type": types.get(name),
            "candidates": list(kept[name_fingerprint(name)].data.get("candidates") or []),
        }
        if name_fingerprint(name) in kept
        else await _resolve_one(
            store,
            record.namespace,
            name,
            types.get(name),
            complete=complete,
            pin=pin if name == subject else None,
        )
        for name in names
    ]


async def with_entity_links(
    storage: Any,
    event: MemoryEvent,
    policy: EntityPolicy | None,
    *,
    projector: EntityIndexProjector | None = None,
    viewer_required: bool = False,
) -> MemoryEvent:
    """The WRITE ``event`` with its ``entity_links`` resolved (unchanged when there are none,
    when the policy is off, or when the event already carries links: a re-delivered effect)."""
    if policy is None or event.kind is not EventKind.WRITE or LINKS_KEY in event.payload:
        return event
    raw = event.payload.get("record")
    if not isinstance(raw, dict):
        return event
    record = MemoryRecord.model_validate(raw)
    links = await resolve_record_links(
        storage, record, policy, projector=projector, viewer_required=viewer_required
    )
    if not links:
        return event
    payload = {**event.payload, LINKS_KEY: links}
    pin = subject_pin(record, policy)
    subject = canonical_entity(record.entity or "")
    subject_fp = name_fingerprint(subject)
    subject_link = next((link for link in links if link["name_fp"] == subject_fp), None)
    if subject_link is not None:
        store = _store(storage)
        kept = await store.select(record.namespace, "link", key=record.record_id)
        prior_link = next((row for row in kept if row.ref == subject_fp), None)
        previous = await storage.get_record(record.record_id) if prior_link is not None else None
        explicit_before = prior_link is not None and prior_link.data.get("basis") == "explicit"
        mode = "preserve" if explicit_before else "new" if pin == "new" else "existing"
        if explicit_before or pin is not None:
            captured = None
            if mode == "existing":
                assert pin is not None
                captured = await _pin_witness(storage, store, record, pin)
            proof = PinProof(
                mode=mode,  # type: ignore[arg-type]
                namespace=record.namespace,
                record_id=record.record_id,
                subject_fp=subject_fp,
                subject_type=record_name_types(record, [subject])[subject],
                entity_id=str(subject_link["entity_id"]),
                input_digest=record_digest(record),
                viewer=current_principal(),
                viewer_required=viewer_required,
                witness_id=captured.record_id if captured is not None else None,
                witness_version=captured.version if captured is not None else None,
                witness_digest=captured.digest if captured is not None else None,
                witness_link_seq=captured.link_seq if captured is not None else None,
                previous_digest=record_digest(previous)
                if previous is not None and mode == "preserve"
                else None,
            )
            payload[PIN_PROOF_KEY] = proof.to_payload()
    return event.model_copy(
        update={"payload": payload, "fingerprint": fingerprint_payload(payload)}
    )


async def relink_events(
    storage: Any,
    event: MemoryEvent,
    policy: EntityPolicy | None,
    *,
    projector: EntityIndexProjector | None = None,
) -> list[MemoryEvent]:
    """The resolution pass for the names a WRITE ``event`` mentions: an
    ``entity_index.link`` MARKER for each ``deferred`` / ``new`` entity of those names that,
    resolved against the complete index at its own sequence (name rows older than it), has
    exactly one match. Empty while the namespace's index is incomplete (the pass then runs at a
    later write). Call it before resolving a write (so a deferred entity no longer splits the
    name's candidates) and after appending one that minted an entity (a cross-process race:
    whichever writer sees both entities folds the newer one into the older)."""
    if policy is None or event.kind is not EventKind.WRITE:
        return []
    raw = event.payload.get("record")
    if not isinstance(raw, dict):
        return []
    record = MemoryRecord.model_validate(raw)
    if record.trust <= 0:
        return []
    names = record_entity_names(record, policy)
    if not names or not await _index_complete(storage, record.namespace, projector):
        return []
    store, ns = _store(storage), record.namespace
    out: list[MemoryEvent] = []
    seen: set[str] = set()
    for name in names:
        rows = await store.select(ns, "name", key=name)
        if len({r.entity_id for r in rows}) < 2:
            continue
        for entity_id in dict.fromkeys(r.entity_id for r in rows):
            if entity_id in seen:
                continue
            seen.add(entity_id)
            entity = await _entity_row(store, ns, entity_id)
            if entity is None or entity.data.get("basis") not in _RELINKABLE:
                continue
            if await store.select(ns, "merge", ref=entity_id) or await store.select(
                ns, "merge", entity_id=entity_id
            ):
                continue  # already folded, or the keeper of a merge: its identity is settled
            outcome, target, _ = await _match(
                store,
                ns,
                str(entity.data.get("name", name)),
                entity.data.get("type"),
                before_seq=entity.seq,
                exclude=entity_id,
            )
            if outcome == "unique" and target is not None:
                out.append(entity_link_event(ns, entity_id, target))
    return out
