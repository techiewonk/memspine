"""RM-51 explicit entity types through the ordinary rule-window write pipeline."""

from __future__ import annotations

from pathlib import Path

import pytest
from scenario_harness import ScriptedExtractor, candidate, msg, send, settle, support

from memspine.observability import tap
from memspine.read.pipeline import router as read_router
from memspine.services.graph.qualifiers import AssertionModality, QualifierFilter, edge_qualifiers
from memspine.services.storage.entity_index_tables import entity_index_store_of
from memspine.store.events import EventKind


@pytest.mark.parametrize("outbox", [True])
async def test_four_explicit_types_reach_claims_registry_and_public_graph_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outbox: bool
) -> None:
    from scenario_harness import boot

    fixtures = [
        ("Atlas is part of Performance.", "Atlas", "Performance", "concept"),
        ("Caching is part of Performance.", "Caching", "Performance", "concept"),
        ("Atlas is part of Handbook.", "Atlas", "Handbook", "document"),
        ("API Guide is part of Handbook.", "API Guide", "Handbook", "document"),
        ("Atlas is part of Toolkit.", "Atlas", "Toolkit", "software"),
        ("Core SDK is part of Toolkit.", "Core SDK", "Toolkit", "software"),
        ("Launch Day is part of Summit Week.", "Launch Day", "Summit Week", "event"),
        ("Demo Day is part of Summit Week.", "Demo Day", "Summit Week", "event"),
        ("Atlas is part of Team.", "Atlas", "Team", "person"),
        ("Mira is part of Team.", "Mira", "Team", "person"),
    ]
    extractor = ScriptedExtractor()
    for content, subject, obj, entity_type in fixtures:
        extractor.on(
            content,
            lambda record, scope, c=content, s=subject, o=obj, t=entity_type: [
                candidate(
                    record,
                    scope,
                    predicate="part_of",
                    subject=s,
                    subject_type=t,
                    obj=o,
                    object_entity_type=t,
                    evidence=support(record, c),
                )
            ],
        )
    eng = await boot(
        monkeypatch,
        tmp_path / "typed.db",
        extractor=extractor,
        resolver=True,
        read={
            "hybrid": True,
            "record_access": False,
            "graph_leg": True,
            "graph_leg_seed_hits": 0,
            "family_fusion": True,
        },
    )
    try:
        # An accepted name with no canonical type precedes the typed claim.
        # Its index node is promoted by the concept claim, then must return to
        # UNKNOWN when that sole typed source is erased.
        untyped = await eng.write(
            "Atlas has an unspecified kind.", namespace="a", memory_type="semantic", entity="Atlas"
        )
        index = entity_index_store_of(eng._require_started())
        (untyped_link,) = await index.select("a", "link", key=untyped.record_id)
        original_atlas_id = untyped_link.entity_id
        assert (await index.select("a", "entity", key=original_atlas_id))[0].data["type"] is None
        await send(
            eng,
            [
                msg(f"m-{i}", "Mira", content, f"2026-10-{i + 1:02d}T09:00Z")
                for i, (content, *_rest) in enumerate(fixtures)
            ],
        )
        await settle(eng)
        storage = eng._require_started()
        claims = [
            record
            for record in await storage.list_records("a", "semantic")
            if "non_generative" in record.tags
        ]
        assert len(claims) == 10
        assert {claim.fingerprint.envelope["registry"]["subject_type"] for claim in claims} == {
            "concept",
            "document",
            "software",
            "event",
            "person",
        }
        events = await storage.read_events(after_seq=0, limit=2000)
        markers = [
            event
            for event in events
            if event.kind is EventKind.MARKER and event.actor == "resolver_projection"
        ]
        assert len(markers) == 20
        assert {event.payload["type"] for event in markers} == {
            "concept",
            "document",
            "software",
            "event",
            "person",
        }
        assert {event.payload["projection"]["selector"] for event in markers} == {
            "subject",
            "object",
        }
        assert eng._associative is not None
        atlas_nodes = (await (await eng._associative.entity_lookup("a")).as_dict())["atlas"]
        assert len(set(atlas_nodes)) == 4  # concept/document/software/person share the surface
        assert original_atlas_id in atlas_nodes
        assert (await index.select("a", "entity", key=original_atlas_id))[0].data[
            "type"
        ] == "concept"
        graph_reads: list[tuple[str, dict[str, object]]] = []

        def observe(stage: str, /, **fields: object) -> None:
            if stage in {"read.graph_filter", "read.graph_hop"}:
                graph_reads.append((stage, dict(fields)))

        monkeypatch.setattr(tap, "event", observe)
        monkeypatch.setattr(tap, "enabled", lambda: True)
        graph_legs: list[object] = []
        real_fuse = read_router.fuse_families

        def capture_fuse(
            vh: object, lh: object, hybrid: object, extra_legs: object, **kw: object
        ) -> object:
            graph_legs.extend(extra_legs)
            return real_fuse(vh, lh, hybrid, extra_legs, **kw)

        monkeypatch.setattr(read_router, "fuse_families", capture_fuse)
        by_type = {
            entity_type: {
                source.record_id
                for source in await storage.list_records("a", "episodic")
                if source.content
                in {content for content, _s, _o, item_type in fixtures if item_type == entity_type}
            }
            for entity_type in ("concept", "document", "software", "event", "person")
        }
        for entity_type, expected_sources in by_type.items():
            graph_reads.clear()
            graph_legs.clear()
            hits = await eng.search(
                "Atlas Caching API Guide Core SDK Launch Day Demo Day Mira",
                namespace="a",
                top_k=20,
                graph_filter=QualifierFilter(
                    assertion_modalities=frozenset({AssertionModality.ASSERTED}),
                    subject_entity_types=frozenset({entity_type}),
                    object_entity_types=frozenset({entity_type}),
                ),
            )
            assert hits
            assert any(
                stage == "read.graph_filter" and 0 < int(fields.get("admitted", 0)) < 20
                for stage, fields in graph_reads
            ), (entity_type, graph_reads)
            served = {
                hit.record_id
                for leg in graph_legs
                if getattr(leg, "name", "") == "graph"
                for hit in leg
            }
            assert served == expected_sources, (
                entity_type,
                served,
                expected_sources,
                graph_legs,
                graph_reads,
            )
        erased = next(
            source.record_id
            for source in await storage.list_records("a", "episodic")
            if source.content == "Atlas is part of Performance."
        )
        erased_claim = next(
            claim.record_id
            for claim in claims
            if claim.fingerprint.envelope["subject"]["surface"] == "Atlas"
            and claim.fingerprint.envelope["registry"]["subject_type"] == "concept"
        )
        await eng.forget(erased, namespace="a", hard=True, cascade=False)
        assert (await index.select("a", "entity", key=original_atlas_id))[0].data["type"] is None
        assert (await index.select("a", "link", key=untyped.record_id))[
            0
        ].entity_id == original_atlas_id
        graph_legs.clear()
        await eng.search(
            "Atlas Caching API Guide Core SDK Launch Day Demo Day Mira",
            namespace="a",
            top_k=20,
            graph_filter=QualifierFilter(subject_entity_types=frozenset({"concept"})),
        )
        assert erased not in {
            hit.record_id
            for leg in graph_legs
            if getattr(leg, "name", "") == "graph"
            for hit in leg
        }
        await settle(eng)  # recompilation cannot restore unsupported type qualifiers
        assert eng._graph is not None
        assert not [
            edge
            for edge in await eng._graph.edge_list("a")
            if edge.weight > 0
            and edge.properties.get("record_id") == erased_claim
            and (q := edge_qualifiers(edge.properties)) is not None
            and q.subject_entity_type == "concept"
        ]
        await eng.rebuild()
        graph_legs.clear()
        await eng.search(
            "Atlas Caching API Guide Core SDK Launch Day Demo Day Mira",
            namespace="a",
            top_k=20,
            graph_filter=QualifierFilter(subject_entity_types=frozenset({"concept"})),
        )
        concept_served = {
            hit.record_id
            for leg in graph_legs
            if getattr(leg, "name", "") == "graph"
            for hit in leg
        }
        assert erased not in concept_served
        assert concept_served <= by_type["concept"] - {erased}
        assert erased not in {
            source_id
            for event in await storage.read_events(after_seq=0, limit=4000)
            if event.actor == "resolver_projection" and event.payload.get("type") == "concept"
            for source_id in event.payload.get("source_ids", ())
            if event.payload.get("name") or event.payload.get("surface")
        }
        await eng.stop()
        eng = await boot(
            monkeypatch,
            tmp_path / "typed.db",
            extractor=extractor,
            resolver=True,
            read={
                "hybrid": True,
                "record_access": False,
                "graph_leg": True,
                "graph_leg_seed_hits": 0,
                "family_fusion": True,
            },
        )
        reopened_index = entity_index_store_of(eng._require_started())
        assert (await reopened_index.select("a", "entity", key=original_atlas_id))[0].data[
            "type"
        ] is None
        graph_legs.clear()
        await eng.search(
            "Atlas Caching API Guide Core SDK Launch Day Demo Day Mira",
            namespace="a",
            top_k=20,
            graph_filter=QualifierFilter(subject_entity_types=frozenset({"concept"})),
        )
        assert erased not in {
            hit.record_id
            for leg in graph_legs
            if getattr(leg, "name", "") == "graph"
            for hit in leg
        }
    finally:
        await eng.stop()
