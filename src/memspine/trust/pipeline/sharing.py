"""ADR-106: a memory is private to the people of its conversation until it is marked shared."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from memspine.exceptions import ConflictError
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.store.scope import validate_namespace
from memspine.store.visibility_policy import VISIBILITY_PREFIX, visibility_of
from memspine.trust.visibility import restrict_to_parents, visibility_tag, visible_to

__all__ = ["set_shared"]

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


def _follow(child: MemoryRecord, parents: Sequence[MemoryRecord]) -> MemoryRecord:
    """A derived record, with the audience its sources now allow."""
    tags = [t for t in child.tags if not t.startswith((VISIBILITY_PREFIX, _BEFORE))]
    axes = child.axes.model_copy(update={"participants": []})
    return restrict_to_parents(child.model_copy(update={"tags": tags, "axes": axes}), parents)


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
        changed = _shared(record) if shared else _taken_back(record)
        if changed == record:
            return record  # type: ignore[no-any-return]
        touched = {record_id: changed}
        level = [record_id]
        while level:
            children = await storage.list_children(ns, level)
            level = []
            for child in children:
                if child.record_id in touched or child.status is RecordStatus.DELETED:
                    continue
                parents = [
                    touched.get(pid) or await storage.get_record(pid)
                    for pid in map(str, child.source.parents)
                ]
                followed = _follow(child, [p for p in parents if p is not None])
                if followed != child:
                    touched[child.record_id] = followed
                    level.append(child.record_id)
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
