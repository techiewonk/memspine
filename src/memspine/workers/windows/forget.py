"""Forget: remove an erased message from open windows, drafts and staged jobs."""

from __future__ import annotations

import asyncio
from typing import Any

from memspine.observability.logging import get_logger
from memspine.services.storage.background_admission import background_admission_context
from memspine.workers.windows.state import WindowState
from memspine.workers.windows.types import DISCOVERY_STAGE, WINDOW_STAGE

_log = get_logger(__name__)


class ForgetPart(WindowState):
    """Forget: remove an erased message from open windows, drafts and staged jobs."""

    def _forget_in_item(self, payload: dict[str, Any], record_id: str) -> dict[str, Any] | None:
        """A queued item loses a forgotten turn; an item left with no turn becomes a no-op."""
        if payload.get("kind") == "required_derivation":
            manifest = payload.get("manifest")
            if not isinstance(manifest, dict) or record_id not in manifest.get(
                "source_record_ids", []
            ):
                return None
            kept = [rid for rid in manifest["source_record_ids"] if rid != record_id]
            return {
                **payload,
                "manifest": {**manifest, "source_record_ids": kept},
                "erased": not kept,
            }
        ids = payload.get("record_ids")
        sources = payload.get("survivor_sources")
        source_ids = (
            [source.get("record_id") for source in sources if isinstance(source, dict)]
            if isinstance(sources, list)
            else []
        )
        if (
            payload.get("kind") not in ("window", "window_context_missing")
            or not isinstance(ids, list)
            or (record_id not in ids and record_id not in source_ids)
        ):
            return None
        self._counts["turns_dropped_forget"] += 1
        kept = [r for r in ids if r != record_id]
        if not kept:
            self._counts["windows_cancelled_forget"] += 1
            return {
                key: value
                for key, value in {
                    **payload,
                    "kind": "empty",
                    "record_ids": [],
                    "source_snapshots": [],
                }.items()
                if key != "survivor_sources"
            }
        updated = {**payload, "record_ids": kept}
        if isinstance(payload.get("source_snapshots"), list):
            updated["source_snapshots"] = [
                source
                for source in payload["source_snapshots"]
                if isinstance(source, dict) and source.get("record_id") != record_id
            ]
        if isinstance(payload.get("survivor_sources"), list):
            updated["survivor_sources"] = [
                source
                for source in payload["survivor_sources"]
                if isinstance(source, dict) and source.get("record_id") != record_id
            ]
        return updated

    # -- forget -----------------------------------------------------------------------------

    async def on_forget(self, namespace: str, record_id: str) -> None:
        """A turn was forgotten (any forget, hard or soft): it leaves the open window and every
        queued window (a window left with no turn is dropped), so no call ever sees its text; a
        window whose call is running is cancelled (its reply may restate the turn); pending
        call-1 edges that cite or cover it are dropped; cached replies for windows that held it
        are deleted."""
        self._unmarked.pop(record_id, None)  # never publish the membership of a forgotten turn
        if record_id in self._marking:
            self._marking[record_id] = True  # being published right now: fenced after the write
        if self._outbox is not None:
            pending = self._outbox.pending_items(self._scope(namespace), WINDOW_STAGE)
            self._counts["turns_dropped_forget"] += sum(
                1
                for _, payload in pending
                if payload.get("kind") == "window" and record_id in payload.get("record_ids", ())
            )
            # Advance the fence before touching queues or in-flight flags.  A
            # worker returning from inference can no longer authorize effects.
            await self._outbox.erase_source(self._scope(namespace), WINDOW_STAGE, record_id)
            if self._outbox.has_source(self._scope(namespace), DISCOVERY_STAGE, record_id):
                await self._outbox.erase_source(self._scope(namespace), DISCOVERY_STAGE, record_id)
            self._staged = [
                (ns, self._forget_in_item(payload, record_id) or payload)
                if ns == namespace
                else (ns, payload)
                for ns, payload in self._staged
            ]
            await self._persist_staged()  # an item still staged is as queued as one stored
            await self._outbox.rewrite_pending(
                self._scope(namespace), WINDOW_STAGE, lambda p: self._forget_in_item(p, record_id)
            )
            await self._outbox.rewrite_all_items(
                self._scope(namespace),
                WINDOW_STAGE,
                lambda p: self._forget_in_item(p, record_id),
            )
            await self._outbox.rewrite_all_stage_items(
                DISCOVERY_STAGE, lambda p: self._forget_in_item(p, record_id)
            )
        store = self._stores.get(namespace)
        if store is not None:
            for win in list(store.windows.values()):
                if win.segmenter.discard(record_id):
                    self._counts["turns_dropped_forget"] += 1
                    self._draft_delete(namespace, (win.key, record_id))
                    win.sources.pop(record_id, None)
                    self._prune(store, win)
            for job in list(store.queue):
                if job.window is None or record_id not in job.members:
                    continue
                job.window.turns = [t for t in job.window.turns if t.record_id != record_id]
                job.members = frozenset(job.window.record_ids)
                self._counts["turns_dropped_forget"] += 1
                if not job.window.turns:
                    store.queue.remove(job)
                    self._counts["windows_cancelled_forget"] += 1
            if store.inflight is not None and record_id in store.inflight.members:
                store.inflight.cancelled = True
            for job in store.inflight_batch:
                if record_id in job.members:
                    job.cancelled = True
            for batch in list(store.pending):
                batch.edges = [(ids, e) for ids, e in batch.edges if record_id not in ids]
                if record_id in batch.covered:
                    batch.covered.remove(record_id)
                if not batch.covered and not batch.edges:
                    store.pending.remove(batch)
            await self._persist_draft(namespace, store)
        await self._forget_in_stored_draft(namespace, record_id)
        for ready in self._prefetched.values():  # W2-05: a batched call's results, not committed
            if ready is not None and record_id in ready.job.members:
                ready.job.cancelled = True
        if self._prepass is not None:  # RM-154: hints cached from the forgotten source go too
            self._prepass.forget_records(namespace, [record_id])
        keys = self._keys_by_record.pop(record_id, set())
        if self._cache is not None:
            for key in keys:
                try:
                    await self._cache.delete(key)
                except Exception as exc:  # best effort; the entry is only a cached reply
                    _log.warning("window.cache_purge_failed", error=str(exc))
        if self._async and self._outbox is not None:
            # The survivor intent is durable already; wake reconciliation after the forget hook
            # returns so it can become a job without holding the namespace write lock.
            if self._startup_forget_wakes_deferred:
                self._deferred_forget_wake_namespaces.add(namespace)
            else:
                self._wake_after_forget(namespace)

    def begin_startup_forget_cleanup(self) -> None:
        """Keep survivor reconciliation asleep until accepted cap cleanup is complete."""
        if self._startup_forget_wakes_deferred:
            raise RuntimeError("window startup forget cleanup is already active")
        self._startup_forget_wakes_deferred = True

    def end_startup_forget_cleanup(self, *, completed: bool) -> None:
        """Release durable survivor work only after the startup cleanup barrier."""
        self._startup_forget_wakes_deferred = False
        namespaces = tuple(sorted(self._deferred_forget_wake_namespaces))
        self._deferred_forget_wake_namespaces.clear()
        if completed:
            for namespace in namespaces:
                self._wake_after_forget(namespace)

    def _wake_after_forget(self, namespace: str) -> None:
        assert self._outbox is not None
        task = asyncio.get_running_loop().create_task(
            self._outbox.drain(self._scope(namespace)),
            context=background_admission_context(),
        )
        self._wake_tasks.add(task)
        task.add_done_callback(self._wake_tasks.discard)

    async def _forget_in_stored_draft(self, namespace: str, record_id: str) -> None:
        """ADR-095 (window drafts): delete every stored draft row of the turn (its id, content
        hash and window metadata), restored or not: a namespace whose draft was not restored
        yet (a forget is the first thing a restarted engine does there) keeps the turn only in
        the stored rows. Under the restore lock, so a concurrent first write restores the
        purged draft, never the old one."""
        if self._outbox is None or not hasattr(self._outbox, "delete_draft_record"):
            return
        async with self._restore_lock, self._draft_lock:
            deleted = await self._outbox.delete_draft_record(
                self._scope(namespace), WINDOW_STAGE, record_id
            )
            known = self._draft_rows.get(namespace)
            if known is not None:
                for key in self._draft_keys_by_record.get(namespace, {}).get(record_id, ()):
                    known.pop(key, None)
            pending = self._draft_pending.get(namespace)
            if pending is not None:
                for key in self._draft_keys_by_record.get(namespace, {}).get(record_id, ()):
                    pending.pop(key, None)
            self._draft_keys_by_record.get(namespace, {}).pop(record_id, None)
        if deleted and namespace not in self._draft_restored:
            self._counts["turns_dropped_forget"] += 1
