"""Drafts: save and restore open windows so a restart loses nothing."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from memspine.core.window import Window, WindowTurn
from memspine.observability import tap
from memspine.observability.logging import get_logger
from memspine.store.events import fingerprint_payload
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.workers.windows.state import WindowState
from memspine.workers.windows.types import (
    _DEFAULT_WINDOW,
    WINDOW_STAGE,
    _DraftChange,
    _Open,
    _Store,
)

_log = get_logger(__name__)


class DraftPart(WindowState):
    """Drafts: save and restore open windows so a restart loses nothing."""

    async def _restore_draft(self, namespace: str) -> None:
        """Restore an incomplete window once per namespace after a restart.

        RM-143 (b): the namespace counts as restored only once the draft and its turns were
        read; a transient error leaves it unrestored, so the next call tries again."""
        if (
            self._outbox is None
            or not hasattr(self._outbox, "load_draft")
            or namespace in self._draft_restored
        ):
            return
        async with self._restore_lock:  # two first writes must not restore the draft twice
            if namespace not in self._draft_restored:
                await self._restore_draft_once(namespace)

    async def _restore_draft_once(self, namespace: str) -> None:
        """ADR-090 item 2: the draft holds the open turns of every window of the namespace,
        each with its window key, session, conversation, source version and content hash. A
        turn whose record changed since (another version or content) is never used from the
        draft: it is refreshed, i.e. observed again from the current record."""
        assert self._outbox is not None
        payload = await self._outbox.load_draft(self._scope(namespace), WINDOW_STAGE)
        if not payload:
            self._draft_restored.add(namespace)
            return
        by_key: dict[str, list[tuple[WindowTurn, dict[str, Any]]]] = {}
        stale: list[tuple[MemoryRecord, str | None]] = []
        stored: dict[tuple[str, str], tuple[int, tuple[Any, ...]]] = {}
        invalid: set[tuple[str, str]] = set()
        staged_sources = self._outbox.staged_sources(self._scope(namespace), WINDOW_STAGE)
        for item in payload.get("turns", []):
            seq = int(item.get("seq") or 0)
            self._draft_seq = max(self._draft_seq, seq)
            row_key = (str(item.get("window_key") or _DEFAULT_WINDOW), str(item["record_id"]))
            # every stored row is known, so the first persist deletes the ones not kept
            stored[row_key] = (seq, ())
            record = await self._get(str(item["record_id"]))
            if record is None or record.status is not RecordStatus.ACTIVATED:
                invalid.add(row_key)
                continue
            if staged_sources.get(record.record_id) == (
                record.version,
                fingerprint_payload({"content": record.content}),
            ):
                invalid.add(row_key)
                continue  # a cut survived, but its old open draft had not yet been deleted
            if item.get("source_version") != record.version or item.get(
                "content_hash"
            ) != fingerprint_payload({"content": record.content}):
                invalid.add(row_key)
                stale.append((record, item.get("session")))
                continue
            when = item.get("when")
            turn = WindowTurn(
                record_id=record.record_id,
                text=record.content,
                session=item.get("session"),
                when=datetime.fromisoformat(when) if isinstance(when, str) else record.valid_from,
                tokens=int(item.get("tokens", 0)),
            )
            by_key.setdefault(row_key[0], []).append((turn, item))
            stored[row_key] = (  # the row as the next persist would write it: left unchanged
                seq,
                (
                    turn.session,
                    item.get("conversation_id") or None,
                    record.version,
                    item["content_hash"],
                    turn.when,
                    turn.tokens,
                ),
            )
        current = payload.get("policy_revision") == self._policy_revision
        if current:  # RM-163: the draft stores no vectors; the topic boundary needs them back
            await self._embed_restored([turn for entries in by_key.values() for turn, _ in entries])
        # Every read succeeded: from here the turns live in memory, so a second restore
        # would add them twice.
        self._draft_restored.add(namespace)
        self._draft_rows[namespace] = stored
        keys_by_record = self._draft_keys_by_record.setdefault(namespace, {})
        for draft_key in stored:
            keys_by_record.setdefault(draft_key[1], set()).add(draft_key)
        for draft_key in invalid:
            self._draft_delete(namespace, draft_key)
        store = self._store(namespace)
        for key, entries in by_key.items():
            win = self._window(store, key)
            for turn, item in entries:
                win.sources[turn.record_id] = (int(item["source_version"]), item["content_hash"])
                win.session = turn.session
                if item.get("conversation_id"):
                    win.conversation_id = str(item["conversation_id"])
                if turn.session is not None:
                    store.open_sessions[turn.session] = None
                    store.last_session = turn.session
                    store.session_windows.setdefault(turn.session, 0)
            turns = [turn for turn, _ in entries]
            if not current:  # another policy: the restored turns are cut as they are
                self._enqueue(
                    namespace, store, Window(turns, "flush", session=turns[0].session), win
                )
            else:
                for turn in turns:
                    for closed in win.segmenter.add(turn):
                        self._enqueue(namespace, store, closed, win)
            self._prune(store, win)
            if key in store.windows:
                self._arm_idle(namespace, store, win)
        if stale:
            self._counts["draft_turns_stale"] += len(stale)
            tap.event("write.window.draft_stale", turns=len(stale))
        await self._persist_staged()
        await self._persist_draft(namespace, store)
        for record, session in stale:  # refreshed through the one canonical observer
            await self.observe(record, session if isinstance(session, str) else None)

    async def _embed_restored(self, turns: list[WindowTurn]) -> None:
        """Recompute the topic vectors of restored turns from their records' text (one batch)."""
        if not turns or self._embed is None or self.settings.topic_k <= 0.0:
            return
        try:
            vectors = await self._embed([turn.text for turn in turns])
        except Exception as exc:  # the topic boundary is an enhancer, never a gate
            _log.warning("window.embed_failed", error=str(exc))
            return
        for turn, vector in zip(turns, vectors, strict=False):
            turn.vector = vector

    def _draft_upsert(self, namespace: str, win: _Open, turn: WindowTurn) -> None:
        """Record the changed turn at its mutation site, without visiting other open turns."""
        if self._outbox is None:
            return
        key = (win.key, turn.record_id)
        version, content_hash = win.sources.get(turn.record_id, (0, ""))
        signature = (
            turn.session,
            win.conversation_id,
            version,
            content_hash,
            turn.when,
            turn.tokens,
        )
        known = self._draft_rows.setdefault(namespace, {})
        pending = self._draft_pending.setdefault(namespace, {})
        previous = pending.get(key)
        if previous is None and known.get(key, (0, ()))[1] == signature:
            return
        if key in known:
            seq = known[key][0]
        elif previous is not None and previous.row is not None:
            seq = previous.seq
        else:
            self._draft_seq += 1
            seq = self._draft_seq
        self._draft_generation += 1
        pending[key] = _DraftChange(
            self._draft_generation,
            seq,
            signature,
            {
                "record_id": turn.record_id,
                "window_key": win.key,
                "session": turn.session,
                "conversation_id": win.conversation_id,
                "source_version": version,
                "content_hash": content_hash,
                "when": turn.when.isoformat() if turn.when is not None else None,
                "tokens": turn.tokens,
                "seq": seq,
                "policy_revision": self._policy_revision,
            },
        )
        self._draft_keys_by_record.setdefault(namespace, {}).setdefault(turn.record_id, set()).add(
            key
        )

    def _draft_delete(self, namespace: str, key: tuple[str, str]) -> None:
        """A cut or erasure removes a turn, including one whose upsert is still in flight."""
        if self._outbox is None:
            return
        known = self._draft_rows.setdefault(namespace, {})
        pending = self._draft_pending.setdefault(namespace, {})
        previous = pending.get(key)
        if key not in known and key not in self._draft_inflight.get(namespace, set()):
            if previous is not None:
                del pending[key]  # the new turn never reached the draft
            self._draft_unindex(namespace, key)
            return
        self._draft_generation += 1
        pending[key] = _DraftChange(self._draft_generation, 0, None, None)
        self._draft_keys_by_record.setdefault(namespace, {}).setdefault(key[1], set()).add(key)

    def _draft_unindex(self, namespace: str, key: tuple[str, str]) -> None:
        by_record = self._draft_keys_by_record.get(namespace, {})
        keys = by_record.get(key[1])
        if keys is not None:
            keys.discard(key)
            if not keys:
                del by_record[key[1]]

    async def _persist_draft(self, namespace: str, store: _Store) -> None:
        """Atomically persist only explicit mutations, retaining failed and later deltas."""
        if self._outbox is None or not hasattr(self._outbox, "update_draft"):
            return
        async with self._draft_lock:
            known = self._draft_rows.setdefault(namespace, {})
            pending = self._draft_pending.setdefault(namespace, {})
            if not pending:
                return
            snapshot = pending.copy()
            rows = [change.row for change in snapshot.values() if change.row is not None]
            removed = [key for key, change in snapshot.items() if change.row is None]
            self._draft_inflight[namespace] = set(snapshot)
            # InlineRunner offloads update_draft to a thread. Cancelling its await does
            # not cancel that SQL transaction, so keep the draft lock until that exact
            # operation settles. Otherwise a later delete can commit first and the
            # abandoned upsert can resurrect an erased turn.
            writing = asyncio.create_task(
                self._outbox.update_draft(self._scope(namespace), WINDOW_STAGE, rows, removed)
            )
            cancelled = False
            try:
                while not writing.done():
                    try:
                        await asyncio.shield(writing)
                    except asyncio.CancelledError:
                        cancelled = True
                        if not writing.done():
                            continue  # another cancellation cannot detach the SQL worker
                written = writing.result()
                for key, change in snapshot.items():
                    if change.signature is None:
                        known.pop(key, None)
                    else:
                        known[key] = (change.seq, change.signature)
                    if pending.get(key) is change:
                        del pending[key]
                        if change.signature is None:
                            self._draft_unindex(namespace, key)
                self._counts["draft_rows_written"] += len(rows)
                self._counts["draft_rows_deleted"] += len(removed)
                self._counts["draft_bytes_written"] += int(written or 0)
            finally:
                self._draft_inflight.pop(namespace, None)
            if cancelled:
                raise asyncio.CancelledError
