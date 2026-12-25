"""Shared types of the window pipeline: jobs, open windows, callbacks and stage names."""

from __future__ import annotations

import asyncio
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from memspine.core.window import Window, WindowTurn
from memspine.derive.information.envelope.envelope_compiler import EnvelopeCompiler
from memspine.derive.information.envelope.envelope_stages import EnvelopeStage
from memspine.derive.information.envelope.items import ItemValidator, RepairAsk
from memspine.derive.pipeline.stages.context import SessionClosed, WindowEdgeBatch
from memspine.derive.run.failure_ledger import FailureLedgerPort
from memspine.derive.run.segmenter import StreamSegmenter
from memspine.store.records import MemoryRecord

#: F-04: the outbox stage (and read-barrier capability) of the window pipeline.
WINDOW_STAGE = "window"


DISCOVERY_STAGE = "window.discovery"


#: F-04: the tenant of a window job's ``OwnerScope`` (the namespace is the owner).
_TENANT = "default"


_LINE_CHARS = 2000


#: ``stop()`` waits this long for the window call in hand before cancelling it.
_STOP_GRACE_S = 5.0


@dataclass(frozen=True)
class _PendingReadinessOutcome:
    """Conservative read result when a deadline expires before a native snapshot."""

    pending: tuple[str, ...]
    status: str = "partial"
    targets: Mapping[str, int] = field(default_factory=dict)
    ready: tuple[str, ...] = ()
    unavailable: tuple[str, ...] = ()
    holes: Mapping[str, tuple[int, ...]] = field(default_factory=dict)

    @property
    def missing(self) -> tuple[str, ...]:
        return self.pending


class WindowExtractor(Protocol):
    """The call-1 model call: ``(sections, prompt variables) -> raw section payload``.

    ``identity`` names the model and prompt version; it is part of the cache key. Raising
    means the whole call failed (unparseable reply, transport error)."""

    identity: str

    async def __call__(
        self, sections: Sequence[str], variables: Mapping[str, object]
    ) -> Mapping[str, Any]: ...


#: ``(namespace, text, entity, attribute, parents, valid_from, session_key, **views)``: the
#: engine's mined-fact door (:class:`~memspine.derive.pipeline.stages.context.DepositFact`).
DepositFactFn = Callable[..., Awaitable[object]]


#: ``(namespace, text, parents, valid_from, window_id, require_live)``: the episode door.
DepositEpisodeFn = Callable[..., Awaitable[object]]


#: ``(namespace, session_id, info)``: the session-closed hook (call 2 interface).
SessionClosedFn = Callable[[SessionClosed], Awaitable[object]]


GetRecord = Callable[[str], Awaitable[MemoryRecord | None]]


#: ``(namespace, record_id)``: tag a live record ``disputed`` through a normal tag-update event;
#: True when the tag was added (FU-GAPS).
MarkDisputedFn = Callable[[str, str], Awaitable[bool]]
#: ADR-103: (earlier sentence, later sentence) -> (replaced, confidence, model id), or None
#: when no model is configured or it is not sure
DecideChangeFn = Callable[[str, str], Awaitable[tuple[bool, float, str] | None]]


#: ``(namespace, window_id) -> removed``: remove the derived records (facts, summaries) one window
#: deposited (RM-141 compensation of a projection the fence refused after the fact).
RemoveDerivedFn = Callable[[str, str], Awaitable[int]]


Embed = Callable[[list[str]], Awaitable[list[list[float]]]]


class WindowCallFailed(RuntimeError):
    """Every model call of a window failed (outbox mode): the offset becomes a hole and is
    retried within the per-hole budget instead of being dropped."""


@dataclass
class EnvelopeWrite:
    """W2-06a (the base extraction envelope): what the pipeline needs to validate and compile items."""

    compiler: EnvelopeCompiler
    validator: ItemValidator
    repair: RepairAsk
    ledger: FailureLedgerPort
    #: W2-06c hook list: ordered post-compile stages (W2-14, W2-08, W2-09, W2-10, W2-13); empty = none
    stages: tuple[EnvelopeStage, ...] = ()
    #: W2-06c (``write.online_extractor``): report the stage list and notes in the window stats
    report_stages: bool = False
    #: FU-GAPS (``write.learned_persist``): the learned kind and alias registries, logged and reloaded
    learned: Any = None


