"""RM145: the ordinary and native doors share one exact ADR089 selector."""

from __future__ import annotations

import pytest

from memspine.memories.associative.entity_index import _match, _representative
from memspine.services.storage.entity_index_tables import EntityIndexRow, MemoryEntityIndexStore
from memspine.store.entity_resolution import (
    IncompleteEntityDecision,
    match_index,
    representative,
)

NS = "a"
NAME = "bob"


def entity(
    local: str, *, kind: str = "new", etype: str | None = None, seq: int = 1
) -> EntityIndexRow:
    eid = f"ent:a:{local}"
    return EntityIndexRow(NS, "entity", eid, eid, data={"basis": kind, "type": etype}, seq=seq)


def name(local: str, *, ref: str = "name", seq: int = 1) -> EntityIndexRow:
    return EntityIndexRow(NS, "name", NAME, f"ent:a:{local}", ref, seq=seq)


def merge(absorbed: str, keeper: str, *, seq: int = 1) -> EntityIndexRow:
    return EntityIndexRow(
        NS, "merge", f"merge-{absorbed}", f"ent:a:{keeper}", f"ent:a:{absorbed}", seq=seq
    )


@pytest.mark.parametrize(
    ("rows", "requested", "expected"),
    [
        ([], None, ("none", None, [])),
        (
            [entity("person", etype="person"), name("person")],
            "place",
            ("type_clash", None, ["ent:a:person"]),
        ),
        (
            [entity("person", etype="person"), name("person")],
            "person",
            ("unique", "ent:a:person", []),
        ),
        (
            [entity("placeholder", kind="ambiguous"), name("placeholder")],
            None,
            ("unique", "ent:a:placeholder", []),
        ),
        (
            [entity("z"), name("z"), entity("a"), name("a")],
            None,
            ("ambiguous", None, ["ent:a:a", "ent:a:z"]),
        ),
        (
            [
                entity("z"),
                name("z"),
                entity("a"),
                name("a"),
                entity("p", kind="ambiguous"),
                name("p"),
            ],
            None,
            ("ambiguous", "ent:a:p", ["ent:a:a", "ent:a:z"]),
        ),
        (
            [
                entity("keeper"),
                name("absorbed"),
                name("keeper", ref="alias:one"),
                merge("absorbed", "keeper"),
            ],
            None,
            ("unique", "ent:a:keeper", []),
        ),
        (
            [
                entity("person", etype="person"),
                name("person"),
                entity("place", etype="place"),
                name("place"),
            ],
            None,
            ("ambiguous", None, ["ent:a:person", "ent:a:place"]),
        ),
    ],
)
async def test_shared_selector_matches_ordinary_resolver(
    rows: list[EntityIndexRow], requested: str | None, expected: tuple[str, str | None, list[str]]
) -> None:
    store = MemoryEntityIndexStore()
    await store.put(rows)
    decision = await match_index(store.select, NS, NAME, requested, strict=True)
    actual = decision.outcome, decision.selected_id, list(decision.candidates)
    assert actual == expected
    assert await _match(store, NS, NAME, requested) == expected


async def test_representative_sequence_cutoff_and_exclude_match_existing_rule() -> None:
    store = MemoryEntityIndexStore()
    await store.put(
        [entity("old", seq=1), name("old", seq=1), entity("new", seq=3), merge("old", "new", seq=3)]
    )
    assert await representative(store.select, NS, "ent:a:old", through_seq=2) == "ent:a:old"
    assert await _representative(store, NS, "ent:a:old", through_seq=2) == "ent:a:old"
    assert await _match(store, NS, NAME, None, before_seq=3) == ("unique", "ent:a:old", [])
    assert await _match(store, NS, NAME, None, exclude="ent:a:new") == ("none", None, [])


async def test_strict_native_selector_refuses_cyclic_merge_chain() -> None:
    store = MemoryEntityIndexStore()
    await store.put([entity("a"), name("a"), entity("b"), merge("a", "b"), merge("b", "a")])
    with pytest.raises(IncompleteEntityDecision, match="cyclic"):
        await match_index(store.select, NS, NAME, None, strict=True)


async def test_strict_native_selector_refuses_name_with_missing_representative() -> None:
    store = MemoryEntityIndexStore()
    await store.put([entity("live"), name("live"), name("missing", ref="alias")])
    assert await _match(store, NS, NAME, None) == ("unique", "ent:a:live", [])
    with pytest.raises(IncompleteEntityDecision, match="missing"):
        await match_index(store.select, NS, NAME, None, strict=True)
