"""The ``disputed`` flag of facts that nobody could rank (ADR-103).

Two different homes, or jobs, of one person may both be current. When neither the rules, nor a
model, can say which one holds, both carry the tag until one value is left. Every change goes
through the event log, so a rebuild gives the same tags. Callers hold the namespace lock.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from memspine.config import constants
from memspine.semantics import load_builtin_registry
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.store.visibility_policy import (
    CORRECTS_PREFIX,
    REPLACES_PREFIX,
    all_see,
    replaced_by_note,
    viewers,
)

__all__ = [
    "CHANGEABLE",
    "DISPUTED",
    "claim_key",
    "claim_modality",
    "claim_value",
    "flag_dispute",
    "reconcile_after_removal",
    "settle_disputes",
]

DISPUTED = "disputed"

#: Facts of which a person usually has one at a time, or that never change (ADR-107).
CHANGEABLE = frozenset(
    name
    for name, spec in load_builtin_registry().predicates.items()
    if spec.change in ("one", "fixed")
)


def claim_key(record: MemoryRecord) -> tuple[str, str] | None:
    """``(subject, predicate)`` of a fact that has one value at a time, else None."""
    assessment = (record.fingerprint.envelope or {}).get("assessment") or {}
    if assessment.get("modality") == "negated":  # "no longer X" is no second value
        return None
    for tag in record.tags:
        if tag.startswith("predicate:") and tag[10:] in CHANGEABLE and record.entity:
            return record.entity.casefold(), tag[10:]
    return None


def claim_modality(record: MemoryRecord) -> str:
    """``asserted``, ``negated``, ... or "" for a record that is no typed claim."""
    assessment = (record.fingerprint.envelope or {}).get("assessment") or {}
    return str(assessment.get("modality") or "")


def claim_value(record: MemoryRecord) -> str:
    return next((t[4:].casefold() for t in record.tags if t.startswith("dst:")), record.record_id)


async def _current(eng: Any, storage: Any, ns: str) -> dict[tuple[str, str], list[MemoryRecord]]:
    from memspine.trust.pipeline.erasure_state import visible_id

    groups: dict[tuple[str, str], list[MemoryRecord]] = defaultdict(list)
    for record in await storage.list_records(ns, "semantic"):
        key = claim_key(record)
        if (
            key is not None
            and record.status is RecordStatus.ACTIVATED
            and not record.quarantined
            and visible_id(eng, record.record_id)
        ):
            groups[key].append(record)
    return groups


def _rivals(record: MemoryRecord, group: list[MemoryRecord]) -> bool:
    """Another value on the same key, known to everybody who sees ``record``. A flag because of
    something told to fewer people would show that they were told it (ADR-108)."""
    mine = viewers([record])
    return any(
        claim_value(other) != claim_value(record)
        and all_see(viewers([other]), mine)
        and other.record_id not in replaced_by_note(record.tags)
        for other in group
    )


async def flag_dispute(eng: Any, storage: Any, ns: str, written: MemoryRecord) -> None:
    """Tag the facts that ``written`` leaves contested (ADR-108). Only the write at hand makes a
    dispute: the pairs it introduces, never two values that already stood together. A flag names a
    value its reader can see, so a fact is flagged only when the rival is visible to everybody who
    sees it — else a change told to fewer people would show in a wider group's facts."""
    key = claim_key(written)
    group = (await _current(eng, storage, ns)).get(key, []) if key is not None else []
    written = next((r for r in group if r.record_id == written.record_id), written)
    wval = claim_value(written)
    wseen = viewers([written])
    rivals = [
        other
        for other in group
        if other.record_id != written.record_id
        and claim_value(other) != wval
        and other.record_id not in replaced_by_note(written.tags)
        and written.record_id not in replaced_by_note(other.tags)
    ]
    # ``written`` is flagged when a rival is visible to all of its readers; each rival when
    # ``written`` is visible to all of that rival's readers.
    contested = [other for other in rivals if all_see(wseen, viewers([other]))]
    if any(all_see(viewers([other]), wseen) for other in rivals):
        contested.append(written)
    for record in contested:
        if DISPUTED in record.tags:
            continue
        await eng._append_and_project(
            MemoryEvent(
                kind=EventKind.DECAY_TRANSITION,
                namespace=ns,
                actor="system",
                payload={
                    "record_id": record.record_id,
                    "set": {"tags_add": [DISPUTED]},
                    "transition": "fact->claim_change_contest",
                    "reason": "claim_change_contest",
                },
            )
        )


