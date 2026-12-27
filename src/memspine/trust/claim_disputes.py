"""The ``disputed`` flag of facts that nobody could rank (ADR-103).

Two different homes, or jobs, of one person may both be current. When neither the rules, nor a
model, can say which one holds, both carry the tag until one value is left. Every change goes
through the event log, so a rebuild gives the same tags. Callers hold the namespace lock.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from memspine.semantics import load_builtin_registry
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import MemoryRecord, RecordStatus

__all__ = [
    "CHANGEABLE",
    "DISPUTED",
    "claim_key",
    "claim_modality",
    "claim_value",
    "flag_dispute",
    "settle_disputes",
]

DISPUTED = "disputed"

#: Facts of which a person usually has one at a time, or that never change (ADR-107).
CHANGEABLE = frozenset(
    name
    for name, spec in load_builtin_registry().predicates.items()
    if spec.change in ("one", "fixed")
)


def claim_key(record: MemoryRecord) -> tuple[str, str] | None:
    """``(subject, predicate)`` of a fact that has one value at a time, else None."""
    assessment = (record.fingerprint.envelope or {}).get("assessment") or {}
    if assessment.get("modality") == "negated":  # "no longer X" is no second value
        return None
    for tag in record.tags:
        if tag.startswith("predicate:") and tag[10:] in CHANGEABLE and record.entity:
            return record.entity.casefold(), tag[10:]
    return None


def claim_modality(record: MemoryRecord) -> str:
    """``asserted``, ``negated``, ... or "" for a record that is no typed claim."""
    assessment = (record.fingerprint.envelope or {}).get("assessment") or {}
    return str(assessment.get("modality") or "")


def claim_value(record: MemoryRecord) -> str:
    return next((t[4:].casefold() for t in record.tags if t.startswith("dst:")), record.record_id)


async def _current(eng: Any, storage: Any, ns: str) -> dict[tuple[str, str], list[MemoryRecord]]:
    from memspine.trust.pipeline.erasure_state import visible_id

    groups: dict[tuple[str, str], list[MemoryRecord]] = defaultdict(list)
    for record in await storage.list_records(ns, "semantic"):
        key = claim_key(record)
        if (
            key is not None
            and record.status is RecordStatus.ACTIVATED
            and not record.quarantined
            and visible_id(eng, record.record_id)
        ):
            groups[key].append(record)
    return groups


async def flag_dispute(eng: Any, storage: Any, ns: str, written: MemoryRecord) -> None:
    """Tag the current facts on the key of ``written``, when they name different values."""
    key = claim_key(written)
    group = (await _current(eng, storage, ns)).get(key, []) if key is not None else []
    if len({claim_value(r) for r in group}) < 2:
        return
    for record in group:
        if DISPUTED in record.tags:
            continue
        await eng._append_and_project(
            MemoryEvent(
                kind=EventKind.DECAY_TRANSITION,
                namespace=ns,
                actor="system",
                payload={
                    "record_id": record.record_id,
                    "set": {"tags_add": [DISPUTED]},
                    "transition": "fact->claim_change_contest",
                    "reason": "claim_change_contest",
                },
            )
        )


async def settle_disputes(eng: Any, storage: Any, ns: str) -> None:
    """Clear the tag where one value is left, after a move or an erasure. Safe to repeat."""
    for group in (await _current(eng, storage, ns)).values():
        if len({claim_value(r) for r in group}) != 1:
            continue
        for record in group:
            if DISPUTED not in record.tags:
                continue
            settled = record.model_copy(update={"tags": [t for t in record.tags if t != DISPUTED]})
            await eng._append_and_project(
                MemoryEvent(
                    kind=EventKind.WRITE,
                    namespace=ns,
                    actor="system",
                    payload={"record": settled.model_dump(mode="json")},
                )
            )
