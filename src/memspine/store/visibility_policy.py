"""Pure effective audience key shared by record reads and claim projections."""

from __future__ import annotations

from collections.abc import Iterable
from contextvars import ContextVar

from memspine.store.records import MemoryRecord

VISIBILITY_PREFIX = "visibility:"
#: ADR-106: the person who wrote a record through a handle or key of their own. Set by the engine
#: only. A message names its sender instead.
AUTHOR_PREFIX = "written_by:"
VISIBILITIES: tuple[str, ...] = ("owner_shared", "participants", "private")


def normalize_participant(name: str) -> str:
    return " ".join(name.strip().casefold().split())


#: The person whose handle or key makes the present change (None: the app itself), and the person a
#: new record of any kind then belongs to. They live here so that detached work can drop them.
ACTING_AS: ContextVar[str | None] = ContextVar("memspine_acting_as", default=None)
WRITING_FOR: ContextVar[str | None] = ContextVar("memspine_writing_for", default=None)


def forget_the_caller() -> None:
    """Work that outlives a call also serves other people: it acts for nobody."""
    ACTING_AS.set(None)
    WRITING_FOR.set(None)


def written_by(tags: Iterable[str]) -> set[str]:
    """The people named as authors, normalised."""
    return {
        normalize_participant(tag[len(AUTHOR_PREFIX) :])
        for tag in tags
        if tag.startswith(AUTHOR_PREFIX)
    }


def visibility_of(tags: Iterable[str]) -> str | None:
    found = [
        tag[len(VISIBILITY_PREFIX) :]
        for tag in tags
        if tag.startswith(VISIBILITY_PREFIX) and tag[len(VISIBILITY_PREFIX) :] in VISIBILITIES
    ]
    return max(found, key=VISIBILITIES.index) if found else None


#: ADR-108: on a fact told to fewer people: the id of a fact of a wider group that no longer holds
#: for those who can see this one (``corrects:``: it never held). The wider fact stays as it is.
REPLACES_PREFIX = "replaces_for_readers:"
CORRECTS_PREFIX = "corrects_for_readers:"


def replaced_by_note(tags: Iterable[str]) -> list[str]:
    """The ids of the wider facts that a fact with these ``tags`` replaced for its readers."""
    prefixes = (REPLACES_PREFIX, CORRECTS_PREFIX)
    return [tag[len(p) :] for tag in tags for p in prefixes if tag.startswith(p)]


def viewers(records: Iterable[MemoryRecord]) -> frozenset[str] | None:
    """The people who may see every one of ``records``; None: everybody."""
    found: frozenset[str] | None = None
    for record in records:
        policy, *names = audience_key(record)
        if policy == "owner_shared" or (policy == "default" and not names):
            continue
        found = frozenset(names) if found is None else found & frozenset(names)
    return found


def all_see(told: frozenset[str] | None, known: frozenset[str] | None) -> bool:
    """Everybody among the viewers ``known`` is also among ``told``. Only then may a message told to
    ``told`` end or change a fact that ``known`` may see (ADR-108)."""
    return told is None or (known is not None and known <= told)


def audience_key(record: MemoryRecord) -> tuple[str, ...]:
    """Exact declared policy and viewers; equal keys are safe to compare.

    The policy label is retained even when two labels happen to admit the same
    current viewers. This conservatively avoids a conflict flag based on a
    differently governed peer.
    """
    policy = visibility_of(record.tags)
    names = [normalize_participant(name) for name in record.axes.participants]
    names = [name for name in names if name]
    if policy == "owner_shared":
        return ("owner_shared",)
    if policy == "private":
        return ("private", names[0]) if names else ("private",)
    if policy == "participants":
        return ("participants", *sorted(set(names)))
    return ("default", *sorted(set(names)))