async def settle_disputes(eng: Any, storage: Any, ns: str) -> None:
    """Clear the tag where one value is left, after a move or an erasure. Safe to repeat."""
    for group in (await _current(eng, storage, ns)).values():
        for record in group:
            if DISPUTED not in record.tags or _rivals(record, group):
                continue
            settled = record.model_copy(update={"tags": [t for t in record.tags if t != DISPUTED]})
            await eng._append_and_project(
                MemoryEvent(
                    kind=EventKind.WRITE,
                    namespace=ns,
                    actor="system",
                    payload={"record": settled.model_dump(mode="json")},
                )
            )


def _subject_predicate(record: MemoryRecord) -> tuple[str, str] | None:
    """``(subject, predicate)`` of any one-at-a-time claim, negated ones included (unlike
    :func:`claim_key`, which drops a ``no longer X``)."""
    if not record.entity:
        return None
    for tag in record.tags:
        if tag.startswith("predicate:") and tag[10:] in CHANGEABLE:
            return record.entity.casefold(), tag[10:]
    return None


def _quote(record: MemoryRecord) -> str:
    evidence = (record.fingerprint.envelope or {}).get("evidence") or []
    first = evidence[0] if evidence else {}
    return str((first.get("span") or {}).get("quote") or "").casefold()


async def _source_stands(eng: Any, storage: Any, record: MemoryRecord) -> bool:
    """A message of ``record`` still stands: present, not deleted, not edited away."""
    from memspine.trust.pipeline.erasure_state import visible_id

    for parent in map(str, record.source.parents):
        if not visible_id(eng, parent):
            continue
        source = await storage.get_record(parent)
        if source is None:
            continue
        if source.status.value in ("deleted", "quarantined"):
            continue
        if constants.EDITED_TAG in source.tags:
            continue
        return True
    return False


async def _archive_orphan(eng: Any, storage: Any, ns: str, record: MemoryRecord) -> None:
    envelope = record.fingerprint.envelope
    archived = record.model_copy(
        update={
            "valid_to": record.valid_from,
            "superseded_at": record.superseded_at or eng._clock(),
            "status": RecordStatus.ARCHIVED,
            "fingerprint": record.fingerprint.model_copy(
                update={"envelope": {**envelope, "status": "superseded"} if envelope else None}
            ),
        }
    )
    await eng._append_and_project(
        MemoryEvent(
            kind=EventKind.WRITE,
            namespace=ns,
            actor="system",
            payload={"record": archived.model_dump(mode="json"), "reason": "ending_source_removed"},
        )
    )
    if eng._config().graph.edge_compiler:
        await eng._retract_compiled_edges(ns, [record.record_id])


async def _drop_orphaned_endings(eng: Any, storage: Any, ns: str) -> None:
    """A derived ``no longer V`` (ADR-099/ADR-108) holds only while some live message states ``V``.
    After a removal or edit, archive one whose value lost its last source: "I quit my job" ending a
    known Acme job says nothing once Acme's message is gone. A value the user stated themselves is
    left alone (its value is in its own words), as is a value another message still carries."""
    from memspine.trust.pipeline.erasure_state import visible_id

    records = await storage.list_records(ns, "semantic")
    alive: set[tuple[str, str, str]] = set()
    for record in records:
        key = _subject_predicate(record)
        if key is None or claim_modality(record) != "asserted":
            continue
        if await _source_stands(eng, storage, record):
            alive.add((key[0], key[1], claim_value(record)))
    for record in records:
        key = _subject_predicate(record)
        if (
            key is None
            or record.status is not RecordStatus.ACTIVATED
            or claim_modality(record) != "negated"
            or not visible_id(eng, record.record_id)
        ):
            continue
        value = claim_value(record)
        if value and value in _quote(record):
            continue  # a stated "no longer V", not a derived ending
        if (key[0], key[1], value) in alive:
            continue  # the value still has a live source
        await _archive_orphan(eng, storage, ns, record)


def _strictly_broader(wider: frozenset[str] | None, narrower: frozenset[str] | None) -> bool:
    """True when someone who sees ``wider`` cannot see ``narrower`` — the mark of a real private
    change, as opposed to a fact the whole audience already shares (where the two are equal). ``None``
    is everybody. A fact replaces another for its readers only across such a gap."""
    if narrower is None:
        return False
    if wider is None:
        return True
    return narrower < wider


