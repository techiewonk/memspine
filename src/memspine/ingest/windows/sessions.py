"""Opens, flushes and closes the windows of a session."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from memspine.config import constants
from memspine.derive.information.extract.online_extractor import OnlineExtractor, _flush_timeout
from memspine.derive.pipeline.stages.context import SessionClosed
from memspine.derive.pipeline.stages.knowledge.close import session_close
from memspine.derive.write import write_derived
from memspine.memories.episodic.lifecycle import session_of
from memspine.models.encoders.query.perspective import inherit_perspective_tags
from memspine.observability.logging import get_logger
from memspine.services.storage.records_port import RecordsStore
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import MemoryRecord, RecordStatus, SourceInfo
from memspine.store.scope import validate_namespace

_log = get_logger(__name__)


async def _reopen_session(eng: Any, storage: RecordsStore, ns: str, session: str | None) -> None:
    """#53: a write to a PASSIVE session reopens it (one SESSION ``active`` event
    listing its members), so the whole conversation is back in default reads."""
    if session is None:
        return
    async with eng._write_locks.setdefault(ns, asyncio.Lock()):
        passive = eng._passive_sessions.get(ns)
        records: list[MemoryRecord] | None = None
        if passive is None:  # first episodic write here since start or a sleep
            records = await storage.list_records(ns, "episodic")
            passive = {
                sid for r in records if r.scoring.passive and (sid := session_of(r)) is not None
            }
            eng._passive_sessions[ns] = passive
        if session not in passive:
            return
        if records is None:
            records = await storage.list_records(ns, "episodic")
        members = sorted(
            r.record_id
            for r in records
            if session_of(r) == session and r.status is not RecordStatus.DELETED
        )
        await eng._append_and_project(
            MemoryEvent(
                kind=EventKind.SESSION,
                namespace=ns,
                actor="system",
                payload={
                    "session_id": session,
                    "state": "active",
                    "record_ids": members,
                    "reason": "new_write",
                },
            )
        )
        passive.discard(session)
    _log.info("memory.session_reopened", namespace=ns, session_id=session)


def end_session(eng: Any, namespace: str = "default", session_id: str | None = None) -> None:
    """B0: forget a session's read ledger (``session_id=None``: the namespace's
    anonymous ledger, which no read or write ever clears on its own)."""
    key = eng._ledger_key(validate_namespace(namespace), session_id)
    eng._read_ledger.pop(key, None)
    eng._ledger_written.discard(key)


async def _window_session_closed(eng: Any, info: SessionClosed) -> dict[str, object]:
    """The session-closed hook of the window manager: the call-2 stage (a stub today)."""
    return await session_close(eng._pipeline_ctx(), info)


async def flush_windows(
    eng: Any, namespace: str | None = None, *, final: bool = True, timeout_s: float = 0.0
) -> dict[str, Any]:
    """W1: run every closed window's call now (all namespaces, or one) and return the
    write-quality counters. ``final=True`` also closes the open windows and fires the
    session-closed hook for the sessions still open: the end of a stream or a batch (the
    eval harness calls it before reads and before the sleep cycle). A no-op returning
    ``{}`` when ``write.window_extract`` is off."""
    eng._require_started()
    budget = _flush_timeout(timeout_s)
    if budget > 0 and not final:
        raise ValueError("bounded flush requires final=True")
    if eng._windows is None:
        return {}
    ns = validate_namespace(namespace) if namespace is not None else None
    return await online_extractor(eng).flush(ns, final=final, timeout_s=budget)


def online_extractor(eng: Any) -> OnlineExtractor:
    """W2-06c: the named entry for online extraction over the engine's window pipeline."""
    return OnlineExtractor(eng._windows)


async def close_session(
    eng: Any, namespace: str = "default", session_id: str | None = None
) -> dict[str, Any]:
    """W1: the real session-closed hook. Cuts the session's open window, runs the
    namespace's queued window calls in order, then fires the session-close stage (call 2:
    a stub today, it only records a ``session_closed`` MARKER). ``session_id=None``: the
    namespace's current session. Works without ``write.window_extract`` too (then only the
    stage runs, and a ``session_id`` is required)."""
    eng._require_started()
    ns = validate_namespace(namespace)
    if eng._windows is not None:
        return await eng._windows.close_session(ns, session_id)  # type: ignore[no-any-return]  # CI-GREEN: pre-existing typing debt
    if session_id is None:
        return {"status": "skipped", "reason": "no session_id and write.window_extract is off"}
    hook = await session_close(eng._pipeline_ctx(), SessionClosed(ns, session_id))
    return {"status": "ok", "session_id": session_id, "hook": hook}


async def _deposit_window_episode(
    eng: Any,
    namespace: str,
    text: str,
    parents: list[str],
    valid_from: datetime,
    window_id: str,
    *,
    require_live: Sequence[str] = (),
) -> MemoryRecord | None:
    """W1: one episode fragment through the semantic door: derived (non-privileged
    ``assistant`` role, channel ``window_episode``), parents = the cited turns, trust capped
    at the least trusted parent, screened by the firewall, never keyed (no entity or
    attribute, so the ladder ADDs it). Skipped under the lock when a parent or another turn
    of the window is no longer live (I72)."""
    storage = eng._require_started()
    ns = validate_namespace(namespace)
    sources = [r for r in [await storage.get_record(p) for p in parents] if r is not None]
    tags = ["episode_fragment", "kind:episode", f"window:{window_id}"]
    if sources and all("assistant_claim" in r.tags for r in sources):
        tags.append("assistant_claim")
    if sources and eng._perspective_options().on:
        tags.extend(t for t in inherit_perspective_tags(sources) if t not in tags)
    record = MemoryRecord(
        namespace=ns,
        memory_type="semantic",
        content=text,
        source=SourceInfo(
            role=constants.DERIVED_ROLE,
            channel=constants.WINDOW_EPISODE_CHANNEL,
            parents=list(parents),
        ),
        valid_from=valid_from,
        tags=tags,
    )
    cap = [min(r.trust for r in sources)] if sources else None
    integrity_cap = await eng._parent_trust_cap(ns, parents)
    if integrity_cap:
        cap = [*(cap or []), *integrity_cap]
    async with eng._write_locks.setdefault(ns, asyncio.Lock()):
        if await eng._derived_parents_gone(ns, [*parents, *require_live], "window_extract"):
            return None
        return await write_derived(
            eng, storage, ns, record, "semantic", "system", trust_cap=cap, site="window_episode"
        )
