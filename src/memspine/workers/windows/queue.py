"""Queue: watch turns, close windows, batch and drain the jobs."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

from memspine.core.window import Window, WindowTurn, estimate_tokens
from memspine.derive.run.backpressure import BackpressureRejected
from memspine.derive.run.call_batcher import BatchItem
from memspine.observability import tap
from memspine.observability.logging import get_logger
from memspine.ops import ledger as _ops
from memspine.services.concurrency import Priority, priority_scope
from memspine.services.storage.background_admission import background_admission_context
from memspine.store.events import fingerprint_payload
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.workers.windows.state import WindowState
from memspine.workers.windows.types import _DEFAULT_WINDOW, WINDOW_STAGE, _Job, _Open, _Store

_log = get_logger(__name__)


class QueuePart(WindowState):
    """Queue: watch turns, close windows, batch and drain the jobs."""

    async def observe(self, record: MemoryRecord, session: str | None) -> None:
        """Add one just-written episodic turn. Quarantined or instruction-flagged turns never
        enter a window (text from them is excluded from every extraction input)."""
        if self._stopped or record.quarantined or record.instruction_flag:
            return
        if record.status is not RecordStatus.ACTIVATED:
            return
        # WRITE projection stamps the canonical source snapshot sequence. Refresh the just
        # committed record here; the pre-append object passed by the caller cannot know it.
        projected = await self._get(record.record_id)
        if (
            projected is not None
            and projected.version == record.version
            and projected.content == record.content
            and projected.source == record.source
        ):
            record = projected
        self._recover_in_background()
        ns = record.namespace
        await self._restore_draft(ns)
        self._observing.add(record.record_id)
        try:
            await self._observe(record, session)
        finally:
            self._observing.discard(record.record_id)
        # RM-143 (a): membership last. Discovery treats an active membership row as "this turn
        # is in durable window state"; written before the item and the draft, a crash between
        # them made discovery skip the replay and lost the turn. Written after them, a crash
        # leaves the turn in durable work without membership, which discovery repairs.
        await self._flush_marks()
        if self._async and not self._stopped and self._outbox is not None:
            self._ensure_worker(ns, self._store(ns))

    def _staged_ids(self) -> set[str]:
        return {
            str(rid)
            for _, payload in self._staged
            for rid in payload.get("record_ids", ())  # a "closed" item has none
        }

    async def _flush_marks(self, accepted_namespaces: frozenset[str] | None = None) -> None:
        """Publish the membership of accepted turns whose work is durable now (RM-143 (a)).

        A turn still in an unaccepted staged item (deferred by backpressure) or in an observe
        that has not persisted the draft yet waits; it is published by a later flush."""
        if self._outbox is None or not self._unmarked:
            return
        if accepted_namespaces is None:
            accepted_namespaces = self._bounded_flush_names.get()
        waiting = self._staged_ids() | self._observing
        ready: dict[str, list[dict[str, Any]]] = {}
        for record_id, (ns, source) in list(self._unmarked.items()):
            if (
                accepted_namespaces is None or ns in accepted_namespaces
            ) and record_id not in waiting:
                del self._unmarked[record_id]  # claimed: a concurrent flush never marks it too
                self._marking[record_id] = False
                ready.setdefault(ns, []).append(source)
        for ns, sources in ready.items():
            try:
                await self._outbox.mark_sources(self._scope(ns), WINDOW_STAGE, sources)
            except BaseException:
                for source in sources:  # not published: a later flush tries again
                    record_id = str(source["record_id"])
                    if not self._marking.pop(record_id, False):
                        self._unmarked[record_id] = (ns, source)
                raise
            for source in sources:
                record_id = str(source["record_id"])
                if self._marking.pop(record_id, False):
                    # forgotten while the membership was being written: its erase found no
                    # row to fence, so fence the row just written
                    await self._outbox.erase_source(self._scope(ns), WINDOW_STAGE, record_id)

    async def _observe(self, record: MemoryRecord, session: str | None) -> None:
        ns = record.namespace
        if self._outbox is not None:
            self._unmarked[record.record_id] = (ns, self._source_of(record))
        store = self._store(ns)
        # The turn's own session is its window's (None in the default window, RM-163); the
        # session-closed bookkeeping keeps the message's session either way.
        key, conversation_id, turn_session = await self._window_key(record, session)
        if turn_session is not None or key != _DEFAULT_WINDOW:
            session = turn_session
        win = self._window(store, key)
        if conversation_id is not None:
            win.conversation_id = conversation_id
        vector: list[float] | None = None
        if self._embed is not None and self.settings.topic_k > 0.0:
            try:
                vector = (await self._embed([record.content]))[0]
            except Exception as exc:  # the topic boundary is an enhancer, never a gate
                _log.warning("window.embed_failed", error=str(exc))
        turn = WindowTurn(
            record_id=record.record_id,
            text=record.content,
            session=turn_session,
            when=record.valid_from,
            vector=vector,
            tokens=estimate_tokens(record.content),
        )
        self._counts["turns"] += 1
        win.sources[record.record_id] = (
            record.version,
            fingerprint_payload({"content": record.content}),
        )
        self._draft_upsert(ns, win, turn)
        # DS-06/DS-07: only this turn's own window is cut; another conversation or session of
        # the namespace is never flushed or closed by it.
        for window in win.segmenter.add(turn):
            self._enqueue(ns, store, window, win)
        win.session = turn_session
        if session is not None:
            store.session_windows.setdefault(session, 0)
            store.open_sessions[session] = None
            store.last_session = session
        self._prune(store, win)
        if key in store.windows:
            self._arm_idle(ns, store, win)
        # The workers wake after the membership is published (``observe``): a worker woken
        # here would meet the source fence for this turn and stop until the next write.
        await self._persist_staged(wake=False)
        await self._persist_draft(ns, store)

    def _enqueue(self, ns: str, store: _Store, window: Window, win: _Open) -> None:
        snapshots = [
            {
                "record_id": record_id,
                "source_version": win.sources[record_id][0],
                "content_hash": win.sources[record_id][1],
            }
            for record_id in window.record_ids
            if record_id in win.sources
        ]
        for record_id in window.record_ids:
            self._draft_delete(ns, (win.key, record_id))
            win.sources.pop(record_id, None)
        if self._outbox is not None:
            self._staged.append(
                (
                    ns,
                    {
                        "kind": "window",
                        "_staging_id": uuid4().hex,
                        "window_key": win.key,
                        "session": window.session,
                        "conversation_id": win.conversation_id,
                        "reason": window.reason,
                        "record_ids": window.record_ids,
                        "source_snapshots": snapshots,
                        **(
                            {"tokens": window.tokens, "staged_at": self._clock()}
                            if self._batcher is not None
                            else {}
                        ),
                    },
                )
            )
        else:
            job = _Job(
                ns,
                window=window,
                members=frozenset(window.record_ids),
                conversation_id=win.conversation_id,
                tokens=window.tokens,
                queued_at=self._clock(),
            )
            store.queue.append(job)
        self._counts["windows"] += 1
        self._reasons[window.reason] += 1
        if self._seg is not None and tap.enabled():
            tap.event(
                "write.segment.cut",
                reason=window.reason,
                turns=len(window.turns),
                tokens=window.tokens,
                grown=len(window.turns) > self.settings.max_turns,
            )
        if tap.enabled():
            tap.event(
                "write.window.cut",
                reason=window.reason,
                turns=len(window.turns),
                tokens=window.tokens,
                session=window.session,
                queued=len(store.queue),
            )
        if window.session is not None:
            store.session_windows[window.session] += 1
        if self._async and self._outbox is None:
            self._ensure_worker(ns, store)

    def _enqueue_closed(self, ns: str, store: _Store, session: str) -> None:
        if self._outbox is not None:
            self._staged.append(
                (
                    ns,
                    {
                        "kind": "closed",
                        "_staging_id": uuid4().hex,
                        "session": session,
                        # the count travels with the item: the in-memory tally dies with the process
                        "windows": store.session_windows.pop(session, 0),
                    },
                )
            )
        else:
            store.queue.append(_Job(ns, closed_session=session))
        if self._async and self._outbox is None:
            self._ensure_worker(ns, store)

    async def _persist_staged(
        self,
        *,
        force: bool = False,
        wake: bool = True,
        namespace: str | None = None,
        accepted_namespaces: frozenset[str] | None = None,
    ) -> None:
        """Durably hand off every cut before promotion and before deleting its draft rows.
        A rejected cut remains in the staged stream and is retried in order through normal
        admission. The staging ID and atomic promotion marker settle unknown acknowledgments."""
        if self._outbox is None:
            return
        if accepted_namespaces is None:
            accepted_namespaces = self._bounded_flush_names.get()
        deferred_s: float | None = None
        promoted: set[str] = set()
        async with self._persist_lock:
            if self._staged:
                # One transaction per scope. Keep memory staging until the write is known
                # durable; a cancelled thread can finish afterward and the IDs dedupe retry.
                if accepted_namespaces is None:
                    staged, self._staged = self._staged, []
                else:
                    staged = [item for item in self._staged if item[0] in accepted_namespaces]
                    self._staged = [
                        item for item in self._staged if item[0] not in accepted_namespaces
                    ]
                try:
                    for ns in dict.fromkeys(ns for ns, _ in staged):
                        payloads = [payload for item_ns, payload in staged if item_ns == ns]
                        await self._outbox.stage_items(self._scope(ns), WINDOW_STAGE, payloads)
                except BaseException:
                    self._staged = staged + self._staged
                    raise
            for scope in self._outbox.staged_scopes(WINDOW_STAGE):
                if namespace is not None and scope.owner != namespace:
                    continue
                if accepted_namespaces is not None and scope.owner not in accepted_namespaces:
                    continue
                for offset, payload in self._outbox.staged_items(scope, WINDOW_STAGE):
                    try:
                        if await self._outbox.promote_staged(
                            scope, WINDOW_STAGE, offset, payload, force=force
                        ):
                            promoted.add(scope.owner)
                    except BackpressureRejected as rejected:
                        self._counts["windows_deferred_backpressure"] += 1
                        deferred_s = rejected.receipt.retry_after_s
                        break  # preserve order within this namespace
        if self._async and not self._stopped:
            if wake:
                for ns in promoted:
                    self._ensure_worker(ns, self._store(ns))
            if deferred_s is not None:
                self._retry_persist_later(deferred_s)

    def _retry_persist_later(self, delay_s: float) -> None:
        """Offer the deferred (backpressured) items again after the receipt's retry time."""
        if self._persist_retry is not None and not self._persist_retry.done():
            return
        loop = asyncio.get_running_loop()

        async def again() -> None:
            await asyncio.sleep(max(delay_s, 0.01))
            self._persist_retry = None
            if not self._stopped:
                await self._persist_staged()
                await self._flush_marks()

        self._persist_retry = loop.create_task(again(), context=background_admission_context())

    # -- timers and workers ---------------------------------------------------------------

    def _arm_idle(self, ns: str, store: _Store, win: _Open) -> None:
        """(Re)arm the idle timer of one window; a write to another window never touches it."""
        win.touch += 1
        if not self._async or self.settings.idle_s <= 0.0:
            return
        if win.idle is not None:
            win.idle.cancel()
        token = win.touch
        loop = asyncio.get_running_loop()
        win.idle = loop.call_later(
            self.settings.idle_s,
            lambda: loop.create_task(
                self._idle_cut(ns, store, win, token), context=background_admission_context()
            ),
            context=background_admission_context(),
        )

    async def _idle_cut(self, ns: str, store: _Store, win: _Open, token: int) -> None:
        if self._stopped or token != win.touch:
            return  # a later write to this window re-armed its timer
        win.idle = None
        window = win.segmenter.close("idle")
        self._prune(store, win)
        if window is not None:
            self._enqueue(ns, store, window, win)
            await self._persist_staged()
            await self._persist_draft(ns, store)
            await self._flush_marks()

    def _ensure_worker(self, ns: str, store: _Store) -> None:
        if store.worker is not None and not store.worker.done():
            return

        async def run() -> None:
            await self._drain(ns, store)

        with priority_scope(Priority.DERIVE):  # RT-02: window work is background derive
            store.worker = asyncio.get_running_loop().create_task(
                run(), context=background_admission_context()
            )

    async def _drain(self, ns: str, store: _Store, *, final: bool = False) -> dict[str, int]:
        """Run what is queued. ``final`` (a flush, a session close) never holds a window back
        for company (W2-05 batching); the background worker does, up to the batch age."""
        totals = {"steps": 0, "items": 0, "holes": 0}
        if self._outbox is not None:
            if self._batcher is not None and not final and not self._outbox_batch_ready(ns, store):
                return totals
            scope = self._scope(ns)
            while True:
                report = await self._outbox.drain(scope)
                totals["steps"] += report.jobs
                totals["items"] += report.items
                totals["holes"] += report.holes
                before = len(self._outbox.staged_items(scope, WINDOW_STAGE))
                if not before:
                    break
                await self._persist_staged(namespace=ns)
                if len(self._outbox.staged_items(scope, WINDOW_STAGE)) == before:
                    break  # still rejected: the retry timer or next drain offers it later
            if not self._staged:
                await self._outbox.prune_promoted_staged(scope, WINDOW_STAGE)
            return totals
        async with store.run_lock:
            while store.queue and not self._stopped:
                if self._batcher is not None:
                    jobs = self._take_batch(ns, store, final)
                    if jobs is None:
                        return totals  # held: the timer (or the next window) wakes the worker
                    if len(jobs) > 1:
                        await self._drain_batch(ns, store, jobs)
                        continue
                    job = jobs[0]
                    store.queue.remove(job)
                else:
                    job = store.queue.popleft()
                store.inflight = job
                try:
                    if job.closed_session is not None:
                        with tap.request("job", stage="window_session_closed"):
                            await self._session_closed(ns, store, job.closed_session)
                    else:
                        with (
                            tap.request("job", stage="window_extract"),
                            _ops.stage("write", "window_extract"),
                        ):
                            await self._run_job(ns, store, job)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # one bad window never stops the queue
                    self._counts["jobs_failed"] += 1
                    tap.event("write.window.job_failed", error=type(exc).__name__)
                    _log.warning("window.job_failed", namespace=ns, error=str(exc), exc_info=True)
                finally:
                    store.inflight = None
        return totals

    def _outbox_batch_ready(self, ns: str, store: _Store) -> bool:
        """Background drain gate (outbox mode): False holds the queued windows for company."""
        assert self._batcher is not None
        items, sentinel = self._outbox_items(ns, None)
        if not items:
            return True
        now = self._clock()
        if self._batcher.plan(items, now, final=sentinel):
            return True
        self._hold(ns, store, items, now)
        return False

    def _take_batch(self, ns: str, store: _Store, final: bool) -> list[_Job] | None:
        """In-memory mode: the next jobs to run (one job, a session-closed sentinel, or a batch of
        windows), or None when the queued windows are held for company."""
        assert self._batcher is not None
        head = store.queue[0]
        if head.closed_session is not None:
            return [head]
        items: list[BatchItem] = []
        sentinel = False
        for job in store.queue:
            if job.closed_session is not None:
                sentinel = True
                break
            items.append(
                BatchItem((ns, job.conversation_id), job, max(job.tokens, 1), job.queued_at)
            )
        now = self._clock()
        plans = self._batcher.plan(items, now, final=final or sentinel)
        if plans:
            self._batch_reason = plans[0].reason
            return [i.ref for i in plans[0].items]  # type: ignore[misc]
        self._hold(ns, store, items, now)
        return None

    def _hold(self, ns: str, store: _Store, items: list[BatchItem], now: float) -> None:
        assert self._batcher is not None
        wait = self._batcher.next_wake(items, now) or 0.0
        self._counts["batch_held"] += 1
        tap.event(
            "write.batch.held",
            windows=len(items),
            tokens=sum(i.tokens for i in items),
            wait_s=round(wait, 3),
        )
        if not self._async or self._stopped:
            return
        if store.batch_timer is not None:
            store.batch_timer.cancel()
        loop = asyncio.get_running_loop()

        def wake() -> None:
            store.batch_timer = None
            if not self._stopped:
                self._ensure_worker(ns, store)

        store.batch_timer = loop.call_later(
            max(wait, 0.01), wake, context=background_admission_context()
        )

    async def _drain_batch(self, ns: str, store: _Store, jobs: list[_Job]) -> None:
        for job in jobs:
            store.queue.remove(job)
        store.inflight_batch = list(jobs)
        try:
            with tap.request("job", stage="window_extract"), _ops.stage("write", "window_extract"):
                prepared = await self._prepare_batch(
                    ns, jobs, strict=False, reason=self._batch_reason
                )
                for ready in prepared:
                    if ready is not None:
                        await self._commit_job(ns, store, ready)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # one bad batch never stops the queue
            self._counts["jobs_failed"] += 1
            tap.event("write.window.job_failed", error=type(exc).__name__)
            _log.warning("window.job_failed", namespace=ns, error=str(exc), exc_info=True)
        finally:
            store.inflight_batch = []

    async def _run_job(self, ns: str, store: _Store, job: _Job) -> None:
        prepared = await self._prepare_job(ns, job)
        if prepared is not None:
            await self._commit_job(ns, store, prepared)