async def _repoint_reader_notes(eng: Any, storage: Any, ns: str) -> None:
    """ADR-108: a narrower fact notes which wider fact it replaced for its readers. When that wider
    fact is removed and an older one of the group comes back, the note (and the dispute it avoids)
    must follow the group's new current fact, so the reader still sees only their own change."""
    from memspine.core.change_words import tells_a_move
    from memspine.trust.pipeline.erasure_state import visible_id

    groups = await _current(eng, storage, ns)
    by_id = {r.record_id: r for r in await storage.list_records(ns, "semantic")}

    def raw_quote(record: MemoryRecord) -> str:
        evidence = (record.fingerprint.envelope or {}).get("evidence") or []
        first = evidence[0] if evidence else {}
        return str((first.get("span") or {}).get("quote") or "")

    async def latest_support(record: MemoryRecord) -> Any:
        """When the fact was last stated by a message that still stands. A fact restated later (its
        record merges both messages) keeps its first ``valid_from``, so that cannot order two facts
        by when the group last heard them; the newest live source can."""
        times = [record.valid_from]
        for parent in map(str, record.source.parents):
            if not visible_id(eng, parent):
                continue
            source = await storage.get_record(parent)
            if source is None or source.status.value in ("deleted", "quarantined"):
                continue
            if constants.EDITED_TAG in source.tags:
                continue
            times.append(source.valid_from)
        return max(t for t in times if t is not None)

    support = {r.record_id: await latest_support(r) for g in groups.values() for r in g}

    def removed(record_id: str) -> bool:
        record = by_id.get(record_id)
        return (
            not visible_id(eng, record_id)
            or record is None
            or record.status is RecordStatus.DELETED
            or constants.EDITED_TAG in record.tags
        )

    for group in groups.values():
        for fact in group:
            readers = viewers([fact])
            if readers is None:
                continue  # a fact the whole group sees notes nothing for a narrower reader
            tags = list(fact.tags)
            changed = False
            was_replacer = any(t.startswith(REPLACES_PREFIX) for t in tags)
            # A note onto a removed wider fact is dropped; its place is taken below.
            for tag in [t for t in tags if t.startswith((REPLACES_PREFIX, CORRECTS_PREFIX))]:
                prefix = REPLACES_PREFIX if tag.startswith(REPLACES_PREFIX) else CORRECTS_PREFIX
                if removed(tag[len(prefix) :]):
                    tags.remove(tag)
                    changed = True
            # When a wider fact of the group comes back (its remover is gone), a later narrower
            # change of this reader still replaces it for them, so it is noted again. Only a fact
            # that already replaced one, or that tells a move (which ends a home; a second job does
            # not), may take the place — else two values simply stand, flagged. Gated on the dispute
            # the gap leaves, so a settled group is left untouched.
            if (changed or DISPUTED in fact.tags) and (
                was_replacer or tells_a_move(raw_quote(fact))
            ):
                for other in group:
                    if (
                        other.record_id != fact.record_id
                        and claim_value(other) != claim_value(fact)
                        and support[other.record_id] < support[fact.record_id]
                        and _strictly_broader(viewers([other]), readers)
                        and other.record_id not in replaced_by_note(tags)
                    ):
                        tags.append(f"{REPLACES_PREFIX}{other.record_id}")
                        changed = True
            if changed:
                moved = fact.model_copy(update={"tags": tags})
                await eng._append_and_project(
                    MemoryEvent(
                        kind=EventKind.WRITE,
                        namespace=ns,
                        actor="system",
                        payload={
                            "record": moved.model_dump(mode="json"),
                            "reason": "reader_note_source_removed",
                        },
                    )
                )


async def reconcile_after_removal(eng: Any, storage: Any, ns: str) -> None:
    """Make a changed-fact group read as if a removed or edited message had never been said
    (Finding 3, ADR-110): drop an ending whose value lost its source, move a reader note onto the
    group's reactivated current fact, then clear any dispute that no longer stands. Lock held;
    every step is a durable event, so a rebuild gives the same result. Safe to repeat."""
    await _drop_orphaned_endings(eng, storage, ns)
    await _repoint_reader_notes(eng, storage, ns)
    await settle_disputes(eng, storage, ns)
