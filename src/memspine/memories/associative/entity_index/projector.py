"""The projector that keeps the entity tables in step with the event log, and its in-memory form."""

from __future__ import annotations

import weakref
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, cast

import fastuuid

from memspine.exceptions import StorageError
from memspine.memories.associative import entity_cache
from memspine.memories.associative.entities import canonical_entity, match_key
from memspine.memories.associative.entity_index.names import (
    _BARRIER_CITE_KIND,
    _BARRIER_KIND,
    _PENDING_CITE_KIND,
    _PENDING_KIND,
    _PURGE_KIND,
    _RELINKABLE,
    _SOURCE_KIND,
    ALIAS_MARKER,
    GONE_KIND,
    INDEX_PROJECTOR,
    LINK_MARKER,
    MERGE_MARKER,
    EntityIndexProjectionIncomplete,
    NameEvictionListener,
    _entity_row,
    _representative,
    _store,
    link_names,
)
from memspine.services.storage.entity_index_tables import EntityIndexRow, EntityIndexStore
from memspine.services.storage.records_port import (
    EntityIndexAdvance,
    EntityIndexEffects,
    EntityIndexProjectionView,
)
from memspine.store.entity_pin import PIN_PROOF_KEY, PinProof
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.projections.projector import Projector
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.trust.erasure import LINKS_KEY

#: Bounded catch-up of the freshness check: events read per page past the index mark, and the
#: pages read before the check gives up (the namespace is then incomplete: deferred).
_CATCH_UP_PAGE = 256


_CATCH_UP_PAGES = 8


