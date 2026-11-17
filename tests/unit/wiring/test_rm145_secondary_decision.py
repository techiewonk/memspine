"""RM145: native pinned WRITE checks the complete ADR089 secondary decision."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from memspine.clients.sqlite import SQLiteClient, SQLiteSpec
from memspine.config.constants import CUE_TAG
from memspine.memories.associative.entities import (
    EntityPolicy,
    name_fingerprint,
    record_entity_names,
    record_name_types,
    role_fillers,
)
from memspine.memories.associative.entity_index import with_entity_links
from memspine.services.storage.entity_index_tables import EntityIndexRow
from memspine.services.storage.sqlite.engine import SQLiteStorage
from memspine.store.entity_pin import (
    PinPreconditionError,
    PinProof,
    PinSecondaryDecisionChanged,
    link_source_types,
    record_digest,
)
from memspine.store.events import EventKind, MemoryEvent, fingerprint_payload
from memspine.store.records import MemoryRecord, RecordFingerprint

NS = "a"
BOB = "bob"
POLICY = EntityPolicy.from_policy(True)


def _entity(local: str, *, etype: str | None = None, basis: str = "new") -> EntityIndexRow:
    eid = f"ent:a:{local}"
    return EntityIndexRow(NS, "entity", eid, eid, data={"type": etype, "basis": basis})


def _name(local: str, *, ref: str = "name") -> EntityIndexRow:
    return EntityIndexRow(NS, "name", BOB, f"ent:a:{local}", ref)


def _merge(absorbed: str, kept: str) -> EntityIndexRow:
    return EntityIndexRow(NS, "merge", f"merge-{absorbed}", f"ent:a:{kept}", f"ent:a:{absorbed}")


def _rows(path: Path) -> dict[str, tuple[tuple[object, ...], ...]]:
    with sqlite3.connect(path) as conn:
        names = [
            name
            for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if not name.startswith("sqlite_")
        ]
        return {
            name: tuple(conn.execute(f'SELECT * FROM "{name}"').fetchall())
            for name in sorted(names)
        }


async def _opened(path: Path) -> tuple[SQLiteClient, SQLiteStorage]:
    client = SQLiteClient(SQLiteSpec(str(path)))
    await client.open()
    storage = SQLiteStorage(client)
    await storage.start()
    return client, storage


async def _prepared(storage: SQLiteStorage, *, bob_type: str | None = None) -> MemoryEvent:
    tags = ["entity_ref:new", "dst:Bob"]
    if bob_type is not None:
        tags.append(f"dst_type:{bob_type}")
    record = MemoryRecord(
        namespace=NS, memory_type="semantic", content="Alice knows Bob", entity="Alice", tags=tags
    )
    event = MemoryEvent(
        kind=EventKind.WRITE, namespace=NS, payload={"record": record.model_dump(mode="json")}
    )
    return await with_entity_links(storage, event, POLICY)


def _second(event: MemoryEvent) -> dict[str, object]:
    return next(
        link for link in event.payload["entity_links"] if link["name_fp"] == name_fingerprint(BOB)
    )


def _changed(event: MemoryEvent, **changes: object) -> MemoryEvent:
    links = [dict(link) for link in event.payload["entity_links"]]
    next(link for link in links if link["name_fp"] == name_fingerprint(BOB)).update(changes)
    payload = {**event.payload, "entity_links": links}
    return event.model_copy(
        update={"payload": payload, "fingerprint": fingerprint_payload(payload)}
    )


@pytest.mark.parametrize(
    ("catalogue", "bob_type", "expected"),
    [
        ([], None, ("new", True, [])),
        ([_entity("p", etype="person"), _name("p")], "place", ("type_clash", True, ["ent:a:p"])),
        ([_entity("p", etype="person"), _name("p")], "person", ("unique_name", False, [])),
        (
            [_entity("placeholder", basis="ambiguous"), _name("placeholder")],
            None,
            ("unique_name", False, []),
        ),
        (
            [_entity("b"), _name("b"), _entity("a"), _name("a")],
            None,
            ("ambiguous", True, ["ent:a:a", "ent:a:b"]),
        ),
        (
            [
                _entity("b"),
                _name("b"),
                _entity("a"),
                _name("a"),
                _entity("p", basis="ambiguous"),
                _name("p"),
            ],
            None,
            ("ambiguous", False, ["ent:a:a", "ent:a:b"]),
        ),
        (
            [
                _entity("keeper"),
                _name("absorbed"),
                _name("keeper", ref="alias:one"),
                _merge("absorbed", "keeper"),
            ],
            None,
            ("unique_name", False, []),
        ),
    ],
)
async def test_native_accepts_each_fresh_shared_decision(
    tmp_path: Path,
    catalogue: list[EntityIndexRow],
    bob_type: str | None,
    expected: tuple[str, bool, list[str]],
) -> None:
    client, storage = await _opened(tmp_path / "branch.db")
    try:
        await storage.entity_index_store().put(catalogue)
        prepared = await _prepared(storage, bob_type=bob_type)
        second = _second(prepared)
        assert (second["basis"], second["new"], second["candidates"]) == expected
        accepted = await storage.append_event(prepared)
        assert accepted.seq == 1
        assert _second(accepted) == second
    finally:
        await storage.stop()
        await client.close()


@pytest.mark.parametrize(
    "mutation",
    [
        "two_real_unique",
        "one_real_new",
        "omit_candidate",
        "stale_new_id",
        "wrong_representative",
        "wrong_basis",
        "wrong_status",
        "extra_candidate",
    ],
)
@pytest.mark.parametrize("door", ["event", "outbox"])
async def test_native_refuses_changed_fresh_decision_without_any_committed_delta(
    tmp_path: Path, mutation: str, door: str
) -> None:
    path = tmp_path / "refusal.db"
    client, storage = await _opened(path)
    try:
        catalogue = [_entity("b"), _name("b")]
        if mutation in ("two_real_unique", "omit_candidate", "wrong_representative"):
            catalogue += [_entity("a"), _name("a")]
        if mutation == "wrong_representative":
            catalogue += [_entity("p", basis="ambiguous"), _name("p")]
        if mutation == "extra_candidate":
            catalogue += [_entity("unrelated")]
        await storage.entity_index_store().put(catalogue)
        prepared = await _prepared(storage)
        if mutation == "two_real_unique":
            forged = _changed(
                prepared, entity_id="ent:a:b", new=False, basis="unique_name", candidates=[]
            )
        elif mutation == "one_real_new":
            forged = _changed(
                prepared, entity_id="ent:a:fresh", new=True, basis="new", candidates=[]
            )
        elif mutation == "omit_candidate":
            forged = _changed(prepared, candidates=["ent:a:a"])
        elif mutation == "stale_new_id":
            forged = _changed(prepared, entity_id="ent:a:fresh", new=True, basis="new")
            await storage.entity_index_store().put([_entity("fresh")])
        elif mutation == "wrong_representative":
            forged = _changed(prepared, entity_id="ent:a:b")
        elif mutation == "wrong_basis":
            forged = _changed(prepared, basis="ambiguous")
        elif mutation == "wrong_status":
            forged = _changed(prepared, status=None)
        else:
            forged = _changed(prepared, candidates=["ent:a:unrelated"])
        before = _rows(path)
        with pytest.raises(PinSecondaryDecisionChanged):
            if door == "outbox":
                await storage.append_with_outbox(forged, [])
            else:
                await storage.append_event(forged)
        assert _rows(path) == before
    finally:
        await storage.stop()
        await client.close()


async def test_native_rejects_malformed_secondary_as_permanent(tmp_path: Path) -> None:
    path = tmp_path / "malformed.db"
    client, storage = await _opened(path)
    try:
        prepared = await _prepared(storage)
        forged = _changed(prepared, name_fp=name_fingerprint("unrelated"))
        before = _rows(path)
        with pytest.raises(PinPreconditionError):
            await storage.append_event(forged)
        assert _rows(path) == before
    finally:
        await storage.stop()
        await client.close()


@pytest.mark.parametrize("source_kind", ["cue", "shared", "zero_trust"])
async def test_native_rejects_policy_independent_ineligible_pinned_source(
    tmp_path: Path, source_kind: str
) -> None:
    path = tmp_path / "ineligible.db"
    client, storage = await _opened(path)
    try:
        prepared = await _prepared(storage)
        record = MemoryRecord.model_validate(prepared.payload["record"])
        if source_kind == "cue":
            record = record.model_copy(update={"tags": [*record.tags, CUE_TAG]})
        elif source_kind == "shared":
            record = record.model_copy(update={"memory_type": "shared"})
        else:
            record = record.model_copy(update={"trust": 0.0})
        proof = PinProof.from_event(prepared, accepted=False)
        assert proof is not None
        payload = {
            **prepared.payload,
            "record": record.model_dump(mode="json"),
            "entity_pin_precondition": replace(
                proof, input_digest=record_digest(record)
            ).to_payload(),
        }
        forged = prepared.model_copy(
            update={"payload": payload, "fingerprint": fingerprint_payload(payload)}
        )
        before = _rows(path)
        with pytest.raises(PinPreconditionError):
            await storage.append_event(forged)
        assert _rows(path) == before
    finally:
        await storage.stop()
        await client.close()


@pytest.mark.parametrize(
    ("binding", "valid"),
    [
        ({"value_kind": "entity", "value": "Bob", "entity_type": "person"}, False),
        ({"role_name": 42, "value_kind": "entity", "value": "Bob", "entity_type": "person"}, False),
        (
            {"role_name": " ", "value_kind": "entity", "value": "Bob", "entity_type": "person"},
            False,
        ),
        ({"role_name": "object", "value_kind": "entity", "entity_type": "person"}, False),
        (
            {"role_name": "object", "value_kind": "entity", "value": 42, "entity_type": "person"},
            False,
        ),
        (
            {"role_name": "object", "value_kind": "entity", "value": " ", "entity_type": "person"},
            False,
        ),
        (
            {"role_name": "object", "value_kind": "text", "value": "Bob", "entity_type": "person"},
            False,
        ),
        (
            {
                "role_name": "object",
                "value_kind": "entity",
                "value": "Bob",
                "entity_type": "person",
            },
            True,
        ),
    ],
)
async def test_native_role_source_shape_matches_ordinary_parser(
    tmp_path: Path, binding: dict[str, object], valid: bool
) -> None:
    path = tmp_path / "role-source.db"
    client, storage = await _opened(path)
    try:
        record = MemoryRecord(
            namespace=NS,
            memory_type="semantic",
            content="Alice knows Bob",
            entity="Alice",
            tags=["entity_ref:new"],
            fingerprint=RecordFingerprint(envelope={"role_bindings": [binding]}),
        )
        event = MemoryEvent(
            kind=EventKind.WRITE,
            namespace=NS,
            payload={"record": record.model_dump(mode="json")},
        )
        prepared = await with_entity_links(storage, event, POLICY)
        names = record_entity_names(record, POLICY)
        source = link_source_types(record)
        if valid:
            assert role_fillers(record) == [("object", "Bob", "person")]
            assert names == ["alice", "bob"]
            assert source[name_fingerprint("bob")] == ("bob", "person")
            assert record_name_types(record, names)["bob"] == "person"
            assert len(prepared.payload["entity_links"]) == 2
            accepted = await storage.append_event(prepared)
            assert accepted.seq == 1
        else:
            assert role_fillers(record) == []
            assert names == ["alice"]
            assert name_fingerprint("bob") not in source
            assert len(prepared.payload["entity_links"]) == 1
            forged_link = {
                "name_fp": name_fingerprint("bob"),
                "entity_id": "ent:a:forged-bob",
                "new": True,
                "basis": "new",
                "status": "provisional",
                "type": "person",
                "candidates": [],
            }
            payload = {
                **prepared.payload,
                "entity_links": [*prepared.payload["entity_links"], forged_link],
            }
            forged = prepared.model_copy(
                update={"payload": payload, "fingerprint": fingerprint_payload(payload)}
            )
            before = _rows(path)
            with pytest.raises(PinPreconditionError):
                await storage.append_event(forged)
            assert _rows(path) == before
    finally:
        await storage.stop()
        await client.close()
