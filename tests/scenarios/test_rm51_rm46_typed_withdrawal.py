"""RM-51/RM-46: withdrawn type evidence cannot survive in public inverse views."""

from __future__ import annotations

from pathlib import Path

import pytest
from scenario_harness import ScriptedExtractor, boot, candidate, claims, msg, send, settle, support

from memspine.services.graph.qualifiers import QualifierFilter, edge_qualifiers
from memspine.services.storage.entity_index_tables import entity_index_store_of


async def test_last_typed_source_erasure_withdraws_inverse_view_and_keeps_untyped_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    text = "Ana is Ben's parent."
    extractor = ScriptedExtractor()
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="parent_of",
                subject="Ana",
                subject_type="person",
                obj="Ben",
                object_entity_type="person",
                evidence=support(record, text),
            )
        ],
    )
    path = tmp_path / "typed-inverse.db"
    read = {
        "graph_leg": True,
        "graph_leg_seed_hits": 0,
        "graph_leg_min_seeds": 1,
        "record_access": False,
    }
    eng = await boot(monkeypatch, path, extractor=extractor, resolver=True, read=read)
    try:
        bare = await eng.write(
            "Ana has an unspecified kind.", namespace="a", memory_type="semantic", entity="Ana"
        )
        index = entity_index_store_of(eng._require_started())
        (bare_link,) = await index.select("a", "link", key=bare.record_id)
        ana_id = bare_link.entity_id
        assert (await index.select("a", "entity", key=ana_id))[0].data["type"] is None
        [raw] = await send(eng, [msg("typed-parent", "Ana", text, "2026-10-01T09:00Z")])
        await settle(eng)
        [claim] = await claims(eng)
        assert (await index.select("a", "entity", key=ana_id))[0].data["type"] == "person"

        async def public_view() -> tuple[object, ...]:
            result = await eng.read(
                "Ben Ana parent",
                namespace="a",
                mode="retrieve",
                focal_entity="Ben",
                graph_filter=QualifierFilter(subject_entity_types=frozenset({"person"})),
            )
            return result.graph_views

        before = await public_view()
        assert len(before) == 1
        assert before[0].claim_id == claim.record_id
        assert before[0].subject_entity_type == "person"
        assert before[0].object_entity_type == "person"
        await eng.forget(raw.record_id, namespace="a", hard=True, cascade=False)
        assert (await index.select("a", "entity", key=ana_id))[0].data["type"] is None
        assert (await index.select("a", "link", key=bare.record_id))[0].entity_id == ana_id
        assert await public_view() == ()
        await settle(eng)
        assert await public_view() == ()
        assert eng._graph is not None
        assert not [
            edge
            for edge in await eng._graph.edge_list("a")
            if edge.weight > 0
            and edge.properties.get("record_id") == claim.record_id
            and (q := edge_qualifiers(edge.properties)) is not None
            and q.subject_entity_type == "person"
        ]
        await eng.rebuild()
        assert await public_view() == ()
        await eng.stop()
        eng = await boot(monkeypatch, path, extractor=extractor, resolver=True, read=read)
        index = entity_index_store_of(eng._require_started())
        assert (await index.select("a", "entity", key=ana_id))[0].data["type"] is None
        assert await public_view() == ()
    finally:
        await eng.stop()
