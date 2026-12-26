"""Entity names: the index lookups every other part uses."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Protocol

from memspine.exceptions import StorageError
from memspine.memories.associative.entities import (
    EntityPolicy,
    name_fingerprint,
    record_entity_names,
)
from memspine.services.storage.entity_index_tables import (
    EntityIndexRow,
    EntityIndexStore,
    entity_index_store_of,
)
from memspine.store.entity_resolution import representative
from memspine.store.events import EventKind
from memspine.store.records import MemoryRecord

#: The projector name (its durable high-water mark key).
INDEX_PROJECTOR = "entity_index"


MERGE_MARKER = "entity_index.merge"


ALIAS_MARKER = "entity_index.alias"


#: The resolution pass folding a deferred / raced entity into its unique match (no evidence).
LINK_MARKER = "entity_index.link"


#: ADR-089 status vocabulary (``pending_merge`` is reserved for a proposed, unapplied merge).
ENTITY_STATUSES = ("confirmed", "provisional", "contested", "pending_merge")


#: Entity bases a resolution pass may re-link (minted without a complete-index uniqueness check).
_RELINKABLE = frozenset({"new", "deferred"})


_SOURCE_KIND = "source_state"


_BARRIER_KIND = "merge_barrier"


_BARRIER_CITE_KIND = "barrier_cite"


_PENDING_KIND = "pending_positive"


_PENDING_CITE_KIND = "pending_cite"


_PURGE_KIND = "purge_guard"


class EntityIndexProjectionIncomplete(StorageError):
    """A bounded ordered page committed, but has not reached the requested event."""


#: The event kinds the name index projects.
_INDEX_KINDS = (
    EventKind.WRITE,
    EventKind.MARKER,
    EventKind.FORGET,
    EventKind.DECAY_TRANSITION,
    EventKind.REGISTRY_ERASURE_FENCE,
)


#: RM-154: the row kind of the name-removal signal. One row per (namespace, projector
#: instance): ``key`` is the instance, ``data.count`` its removals in the namespace so far. A
#: KNOWN cursor of another process sees the count change and reads the namespace again. Each
#: instance writes only its own row (no lost update between processes); the row carries no
#: name and no entity id (ADR-095).
GONE_KIND = "gone"


class NameEvictionListener(Protocol):
    """RM-154: told by :class:`EntityIndexProjector` when name rows go (a forget, an erasure,
    a re-write that moves a record's links, a reset). ``namespace`` None is every namespace;
    ``entity_ids`` None is every entity of the namespace."""

    def evict(self, namespace: str | None, entity_ids: frozenset[str] | None) -> None: ...


def _store(storage: Any) -> EntityIndexStore:
    return entity_index_store_of(storage)


def _superset_names(record: MemoryRecord, *, turns: bool) -> list[str]:
    """Every canonical name ``record`` could mention under any policy (link names are matched
    by fingerprint, so the projection is independent of today's policy)."""
    return record_entity_names(record, EntityPolicy(blocklist=frozenset(), turn_mentions=turns))


def link_names(
    record: MemoryRecord, links: Sequence[Mapping[str, Any]]
) -> list[tuple[str, dict[str, Any]]]:
    """``(canonical name, link)`` for each recorded link whose name ``record`` still carries
    (a redacted record carries none: its links project nothing)."""
    if not links:
        return []
    by_fp: dict[str, str] = {}
    for name in _superset_names(record, turns=False):
        by_fp.setdefault(name_fingerprint(name), name)
    if any(str(link.get("name_fp")) not in by_fp for link in links):
        for name in _superset_names(record, turns=True):
            by_fp.setdefault(name_fingerprint(name), name)
    out: list[tuple[str, dict[str, Any]]] = []
    for link in links:
        found = by_fp.get(str(link.get("name_fp")))
        if found is not None and isinstance(link.get("entity_id"), str):
            out.append((found, dict(link)))
    return out


#: :func:`_namespace_mark` of a storage without an event log (the index is all there is).
_NO_LOG = -1


async def _representative(
    store: EntityIndexStore, namespace: str, entity_id: str, *, through_seq: int | None = None
) -> str:
    return await representative(store.select, namespace, entity_id, through_seq=through_seq)


async def _entity_row(
    store: EntityIndexStore, namespace: str, entity_id: str
) -> EntityIndexRow | None:
    rows = await store.select(namespace, "entity", key=entity_id)
    return rows[0] if rows else None


async def entity_names(storage: Any, namespace: str, entity_ids: Iterable[str]) -> dict[str, str]:
    """``entity id -> canonical name`` from the index (ids it does not hold are absent)."""
    store = _store(storage)
    out: dict[str, str] = {}
    for entity_id in dict.fromkeys(entity_ids):
        row = await _entity_row(store, namespace, entity_id)
        if row is not None and isinstance(row.data.get("name"), str):
            out[entity_id] = str(row.data["name"])
    return out


async def namespace_entity_names(storage: Any, namespace: str) -> list[str]:
    """Every canonical entity name of ``namespace`` in the index (sorted, once each)."""
    rows = await _store(storage).select(namespace, "entity")
    return sorted({str(r.data["name"]) for r in rows if isinstance(r.data.get("name"), str)})


async def record_entity_ids(
    storage: Any, namespace: str, record_ids: Iterable[str]
) -> dict[str, dict[str, str]]:
    """``record id -> {canonical name: entity id}`` of the records' current links."""
    store = _store(storage)
    out: dict[str, dict[str, str]] = {}
    for record_id in dict.fromkeys(record_ids):
        for row in await store.select(namespace, "link", key=record_id):
            name = row.data.get("name")
            if isinstance(name, str):
                out.setdefault(record_id, {})[name] = row.entity_id
    return out


async def entity_status(storage: Any, namespace: str, entity_id: str) -> str | None:
    """The entity's ADR-089 status: ``confirmed`` (explicit, or a live merge / alias cites
    evidence for it), ``contested`` (identity evidence for it was revoked), else
    ``provisional``; None when the index does not hold it."""
    store = _store(storage)
    row = await _entity_row(store, namespace, entity_id)
    if row is None:
        return None
    if row.data.get("basis") == "explicit":
        return "confirmed"
    merges = [
        *await store.select(namespace, "merge", entity_id=entity_id),
        *await store.select(namespace, "merge", ref=entity_id),
    ]
    if any(not m.data.get("link") for m in merges):  # a resolution link is no evidence
        return "confirmed"
    if any(
        r.ref.startswith("alias:")
        for r in await store.select(namespace, "name", entity_id=entity_id)
    ):
        return "confirmed"
    return "contested" if row.data.get("contested") else "provisional"
