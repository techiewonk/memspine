"""Checks that a caller's pinned subject is still the entity it named."""

from __future__ import annotations

from typing import Any

from memspine.exceptions import ConflictError
from memspine.memories.associative.entities import (
    EntityPolicy,
    canonical_entity,
    name_fingerprint,
    record_name_types,
    subject_pin,
    types_compatible,
)
from memspine.memories.associative.entity_index.names import _entity_row, _store
from memspine.services.storage.entity_index_tables import EntityIndexStore
from memspine.store.entity_pin import (
    PIN_INTENT_NEW_ID,
    PIN_INTENT_WITNESS,
    PinPreconditionError,
    PinWitness,
    multi_party_record,
    record_digest,
)
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.trust.privacy import current_principal
from memspine.trust.visibility import visible_to


async def validate_subject_pin(
    storage: Any,
    record: MemoryRecord,
    policy: EntityPolicy | None,
    *,
    viewer_required: bool = False,
) -> str | None:
    """Validate a subject pin against the current live index before a WRITE side effect."""
    pin = subject_pin(record, policy)
    if pin is None:
        return None
    assert policy is not None
    if viewer_required and current_principal() is None:
        list_records = getattr(storage, "list_records", None)
        if not callable(list_records) or any(
            multi_party_record(other) for other in await list_records(record.namespace)
        ):
            raise _pin_conflict("no such entity in namespace")
    store = _store(storage)
    subject = canonical_entity(record.entity or "")
    kept = await store.select(record.namespace, "link", key=record.record_id)
    kept_row = next((row for row in kept if row.ref == name_fingerprint(subject)), None)
    kept_subject = kept_row.entity_id if kept_row is not None else None
    if kept_row is not None:
        get_previous = getattr(storage, "get_record", None)
        previous = await get_previous(record.record_id) if callable(get_previous) else None
        if pin == "new":
            if (
                previous is None
                or previous.namespace != record.namespace
                or subject_pin(previous, policy) != "new"
            ):
                raise _pin_conflict("entity_ref conflicts with the existing subject link")
        elif kept_subject != pin:
            raise _pin_conflict("entity_ref conflicts with the existing subject link")
        if kept_row.data.get("basis") == "explicit":
            if (
                previous is None
                or canonical_entity(previous.entity or "") != subject
                or record_name_types(previous, [subject])[subject]
                != record_name_types(record, [subject])[subject]
                or previous.memory_type != record.memory_type
                or previous.source.principal != record.source.principal
                or subject_pin(previous, policy) != pin
            ):
                raise _pin_conflict("entity_ref conflicts with the existing subject link")
            return pin
    if record.status is not RecordStatus.ACTIVATED or record.quarantined:
        raise _pin_conflict("entity_ref needs an eligible subject entity")
    if pin == "new":
        return pin
    row = await _entity_row(store, record.namespace, pin)
    if row is None:
        raise _pin_conflict("no such entity in namespace")
    await _pin_witness(storage, store, record, pin)
    requested_type = record_name_types(record, [subject])[subject]
    if not types_compatible(row.data.get("type"), requested_type):
        raise _pin_conflict("entity_ref type conflicts with the existing entity")
    return pin


def _pin_conflict(message: str) -> ConflictError:
    return (
        PinPreconditionError(message)
        if PIN_INTENT_WITNESS.get() is not None or PIN_INTENT_NEW_ID.get() is not None
        else ConflictError(message)
    )


async def _pin_witness(
    storage: Any, store: EntityIndexStore, record: MemoryRecord, pin: str
) -> PinWitness:
    viewer = current_principal()
    expected = PIN_INTENT_WITNESS.get()
    links = await store.select(record.namespace, "link", entity_id=pin)
    get_record = getattr(storage, "get_record", None)
    if not callable(get_record):
        raise ConflictError("no such entity in namespace")
    for link in links:
        backing = await get_record(link.key)
        if (
            backing is not None
            and backing.namespace == record.namespace
            and backing.status is RecordStatus.ACTIVATED
            and not backing.quarantined
            and (viewer is None or visible_to(backing, viewer))
        ):
            witness = PinWitness(
                backing.record_id, pin, backing.version, record_digest(backing), link.seq
            )
            if expected is None or expected == witness:
                return witness
    if expected is not None:
        raise PinPreconditionError("no such entity in namespace")
    raise ConflictError("no such entity in namespace")


async def capture_pin_witness(
    storage: Any,
    record: MemoryRecord,
    policy: EntityPolicy | None,
    *,
    viewer_required: bool = False,
) -> PinWitness | None:
    """Persist the pre-submit target choice of an accepted intake intent."""
    pin = await validate_subject_pin(storage, record, policy, viewer_required=viewer_required)
    if pin is None or pin == "new":
        return None
    return await _pin_witness(storage, _store(storage), record, pin)
