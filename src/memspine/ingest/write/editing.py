"""RM-175 / ADR-107: an edited message. The new text wins and the old text becomes history.

The new text is a new record with the sender, conversation, day and audience of the message, and
the message id moves to it. What only the old text stated is closed as wrong, what the old text
closed comes back, and the new text is read like any message."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from memspine.config import constants
from memspine.core.forget_request import split_request
from memspine.exceptions import ConflictError
from memspine.ingest.message_retry import input_fingerprint
from memspine.ingest.write.writing import _caller_tags
from memspine.memories.episodic.lifecycle import session_of
from memspine.observability.logging import EVENT_WRITE, get_logger
from memspine.services.storage.intake_port import intake_ledger_of
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.store.scope import validate_namespace
from memspine.store.visibility_policy import AUTHOR_PREFIX, written_by
from memspine.trust.pipeline.erasure_state import settle_edit
from memspine.trust.visibility import record_authors

__all__ = ["edit_message", "finish_held_edit", "message_record"]

_log = get_logger(__name__)


def _merge_correction_tags(old: Sequence[str], extra: Sequence[str] | None, ns: str) -> list[str]:
    """Tags of a corrected record: the old ones minus ``disputed``, plus the caller's
    (reserved tags dropped); a new ``src:*`` tag replaces the old ``src:*`` ones."""
    added = _caller_tags(extra, ns)
    keep = [t for t in old if t != "disputed"]
    if any(t.startswith("src:") for t in added):
        keep = [t for t in keep if not t.startswith("src:")]
    return [*keep, *(t for t in added if t not in keep)]


async def message_record(eng: Any, ns: str, message_id: str) -> MemoryRecord | None:
    """The record that holds the latest text of ``message_id``."""
    return (await _versions(eng, ns, message_id))[1]


async def _versions(
    eng: Any, ns: str, message_id: str
) -> tuple[MemoryRecord | None, MemoryRecord | None]:
    """The record the id names, and the one with the latest text. They differ only after an edit
    that was interrupted before the id moved."""
    storage = eng._require_started()
    ledger = intake_ledger_of(storage)
    if ledger is None:
        return None, None
    found = (await ledger.lookup_messages(ns, [message_id])).get(message_id) or {}
    named = await storage.get_record(found["record_id"]) if found.get("record_id") else None
    if named is None or named.namespace != ns:
        return None, None
    latest = named
    while constants.EDITED_TAG in latest.tags and latest.evolve_to:
        after = await storage.get_record(latest.evolve_to)
        if after is None:  # interrupted before the new text was written
            break
        latest = after
    return named, latest


async def edit_message(
    eng: Any,
    message_id: str,
    new_text: str,
    *,
    namespace: str = "default",
    edited_at: datetime | None = None,
    actor: str = "user",
    reason: str = "",
    tags: Sequence[str] | None = None,
) -> MemoryRecord:
    """Replace the text of a stored message. Returns the record of the new text; the same text
    again changes nothing. A new text the firewall holds back leaves the message as it was."""
    storage = eng._require_started()
    ns = validate_namespace(namespace)
    if not new_text.strip():
        raise ValueError("an edited message needs a text; use forget() to remove it")
    if split_request(new_text)[0]:
        raise ConflictError("a request to forget is a new message, not an edit")
    edited = eng._localize(edited_at) if edited_at is not None else eng._clock()
    async with eng._write_locks.setdefault(ns, asyncio.Lock()):
        named, old = await _versions(eng, ns, message_id)
        if named is None or old is None:
            raise ConflictError(f"no such message {message_id!r} in namespace {ns!r}")
        unfinished = constants.EDITED_TAG in named.tags
        if old.quarantined or not (
            old.status is RecordStatus.ACTIVATED or constants.EDITED_TAG in old.tags
        ):
            raise ConflictError(f"message {message_id!r} is not live, so it cannot be edited")
        if unfinished:
            await settle_edit(eng, storage, ns, named)
        written = old
        kept = [t for t in old.tags if t != constants.EDITED_TAG]
        kept = _merge_correction_tags(kept, tags, ns) if tags else kept
        if not _says(old, new_text) or set(kept) != set(old.tags):
            change = {"supersedes": old.record_id, "actor": actor, "reason": reason or "edited"}
            written = await _replace(eng, storage, ns, old, new_text, edited, kept, change)
            if written.quarantined:
                return written
        elif not unfinished:
            return old
        await _move_id(storage, ns, message_id, written)
    if eng._windows is not None:
        await eng._windows.observe(written, session_of(written))
    _log.info(EVENT_WRITE, namespace=ns, record_id=written.record_id, edited=old.record_id)
    await eng._audit_action(
        "edit_message", ns, [old.record_id, written.record_id], actor=actor, reason=reason or None
    )
    return written


def _says(record: MemoryRecord, text: str) -> bool:
    """``text`` is what the record was made from, whatever the firewall masked in it."""
    prints = (record.source.message or {}).get("input_fingerprints") or {}
    return record.content == text or prints.get("content") == input_fingerprint(text)


async def _replace(
    eng: Any,
    storage: Any,
    ns: str,
    old: MemoryRecord,
    text: str,
    edited: datetime,
    tags: list[str],
    change: dict[str, str],
) -> MemoryRecord:
    envelope = dict(old.source.message or {})
    prints = dict(envelope.get("input_fingerprints") or {})
    prints["content"] = input_fingerprint(text)
    envelope |= {"updated_at": edited.isoformat(), "input_fingerprints": prints}
    actor = change["actor"]
    if not written_by(tags):
        authors = await record_authors(storage, old)
        tags.extend(f"{AUTHOR_PREFIX}{name}" for name in sorted(authors))
    incoming = MemoryRecord(
        namespace=ns,
        memory_type=old.memory_type,
        content=text,
        source=old.source.model_copy(update={"message": envelope}),
        source_at=old.source_at,
        source_tz=old.source_tz,
        group_id=old.group_id,
        tags=tags,
        pii_tier=old.pii_tier,
        consent_tags=list(old.consent_tags),
        axes=old.axes,
        valid_from=old.valid_from,
        recorded_at=eng._clock(),
    )
    incoming, verdict = await eng._screen_write(incoming, None)
    write = {"record": incoming.model_dump(mode="json"), "correction": change}
    if verdict.quarantine:
        write["firewall"] = {"reasons": verdict.reasons}
        await _append(eng, ns, actor, write)
        return incoming  # type: ignore[no-any-return]
    # The old text names its successor before that is written, so an edit interrupted anywhere is
    # found and finished when it is repeated.
    await _close(eng, ns, old, incoming, change)
    await _append(eng, ns, actor, write)
    await settle_edit(eng, storage, ns, old)
    return incoming  # type: ignore[no-any-return]


async def _close(
    eng: Any, ns: str, old: MemoryRecord, successor: MemoryRecord, change: dict[str, str]
) -> None:
    closed = old.model_copy(
        update={
            "superseded_at": eng._clock(),
            "status": RecordStatus.ARCHIVED,
            "evolve_to": successor.record_id,
            "tags": [*(t for t in old.tags if t != constants.EDITED_TAG), constants.EDITED_TAG],
        }
    )
    payload = {"record": closed.model_dump(mode="json"), "correction": change}
    await _append(eng, ns, change["actor"], payload)


async def finish_held_edit(eng: Any, ns: str, released: MemoryRecord, actor: str) -> bool:
    """A held-back text of an edited message was approved: the later of the two texts wins.
    True when ``released`` is a text of an edited message."""
    message = released.source.message
    if released.source.parents or not isinstance(message, dict) or not message.get("updated_at"):
        return False
    storage = eng._require_started()
    message_id = str(message.get("message_id"))
    async with eng._write_locks.setdefault(ns, asyncio.Lock()):
        _, current = await _versions(eng, ns, message_id)
        if current is None or current.record_id == released.record_id:
            return False
        edited = datetime.fromisoformat(message["updated_at"])
        latest = (current.source.message or {}).get("updated_at")
        if latest and datetime.fromisoformat(latest) > edited:
            change = {"supersedes": released.record_id, "actor": actor, "reason": "edited"}
            await _close(eng, ns, released, current, change)
            return True
        change = {"supersedes": current.record_id, "actor": actor, "reason": "edited"}
        await _close(eng, ns, current, released, change)
        await settle_edit(eng, storage, ns, current)
        await _move_id(storage, ns, message_id, released)
    if eng._windows is not None:
        await eng._windows.observe(released, session_of(released))
    return True


async def _append(eng: Any, ns: str, actor: str, payload: dict[str, Any]) -> None:
    await eng._append_and_project(
        MemoryEvent(kind=EventKind.WRITE, namespace=ns, actor=actor, payload=payload)
    )


async def _move_id(storage: Any, ns: str, message_id: str, record: MemoryRecord) -> None:
    ledger = intake_ledger_of(storage)
    assert ledger is not None
    await ledger.move_message(ns, message_id, record.record_id, dict(record.source.message or {}))
