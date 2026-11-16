"""The public intake door produces a typed claim whose inverse is a read sidecar."""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from scenario_harness import ScriptedExtractor, boot, candidate, claims, msg, send, settle, support

import memspine
from memspine import Engine
from memspine.config.schema import MemspineConfig
from memspine.read.pipeline import router as read_router
from memspine.services.graph.qualifiers import AssertionModality, Polarity, QualifierFilter
from memspine.services.llm.base import LLMRouter
from memspine.services.storage.graph_admission import _CURRENT


@pytest.mark.parametrize("modality", ["negated", "hypothetical"])
async def test_public_nonasserted_candidate_has_no_inverse_view(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, modality: str
) -> None:
    extractor = ScriptedExtractor()
    text = f"Ana {modality} parent_of Ben."
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="parent_of",
                subject="Ana",
                obj="Ben",
                object_entity_type="person",
                evidence=support(record, text),
                modality=modality,
            )
        ],
    )
    eng = await boot(
        monkeypatch,
        tmp_path / f"rm46-{modality}.db",
        extractor=extractor,
        read={
            "graph_leg": True,
            "graph_leg_seed_hits": 0,
            "graph_leg_min_seeds": 1,
            "record_access": False,
        },
    )
    try:
        await send(eng, [msg("m1", "Ana", text, "2026-10-01T09:00:00+00:00")])
        await settle(eng)
        result = await eng.read(
            "Ben Ana parent", namespace="a", mode="retrieve", focal_entity="Ben"
        )
        assert result.graph_views == ()  # current public graph path admits neither candidate
    finally:
        await eng.stop()


async def test_public_read_rejects_forged_qualifier_authority(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    extractor = ScriptedExtractor()
    text = "Ana is Ben's parent."
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="parent_of",
                subject="Ana",
                obj="Ben",
                object_entity_type="person",
                evidence=support(record, text),
            )
        ],
    )
    eng = await boot(
        monkeypatch,
        tmp_path / "rm46-forged-qualifiers.db",
        extractor=extractor,
        read={
            "graph_leg": True,
            "graph_leg_seed_hits": 0,
            "graph_leg_min_seeds": 1,
            "record_access": False,
        },
    )
    try:
        [source] = await send(eng, [msg("m1", "Ana", text, "2026-10-01T09:00:00+00:00")])
        await settle(eng)
        [claim] = await claims(eng)
        graph = eng._graph
        assert graph is not None
        edge = next(
            item
            for item in await graph.edge_list("a")
            if item.properties.get("record_id") == claim.record_id
            and item.properties.get("edge_kind") == "projection"
        )

        async def read(graph_filter: QualifierFilter | None = None):
            return await eng.read(
                "Ben Ana parent",
                namespace="a",
                mode="retrieve",
                focal_entity="Ben",
                graph_filter=graph_filter,
            )

        baseline = await read()
        assert len(baseline.graph_views) == 1
        assert baseline.graph_views[0].evidence_ids == (source.record_id,)
        assert baseline.graph_views[0].qualifiers.independent_support_count == 1
        props = edge.properties

        async def rejects(
            mutated: dict[str, object], graph_filter: QualifierFilter | None = None
        ) -> None:
            await graph.upsert_edge(edge.src, edge.dst, edge.rel_type, mutated, namespace="a")
            assert (await read(graph_filter)).graph_views == ()
            await graph.upsert_edge(edge.src, edge.dst, edge.rel_type, props, namespace="a")

        await rejects(
            {
                **props,
                "evidence_roots": {source.record_id: ["fake-root-a", "fake-root-b"]},
                "qualifiers": {**props["qualifiers"], "independent_support_count": 2},
            },
            QualifierFilter(min_independent_support=2),
        )
        await rejects(
            {**props, "qualifiers": {**props["qualifiers"], "polarity": "negative"}},
            QualifierFilter(polarities=frozenset({Polarity.NEGATIVE})),
        )
        await rejects(
            {**props, "qualifiers": {**props["qualifiers"], "assertion_modality": "hypothetical"}},
        )
        await rejects(
            {
                **props,
                "qualifiers": {**props["qualifiers"], "valid_from": "2020-01-01T00:00:00+00:00"},
            },
            QualifierFilter(valid_at=datetime.fromisoformat("2020-02-01T00:00:00+00:00")),
        )
        await rejects({**props, "qualifiers": {**props["qualifiers"], "valid_open_ended": False}})
        await rejects({**props, "qualifiers": {**props["qualifiers"], "claim_state": "contested"}})
        await rejects(
            {**props, "qualifiers": {**props["qualifiers"], "statement_kind": "directive"}}
        )
        await rejects(
            {
                **props,
                "qualifiers": {
                    **props["qualifiers"],
                    "provenance": {**props["qualifiers"]["provenance"], "origin_type": "document"},
                },
            }
        )
        await rejects(
            {**props, "qualifiers": {**props["qualifiers"], "topical_domain": "health"}},
            QualifierFilter(topical_domains=frozenset({"health"})),
        )
        await rejects(
            {
                **props,
                "qualifiers": {
                    **props["qualifiers"],
                    "sensitivity": ["health"],
                    "sensitivity_checked": True,
                },
            },
            QualifierFilter(sensitivities=frozenset({"health"})),
        )
        assert len((await read()).graph_views) == 1
    finally:
        await eng.stop()