@dataclass
class _Prepared:
    """Output of the lock-free phase of one window (F-04): validated inputs for the commit."""

    job: _Job
    records: list[MemoryRecord]
    merged: dict[str, Any]
    line_texts: list[str]
    window_id: str
    groups: int
    failed: bool
    rule_facts: tuple[Any, ...] = ()
    unresolved: tuple[Any, ...] = ()
    annotation_batches: tuple[Any, ...] = ()
    #: RM-22 / RM-54: rule envelope write id -> the prior claim it supersedes or closes
    rule_targets: Mapping[str, Any] = field(default_factory=dict)
    window_context: dict[str, Any] | None = None
    #: Actual canonical claim records deposited during authorized commit (quote-free receipt).
    rule_deposits: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class _Job:
    namespace: str
    window: Window | None = None
    #: a session-closed sentinel (processed in queue order, after the session's windows)
    closed_session: str | None = None
    cancelled: bool = False
    members: frozenset[str] = frozenset()
    conversation_id: str | None = None
    #: W2-05: what the batcher needs (estimated tokens, when the window closed)
    tokens: int = 0
    queued_at: float = 0.0


#: ADR-090 item 2: the window of a turn with no conversation, session or reply parent.
_DEFAULT_WINDOW = "namespace"


#: RM-163: how many reply parents the window key follows before it falls back to the default.
_PARENT_DEPTH = 8


@dataclass
class _Open:
    """One open window of a namespace (ADR-090 item 2), keyed by ``conversation:<id>``, else
    ``session:<id>``, else the reply parent's window (RM-36), else :data:`_DEFAULT_WINDOW`.
    Interleaved windows never cut or close each other; idle and close cuts apply per window."""

    key: str
    segmenter: StreamSegmenter
    session: str | None = None
    conversation_id: str | None = None
    idle: asyncio.TimerHandle | None = None
    touch: int = 0
    #: record id -> (source version, content hash) of each open turn, for the restart draft
    sources: dict[str, tuple[int, str]] = field(default_factory=dict)


@dataclass(frozen=True)
class _DraftChange:
    generation: int
    seq: int
    signature: tuple[Any, ...] | None
    row: dict[str, Any] | None


class _OpenTurnsView:
    """Read view over every open window of a namespace: what one segmenter per namespace used
    to expose (``open_turns``, and the namespace's own topic level)."""

    def __init__(self, store: _Store) -> None:
        self._store = store

    @property
    def open_turns(self) -> list[WindowTurn]:
        return [t for w in self._store.windows.values() for t in w.segmenter.open_turns]

    @property
    def pairs(self) -> int:
        return self._store.topic.pairs

    @property
    def topic_level(self) -> float | None:
        return self._store.topic.topic_level


@dataclass
class _Store:
    #: holds the namespace's topic statistics; every window's segmenter shares them
    topic: StreamSegmenter
    windows: dict[str, _Open] = field(default_factory=dict)
    #: sessions with an observed turn that were not closed yet (insertion order), and the latest
    open_sessions: dict[str, None] = field(default_factory=dict)
    last_session: str | None = None
    queue: deque[_Job] = field(default_factory=deque)
    run_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    worker: asyncio.Task[None] | None = None
    pending: list[WindowEdgeBatch] = field(default_factory=list)
    inflight: _Job | None = None
    #: W2-05: the jobs of a batched call in hand (a forget cancels the one it touches)
    inflight_batch: list[_Job] = field(default_factory=list)
    batch_timer: asyncio.TimerHandle | None = None
    session_windows: Counter[str] = field(default_factory=Counter)
    #: W2-06b: the last turns of the previous window (the CONTEXT part of the prompt)
    tails: dict[str | None, list[str]] = field(default_factory=dict)

    @property
    def segmenter(self) -> _OpenTurnsView:
        return _OpenTurnsView(self)


_MISSING: Any = object()
