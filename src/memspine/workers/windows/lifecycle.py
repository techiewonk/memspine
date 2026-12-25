"""Lifecycle: flush, close a session, recover and stop."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from memspine.derive.information.extract.online_extractor import _flush_timeout
from memspine.derive.pipeline.stages.context import SessionClosed
from memspine.services.storage.background_admission import background_admission_context
from memspine.workers.windows.state import WindowState
from memspine.workers.windows.types import _STOP_GRACE_S, DISCOVERY_STAGE, WINDOW_STAGE, _Store


class LifecyclePart(WindowState):
    """Lifecycle: flush, close a session, recover and stop."""

    async def drain_durable(self, namespace: str | None = None) -> dict[str, int]:
        """Drain persisted discovery/window work through the normal staged handoff path.

        Used by the CLI; it does not close open windows or sessions. An explicit
        namespace stays scoped, while an all-scope drain discovers stored rows even
        when this process has not observed that namespace yet.
        """
        if self._outbox is None:
            raise RuntimeError("durable window drain requires an outbox")
        await self._await_recovery()
        await self._persist_staged(namespace=namespace)
        if namespace is None:
            outbox = self._outbox
            names = dict.fromkeys(
                [
                    *self._stores,
                    *(scope.owner for scope in outbox.staged_scopes(WINDOW_STAGE)),
                    *(scope.owner for scope in outbox.store.item_scopes(DISCOVERY_STAGE)),
                    *(scope.owner for scope in outbox.store.item_scopes(WINDOW_STAGE)),
                    *(scope.owner for scope in outbox.store.hole_scopes(DISCOVERY_STAGE)),
                    *(scope.owner for scope in outbox.store.hole_scopes(WINDOW_STAGE)),
                    *(scope.owner for scope, _ in outbox.store.live_scopes()),
                ]
            )
        else:
            names = {namespace: None}
        totals = {"steps": 0, "items": 0, "holes": 0}
        for ns in names:
            report = await self._drain(ns, self._store(ns), final=True)
            for key in totals:
                totals[key] += report[key]
        return totals

    async def recover_inline_resolver(self, namespace: str | None = None) -> int:
        """Reconcile accepted inline canonical WRITE intents without re-extracting text.

        Called from an awaited startup hook before serving, and from explicit
        flush. The canonical claim is the durable pending-work queue in this mode.
        """
        # Persisted inline intents remain inline obligations after a config
        # change enables the outbox. The current worker mode cannot erase them.
        if self._resolver is None or self._list_resolver_claims is None:
            return 0
        namespaces = (
            [namespace]
            if namespace is not None
            else await self._list_namespaces()
            if self._list_namespaces is not None
            else []
        )
        total = 0
        for ns in namespaces:
            for claim in await self._list_resolver_claims(ns):
                total += await self._resolver.project_inline_claim(ns, claim)
        return total

    async def flush(
        self, namespace: str | None = None, *, final: bool = True, timeout_s: float = 0.0
    ) -> dict[str, Any]:
        """Process every closed window now. ``final`` also closes the open ones (and fires the
        session-closed hook for the sessions still open): the end of a stream or a batch."""
        budget = _flush_timeout(timeout_s)
        if budget > 0:
            if not final:
                raise ValueError("bounded flush requires final=True")
            if self._outbox is None:
                raise ValueError("bounded flush requires a durable outbox")
            return await self._flush_final_durable_bounded(namespace, budget)
        if final and self._outbox is not None:
            return await self._flush_final_durable(namespace)
        await self.recover_inline_resolver(namespace)
        if self._outbox is not None:
            await self._await_recovery()
        if namespace is not None:
            await self._restore_draft(namespace)
        await self._persist_staged(force=final, namespace=namespace)
        names = [namespace] if namespace is not None else list(self._stores)
        for ns in names:
            store = self._stores.get(ns)
            if store is None:
                if self._outbox is not None:
                    store = self._store(ns)
                else:
                    continue
            for win in store.windows.values():
                if win.idle is not None:
                    win.idle.cancel()
                    win.idle = None
            if final:
                for win in list(store.windows.values()):
                    window = win.segmenter.close("flush")
                    if window is not None:
                        self._enqueue(ns, store, window, win)
                    self._prune(store, win)
                for session in list(store.open_sessions):
                    self._enqueue_closed(ns, store, session)
                store.open_sessions.clear()
                store.last_session = None
                await self._persist_staged(force=True, namespace=ns)  # explicit flush
                await self._persist_draft(ns, store)
                await self._flush_marks()
            if store.worker is not None and not store.worker.done():
                await asyncio.shield(store.worker)
            await self._drain(ns, store, final=True)
        if self._outbox is not None and namespace is None:
            await self._outbox.drain()  # leftovers of namespaces not seen since start
        elif self._outbox is None:
            await self.recover_inline_resolver(namespace)
        return self.stats()

    async def _flush_final_durable(self, namespace: str | None) -> dict[str, Any]:
        """Close one finite discovery prefix and its resulting finite window prefix.

        D is captured once after draft/staged acceptance, before any drain lock or
        worker wait. W is captured once after D's observer and the final close
        persist their work. Later arrivals remain for a later caller.

        One failed item never stops the rest: every other window is still closed and
        run, and ``frontier_pending`` names the first stage that kept unsettled work.
        """
        outbox = self._outbox
        assert outbox is not None
        pending: str | None = None
        await self.recover_inline_resolver(namespace)
        await self._await_recovery()
        if namespace is not None:
            await self._restore_draft(namespace)
        await self._persist_staged(force=True, namespace=namespace)
        names = (
            [namespace]
            if namespace is not None
            else list(
                dict.fromkeys(
                    [
                        *self._stores,
                        *(scope.owner for scope in outbox.staged_scopes(WINDOW_STAGE)),
                        *(scope.owner for scope in outbox.store.item_scopes(DISCOVERY_STAGE)),
                        *(scope.owner for scope in outbox.store.item_scopes(WINDOW_STAGE)),
                        *(scope.owner for scope in outbox.store.hole_scopes(DISCOVERY_STAGE)),
                        *(scope.owner for scope in outbox.store.hole_scopes(WINDOW_STAGE)),
                        *(scope.owner for scope, _ in outbox.store.live_scopes()),
                    ]
                )
            )
        )
        discovery = {ns: outbox.store.last_offset(self._scope(ns), DISCOVERY_STAGE) for ns in names}
        for ns, through in discovery.items():
            if not await self._drain_prefix(ns, DISCOVERY_STAGE, through):
                pending = pending or "discovery"
        for ns in names:
            store = self._store(ns)
            for win in store.windows.values():
                if win.idle is not None:
                    win.idle.cancel()
                    win.idle = None
            for win in list(store.windows.values()):
                window = win.segmenter.close("flush")
                if window is not None:
                    self._enqueue(ns, store, window, win)
                self._prune(store, win)
            for session in list(store.open_sessions):
                self._enqueue_closed(ns, store, session)
            store.open_sessions.clear()
            store.last_session = None
            await self._persist_staged(force=True, namespace=ns)
            await self._persist_draft(ns, store)
            await self._flush_marks()
        window_targets = {
            ns: outbox.store.last_offset(self._scope(ns), WINDOW_STAGE) for ns in names
        }
        for ns, through in window_targets.items():
            if not await self._drain_prefix(ns, WINDOW_STAGE, through):
                pending = pending or "window"
        return self.stats() if pending is None else {**self.stats(), "frontier_pending": pending}

    async def _drain_prefix(self, namespace: str, stage: str, through: int) -> bool:
        """Run one fixed prefix to the end for an unbounded flush; True when it settled.

        Waits for a drain that is already running in this process, then retries failed
        items once: a single failed model call must not cost the caller its facts.
        """
        outbox = self._outbox
        assert outbox is not None
        for _ in range(2):
            report = await outbox.drain_through(self._scope(namespace), stage, through, wait=True)
            if self._frontier_settled(namespace, stage, through):
                return True
            if report.fenced:
                break  # an erasure moved the source: the next flush derives it again
        return False

    async def _flush_final_durable_bounded(
        self, namespace: str | None, timeout_s: float
    ) -> dict[str, Any]:
        """Finish a fixed discovery prefix D, then capture and finish one window prefix W.

        N and D are captured before the first await. The selected namespaces are
        closed and persisted after D settles, so turns and staged window items
        admitted there before that handoff can be included. W is captured once
        after the handoff; later W offsets never extend this caller's target.
        """
        outbox = self._outbox
        assert outbox is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        # Freeze the selected namespace set N and discovery cut D before an awaited
        # helper can admit work. This is not a source-at-entry cut within N: the
        # later close/persist handoff may include intervening turns and W items.
        names = (
            [namespace]
            if namespace is not None
            else list(
                dict.fromkeys(
                    [
                        *self._stores,
                        *(ns for ns, _ in self._staged),
                        *(ns for ns, _ in self._unmarked.values()),
                        *(scope.owner for scope in outbox.staged_scopes(WINDOW_STAGE)),
                        *(scope.owner for scope in outbox.store.item_scopes(DISCOVERY_STAGE)),
                        *(scope.owner for scope in outbox.store.item_scopes(WINDOW_STAGE)),
                        *(scope.owner for scope in outbox.store.hole_scopes(DISCOVERY_STAGE)),
                        *(scope.owner for scope in outbox.store.hole_scopes(WINDOW_STAGE)),
                        *(scope.owner for scope, _ in outbox.store.live_scopes()),
                    ]
                )
            )
        )
        accepted_namespaces = frozenset(names)
        discovery = {ns: outbox.store.last_offset(self._scope(ns), DISCOVERY_STAGE) for ns in names}
        phase = "recovery"
        scope_token = self._bounded_flush_names.set(accepted_namespaces)
        try:
            async with asyncio.timeout_at(deadline):
                for ns in names:
                    await self.recover_inline_resolver(ns)
                    await self._restore_draft(ns)
                    await self._persist_staged(
                        force=True, namespace=ns, accepted_namespaces=accepted_namespaces
                    )
                recovery = self._recover_task
                if recovery is not None:
                    try:
                        await asyncio.shield(recovery)
                    except asyncio.CancelledError:
                        if recovery.cancelled():
                            return {**self.stats(), "frontier_pending": "recovery"}
                        raise
                    except Exception:
                        return {**self.stats(), "frontier_pending": "recovery"}
                self._recovered = True
                phase = "discovery"
                for ns, through in discovery.items():
                    await outbox.wait_targets(
                        self._scope(ns),
                        {DISCOVERY_STAGE: through},
                        max(0.0, deadline - loop.time()),
                    )
                    if not self._frontier_settled(ns, DISCOVERY_STAGE, through):
                        return {**self.stats(), "frontier_pending": phase}
                phase = "window"
                for ns in names:
                    store = self._store(ns)
                    for win in store.windows.values():
                        if win.idle is not None:
                            win.idle.cancel()
                            win.idle = None
                    for win in list(store.windows.values()):
                        window = win.segmenter.close("flush")
                        if window is not None:
                            self._enqueue(ns, store, window, win)
                        self._prune(store, win)
                    for session in list(store.open_sessions):
                        self._enqueue_closed(ns, store, session)
                    store.open_sessions.clear()
                    store.last_session = None
                    await self._persist_staged(
                        force=True, namespace=ns, accepted_namespaces=accepted_namespaces
                    )
                    await self._persist_draft(ns, store)
                    await self._flush_marks(accepted_namespaces)
                # Capture W only after D observation and the selected close/persist
                # handoff. Work admitted above W remains for a later caller.
                window_targets = {
                    ns: outbox.store.last_offset(self._scope(ns), WINDOW_STAGE) for ns in names
                }
                for ns, through in window_targets.items():
                    await outbox.wait_targets(
                        self._scope(ns),
                        {WINDOW_STAGE: through},
                        max(0.0, deadline - loop.time()),
                    )
                    if not self._frontier_settled(ns, WINDOW_STAGE, through):
                        return {**self.stats(), "frontier_pending": phase}
                return self.stats()
        except TimeoutError:
            return {**self.stats(), "frontier_pending": phase}
        finally:
            self._bounded_flush_names.reset(scope_token)

    def _frontier_settled(self, namespace: str, stage: str, through: int) -> bool:
        outbox = self._outbox
        assert outbox is not None
        if through < 0:
            return True
        progress = outbox.book.progress(self._scope(namespace), stage)
        return progress.watermark >= through and not any(
            hole.offset <= through and not hole.waived for hole in progress.holes
        )

    async def close_session(self, namespace: str, session_id: str | None = None) -> dict[str, Any]:
        """The session-closed hook: cut the open window of ``session_id`` (default: the
        namespace's current session), process the namespace's queue in order, fire the call-2
        interface once. Returns what the hook returned."""
        await self._restore_draft(namespace)
        store = self._stores.get(namespace)
        if store is None:
            return {"status": "skipped", "reason": "no window state for this namespace"}
        session = session_id if session_id is not None else store.last_session
        if session is None:
            return {"status": "skipped", "reason": "no open session"}
        # Only the windows of this session are cut; every other window stays open.
        for win in list(store.windows.values()):
            open_turns = win.segmenter.open_turns
            if open_turns and open_turns[-1].session == session:
                window = win.segmenter.close("session_end")
                if window is not None:
                    self._enqueue(namespace, store, window, win)
                self._prune(store, win)
        store.open_sessions.pop(session, None)
        if store.last_session == session:
            store.last_session = next(reversed(store.open_sessions), None)
        before = self._counts["sessions_closed"]
        self._enqueue_closed(namespace, store, session)
        await self._persist_staged(force=True, namespace=namespace)
        await self._persist_draft(namespace, store)
        await self._flush_marks()
        if store.worker is not None and not store.worker.done():
            await asyncio.shield(store.worker)
        await self._drain(namespace, store, final=True)
        return {
            "status": "ok",
            "session_id": session,
            "closed": self._counts["sessions_closed"] - before,
            "hook": self.closed_results.get((namespace, session)),
        }

    async def _session_closed(
        self, ns: str, store: _Store, session: str, windows: int | None = None
    ) -> None:
        info = SessionClosed(
            namespace=ns,
            session_id=session,
            windows=store.session_windows.pop(session, 0) if windows is None else windows,
        )
        self._counts["sessions_closed"] += 1
        if self._on_closed is not None:
            self.closed_results[(ns, session)] = await self._on_closed(info)
            while len(self.closed_results) > 100:  # the last few, for close_session's reply
                self.closed_results.pop(next(iter(self.closed_results)))

    async def stop(self) -> None:
        """Settle owned native work before returning, including when callers cancel."""
        self._stopped = True
        if self._outbox is not None:
            self._outbox.request_stop()
        task = self._stop_task
        if task is not None and task.done():
            try:
                task.result()
            except BaseException:
                # A failed cleanup kept its providers open; a later stop may retry.
                task = None
        if task is None:
            task = asyncio.create_task(self._stop_inner(), context=background_admission_context())
            self._stop_task = task
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
            except BaseException:
                break
        # A native failure takes precedence over caller cancellation. The task
        # has settled all resources it could before either error is returned.
        task.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _stop_inner(self) -> None:
        """Cancel timers and workers. Windows still queued are abandoned (counted)."""
        if self._outbox is not None:
            if self._readiness_stages:
                await asyncio.gather(
                    *tuple(self._readiness_stages.values()), return_exceptions=True
                )
                self._readiness_stages.clear()
            stop_error: BaseException | None = None
            try:
                await self._persist_staged()
            except BaseException as exc:
                stop_error = exc
            # ER-10: stop admission before waiting, then join recovery through
            # its native claim result and lease bookkeeping before store close.
            # A failed stop or recovery keeps the outbox open for retry.
            try:
                await self._outbox.stop(_STOP_GRACE_S)
            except BaseException as exc:
                if stop_error is None:
                    stop_error = exc
            if self._recover_task is not None:
                try:
                    await asyncio.shield(self._recover_task)
                except BaseException as exc:
                    if stop_error is None:
                        stop_error = exc
            if stop_error is not None:
                raise stop_error
            if self._wake_tasks:
                await asyncio.gather(*tuple(self._wake_tasks), return_exceptions=True)
        self._prefetched.clear()
        for store in self._stores.values():
            for win in store.windows.values():
                if win.idle is not None:
                    win.idle.cancel()
            if store.batch_timer is not None:
                store.batch_timer.cancel()
                store.batch_timer = None
            if store.worker is not None and not store.worker.done():
                # let the job in hand finish its writes (the drain loop stops after it), but
                # never wait on a stuck model call for long
                await asyncio.wait({store.worker}, timeout=_STOP_GRACE_S)
                if not store.worker.done():
                    store.worker.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await store.worker
            self._counts["jobs_abandoned"] += sum(1 for j in store.queue if j.window is not None)
            store.queue.clear()
        if self._outbox is not None:
            self._counts["jobs_persisted"] += self._outbox.depth()
            self._outbox.close()
        if self._env is not None:
            self._env.ledger.close()

    # -- outbox (F-04) ----------------------------------------------------------------------

    def _recover_in_background(self) -> None:
        """First write of a process: resume leftovers of the last run (async mode only; in batch
        mode ``flush`` drains everything, as for a fresh queue)."""
        if self._recovered or self._outbox is None or self._stopped:
            return
        self._recovered = True
        if self._async:
            outbox = self._outbox

            async def recover() -> Any:
                # Scheduling can precede stop while first execution follows it.
                # Do not let outbox.start reset the synchronous stop request.
                if self._stopped:
                    return None
                return await outbox.start()

            self._recover_task = asyncio.get_running_loop().create_task(
                recover(), context=background_admission_context()
            )

    async def _await_recovery(self) -> None:
        self._recovered = True
        task = self._recover_task
        if task is not None:
            await asyncio.shield(task)