async def test_public_typed_intake_inverse_survives_rebuild_and_reopen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    expected = (
        Path(
            os.environ.get(
                "MEMSPINE_EXPECTED_SRC", str(Path(__file__).resolve().parents[2] / "src")
            )
        ).resolve()
        / "memspine"
    )
    assert Path(memspine.__file__).resolve().parent == expected
    extractor = ScriptedExtractor()
    text = "Ana is Ben's parent."
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="parent_of",
                subject="Ana",
                obj="Ben",
                object_entity_type="person",
                evidence=support(record, text),
            )
        ],
    )
    path = tmp_path / "rm46-public.db"
    read = {
        "graph_leg": True,
        "graph_leg_seed_hits": 0,
        "graph_leg_min_seeds": 1,
        "record_access": False,
    }
    eng = await boot(monkeypatch, path, extractor=extractor, read=read)
    try:
        assemble = read_router.materialize_graph_views

        async def pinned_assembly(*args: object, **kwargs: object) -> object:
            token = _CURRENT.get()
            assert token is not None and token.kind == "read"
            return await assemble(*args, **kwargs)

        monkeypatch.setattr(read_router, "materialize_graph_views", pinned_assembly)
        [source] = await send(eng, [msg("m1", "Ana", text, "2026-10-01T09:00:00+00:00")])
        await settle(eng)
        [claim] = await claims(eng)
        assert (claim.subject, claim.predicate, claim.object) == ("Ana", "parent_of", "Ben")
        events_before = len(await eng._storage.read_events(after_seq=0, limit=10000))
        edges_before = await eng._graph.edge_list("a")

        async def checked_read() -> None:
            result = await eng.read(
                "Ben Ana parent", namespace="a", mode="retrieve", focal_entity="Ben"
            )
            assert len(result.graph_views) == 1, result.graph_views
            (view,) = result.graph_views
            assert (view.subject, view.label, view.object) == ("Ben", "child_of", "Ana")
            assert view.claim_id == claim.record_id
            assert source.record_id in view.evidence_ids
            assert not view.asserted
            forward = await eng.read(
                "Ana Ben parent", namespace="a", mode="retrieve", focal_entity="Ana"
            )
            assert [(v.subject, v.label, v.object, v.asserted) for v in forward.graph_views] == [
                ("Ana", "parent_of", "Ben", True)
            ]
            assert view.qualifiers.known_at is not None
            known = await eng.read(
                "Ben Ana parent",
                namespace="a",
                mode="retrieve",
                focal_entity="Ben",
                graph_filter=QualifierFilter(known_as_of=view.qualifiers.known_at),
            )
            assert len(known.graph_views) == 1
            unknown = await eng.read(
                "Ben Ana parent",
                namespace="a",
                mode="retrieve",
                focal_entity="Ben",
                graph_filter=QualifierFilter(
                    known_as_of=view.qualifiers.known_at - timedelta(microseconds=1)
                ),
            )
            assert unknown.graph_views == ()
            assert view.qualifiers.valid_from is not None
            valid = await eng.read(
                "Ben Ana parent",
                namespace="a",
                mode="retrieve",
                focal_entity="Ben",
                graph_filter=QualifierFilter(valid_at=view.qualifiers.valid_from),
            )
            assert len(valid.graph_views) == 1
            not_yet = await eng.read(
                "Ben Ana parent",
                namespace="a",
                mode="retrieve",
                focal_entity="Ben",
                graph_filter=QualifierFilter(
                    valid_at=view.qualifiers.valid_from - timedelta(days=1)
                ),
            )
            assert not_yet.graph_views == ()

        await checked_read()
        with monkeypatch.context() as no_scan:

            async def forbid_namespace_scan(*args: object, **kwargs: object) -> None:
                raise AssertionError("focal filtered read scanned the namespace edge list")

            no_scan.setattr(eng._graph, "edge_list", forbid_namespace_scan)
            targeted = await eng.read(
                "Ben Ana parent",
                namespace="a",
                mode="retrieve",
                focal_entity="Ben",
                graph_filter=QualifierFilter(
                    assertion_modalities=frozenset({AssertionModality.ASSERTED})
                ),
            )
            assert len(targeted.graph_views) == 1
        assert len(await eng._storage.read_events(after_seq=0, limit=10000)) == events_before
        assert await eng._graph.edge_list("a") == edges_before
        assert await claims(eng) == [claim]
        await eng.rebuild()
        await checked_read()
    finally:
        await eng.stop()
    reopened = await boot(monkeypatch, path, extractor=extractor, read=read)
    try:
        result = await reopened.read(
            "Ben Ana parent", namespace="a", mode="retrieve", focal_entity="Ben"
        )
        assert [view.claim_id for view in result.graph_views] == [claim.record_id]
    finally:
        await reopened.stop()
    assert all(
        Path(module.__file__).resolve().is_relative_to(expected)
        for name, module in sys.modules.items()
        if name.startswith("memspine.") and getattr(module, "__file__", None)
    )


