"""Participant visibility over canonical typed record axes.

Namespaces remain the hard isolation boundary. Within one namespace a record may be
private to its first participant, visible to all participants, or owner-shared.
Derived records inherit parent participants and the strictest visibility policy.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from contextvars import ContextVar

from memspine.store.records import MemoryRecord
from memspine.store.visibility_policy import (
    VISIBILITIES,
    VISIBILITY_PREFIX,
    audience_key,
    normalize_participant,
    visibility_of,
)


def _norm(name: str) -> str:
    return normalize_participant(name)


def _names(names: Iterable[str]) -> list[str]:
    unique: dict[str, str] = {}
    for name in names:
        key = _norm(name)
        if key:
            unique.setdefault(key, name.strip())
    return list(unique.values())


def visibility_tag(visibility: str) -> str:
    if visibility not in VISIBILITIES:
        raise ValueError(f"visibility must be one of {VISIBILITIES}, got {visibility!r}")
    return f"{VISIBILITY_PREFIX}{visibility}"


def participants_of(record: MemoryRecord) -> list[str]:
    return list(record.axes.participants)


def visible_to(record: MemoryRecord, viewer: str) -> bool:
    audience = audience_key(record)
    if audience[0] == "owner_shared":
        return True
    if audience[0] == "default" and len(audience) == 1:
        return True
    return _norm(viewer) in audience[1:]


def authors_of(record: MemoryRecord) -> set[str]:
    """Whose memory a record is, when it was not made from others: who said it, else the people it
    was written for. Empty when nobody is named."""
    sender = (record.source.message or {}).get("sender")
    if record.source.role == "user" and isinstance(sender, dict):
        who = _norm(str(sender.get("id") or sender.get("name") or ""))
        if who:
            return {who}
    return {_norm(name) for name in record.axes.participants if _norm(name)}


#: ADR-106: the person a handle is bound to while it writes. A new record that names nobody is
#: theirs, whatever its kind (a skill, a plan, a watch).
WRITING_FOR: ContextVar[str | None] = ContextVar("memspine_writing_for", default=None)


def restrict_to_parents(record: MemoryRecord, parents: Sequence[MemoryRecord]) -> MemoryRecord:
    """Intersect the child's audience with every parent's effective audience.

    ``owner_shared`` and an empty default audience allow every viewer. Every
    other audience is finite; its participants must be present in all finite
    parent audiences. An empty intersection is encoded as ``private`` with no
    participants, which :func:`visible_to` denies to everyone.
    """
    audiences = [audience_key(item) for item in (record, *parents)]
    finite = [
        set(audience[1:])
        for audience in audiences
        if audience[0] != "owner_shared" and not (audience[0] == "default" and len(audience) == 1)
    ]
    visibilities = [v for item in (record, *parents) if (v := visibility_of(item.tags))]
    tags = [t for t in record.tags if not t.startswith(VISIBILITY_PREFIX)]
    if finite:
        allowed = set.intersection(*finite)
        display = {
            _norm(name): name.strip()
            for item in (record, *parents)
            for name in item.axes.participants
            if _norm(name)
        }
        names = [display[key] for key in sorted(allowed)]
        if not names or any(audience[0] == "private" for audience in audiences):
            policy = "private"
            if names:
                # ``private`` admits only its first participant. Keep the
                # other source participants as conversational metadata after
                # that effective viewer, as the existing derived-record
                # contract requires.
                metadata = _names(name for parent in parents for name in parent.axes.participants)
                names.extend(name for name in metadata if _norm(name) not in allowed)
        elif any(audience[0] == "participants" for audience in audiences):
            policy = "participants"
        else:
            policy = None
    else:
        names = _names(name for parent in parents for name in parent.axes.participants)
        if not names:
            names = list(record.axes.participants)
        policy = max(visibilities, key=VISIBILITIES.index) if visibilities else None
    if policy is not None:
        tags.append(visibility_tag(policy))
    axes = record.axes.model_copy(update={"participants": names})
    if tags == record.tags and axes == record.axes:
        return record
    return record.model_copy(update={"tags": tags, "axes": axes})
