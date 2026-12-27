"""State shared by every part of the window pipeline."""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from memspine.config import constants
from memspine.core.window import Window, WindowSettings, WindowTurn
from memspine.derive.information.extract.prompt_context import PromptContextBuilder
from memspine.derive.run.call_batcher import BatchItem, CallBatcher
from memspine.derive.run.failure_ledger import FailureLedgerPort
from memspine.derive.run.segmenter import SegmentationSettings, StreamSegmenter
from memspine.schemas.durable.common import OwnerScope
from memspine.store.events import fingerprint_payload
from memspine.store.records import MemoryRecord
from memspine.workers.windows.sources import _conversation_id, _session_id
from memspine.workers.windows.types import (
    _DEFAULT_WINDOW,
    _PARENT_DEPTH,
    _TENANT,
    DISCOVERY_STAGE,
    WINDOW_STAGE,
    DecideChangeFn,
    DepositEpisodeFn,
    DepositFactFn,
    Embed,
    EnvelopeWrite,
    GetRecord,
    MarkDisputedFn,
    RemoveDerivedFn,
    SessionClosedFn,
    WindowExtractor,
    _DraftChange,
    _Job,
    _Open,
    _Prepared,
    _Store,
)


class WindowState:
    """State shared by every part of the window pipeline."""

    def __init__(
        self,
        *,
        settings: WindowSettings,
        sections: Sequence[str],
        extractor: WindowExtractor,
        get_record: GetRecord,
        deposit_fact: DepositFactFn | None,
        deposit_episode: DepositEpisodeFn | None = None,
        embed: Embed | None = None,
        lock: Callable[[str], AbstractAsyncContextManager[None]] | None = None,
        cache: Any = None,
        use_cache: bool = True,
        asynchronous: bool = True,
        on_session_closed: SessionClosedFn | None = None,
        outbox: Any
        | None = None,  # runtime.runner.InlineRunner; untyped (workers is below runtime)
        segmentation: SegmentationSettings | None = None,
        clock: Callable[[], float] = time.time,
        role_policy: bool = False,
        envelope: EnvelopeWrite | None = None,
        context_builder: PromptContextBuilder | None = None,
        prepass: Any = None,
        mark_disputed: MarkDisputedFn | None = None,
        rule_only: bool = False,
        non_generative_extractor: Any = None,
        remove_derived: RemoveDerivedFn | None = None,
        list_claims: Callable[[str], Awaitable[list[MemoryRecord]]] | None = None,
        list_session: Callable[[str, str], Awaitable[list[MemoryRecord]]] | None = None,
        resolver: Any = None,
        resolver_enabled: bool = False,
        list_resolver_claims: Callable[[str], Awaitable[list[MemoryRecord]]] | None = None,
        list_namespaces: Callable[[], Awaitable[list[str]]] | None = None,
        decide_change: DecideChangeFn | None = None,
    ) -> None:
        #: ADR-103: (earlier, later sentence) -> (replaced, confidence, model id), or None
        self._decide_change = decide_change
        #: RM-22 / RM-54: the live (visible, active) canonical claims of a namespace, the
        #: targets a correction or cancellation of the rules path resolves against
        self._list_claims = list_claims
        #: RM-168: one conversation, to see what "it's X, not Y" answers
        self._list_session = list_session
        self._resolver = resolver
        self._resolver_enabled = resolver_enabled
        self._list_resolver_claims = list_resolver_claims
        self._list_namespaces = list_namespaces
        #: W2-06b (the base prompt layout): one call per window or batch, NEW / CONTEXT / KNOWN.
        self._ctx = context_builder
        self._role_policy = role_policy  # W2-03: write.role_policy
        #: W2-13 (``write.prepass``): a ``derive.prepass.Prepass``; windows with nothing extractable
        #: skip the extraction call. None = off.
        self._prepass = prepass
        self.settings = settings
        self.sections = tuple(sections)
        self._extract = extractor
        self._get = get_record
        self._deposit_fact = deposit_fact
        self._rule_only = rule_only
        self._non_generative_extractor = non_generative_extractor
        self._deposit_episode = deposit_episode
        #: FU-GAPS (``write.integration``): marks the older live peer of a contest ``disputed``.
        self._mark_disputed = mark_disputed
        self._remove_derived = remove_derived
        self._embed = embed
        self._lock = lock or (lambda _ns: nullcontext())
        self._cache = cache if use_cache else None
        self._async = asynchronous
        self._on_closed = on_session_closed
        self._stores: dict[str, _Store] = {}
        self._counts: Counter[str] = Counter()
        self._reasons: Counter[str] = Counter()
        self._calls_by_layer: Counter[str] = Counter()
        self._dropped_by_layer: Counter[str] = Counter()
        self._dead_by_code: Counter[str] = Counter()
        self._stage_notes: Counter[str] = Counter()
        self._keys_by_record: dict[str, set[str]] = {}
        self._stopped = False
        #: F-04 (``workers.outbox``): the durable queue and its runner; None = in-memory deque.
        self._outbox = outbox
        self._recover_task: asyncio.Task[Any] | None = None
        self._readiness_stages: dict[str, asyncio.Task[None]] = {}
        self._stop_task: asyncio.Task[None] | None = None
        self._wake_tasks: set[asyncio.Task[Any]] = set()
        self._startup_forget_wakes_deferred = False
        self._deferred_forget_wake_namespaces: set[str] = set()
        #: W2-06a: only present with the base extraction envelope.
        self._env = envelope if "facts" in self.sections else None
        self._staged: list[tuple[str, dict[str, Any]]] = []
        self._persist_retry: asyncio.Task[None] | None = None  # RT-02 backpressure retry
        self._persist_lock = asyncio.Lock()
        self._bounded_flush_names: ContextVar[frozenset[str] | None] = ContextVar(
            "window_bounded_flush_names", default=None
        )
        self._recovered = outbox is None
        self._draft_restored: set[str] = set()
        self._restore_lock = asyncio.Lock()
        #: RM-163: what the durable draft holds per namespace, ``(window key, record id) ->
        #: (seq, row signature)``, so a persist writes only the turns that changed.
        self._draft_rows: dict[str, dict[tuple[str, str], tuple[int, tuple[Any, ...]]]] = {}
        #: Only touched turns enter this map. The generation protects a mutation made while
        #: update_draft is awaiting its transactional write from an older completion.
        self._draft_pending: dict[str, dict[tuple[str, str], _DraftChange]] = {}
        self._draft_inflight: dict[str, set[tuple[str, str]]] = {}
        self._draft_keys_by_record: dict[str, dict[str, set[tuple[str, str]]]] = {}
        self._draft_generation = 0
        self._draft_seq = 0
        self._draft_lock = asyncio.Lock()
        #: RM-143 (a): record ids whose observe is in progress (discovery must not replay them)
        #: and accepted sources whose membership waits until their work is durable.
        self._observing: set[str] = set()
        self._unmarked: dict[str, tuple[str, dict[str, Any]]] = {}
        #: record id -> forgotten while its membership was being written
        self._marking: dict[str, bool] = {}
        #: W2-05 (stream segmentation): time-gap/adaptive segmenter and the call batcher.
        self._seg = segmentation or SegmentationSettings()
        self._clock = clock
        self._policy_revision = fingerprint_payload(
            {
                "settings": {
                    "max_turns": settings.max_turns,
                    "max_tokens": settings.max_tokens,
                    "topic_k": settings.topic_k,
                    "idle_s": settings.idle_s,
                },
                "sections": list(self.sections),
                "segmentation": vars(self._seg),
                "role_policy": role_policy,
            }
        )
        self._batch_sections = self.sections
        self._batcher: CallBatcher | None = None
        if segmentation is not None and segmentation.batching and self._batch_sections:
            self._batcher = CallBatcher(
                max_tokens=segmentation.batch_max_tokens,
                max_windows=segmentation.batch_max_windows,
                max_age_s=segmentation.batch_max_age_s,
            )
        #: outbox mode: results of a batched call for the offsets after the one that made it
        self._prefetched: dict[tuple[str, int], _Prepared | None] = {}
        self._batch_reason = ""
        if outbox is not None:
            # Discovery must drain before windows.  A crash can leave an applied raw
            # intent without the foreground observer call; replaying that source first
            # lets the same drain consume the canonical window item it creates.
            outbox.register(
                DISCOVERY_STAGE,
                prepare=self._discovery_prepare,
                commit=self._discovery_commit,
            )
            outbox.register(
                WINDOW_STAGE,
                prepare=self._outbox_prepare,
                commit=self._outbox_commit,
                effect_results=self._outbox_effect_results,
                compensate=self._outbox_compensate,
                finalization_artifacts=(
                    self._outbox_finalization_artifacts if resolver is not None else None
                ),
                project_finalized=(
                    self._outbox_project_finalized if resolver is not None else None
                ),
            )
        #: (namespace, session) -> what the session-closed hook returned (the last 100).
        self.closed_results: dict[tuple[str, str], object] = {}

    @property
    def rule_only(self) -> bool:
        """The rules-only path (no model call): it also derives document chunks (RM-54)."""
        return self._rule_only

    @property
    def failure_ledger(self) -> FailureLedgerPort | None:
        """The dead-letter list (the base extraction envelope), else None."""
        return self._env.ledger if self._env is not None else None

    @property
    def asynchronous(self) -> bool:
        """True when window calls run in background tasks (live mode), False when they run
        only at ``flush`` / ``close_session`` / ``sleep`` (batch mode)."""
        return self._async

    # -- feeding ------------------------------------------------------------------------

    def _store(self, namespace: str) -> _Store:
        store = self._stores.get(namespace)
        if store is None:
            store = _Store(topic=StreamSegmenter(self.settings, segmentation=self._seg))
            self._stores[namespace] = store
        return store

    def _window(self, store: _Store, key: str) -> _Open:
        """The open window ``key`` of ``store`` (created empty on first use)."""
        win = store.windows.get(key)
        if win is None:
            segmenter = StreamSegmenter(
                self.settings, segmentation=self._seg, _stats=store.topic._stats
            )
            win = store.windows[key] = _Open(key=key, segmenter=segmenter)
        return win

    @staticmethod
    def _prune(store: _Store, win: _Open) -> None:
        """Forget a window left with no open turn (its timer goes with it)."""
        if win.segmenter.open_turns:
            return
        if win.idle is not None:
            win.idle.cancel()
            win.idle = None
        if store.windows.get(win.key) is win:
            del store.windows[win.key]

    async def _window_key(
        self, record: MemoryRecord, session: str | None, *, depth: int = 0
    ) -> tuple[str, str | None, str | None]:
        """ADR-090 amendment: ``(window key, conversation id, session)`` of a turn. The key is
        the conversation, else the session, else the inherited reply-parent conversation or
        session (RM-36: an omitted session inherits the stored parent's), else the
        namespace's default window.

        RM-163: only a caller-given conversation or session keys a window. Message identity
        assigns every message both ids (a root without a conversation gets a fresh one); an
        assigned id (envelope ``conversation_generated`` / ``session_generated``) is identity
        only, else every such message opened a one-turn window that only the idle timer
        closed. A reply that inherited its parent's conversation joins the parent's window."""
        message = record.source.message if isinstance(record.source.message, dict) else {}
        conversation_id = _conversation_id(record)
        if conversation_id is not None and not message.get("conversation_generated"):
            return f"conversation:{conversation_id}", conversation_id, session
        parent_id = next(
            (
                t[len(constants.REPLY_TO_PREFIX) :]
                for t in record.tags
                if t.startswith(constants.REPLY_TO_PREFIX)
            ),
            None,
        )
        parent = await self._get(parent_id) if parent_id else None
        if parent is not None and parent.namespace != record.namespace:
            parent = None
        if depth >= _PARENT_DEPTH:
            parent = None
        if (
            parent is not None
            and conversation_id is not None
            and conversation_id == _conversation_id(parent)
        ):
            return await self._window_key(parent, _session_id(parent), depth=depth + 1)
        if session is not None and not message.get("session_generated"):
            return f"session:{session}", None, session
        if parent is not None:
            key, parent_conversation, parent_session = await self._window_key(
                parent, _session_id(parent), depth=depth + 1
            )
            if key != _DEFAULT_WINDOW:
                return key, parent_conversation, parent_session
        # The default window has no session: an assigned session would cut it per message.
        return _DEFAULT_WINDOW, None, None

    @staticmethod
    def _source_of(record: MemoryRecord) -> dict[str, Any]:
        """The versioned source snapshot the effect door fences on."""
        return {
            "record_id": record.record_id,
            "source_id": record.record_id,
            "source_version": record.version,
            "content_hash": fingerprint_payload({"content": record.content}),
        }

    def _scope(self, ns: str) -> OwnerScope:
        return OwnerScope(tenant=_TENANT, owner=ns)

    if TYPE_CHECKING:
        # Provided by the other parts of WindowPipeline; declared here for the type checker only.
        async def _restore_draft(self, namespace: str) -> None: ...

        def _draft_upsert(self, namespace: str, win: _Open, turn: WindowTurn) -> None: ...

        def _draft_delete(self, namespace: str, key: tuple[str, str]) -> None: ...

        async def _persist_draft(self, namespace: str, store: _Store) -> None: ...

        async def observe(self, record: MemoryRecord, session: str | None) -> None: ...

        async def _flush_marks(self, accepted_namespaces: frozenset[str] | None = None) -> None: ...

        def _enqueue(self, ns: str, store: _Store, window: Window, win: _Open) -> None: ...

        def _enqueue_closed(self, ns: str, store: _Store, session: str) -> None: ...

        async def _persist_staged(
            self,
            *,
            force: bool = False,
            wake: bool = True,
            namespace: str | None = None,
            accepted_namespaces: frozenset[str] | None = None,
        ) -> None: ...

        def _arm_idle(self, ns: str, store: _Store, win: _Open) -> None: ...

        async def _drain(
            self, ns: str, store: _Store, *, final: bool = False
        ) -> dict[str, int]: ...

        def _frontier_settled(self, namespace: str, stage: str, through: int) -> bool: ...

        async def _session_closed(
            self, ns: str, store: _Store, session: str, windows: int | None = None
        ) -> None: ...

        def _recover_in_background(self) -> None: ...

        async def _outbox_prepare(
            self, scope: OwnerScope, offset: int, payload: dict[str, Any]
        ) -> Any: ...

        async def _discovery_prepare(
            self, scope: OwnerScope, offset: int, payload: dict[str, Any]
        ) -> tuple[str, tuple[str, ...], tuple[str, ...]]: ...

        async def _discovery_commit(
            self,
            scope: OwnerScope,
            offset: int,
            prepared: tuple[str, tuple[str, ...], tuple[str, ...]],
        ) -> None: ...

        def _outbox_items(self, ns: str, start: int | None) -> tuple[list[BatchItem], bool]: ...

        async def _prepare_batch(
            self, ns: str, jobs: list[_Job], *, strict: bool, reason: str = ""
        ) -> list[_Prepared | None]: ...

        async def _outbox_commit(self, scope: OwnerScope, offset: int, prepared: Any) -> None: ...

        def _outbox_finalization_artifacts(
            self, prepared: Any, effects: list[dict[str, Any]]
        ) -> None: ...

        async def _outbox_project_finalized(
            self, scope: OwnerScope, offset: int, effects: Sequence[dict[str, Any]]
        ) -> None: ...

        def _outbox_effect_results(self, prepared: Any) -> dict[str, Any]: ...

        async def _outbox_compensate(
            self,
            scope: OwnerScope,
            offset: int,
            prepared: Any,
            effects: Sequence[Mapping[str, Any]],
        ) -> None: ...

        async def _prepare_job(
            self, ns: str, job: _Job, *, strict: bool = False
        ) -> _Prepared | None: ...

        async def _resolve_record(
            self,
            ns: str,
            record: MemoryRecord,
            records: Sequence[MemoryRecord],
            scope: OwnerScope,
            result: Any,
            window: Sequence[Any],
            targets: Mapping[str, Any],
        ) -> tuple[Any, list[MemoryRecord]]: ...

        async def _resolve_known(
            self,
            ns: str,
            record: MemoryRecord,
            records: Sequence[MemoryRecord],
            scope: OwnerScope,
            result: Any,
            window: Sequence[Any],
            targets: Mapping[str, Any],
        ) -> tuple[Any, list[MemoryRecord]]: ...

        async def _reply_move_origin(
            self, ns: str, reply: MemoryRecord, scope: OwnerScope
        ) -> tuple[Any | None, MemoryRecord | None]: ...

        async def _resolve_moves(
            self, ns: str, records: Sequence[MemoryRecord], result: Any, window: Sequence[Any]
        ) -> Any: ...

        async def _resolve_corrections(
            self,
            ns: str,
            record: MemoryRecord,
            scope: OwnerScope,
            result: Any,
            window: Sequence[Any],
            targets: Mapping[str, Any],
        ) -> Any: ...
        async def _resolve_endings(
            self,
            ns: str,
            record: MemoryRecord,
            scope: OwnerScope,
            result: Any,
            window: Sequence[Any],
            targets: Mapping[str, Any],
        ) -> Any: ...

        async def _resolve_changes(
            self,
            ns: str,
            record: MemoryRecord,
            scope: OwnerScope,
            result: Any,
            window: Sequence[Any],
            targets: Mapping[str, Any],
        ) -> Any: ...

        async def _resolve_pending(
            self, ns: str, record: MemoryRecord, result: Any
        ) -> tuple[Any, list[MemoryRecord]]: ...

        async def _commit_job(self, ns: str, store: _Store, prepared: _Prepared) -> None: ...

        def _membership(
            self, ns: str, record_ids: Sequence[str]
        ) -> dict[str, dict[str, Any]] | None: ...

        def _storable_facts(
            self, envelopes: Sequence[Any], records: Sequence[MemoryRecord]
        ) -> list[Any]: ...

        async def _purge_window_cache(self, member_ids: Sequence[str]) -> None: ...

        def stats(self, *, reset: bool = False) -> dict[str, Any]: ...
