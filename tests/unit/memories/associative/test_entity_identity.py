"""RM-130 (ADR-089): opaque entity ids, the auto-link rule, evidence-cited merges and replay.

Model-free. The write door's entity step (``with_entity_links``) mints ids into the event; the
``entity_index`` projector folds them into the name index; replay of the log reproduces both.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from memspine.memories.associative.entities import EntityPolicy, record_name_types
from memspine.memories.associative.entity_index import (
    LINKS_KEY,
    EntityIndexProjector,
    alias_event,
    entity_status,
    merge_event,
    with_entity_links,
)
from memspine.services.storage.entity_index_tables import entity_index_store_of
from memspine.services.storage.entity_projection_memory import MemoryEntityIndexProjection
from memspine.store.entity_pin import PinProof, seal_event
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import MemoryRecord, RecordFingerprint

ON = EntityPolicy.from_policy(True)
NS = "default"


class _Log:
    def __init__(self) -> None:
        self.storage = MemoryEntityIndexProjection()
        self.index = EntityIndexProjector(self.storage)
        self.events = self.storage.events

    async def append(self, event: MemoryEvent) -> MemoryEvent:
        event = await with_entity_links(self.storage, event, ON, projector=self.index)
        if event.payload.get("entity_pin_precondition") is not None:
            proof = PinProof.from_event(event, accepted=False)
            assert proof is not None
            proof.check_event(event)
            event = seal_event(event, proof)  # the fake models an accepted native WRITE
        event = self.storage.append(event)
        await self.index.apply(event)
        return event

    async def write(self, record: MemoryRecord) -> list[dict[str, Any]]:
        event = await self.append(
            MemoryEvent(
                kind=EventKind.WRITE,
                namespace=record.namespace,
                payload={"record": record.model_dump(mode="json")},
            )
        )
        return list(event.payload.get(LINKS_KEY, []))

    async def subject(self, record: MemoryRecord) -> dict[str, Any]:
        return (await self.write(record))[0]

    async def forget(self, record_id: str) -> None:
        await self.append(
            MemoryEvent(kind=EventKind.FORGET, namespace=NS, payload={"record_id": record_id})
        )

    async def rows(self) -> list[tuple[object, ...]]:
        store = entity_index_store_of(self.storage)
        out: list[tuple[object, ...]] = []
        for kind in ("entity", "name", "link", "merge", "cite"):
            out.extend(
                (r.kind, r.key, r.entity_id, r.ref, r.match, sorted(r.data.items()))
                for r in await store.select(NS, kind)
            )
        return out


def _rec(
    make_record: Callable[..., MemoryRecord], name: str, *tags: str, **kw: Any
) -> MemoryRecord:
    content = str(kw.pop("content", f"about {name}"))
    return make_record(content, entity=name, tags=list(tags), **kw)


async def test_unique_name_links_but_stays_provisional(
    make_record: Callable[..., MemoryRecord],
) -> None:
    log = _Log()
    first = await log.subject(_rec(make_record, "Alex"))
    assert first["new"] and first["basis"] == "new"
    second = await log.subject(_rec(make_record, "ALEX "))
    assert second["entity_id"] == first["entity_id"]
    assert second["basis"] == "unique_name" and second["status"] == "provisional"
    assert await entity_status(log.storage, NS, first["entity_id"]) == "provisional"


async def test_two_same_named_people_stay_distinct_and_ambiguity_goes_provisional(
    make_record: Callable[..., MemoryRecord],
) -> None:
    log = _Log()
    one = await log.subject(_rec(make_record, "Alex", "entity_type:person"))
    two = await log.subject(_rec(make_record, "Alex", "entity_type:person", "entity_ref:new"))
    assert two["new"] and two["entity_id"] != one["entity_id"]
    assert two["basis"] == "explicit" and two["status"] == "confirmed"
    # a pinned mention goes to the person it names, never the other Alex
    pinned = await log.subject(_rec(make_record, "Alex", f"entity_ref:{one['entity_id']}"))
    assert pinned["entity_id"] == one["entity_id"] and pinned["basis"] == "explicit"
    # a bare "Alex" now has two candidates: a provisional placeholder, candidates recorded
    ambiguous = await log.subject(_rec(make_record, "Alex"))
    assert ambiguous["new"] and ambiguous["basis"] == "ambiguous"
    assert ambiguous["entity_id"] not in (one["entity_id"], two["entity_id"])
    assert ambiguous["candidates"] == sorted([one["entity_id"], two["entity_id"]])
    # the next ambiguous mention joins that placeholder instead of minting another
    again = await log.subject(_rec(make_record, "Alex"))
    assert again["entity_id"] == ambiguous["entity_id"] and not again["new"]
    assert again["basis"] == "ambiguous"


async def test_type_clash_gives_a_new_provisional_entity(
    make_record: Callable[..., MemoryRecord],
) -> None:
    log = _Log()
    person = await log.subject(_rec(make_record, "Jordan", "entity_type:person"))
    place = await log.subject(_rec(make_record, "Jordan", "entity_type:location"))
    assert place["new"] and place["basis"] == "type_clash"
    assert place["candidates"] == [person["entity_id"]]
    assert await entity_status(log.storage, NS, place["entity_id"]) == "provisional"
    # untyped is compatible with both: two candidates, so no auto-link
    untyped = await log.subject(_rec(make_record, "Jordan"))
    assert untyped["basis"] == "ambiguous"
    # a typed mention links to the one compatible entity
    again = await log.subject(_rec(make_record, "Jordan", "entity_type:location"))
    assert again["entity_id"] == place["entity_id"] and again["basis"] == "unique_name"
    unknown = await log.subject(_rec(make_record, "Jordan", "entity_type:unknown"))
    assert unknown["basis"] == "ambiguous"  # "unknown" counts as untyped


async def test_canonical_subject_type_withdraws_when_its_only_record_goes(
    make_record: Callable[..., MemoryRecord],
) -> None:
    log = _Log()
    bare = _rec(make_record, "Mercury")
    first = await log.subject(bare)
    typed = _rec(
        make_record,
        "Mercury",
        fingerprint=RecordFingerprint(envelope={"registry": {"subject_type": "software"}}),
    )
    second = await log.subject(typed)
    assert second["entity_id"] == first["entity_id"]
    restated = _rec(
        make_record,
        "Mercury",
        fingerprint=RecordFingerprint(envelope={"registry": {"subject_type": "software"}}),
    )
    third = await log.subject(restated)
    assert third["entity_id"] == first["entity_id"]
    store = entity_index_store_of(log.storage)
    assert (await store.select(NS, "entity", key=first["entity_id"]))[0].data["type"] == "software"
    await log.forget(typed.record_id)
    assert (await store.select(NS, "entity", key=first["entity_id"]))[0].data["type"] == "software"
    await log.forget(restated.record_id)
    assert (await store.select(NS, "entity", key=first["entity_id"]))[0].data["type"] is None
    assert (await store.select(NS, "link", key=bare.record_id))[0].data["type"] is None


async def test_canonical_type_support_tracks_each_raw_version_and_visibility(
    make_record: Callable[..., MemoryRecord],
) -> None:
    log = _Log()
    bare = _rec(make_record, "Mercury")
    entity_id = (await log.subject(bare))["entity_id"]
    raw_one = make_record("first source", memory_type="episodic")
    raw_two = make_record("second source", memory_type="episodic")
    await log.write(raw_one)
    await log.write(raw_two)

    async def typed_from(raw: MemoryRecord) -> MemoryRecord:
        claim = _rec(
            make_record,
            "Mercury",
            fingerprint=RecordFingerprint(
                envelope={
                    "registry": {"subject_type": "software"},
                    "evidence": [
                        {
                            "turn": {
                                "source_id": raw.record_id,
                                "source_version": raw.version,
                                "seg_index": 0,
                            }
                        }
                    ],
                }
            ),
        )
        assert (await log.subject(claim))["entity_id"] == entity_id
        return claim

    first = await typed_from(raw_one)
    second = await typed_from(raw_two)
    store = entity_index_store_of(log.storage)
    assert (await store.select(NS, "entity", key=entity_id))[0].data["type"] == "software"
    first_link = (await store.select(NS, "link", key=first.record_id))[0]
    assert first_link.data["type_sources"] == [
        [raw_one.record_id, raw_one.version, raw_one.content_fingerprint]
    ]

    await log.write(
        make_record(
            "updated first source",
            memory_type="episodic",
            record_id=raw_one.record_id,
            version=raw_one.version + 1,
        )
    )
    assert (await store.select(NS, "link", key=first.record_id))[0].data["type"] is None
    assert (await store.select(NS, "entity", key=entity_id))[0].data["type"] == "software"

    await log.append(
        MemoryEvent(
            kind=EventKind.DECAY_TRANSITION,
            namespace=NS,
            payload={"record_id": raw_two.record_id, "set": {"quarantined": True}},
        )
    )
    assert (await store.select(NS, "link", key=second.record_id))[0].data["type"] is None
    assert (await store.select(NS, "entity", key=entity_id))[0].data["type"] is None
    assert (await store.select(NS, "link", key=bare.record_id))[0].entity_id == entity_id


def test_canonical_object_type_requires_entity_kind(
    make_record: Callable[..., MemoryRecord],
) -> None:
    record = _rec(
        make_record,
        "Atlas",
        "dst:Manual",
        fingerprint=RecordFingerprint(
            envelope={
                "registry": {
                    "subject_type": "software",
                    "object_kind": "entity",
                    "object_entity_type": "document",
                }
            }
        ),
    )
    assert record_name_types(record, ["atlas", "manual"]) == {
        "atlas": "software",
        "manual": "document",
    }
    text = record.model_copy(
        update={
            "tags": [*record.tags, "dst_type:document"],
            "fingerprint": RecordFingerprint(
                envelope={
                    "registry": {
                        "subject_type": "software",
                        "object_kind": "text",
                        "object_entity_type": "document",
                    }
                }
            ),
        }
    )
    assert record_name_types(text, ["atlas", "manual"])["manual"] is None


async def test_deferred_index_never_auto_links(make_record: Callable[..., MemoryRecord]) -> None:
    log = _Log()
    first = await log.subject(_rec(make_record, "Pia"))

    class _Behind:  # the log has an event the index has not applied
        async def get_offset(self, name: str) -> int:
            return 0

        async def read_events(self, after_seq: int = 0, limit: int = 1000) -> list[MemoryEvent]:
            return [MemoryEvent(kind=EventKind.WRITE, namespace=NS, seq=after_seq + 1)]

        async def read_scoped_events(
            self, namespace: str, kinds: tuple[EventKind, ...], *, after_seq: int, limit: int
        ) -> tuple[list[MemoryEvent], int]:
            del namespace, kinds, limit
            return [
                MemoryEvent(kind=EventKind.WRITE, namespace=NS, seq=after_seq + 1)
            ], after_seq + 1

    from memspine.memories.associative import entity_index as module

    record = _rec(make_record, "Pia")
    links = await module.resolve_record_links(_Behind(), record, ON)
    assert links[0]["new"] and links[0]["basis"] == "deferred"
    assert links[0]["entity_id"] != first["entity_id"]


async def test_merge_with_evidence_then_undo_on_erasure(
    make_record: Callable[..., MemoryRecord],
) -> None:
    log = _Log()
    mel = await log.subject(_rec(make_record, "Mel"))
    melanie = await log.subject(_rec(make_record, "Melanie"))
    evidence = _rec(make_record, "Melanie", content="Mel is short for Melanie")
    await log.write(evidence)
    await log.append(merge_event(NS, melanie["entity_id"], mel["entity_id"], [evidence.record_id]))
    assert await entity_status(log.storage, NS, mel["entity_id"]) == "confirmed"
    store = entity_index_store_of(log.storage)
    assert await store.select(NS, "merge", entity_id=melanie["entity_id"])
    # a merge without evidence is never applied
    await log.append(merge_event(NS, mel["entity_id"], melanie["entity_id"], []))
    assert len(await store.select(NS, "merge")) == 1
    await log.forget(evidence.record_id)
    assert await store.select(NS, "merge") == []
    assert await entity_status(log.storage, NS, mel["entity_id"]) == "contested"


async def test_alias_with_evidence_links_and_undoes(
    make_record: Callable[..., MemoryRecord],
) -> None:
    log = _Log()
    melanie = await log.subject(_rec(make_record, "Melanie"))
    evidence = _rec(make_record, "Melanie", content="everyone calls Melanie Mel")
    await log.write(evidence)
    await log.append(alias_event(NS, melanie["entity_id"], "Mel", [evidence.record_id]))
    linked = await log.subject(_rec(make_record, "Mel"))
    assert linked["entity_id"] == melanie["entity_id"] and linked["basis"] == "unique_name"
    assert await entity_status(log.storage, NS, melanie["entity_id"]) == "confirmed"
    await log.forget(evidence.record_id)
    assert await entity_status(log.storage, NS, melanie["entity_id"]) == "contested"


async def test_rebuild_from_the_log_reproduces_ids_and_index(
    make_record: Callable[..., MemoryRecord],
) -> None:
    log = _Log()
    a = _rec(make_record, "Alex", "entity_type:person", "dst:Rome", "rel:lives_in")
    await log.write(a)
    await log.write(_rec(make_record, "Alex", "entity_type:person", "entity_ref:new"))
    await log.write(_rec(make_record, "Alex"))
    evidence = _rec(make_record, "Rome")
    await log.write(evidence)
    links = [lk for e in log.events for lk in e.payload.get(LINKS_KEY, [])]
    await log.append(
        merge_event(NS, links[0]["entity_id"], links[3]["entity_id"], [evidence.record_id])
    )
    await log.forget(a.record_id)
    before = await log.rows()
    ids_before = [lk["entity_id"] for lk in links]
    await log.index.reset()
    assert await log.rows() == []
    for event in log.events:  # replay: links are read from the log, never minted
        await log.index.apply(event)
    assert await log.rows() == before
    assert [
        lk["entity_id"] for e in log.events for lk in e.payload.get(LINKS_KEY, [])
    ] == ids_before