class EntityIndexProjector(Projector):
    """Projects entity creation, links, aliases and merges into the name index."""

    name = INDEX_PROJECTOR

    def __init__(self, storage: Any) -> None:
        self._storage = storage
        #: the last seq this process applied, in log order
        self.applied = 0
        #: namespace -> the seq up to which the freshness check scanned that namespace's events
        #: to the head and applied them (:func:`_index_complete`)
        self.caught_up: dict[str, int] = {}
        #: seqs this process applied past the namespace's scan mark (a catch-up skips them)
        self._own: dict[str, set[int]] = {}
        #: RM-154: in-process caches of index names (the KNOWN cursors), told of removals
        self._listeners: weakref.WeakSet[Any] = weakref.WeakSet()
        #: RM-154: this instance's key in the removal signal rows, and its removal counts
        self.instance = str(fastuuid.uuid4())
        self._removals: dict[str, int] = {}

    def add_listener(self, listener: NameEvictionListener) -> None:
        """Tell ``listener`` of every name removal this projector applies (held weakly)."""
        self._listeners.add(listener)

    async def _names_removed(self, ns: str, entity_ids: Iterable[str], seq: int | None) -> None:
        """Name rows of ``entity_ids`` went: signal it in the index (other processes) and to
        this process's listeners (evicted now, not at their next refresh)."""
        gone = frozenset(entity_ids)
        if not gone:
            return
        count = self._removals[ns] = self._removals.get(ns, 0) + 1
        await self.store.put(
            [
                EntityIndexRow(
                    ns, GONE_KIND, self.instance, "", "", data={"count": count}, seq=seq or 0
                )
            ]
        )
        for listener in list(self._listeners):
            listener.evict(ns, gone)

    @property
    def store(self) -> EntityIndexStore:
        return _store(self._storage)

    def _changed(self, namespace: str) -> None:
        entity_cache.invalidate(self._storage, namespace)

    async def apply(self, event: MemoryEvent) -> None:
        if event.seq is None:
            raise StorageError("ordered entity index requires a committed event sequence")
        receipt = await self.advance_to(event.namespace, int(event.seq))
        if not receipt.complete or receipt.namespace_cursor < event.seq:
            raise EntityIndexProjectionIncomplete(
                "entity index projection is behind its committed event"
            )

    async def advance_to(self, namespace: str, target_seq: int) -> EntityIndexAdvance:
        advance = getattr(self._storage, "advance_entity_index", None)
        if not callable(advance):
            raise StorageError("records store lacks ordered entity-index projection")

        async def apply_batch(
            view: EntityIndexProjectionView, events: Sequence[MemoryEvent]
        ) -> EntityIndexEffects:
            reducer = _EntityIndexReducer(view, self.instance)
            for pending in await view.pending_events(_CATCH_UP_PAGE * _CATCH_UP_PAGES):
                await reducer.retry_positive(pending)
            for event in events:
                await reducer._project(event)
            return reducer.effects()

        receipt: EntityIndexAdvance = await advance(
            namespace, target_seq, _CATCH_UP_PAGE * _CATCH_UP_PAGES, apply_batch
        )
        self.applied = max(self.applied, receipt.namespace_cursor)
        self.mark_scanned(namespace, receipt.namespace_cursor)
        if receipt.effects.changed:
            entity_cache.invalidate(self._storage, namespace)
        if receipt.effects.removed_entity_ids:
            gone = frozenset(receipt.effects.removed_entity_ids)
            for listener in list(self._listeners):
                listener.evict(namespace, gone)
        return receipt

    def mark_scanned(self, namespace: str, seq: int) -> None:
        """The freshness check scanned ``namespace`` up to ``seq``: own seqs at or below it
        are behind the scan mark now."""
        self.caught_up[namespace] = max(self.caught_up.get(namespace, 0), seq)
        own = self._own.get(namespace)
        if own:
            own.difference_update({s for s in own if s <= seq})

    async def catch_up(self, event: MemoryEvent) -> None:
        """Route catch-up through the same canonical ordered storage door as direct apply."""
        await self.apply(event)

    async def fold_ephemeral(
        self, view: EntityIndexProjectionView, events: Sequence[MemoryEvent]
    ) -> EntityIndexEffects:
        """Retry-pure fold inside the records store's ephemeral native transaction."""
        reducer = _EntityIndexReducer(view, self.instance)
        for event in events:
            await reducer._project(event)
        return reducer.effects()

    def ephemeral_committed(self, event: MemoryEvent) -> None:
        """Notify local readers after the records and entity fold both committed."""
        assert event.seq is not None
        self.applied = max(self.applied, event.seq)
        self.mark_scanned(event.namespace, event.seq)
        entity_cache.invalidate(self._storage, event.namespace)
        for listener in list(self._listeners):
            listener.evict(event.namespace, None)

    async def _project(self, event: MemoryEvent) -> None:
        if event.kind is EventKind.WRITE:
            await self._write(event)
        elif event.kind is EventKind.FORGET:
            await self._forget(
                event.namespace,
                str(event.payload.get("record_id", "")),
                hard=bool(event.payload.get("hard")),
                seq=event.seq,
            )
        elif event.kind is EventKind.MARKER:
            marker = event.payload.get("marker")
            if marker == MERGE_MARKER:
                await self._merge(event)
            elif marker == ALIAS_MARKER:
                await self._alias(event)
            elif marker == LINK_MARKER:
                await self._link(event)

    async def _write(self, event: MemoryEvent) -> None:
        raw = event.payload.get("record")
        if not isinstance(raw, dict):
            return
        record = MemoryRecord.model_validate(raw)
        if PIN_PROOF_KEY in event.payload and not event.payload.get("redacted"):
            proof = PinProof.from_event(event, accepted=True)
            if proof is None:
                raise StorageError("invalid accepted entity pin")
            proof.check_event(event)
            if proof.mode == "preserve":
                prior_links = await self.store.select(
                    record.namespace, "link", key=record.record_id, ref=proof.subject_fp
                )
                if not any(
                    row.entity_id == proof.entity_id and row.data.get("basis") == "explicit"
                    for row in prior_links
                ):
                    raise StorageError("accepted entity pin has no prior binding")
        ns, seq = record.namespace, int(event.seq or 0)
        store = self.store
        envelope = record.fingerprint.envelope
        registry = envelope.get("registry") if isinstance(envelope, dict) else None
        evidence = envelope.get("evidence") if isinstance(envelope, dict) else None
        type_refs = (
            sorted(
                {
                    (turn["source_id"], turn["source_version"])
                    for item in evidence
                    if isinstance(item, dict)
                    and isinstance((turn := item.get("turn")), dict)
                    and isinstance(turn.get("source_id"), str)
                    and isinstance(turn.get("source_version"), int)
                }
            )
            if isinstance(registry, dict) and isinstance(evidence, list)
            else []
        )
        type_sources: list[list[str | int | None]] = []
        for source_id, version in type_refs:
            current = await store.select(ns, _SOURCE_KIND, key=source_id)
            content_hash = current[0].data.get("content_hash") if current else None
            type_sources.append([source_id, version, content_hash])
        previous = {r.entity_id for r in await store.select(ns, "link", key=record.record_id)}
        await store.delete(ns, "link", key=record.record_id)
        raw_links = event.payload.get(LINKS_KEY)
        links = raw_links if isinstance(raw_links, list) and record.trust > 0 else []
        rows: list[EntityIndexRow] = []
        linked: set[str] = set()
        for name, link in link_names(record, links):
            entity_id = str(link["entity_id"])
            etype = link.get("type")
            existing = await _entity_row(store, ns, entity_id)
            if existing is None:
                rows.append(
                    EntityIndexRow(
                        ns,
                        "entity",
                        entity_id,
                        entity_id,
                        data={
                            "name": name,
                            "type": etype,
                            "basis": str(link.get("basis", "new")),
                            "candidates": list(link.get("candidates") or []),
                        },
                        seq=seq,
                    )
                )
            elif existing.data.get("type") is None and etype is not None:
                rows.append(
                    EntityIndexRow(
                        ns,
                        "entity",
                        entity_id,
                        entity_id,
                        data={**existing.data, "type": etype},
                        seq=existing.seq,
                    )
                )
            if existing is None or not await store.select(
                ns, "name", key=name, entity_id=entity_id
            ):
                rows.append(
                    EntityIndexRow(ns, "name", name, entity_id, "name", match_key(name), seq=seq)
                )
            rows.append(
                EntityIndexRow(
                    ns,
                    "link",
                    record.record_id,
                    entity_id,
                    str(link.get("name_fp", "")),
                    data={
                        "name": name,
                        "type": etype,
                        "type_sources": type_sources if etype is not None else [],
                        "basis": link.get("basis"),
                        "status": link.get("status"),
                        "candidates": list(link.get("candidates") or []),
                    },
                    seq=seq,
                )
            )
            linked.add(entity_id)
        await store.put(rows)
        await self._names_removed(ns, await self._drop_orphans(ns, previous - linked), seq)
        await self._refresh_entity_types(ns, previous | linked)
        self._changed(ns)

    async def _refresh_entity_types(self, ns: str, entity_ids: Iterable[str]) -> None:
        """Derive a node's type from its live record links after every replacement/erase."""
        for entity_id in sorted(set(entity_ids)):
            entity = await _entity_row(self.store, ns, entity_id)
            if entity is None:
                continue
            types = {
                row.data.get("type")
                for row in await self.store.select(ns, "link", entity_id=entity_id)
                if row.data.get("type")
            }
            etype = next(iter(types)) if len(types) == 1 else None
            if entity.data.get("type") != etype:
                await self.store.put(
                    [
                        EntityIndexRow(
                            ns,
                            "entity",
                            entity_id,
                            entity_id,
                            data={**entity.data, "type": etype},
                            seq=entity.seq,
                        )
                    ]
                )

    async def _drop_orphans(self, ns: str, entity_ids: Iterable[str]) -> list[str]:
        """Remove each entity no record links to any more (with its names and merges); returns
        the removed ids."""
        store = self.store
        dropped: list[str] = []
        for entity_id in sorted(entity_ids):
            if await store.select(ns, "link", entity_id=entity_id):
                continue
            dropped.append(entity_id)
            await store.delete(ns, "entity", key=entity_id)
            await store.delete(ns, "name", entity_id=entity_id)
            for row in [
                *await store.select(ns, "merge", entity_id=entity_id),
                *await store.select(ns, "merge", ref=entity_id),
            ]:
                await store.delete(ns, "merge", key=row.key)
        return dropped

    async def _forget(
        self, ns: str, record_id: str, *, hard: bool = False, seq: int | None = None
    ) -> None:
        if not record_id:
            return
        store = self.store
        removed: set[str] = set()
        previous = {r.entity_id for r in await store.select(ns, "link", key=record_id)}
        await store.delete(ns, "link", key=record_id)
        cites = await store.select(ns, "cite", key=record_id)
        await store.delete(ns, "cite", key=record_id)
        for cite in cites:
            # A hard erase undoes an alias read from the erased record even while other
            # evidence remains: the marker's alias text is scrubbed (scrub_alias_marker), so a
            # replay does not project it either.
            if (not hard or cite.ref != "alias") and await store.select(
                ns, "cite", entity_id=cite.entity_id
            ):
                continue  # other live evidence still supports it
            if cite.ref == "merge":
                for merge in await store.select(ns, "merge", key=cite.entity_id):
                    await store.delete(ns, "merge", key=merge.key)
                    await self._contest(ns, [merge.entity_id, merge.ref])
            elif cite.ref == "alias":
                for alias in await self._alias_rows(ns, cite.entity_id):
                    await store.delete(
                        ns, "name", key=alias.key, entity_id=alias.entity_id, ref=alias.ref
                    )
                    removed.add(alias.entity_id)
                    await self._contest(ns, [alias.entity_id])
                await store.delete(ns, "cite", entity_id=cite.entity_id, ref="alias")
        removed.update(await self._drop_orphans(ns, previous))
        await self._refresh_entity_types(ns, previous)
        await self._names_removed(ns, removed, seq)
        self._changed(ns)

    async def _alias_rows(self, ns: str, alias_id: str) -> list[EntityIndexRow]:
        return await self.store.select(ns, "name", ref=f"alias:{alias_id}")

    async def _contest(self, ns: str, entity_ids: Iterable[str]) -> None:
        store = self.store
        for entity_id in entity_ids:
            row = await _entity_row(store, ns, entity_id)
            if row is not None and not row.data.get("contested"):
                await store.put(
                    [
                        EntityIndexRow(
                            ns,
                            "entity",
                            entity_id,
                            entity_id,
                            data={**row.data, "contested": True},
                            seq=row.seq,
                        )
                    ]
                )

    @staticmethod
    def _evidence(payload: Mapping[str, Any]) -> list[str]:
        raw = payload.get("evidence")
        return [str(e) for e in raw if str(e)] if isinstance(raw, list) else []

    async def _live_evidence(self, ns: str, evidence: Sequence[str]) -> list[str]:
        """The cited records still live in ``ns`` (not forgotten, not erased). A store without
        a read model (projector fakes) counts every citation as live.

        Live, this closes the race with a forget that committed between an identity change's
        check and its append. On a rebuild the read model holds the final state, so a merge
        whose evidence was forgotten later is ignored (and contested) at replay: the same end
        state as the live undo."""
        get_record = getattr(self._storage, "get_record", None)
        if not callable(get_record):
            return list(evidence)
        live: list[str] = []
        for record_id in evidence:
            record = await get_record(record_id)
            if (
                record is not None
                and record.namespace == ns
                and record.status is not RecordStatus.DELETED
            ):
                live.append(record_id)
        return live

    async def _merge(self, event: MemoryEvent) -> None:
        p, ns = event.payload, event.namespace
        keep, absorb, evidence = str(p.get("keep", "")), str(p.get("absorb", "")), self._evidence(p)
        merge_id = str(p.get("merge_id", ""))
        store = self.store
        if (
            not evidence
            or not merge_id
            or keep == absorb
            or await _entity_row(store, ns, keep) is None
            or await _entity_row(store, ns, absorb) is None
        ):
            return
        evidence = await self._live_evidence(ns, evidence)
        if not evidence:  # every cited record was forgotten first: never applied
            await self._contest(ns, [keep, absorb])
            return
        rows = [
            EntityIndexRow(
                ns,
                "merge",
                merge_id,
                keep,
                absorb,
                data={"evidence": evidence},
                seq=int(event.seq or 0),
            )
        ]
        rows += [
            EntityIndexRow(ns, "cite", rid, merge_id, "merge", seq=int(event.seq or 0))
            for rid in evidence
        ]
        await store.put(rows)
        self._changed(ns)

    async def _alias(self, event: MemoryEvent) -> None:
        p, ns = event.payload, event.namespace
        entity_id, evidence = str(p.get("entity_id", "")), self._evidence(p)
        alias, alias_id = canonical_entity(str(p.get("alias", ""))), str(p.get("alias_id", ""))
        store = self.store
        if not evidence or not alias_id or await _entity_row(store, ns, entity_id) is None:
            return
        if not alias:
            if p.get("redacted"):  # scrubbed by a hard erase: the live undo contested it
                await self._contest(ns, [entity_id])
            return
        evidence = await self._live_evidence(ns, evidence)
        if not evidence:  # every cited record was forgotten first: never applied
            await self._contest(ns, [entity_id])
            return
        seq = int(event.seq or 0)
        rows = [
            EntityIndexRow(
                ns, "name", alias, entity_id, f"alias:{alias_id}", match_key(alias), seq=seq
            )
        ]
        rows += [EntityIndexRow(ns, "cite", rid, alias_id, "alias", seq=seq) for rid in evidence]
        await store.put(rows)
        self._changed(ns)

    async def _link(self, event: MemoryEvent) -> None:
        """The resolution pass's link: fold a deferred / raced entity into its unique match.
        Kept as a ``merge`` row marked ``link`` (groups, seeds and lookups follow it like a
        merge) without evidence, so the entities stay provisional."""
        p, ns = event.payload, event.namespace
        entity_id, target = str(p.get("entity_id", "")), str(p.get("target", ""))
        link_id = str(p.get("link_id", ""))
        store = self.store
        if not link_id or not entity_id or not target or entity_id == target:
            return
        entity = await _entity_row(store, ns, entity_id)
        keeper = await _entity_row(store, ns, target)
        seq = int(event.seq or 0)
        if (
            entity is None
            or entity.data.get("basis") not in _RELINKABLE
            or keeper is None
            or entity.seq > seq
            or keeper.seq > seq
        ):
            return
        row = EntityIndexRow(
            ns,
            "merge",
            link_id,
            target,
            entity_id,
            data={"link": True, "basis": "unique_name"},
            seq=seq,
        )
        existing = await store.select(ns, "merge", ref=entity_id)
        if any(r.seq <= seq for r in existing):
            return  # an earlier link or cited merge already settled this entity
        if any(r.pk == row.pk and r.data.get("link") for r in existing):
            # An identical later link raced ahead of this one. The store keeps
            # the first eligible event's seq atomically across peer Engines.
            await store.put([row])
            self._changed(ns)
            return
        if await _representative(store, ns, target, through_seq=seq) == entity_id:
            return
        await store.put([row])
        self._changed(ns)

    async def purge_records(self, ns: str, record_ids: Iterable[str]) -> None:
        """Erasure's direct purge (records removed outside the projector)."""
        ids = tuple(dict.fromkeys(rid for rid in record_ids if rid))
        if not ids:
            return
        purge = getattr(self._storage, "purge_entity_index", None)
        if not callable(purge):
            raise StorageError("records store lacks ordered entity-index purge")

        async def apply_purge(
            view: EntityIndexProjectionView, batch: Sequence[str]
        ) -> EntityIndexEffects:
            reducer = _EntityIndexReducer(view, self.instance)
            await view.put([EntityIndexRow(ns, _PURGE_KIND, rid, "", seq=0) for rid in batch])
            reducer._did_change = True
            for record_id in batch:
                await reducer._forget(ns, record_id, hard=True)
            return reducer.effects()

        receipt: EntityIndexAdvance = await purge(ns, ids, apply_purge)
        if receipt.effects.changed:
            entity_cache.invalidate(self._storage, ns)
        if receipt.effects.removed_entity_ids:
            gone = frozenset(receipt.effects.removed_entity_ids)
            for listener in list(self._listeners):
                listener.evict(ns, gone)

    async def reset(self) -> None:
        reset = getattr(self._storage, "reset_entity_index", None)
        if not callable(reset):
            raise StorageError("records store lacks ordered entity-index reset")
        await reset()
        self.applied = 0
        self.caught_up.clear()
        self._own.clear()
        entity_cache.invalidate(self._storage)
        for listener in list(self._listeners):
            listener.evict(None, None)


