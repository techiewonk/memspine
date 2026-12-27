"""Projector contract: idempotent event appliers with durable high-water marks.

Every derived store (vector/graph/FTS/cache/relational read models) implements
:class:`Projector`. The engine replays events past each projector's high-water
mark at startup (catch-up, §4 step 6) and can rebuild any projector from seq 0 —
unless the event log runs in a reduced-retention mode (D-45), in which case
rebuild raises :class:`~memspine.exceptions.RebuildUnavailableError`.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any

from memspine.store.events import MemoryEvent
from memspine.store.records import MemoryRecord

__all__ = ["Projector", "TextOf", "indexed_text"]


class Projector(ABC):
    """Idempotent apply(event) + reset() for rebuilds.

    Idempotency contract: applying the same event twice must leave the projection
    in the same state — catch-up may re-deliver the event at the high-water mark.
    """

    #: Stable name used as the key for the durable high-water mark.
    name: str

    @abstractmethod
    async def apply(self, event: MemoryEvent) -> None:
        """Apply one event. Must be idempotent."""

    @abstractmethod
    async def reset(self) -> None:
        """Drop all projected state so a rebuild can replay from seq 0."""

    def begin_batch(self) -> None:
        """A run of applies starts that the engine closes with :meth:`flush`.

        A projector may then buffer work that is costly per event (an index
        commit), provided every read it serves still sees each applied event.
        The engine holds this projector's high-water mark back until
        :meth:`flush` returns, so a crash before it only causes a replay.
        Default: nothing is buffered."""
        return None

    async def flush(self) -> None:
        """Make every apply since :meth:`begin_batch` durable and end the batch.
        Default: applies are durable when they return."""
        return None

    async def apply_replay_batch(self, events: Sequence[MemoryEvent]) -> None:
        """Apply one bounded log page in order, durably before returning.

        The default preserves immediate per-event persistence for custom providers.
        Native projectors may opt in to an explicit store replay scope.
        """
        for event in events:
            await self.apply(event)

    async def _apply_scoped_replay_batch(
        self,
        events: Sequence[MemoryEvent],
        scope_factory: Callable[[], AbstractAsyncContextManager[None]],
    ) -> None:
        """Drain an owned native page despite repeated caller cancellation.

        The worker owns both the context-local hold and its release. The caller
        receives cancellation only after native I/O, bookkeeping and cleanup end;
        replay then cannot checkpoint a cancelled page.
        """

        async def owned() -> None:
            scope = scope_factory()
            await scope.__aenter__()
            primary: BaseException | None = None
            try:
                for event in events:
                    await self.apply(event)
            except BaseException as exc:
                primary = exc
            try:
                await scope.__aexit__(
                    type(primary) if primary is not None else None,
                    primary,
                    primary.__traceback__ if primary is not None else None,
                )
            except BaseException as cleanup_exc:
                if primary is None:
                    raise
                primary.add_note(f"Replay scope cleanup also failed: {cleanup_exc!r}")
            if primary is not None:
                raise primary

        task = asyncio.create_task(owned())
        cancelled = False
        while True:
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
                if not task.done():
                    continue
            break
        task.result()
        if cancelled:
            raise asyncio.CancelledError


#: The search text of a record.
TextOf = Callable[[MemoryRecord], str]


def indexed_text(
    payload: Mapping[str, Any], record: MemoryRecord, text_of: TextOf | None = None
) -> str:
    """The text of ``record`` the search indexes see: the one stored with the event
    (``write.index_view``), else what ``text_of`` makes of the record (``write.index_sender``),
    else its content."""
    stored = payload.get("index_text")
    if isinstance(stored, str) and stored:
        return stored
    return text_of(record) if text_of is not None else record.content
