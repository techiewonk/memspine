"""Facts that no longer hold for one reader, because of something told to fewer people (ADR-108).

A fact told in private never touches the fact of a wider group. It carries a tag that names it.
Whoever may see the private fact does not get the wider one from a search; everybody else does.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from memspine.config import constants
from memspine.core.read_filters import DateBound, to_utc
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.store.visibility_policy import CORRECTS_PREFIX, REPLACES_PREFIX
from memspine.trust.visibility import visible_to


@dataclass(frozen=True, slots=True)
class _Note:
    """``by`` says that ``fact_id`` stopped holding at ``since`` (None: it never held)."""

    by: MemoryRecord
    fact_id: str
    since: datetime | None


def _still_stands(record: MemoryRecord, by_id: Mapping[str, MemoryRecord], fact_id: str) -> bool:
    """``record`` holds, or something that holds came after it, and that is not the wider fact."""
    seen: set[str] = set()
    at: MemoryRecord | None = record
    while at is not None and at.record_id not in seen and at.record_id != fact_id:
        seen.add(at.record_id)
        if at.quarantined or constants.EDITED_TAG in at.tags:
            return False
        if at.status is not RecordStatus.ARCHIVED:
            return at.status is RecordStatus.ACTIVATED
        at = by_id.get(at.evolve_to or "")
    return False


#: How far the log was read for facts with a note, and their ids, for each namespace.
_Seen = tuple[int, set[str]]


def _has_note(tags: Any) -> bool:
    return any(str(tag).startswith((REPLACES_PREFIX, CORRECTS_PREFIX)) for tag in tags or ())


async def _with_notes(eng: Any, namespace: str) -> set[str]:
    """The ids of the facts that carry a note. The log tells what is new since the last read, also
    when another process wrote it, so a write never makes the next read list every fact."""
    storage = eng._require_started()
    seen: dict[str, _Seen] = eng.__dict__.setdefault("_reader_notes", {})
    head = await storage.event_head_seq()
    # head == 0 means an ephemeral log (it keeps nothing, so the catch-up below never sees a new
    # note) or an empty one: read the records each time, as there is nothing to read forward over.
    if head == 0 or namespace not in seen or seen[namespace][0] > head:
        records = await storage.list_records(namespace, "semantic")
        seen[namespace] = (head, {r.record_id for r in records if _has_note(r.tags)})
        return seen[namespace][1]
    after, ids = seen[namespace]
    while after < head and (batch := await storage.read_events(after_seq=after)):
        for event in batch:
            payload = event.payload or {}
            record, changed = payload.get("record") or {}, payload.get("set") or {}
            if event.namespace != namespace:
                continue
            if _has_note(record.get("tags")):
                ids.add(str(record.get("record_id")))
            if _has_note(changed.get("tags_add")):
                ids.add(str(payload.get("record_id")))
        after = batch[-1].seq
    seen[namespace] = (max(after, head), ids)
    return ids


async def _notes(eng: Any, namespace: str) -> list[_Note]:
    ids = await _with_notes(eng, namespace)
    if not ids:
        return []
    storage = eng._require_started()
    by_id: dict[str, MemoryRecord] = {}
    wanted = set(ids)
    while wanted:  # what came after each of them too
        found = await storage.get_records(sorted(wanted))
        by_id.update(found)
        wanted = {r.evolve_to for r in found.values() if r.evolve_to} - set(by_id)
    notes = []
    for record in (by_id[i] for i in sorted(ids) if i in by_id):
        if record.namespace != namespace:
            continue
        for tag in record.tags:
            for prefix in (REPLACES_PREFIX, CORRECTS_PREFIX):
                if tag.startswith(prefix):
                    fact_id = tag[len(prefix) :]
                    if _still_stands(record, by_id, fact_id):
                        since = record.valid_from if prefix == REPLACES_PREFIX else None
                        notes.append(_Note(record, fact_id, since))
    return notes


async def replaced_for(
    eng: Any, namespace: str, viewer: str | None, known_at: DateBound | None = None
) -> dict[str, datetime | None] | None:
    """The ids of the facts that no longer hold for ``viewer``, and since when. ``known_at``: from
    what was known by then."""
    from memspine.trust.pipeline.erasure_state import visible_id

    if viewer is None:
        return None
    known = to_utc(known_at) if known_at is not None else None
    out: dict[str, datetime | None] = {}
    for note in await _notes(eng, namespace):
        if not visible_to(note.by, viewer) or not visible_id(eng, note.by.record_id):
            continue
        if known is not None and note.by.recorded_at >= known:
            continue
        since = out.get(note.fact_id, note.since)
        out[note.fact_id] = None if since is None or note.since is None else min(since, note.since)
    return out or None


def without_notes(result: Any) -> Any:
    """``result`` of a read without the notes: they name facts of people the reader may not know."""
    if isinstance(result, MemoryRecord):
        if not _has_note(result.tags):
            return result
        return result.model_copy(update={"tags": [t for t in result.tags if not _has_note([t])]})
    if isinstance(result, list):
        return [without_notes(item) for item in result]
    if isinstance(result, tuple) and type(result) is tuple:
        return tuple(without_notes(item) for item in result)
    if isinstance(getattr(result, "records", None), list):
        records = without_notes(result.records)
        if any(a is not b for a, b in zip(records, result.records, strict=True)):
            result.records[:] = records
    return result