class _EntityIndexReducer(EntityIndexProjector):
    """One retry-pure fold, explicitly bound to the storage transaction's view."""

    def __init__(self, view: EntityIndexProjectionView, instance: str) -> None:
        super().__init__(view)
        self._view = view
        self.instance = instance
        self._did_change = False
        self._removed: set[str] = set()

    @property
    def store(self) -> EntityIndexStore:
        return cast(EntityIndexStore, self._view)

    def _changed(self, namespace: str) -> None:
        self._did_change = True

    async def _names_removed(self, ns: str, entity_ids: Iterable[str], seq: int | None) -> None:
        gone = frozenset(entity_ids)
        if not gone:
            return
        self._removed.update(gone)
        previous = await self._view.select(ns, GONE_KIND, key=self.instance)
        count = int(previous[0].data.get("count", 0)) + 1 if previous else 1
        await self._view.put(
            [
                EntityIndexRow(
                    ns, GONE_KIND, self.instance, "", "", data={"count": count}, seq=seq or 0
                )
            ]
        )
        self._did_change = True

    def effects(self) -> EntityIndexEffects:
        return EntityIndexEffects(self._did_change, tuple(sorted(self._removed)))

    async def _contest(self, ns: str, entity_ids: Iterable[str]) -> None:
        await super()._contest(ns, entity_ids)
        self._did_change = True

    async def _source_live(self, namespace: str, record_id: str) -> bool:
        rows = await self._view.select(namespace, _SOURCE_KIND, key=record_id)
        return bool(rows and rows[0].data.get("live"))

    async def _set_source(
        self,
        namespace: str,
        record_id: str,
        live: bool,
        seq: int,
        *,
        status: str = "",
        quarantined: bool = False,
        gone: bool = False,
        version: int | None = None,
        content_hash: str | None = None,
    ) -> None:
        if not record_id:
            return
        prior = await self._view.select(namespace, _SOURCE_KIND, key=record_id)
        if prior:
            if version is None:
                version = prior[0].data.get("version")
            if content_hash is None:
                content_hash = prior[0].data.get("content_hash")
        await self._view.put(
            [
                EntityIndexRow(
                    namespace,
                    _SOURCE_KIND,
                    record_id,
                    "",
                    data={
                        "live": live,
                        "status": status,
                        "quarantined": quarantined,
                        "gone": gone,
                        "version": version,
                        "content_hash": content_hash,
                    },
                    seq=seq,
                )
            ]
        )
        self._did_change = True

    async def _project(self, event: MemoryEvent) -> None:
        if event.kind is EventKind.DECAY_TRANSITION:
            record_id = event.payload.get("record_id")
            delta = event.payload.get("set")
            if (
                isinstance(record_id, str)
                and isinstance(delta, dict)
                and ("status" in delta or "quarantined" in delta)
            ):
                rows = await self._view.select(event.namespace, _SOURCE_KIND, key=record_id)
                if rows and not rows[0].data.get("gone"):
                    status = str(delta.get("status", rows[0].data.get("status", "")))
                    quarantined = bool(
                        delta.get("quarantined", rows[0].data.get("quarantined", False))
                    )
                    live = (
                        status
                        in {
                            RecordStatus.ACTIVATED.value,
                            RecordStatus.ARCHIVED.value,
                        }
                        and not quarantined
                    )
                    await self._set_source(
                        event.namespace,
                        record_id,
                        live,
                        int(event.seq or 0),
                        status=status,
                        quarantined=quarantined,
                    )
                    await self._withdraw_invalid_type_sources(event.namespace, record_id)
            return
        if event.kind is EventKind.REGISTRY_ERASURE_FENCE:
            raw = event.payload.get("source_ids")
            if isinstance(raw, list):
                for record_id in raw:
                    if isinstance(record_id, str) and record_id:
                        await self._forget(event.namespace, record_id, hard=True, seq=event.seq)
            return
        await super()._project(event)

    async def _write(self, event: MemoryEvent) -> None:
        raw = event.payload.get("record")
        if not isinstance(raw, dict):
            return
        record_id = raw.get("record_id")
        if not isinstance(record_id, str) or not record_id:
            return
        if raw.get("namespace") != event.namespace:
            return
        if await self._view.select(event.namespace, _PURGE_KIND, key=record_id):
            await self._set_source(
                event.namespace, record_id, False, int(event.seq or 0), gone=True
            )
            return
        live = raw.get("status") in {
            RecordStatus.ACTIVATED.value,
            RecordStatus.ARCHIVED.value,
        } and not bool(raw.get("quarantined", False))
        await self._set_source(
            event.namespace,
            record_id,
            live,
            int(event.seq or 0),
            status=str(raw.get("status", "")),
            quarantined=bool(raw.get("quarantined", False)),
            version=int(raw.get("version", 0)),
            content_hash=str(raw.get("content_fingerprint", "")),
        )
        await super()._write(event)
        await self._withdraw_invalid_type_sources(event.namespace, record_id)

    async def _forget(
        self, ns: str, record_id: str, *, hard: bool = False, seq: int | None = None
    ) -> None:
        await self._set_source(ns, record_id, False, int(seq or 0), gone=True)
        for cite in await self._view.select(ns, _PENDING_CITE_KIND, key=record_id):
            pending = await self._view.select(ns, _PENDING_KIND, key=cite.entity_id)
            if pending and hard and pending[0].ref == "alias":
                # Hard erasure scrubs the alias marker's text even if another
                # citation survives. A pending retry must not materialize the
                # old text in the gap before the historical marker is scrubbed.
                await self._contest_pending(ns, pending[0])
                await self._clear_pending_seq(ns, cite.entity_id)
                continue
            remaining = False
            for rid in pending[0].data.get("evidence", []) if pending else []:
                if await self._source_live(ns, rid):
                    remaining = True
                    break
            if pending and not remaining:
                await self._contest_pending(ns, pending[0])
                await self._clear_pending_seq(ns, cite.entity_id)
        citations = await self._view.select(ns, _BARRIER_CITE_KIND, key=record_id)
        await self._view.delete(ns, _BARRIER_CITE_KIND, key=record_id)
        for cite in citations:
            if not await self._view.select(ns, _BARRIER_CITE_KIND, entity_id=cite.entity_id):
                await self._view.delete(ns, _BARRIER_KIND, key=cite.entity_id)
        await super()._forget(ns, record_id, hard=hard, seq=seq)
        await self._withdraw_invalid_type_sources(ns, record_id)

    async def _withdraw_invalid_type_sources(self, namespace: str, changed_id: str) -> None:
        """A source's erased or replaced version cannot keep a claim link typed."""
        changed: set[str] = set()
        for link in await self._view.select(namespace, "link"):
            refs = link.data.get("type_sources")
            if not link.data.get("type") or not isinstance(refs, list) or not refs:
                continue
            if changed_id != link.key and not any(
                isinstance(ref, list | tuple) and len(ref) == 3 and ref[0] == changed_id
                for ref in refs
            ):
                continue
            valid = True
            for ref in refs:
                if not isinstance(ref, list | tuple) or len(ref) != 3:
                    valid = False
                    break
                rows = await self._view.select(namespace, _SOURCE_KIND, key=str(ref[0]))
                if (
                    not rows
                    or not rows[0].data.get("live")
                    or rows[0].data.get("version") != ref[1]
                    or rows[0].data.get("content_hash") != ref[2]
                ):
                    valid = False
                    break
            if valid:
                continue
            await self._view.put(
                [
                    EntityIndexRow(
                        namespace,
                        "link",
                        link.key,
                        link.entity_id,
                        link.ref,
                        link.match,
                        data={**link.data, "type": None},
                        seq=link.seq,
                    )
                ]
            )
            changed.add(link.entity_id)
        if changed:
            await self._refresh_entity_types(namespace, changed)
            self._did_change = True

    async def _clear_pending_seq(self, namespace: str, key: str) -> None:
        if await self._view.select(namespace, _PENDING_KIND, key=key):
            await self._view.delete(namespace, _PENDING_KIND, key=key)
            cites = await self._view.select(namespace, _PENDING_CITE_KIND, entity_id=key)
            for cite in cites:
                await self._view.delete(namespace, _PENDING_CITE_KIND, key=cite.key, entity_id=key)
            self._did_change = True

    async def _clear_pending(self, event: MemoryEvent) -> None:
        await self._clear_pending_seq(event.namespace, str(event.seq or 0))

    async def _contest_pending(self, namespace: str, row: EntityIndexRow) -> None:
        if row.ref == "merge":
            await self._contest(
                namespace, [str(row.data.get("keep", "")), str(row.data.get("absorb", ""))]
            )
        elif row.ref == "alias":
            await self._contest(namespace, [str(row.data.get("entity_id", ""))])

    async def _contest_positive(self, event: MemoryEvent) -> None:
        payload = event.payload
        if payload.get("marker") == MERGE_MARKER:
            await self._contest(
                event.namespace, [str(payload.get("keep", "")), str(payload.get("absorb", ""))]
            )
        elif payload.get("marker") == ALIAS_MARKER:
            await self._contest(event.namespace, [str(payload.get("entity_id", ""))])

    async def _positive_ready(self, event: MemoryEvent) -> bool | None:
        """True if every prefix-live citation has a lawful current read-model row.

        None means the marker needs a later bounded retry. False means canonical
        prefix state already rules out a positive identity effect.
        """
        evidence = self._evidence(event.payload)
        if not evidence:
            return False
        live = [rid for rid in evidence if await self._source_live(event.namespace, rid)]
        if not live:
            return False
        for record_id in live:
            record = await self._view.get_record(record_id)
            if record is None:
                return None
            if (
                record.namespace != event.namespace
                or record.status not in {RecordStatus.ACTIVATED, RecordStatus.ARCHIVED}
                or bool(getattr(record, "quarantined", False))
            ):
                return None
        return True

    async def _materialize_positive(self, event: MemoryEvent, *, retry: bool) -> None:
        marker = event.payload.get("marker")
        if marker not in {MERGE_MARKER, ALIAS_MARKER}:
            await self._clear_pending(event)
            return
        if marker == ALIAS_MARKER and not canonical_entity(str(event.payload.get("alias", ""))):
            await self._clear_pending(event)
            if event.payload.get("redacted"):
                await self._contest_positive(event)
            return
        ready = await self._positive_ready(event)
        if ready is None:
            if not retry:
                seq = int(event.seq or 0)
                marker_id = str(
                    event.payload.get("merge_id" if marker == MERGE_MARKER else "alias_id", "")
                )
                await self._view.put(
                    [
                        EntityIndexRow(
                            event.namespace,
                            _PENDING_KIND,
                            str(seq),
                            marker_id,
                            "merge" if marker == MERGE_MARKER else "alias",
                            data={
                                "evidence": self._evidence(event.payload),
                                "keep": str(event.payload.get("keep", "")),
                                "absorb": str(event.payload.get("absorb", "")),
                                "entity_id": str(event.payload.get("entity_id", "")),
                            },
                            seq=seq,
                        ),
                        *[
                            EntityIndexRow(
                                event.namespace, _PENDING_CITE_KIND, rid, str(seq), seq=seq
                            )
                            for rid in self._evidence(event.payload)
                        ],
                    ]
                )
                self._did_change = True
            return
        await self._clear_pending(event)
        if not ready:
            await self._contest_positive(event)
            return
        if marker == MERGE_MARKER:
            await super()._merge(event)
        else:
            await super()._alias(event)

    async def retry_positive(self, event: MemoryEvent) -> None:
        await self._materialize_positive(event, retry=True)

    async def _merge(self, event: MemoryEvent) -> None:
        payload, ns = event.payload, event.namespace
        keep, absorb = payload.get("keep"), payload.get("absorb")
        merge_id = payload.get("merge_id")
        evidence = self._evidence(payload)
        if (
            isinstance(keep, str)
            and keep
            and isinstance(absorb, str)
            and absorb
            and keep != absorb
            and isinstance(merge_id, str)
            and merge_id
            and evidence
        ):
            live = [rid for rid in evidence if await self._source_live(ns, rid)]
            if live:
                seq = int(event.seq or 0)
                await self._view.put(
                    [
                        EntityIndexRow(ns, _BARRIER_KIND, merge_id, absorb, keep, seq=seq),
                        *[
                            EntityIndexRow(ns, _BARRIER_CITE_KIND, rid, merge_id, absorb, seq=seq)
                            for rid in live
                        ],
                    ]
                )
                self._did_change = True
        await self._materialize_positive(event, retry=False)

    async def _alias(self, event: MemoryEvent) -> None:
        await self._materialize_positive(event, retry=False)

    async def _link(self, event: MemoryEvent) -> None:
        absorb = event.payload.get("entity_id")
        if isinstance(absorb, str) and await self._view.select(
            event.namespace, _BARRIER_KIND, entity_id=absorb
        ):
            return
        await super()._link(event)