async def test_warm_cache_and_focal_read_recheck_consent_after_revoke(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def no_models(
        config: MemspineConfig, hooks: object = None, wiring: object = None
    ) -> LLMRouter:
        return LLMRouter({})

    monkeypatch.setattr("memspine.runtime.container.build_llm_router", no_models)
    extractor = ScriptedExtractor()
    text = "Ana is Ben's parent."
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="parent_of",
                subject="Ana",
                obj="Ben",
                object_entity_type="person",
                evidence=support(record, text),
            )
        ],
    )
    eng = Engine(
        template="base",
        dotenv_path=None,
        storage={
            "records": {"provider": "sqlite", "settings": {"path": str(tmp_path / "consent.db")}}
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"associative": {"enabled": True, "policies": {"entity_nodes": True}}},
        graph={"edge_compiler": True},
        write={"window_async": False, "window_idle_s": 0.0, "window_max_turns": 1},
        read={
            "graph_leg": True,
            "graph_leg_seed_hits": 0,
            "graph_leg_min_seeds": 1,
            "record_access": False,
        },
        consent={"enabled": True},
    )
    await eng.start()
    try:
        assert eng._windows is not None
        eng._windows._non_generative_extractor = extractor
        await send(eng, [msg("m1", "Ana", text, "2026-10-01T09:00:00+00:00")])
        await settle(eng)
        cached = await eng.read("Ben Ana parent", namespace="a", mode="retrieve", purpose="diet")
        assert cached.graph_views == ()
        for _ in range(2):
            warm = await eng.read(
                "Ben Ana parent", namespace="a", mode="retrieve", focal_entity="Ben", purpose="diet"
            )
            assert len(warm.graph_views) == 1
        await eng.consent_revoke("a", "diet")
        revoked = await eng.read(
            "Ben Ana parent", namespace="a", mode="retrieve", focal_entity="Ben", purpose="diet"
        )
        assert revoked.graph_views == ()
    finally:
        await eng.stop()


