"""How far the entity index has read the event log."""

from __future__ import annotations

from typing import Any

from memspine.memories.associative.entity_index.names import _INDEX_KINDS, _NO_LOG, INDEX_PROJECTOR
from memspine.memories.associative.entity_index.projector import (
    _CATCH_UP_PAGE,
    _CATCH_UP_PAGES,
    EntityIndexProjector,
)


async def _namespace_mark(
    storage: Any, namespace: str, projector: EntityIndexProjector | None
) -> int | None:
    """The log sequence up to which the name index provably holds every event of ``namespace``
    (None: it is behind; ``_NO_LOG`` without an event log).

    Freshness is per namespace: events of other namespaces past the mark never make it stale.
    The namespace's pending index events are fetched by the records port under a captured
    global head. At most ``_CATCH_UP_PAGE * _CATCH_UP_PAGES`` relevant events are applied
    per check; a longer backlog counts as behind. Without a projector any pending event
    of the namespace is behind."""
    if projector is not None and callable(getattr(storage, "advance_entity_index", None)):
        try:
            receipt = await projector.advance_to(namespace, 2**63 - 1)
        except Exception:
            return None
        return receipt.namespace_cursor if receipt.complete else None
    # The scan starts where this process last scanned the namespace to the head (its own
    # in-order mark is no start: another process's event may sit below it), else at the
    # durable mark (startup catch-up brought the index there).
    after = projector.caught_up.get(namespace) if projector is not None else None
    if after is None:
        try:
            after = int(await storage.get_offset(INDEX_PROJECTOR))
        except Exception:
            after = 0
    reader = getattr(storage, "read_scoped_events", None)
    if not callable(reader):
        # A reference store without an event log has only its in-memory name index.
        # A real log without the required scoped capability fails closed.
        return _NO_LOG if not callable(getattr(storage, "read_events", None)) else None
    budget = _CATCH_UP_PAGE * _CATCH_UP_PAGES
    if budget <= 0:
        return None
    try:
        pending, head = await reader(namespace, _INDEX_KINDS, after_seq=after, limit=budget + 1)
    except Exception:
        return None
    if not isinstance(head, int) or head < after or len(pending) > budget + 1:
        return None
    last = after
    for event in pending:
        if (
            event.seq is None
            or event.seq <= last
            or event.seq > head
            or event.namespace != namespace
            or event.kind not in _INDEX_KINDS
        ):
            return None
        last = event.seq
    if pending and projector is None:
        return None
    for event in pending[:budget]:
        assert projector is not None
        await projector.catch_up(event)
    if len(pending) > budget:
        if projector is not None:
            projector.mark_scanned(namespace, int(pending[budget - 1].seq or after))
        return None
    if projector is not None:
        projector.mark_scanned(namespace, head)
    return head


async def _index_complete(
    storage: Any, namespace: str, projector: EntityIndexProjector | None = None
) -> bool:
    """Is the name index complete for ``namespace`` at the log head? (A capped catch-up is
    incomplete: never an auto-link.)"""
    return await _namespace_mark(storage, namespace, projector) is not None


async def index_watermark(
    storage: Any, namespace: str, projector: EntityIndexProjector | None = None
) -> int | None:
    """RM-154 (DS-12): the name index's per-namespace projection watermark.

    Every event of ``namespace`` at or below the returned log sequence is applied to the index
    (the namespace's backlog is caught up first, as for the write path's uniqueness check), so
    every name row whose seq is at or below it is present now and no later projection adds one.
    None when that cannot be proven: the backlog is longer than the bounded catch-up, or there
    is no event log to compare with. A reader is complete only once it has read every row up
    to the watermark."""
    mark = await _namespace_mark(storage, namespace, projector)
    return None if mark is None or mark == _NO_LOG else mark
