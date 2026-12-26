"""ADR-106: a memory is private to the people of its conversation until it is marked shared."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from memspine.exceptions import ConflictError
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.store.scope import validate_namespace
from memspine.store.visibility_policy import (
    VISIBILITY_PREFIX,
    audience_key,
    normalize_participant,
    visibility_of,
)
from memspine.trust.visibility import (
    authors_of,
    restrict_to_parents,
    visibility_tag,
    visible_to,
)

__all__ = ["check_author", "set_shared"]

#: What the memory was before it was shared, so that taking it back never shows it to more people.
_BEFORE = "shared_from:"


def _shared(record: MemoryRecord) -> MemoryRecord:
    before = visibility_of(record.tags)
    if before == "owner_shared":
        return record
    tags = [t for t in record.tags if not t.startswith((VISIBILITY_PREFIX, _BEFORE))]
    tags.append(visibility_tag("owner_shared"))
    if before is not None:
        tags.append(f"{_BEFORE}{before}")
    return record.model_copy(update={"tags": tags})


def _taken_back(record: MemoryRecord) -> MemoryRecord:
    if visibility_of(record.tags) != "owner_shared":
        return record
    before = next((t[len(_BEFORE) :] for t in record.tags if t.startswith(_BEFORE)), None)
    tags = [t for t in record.tags if not t.startswith((VISIBILITY_PREFIX, _BEFORE))]
    if before is not None:
        tags.append(visibility_tag(before))
    return record.model_copy(update={"tags": tags})


def _follow(
    child: MemoryRecord, before: Sequence[MemoryRecord], parents: Sequence[MemoryRecord]
) -> MemoryRecord:
    """A derived record, with the audience its sources now allow. One that was more private than
    its sources ``before`` (somebody asked for that) is never opened by sharing a source."""
    if audience_key(child) != audience_key(_inherited(child, before)):
        return restrict_to_parents(child, parents)
    return _inherited(child, parents)


def _inherited(child: MemoryRecord, parents: Sequence[MemoryRecord]) -> MemoryRecord:
    tags = [t for t in child.tags if not t.startswith((VISIBILITY_PREFIX, _BEFORE))]
    axes = child.axes.model_copy(update={"participants": []})
    return restrict_to_parents(child.model_copy(update={"tags": tags, "axes": axes}), parents)


async def _follow_corrections(
    storage: Any,
    before: MemoryRecord,
    after: MemoryRecord,
    touched: dict[str, MemoryRecord],
    level: list[str],
) -> None:
    """A record that replaced a taken-back one and names no source (a correction made by hand) is
    taken back with it while both have the same audience. Only when taking back: sharing a memory
    never opens what replaced it."""
    while before.evolve_to and before.evolve_to not in touched:
        successor = await storage.get_record(before.evolve_to)
        if (
            successor is None
            or successor.namespace != before.namespace
            or successor.source.parents
            or audience_key(successor) != audience_key(before)
        ):
            return
        own = [t for t in successor.tags if not t.startswith((VISIBILITY_PREFIX, _BEFORE))]
        theirs = [t for t in after.tags if t.startswith((VISIBILITY_PREFIX, _BEFORE))]
        participants = {"participants": list(after.axes.participants)}
        followed = successor.model_copy(
            update={
                "tags": [*own, *theirs],
                "axes": successor.axes.model_copy(update=participants),
            }
        )
        touched[successor.record_id] = followed
        level.append(successor.record_id)
        before, after = successor, followed


async def check_author(storage: Any, record: MemoryRecord, viewer: str) -> None:
    """ADR-106: only its author changes, shares or removes a memory others can see. What was made
    from messages belongs to the people who said them. One that names nobody is everybody's."""
    authors: set[str] = set()
    seen = {record.record_id}
    level = [record]
    while level:
        parents: list[MemoryRecord] = []
        for item in level:
            found = [
                parent
                for pid in map(str, item.source.parents)
                if (parent := await storage.get_record(pid)) is not None
            ]
            if not found:
                authors |= authors_of(item)
            parents.extend(p for p in found if p.record_id not in seen)
            seen.update(p.record_id for p in found)
        level = parents
    if authors and normalize_participant(viewer) not in authors:
        raise ConflictError(f"only its author may change record {record.record_id!r}")


async def set_shared(
    eng: Any, record_id: str, shared: bool, namespace: str, *, actor: str, viewer: str | None
) -> MemoryRecord:
    """Mark one memory shared with everybody in ``namespace``, or take that back.

    What was derived from it follows, as far as its other sources allow. A ``viewer`` who may not
    see the memory gets the same answer as for one that does not exist."""
    ns = validate_namespace(namespace)
    storage = eng._require_started()
    async with eng._write_locks.setdefault(ns, asyncio.Lock()):
        record = await storage.get_record(record_id)
        if (
            record is None
            or record.namespace != ns
            or record.status is RecordStatus.DELETED
            or record.quarantined
            or (viewer is not None and not visible_to(record, viewer))
        ):
            raise ConflictError(f"no such record {record_id!r} in namespace {ns!r}")
        if viewer is not None:
            await check_author(storage, record, viewer)
        changed = _shared(record) if shared else _taken_back(record)
        if changed == record:
            return record  # type: ignore[no-any-return]
        touched = {record_id: changed}
        level = [record_id]
        if not shared:
            await _follow_corrections(storage, record, changed, touched, level)
        while level:
            children = await storage.list_children(ns, level)
            level = []
            for child in children:
                if child.record_id in touched or child.status is RecordStatus.DELETED:
                    continue
                ids = [str(pid) for pid in child.source.parents]
                stored = {pid: p for pid in ids if (p := await storage.get_record(pid))}
                now = [touched.get(pid, p) for pid, p in stored.items()]
                followed = _follow(child, list(stored.values()), now)
                if followed != child:
                    touched[child.record_id] = followed
                    level.append(child.record_id)
                    if not shared:
                        await _follow_corrections(storage, child, followed, touched, level)
        for item in touched.values():
            await eng._append_and_project(
                MemoryEvent(
                    kind=EventKind.WRITE,
                    namespace=ns,
                    actor=actor,
                    payload={"record": item.model_dump(mode="json"), "shared": shared},
                )
            )
        if eng._semantic is not None:
            eng._semantic.invalidate_index(ns)
    await eng._audit_action(
        "share" if shared else "unshare", ns, list(touched), actor=actor, reason=None
    )
    return changed