async def test_public_symmetric_claim_has_one_stored_projection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    extractor = ScriptedExtractor()
    text = "Ana and Cy are friends."
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="friend_of",
                subject="Ana",
                obj="Cy",
                object_entity_type="person",
                evidence=support(record, text),
            )
        ],
    )
    eng = await boot(
        monkeypatch,
        tmp_path / "symmetric.db",
        extractor=extractor,
        read={
            "graph_leg": True,
            "graph_leg_seed_hits": 0,
            "graph_leg_min_seeds": 1,
            "record_access": False,
        },
    )
    try:
        await send(eng, [msg("m1", "Ana", text, "2026-10-01T09:00:00+00:00")])
        await settle(eng)
        [claim] = await claims(eng)
        graph = eng._graph
        assert graph is not None
        projections = [
            edge
            for edge in await graph.edge_list("a")
            if edge.properties.get("record_id") == claim.record_id
            and edge.properties.get("edge_kind") == "projection"
        ]
        assert len(projections) == 1
        forward = await eng.read(
            "Ana Cy friends", namespace="a", mode="retrieve", focal_entity="Ana"
        )
        reverse = await eng.read(
            "Cy Ana friends", namespace="a", mode="retrieve", focal_entity="Cy"
        )
        assert [(v.subject, v.label, v.object, v.asserted) for v in forward.graph_views] == [
            ("Ana", "friend_of", "Cy", True)
        ]
        assert [(v.subject, v.label, v.object, v.asserted) for v in reverse.graph_views] == [
            ("Cy", "friend_of", "Ana", False)
        ]
        assert forward.graph_views[0].claim_id == reverse.graph_views[0].claim_id
        assert forward.graph_views[0].evidence_ids == reverse.graph_views[0].evidence_ids
    finally:
        await eng.stop()


async def test_independent_restatement_keeps_only_surviving_view_support(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    extractor = ScriptedExtractor()
    first_text = "Ana is Ben's parent."
    second_text = "Yes, Ana is Ben's parent."
    for text in (first_text, second_text):
        extractor.on(
            text,
            lambda record, scope, text=text: [
                candidate(
                    record,
                    scope,
                    predicate="parent_of",
                    subject="Ana",
                    obj="Ben",
                    object_entity_type="person",
                    evidence=support(record, text),
                )
            ],
        )
    eng = await boot(
        monkeypatch,
        tmp_path / "restatement.db",
        extractor=extractor,
        read={
            "graph_leg": True,
            "graph_leg_seed_hits": 0,
            "graph_leg_min_seeds": 1,
            "record_access": False,
        },
    )
    try:
        [first] = await send(eng, [msg("m1", "Ana", first_text, "2026-10-01T09:00:00+00:00")])
        [second] = await send(eng, [msg("m2", "Ana", second_text, "2026-10-01T09:01:00+00:00")])
        await settle(eng)
        [claim] = await claims(eng)
        record = await eng._storage.get_record(claim.record_id)
        assert record is not None and record.fingerprint.restatement_support is not None
        before = await eng.read(
            "Ben Ana parent", namespace="a", mode="retrieve", focal_entity="Ben"
        )
        assert len(before.graph_views) == 1
        assert set(before.graph_views[0].evidence_ids) == {first.record_id, second.record_id}
        await eng.forget(first.record_id, namespace="a", hard=True)
        after = await eng.read("Ben Ana parent", namespace="a", mode="retrieve", focal_entity="Ben")
        assert len(after.graph_views) == 1
        assert after.graph_views[0].evidence_ids == (second.record_id,)
        assert after.graph_views[0].qualifiers.claim_state.value == "contested"
    finally:
        await eng.stop()
