"""RM-46: public read views come from a compiled, supported canonical claim."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

import memspine
from memspine import Engine
from memspine.compose.pack import AssembledContext
from memspine.derive.pipeline.stages.knowledge.edge_compiler import compile_graph_edges
from memspine.read.pipeline import request as read_request
from memspine.read.pipeline import router as read_router
from memspine.read.pipeline.state import _FOCAL_ENTITY, ReadResult
from memspine.schemas.durable.evidence import TurnRef
from memspine.schemas.durable.identity import AssertionKey
from memspine.schemas.durable.semantic import Evidence, Mention, PredicateTyping, SemanticEnvelope
from memspine.semantics.registry import load_builtin_registry
from memspine.semantics.views import StoredEdge, edge_views
from memspine.services.graph.qualifiers import AssertionModality, Polarity, QualifierFilter
from memspine.store.envelope import to_envelope
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import SourceInfo


def _assert_import_contract() -> None:
    package = Path(memspine.__file__).resolve().parent
    expected = (
        Path(
            os.environ.get(
                "MEMSPINE_EXPECTED_SRC", str(Path(__file__).resolve().parents[3] / "src")
            )
        ).resolve()
        / "memspine"
    )
    assert package == expected, (package, expected)
    foreign = [
        (name, str(Path(module.__file__).resolve()))
        for name, module in sys.modules.items()
        if name.startswith("memspine.")
        and getattr(module, "__file__", None)
        and not Path(module.__file__).resolve().is_relative_to(package)
    ]
    assert not foreign, foreign


def test_pure_views_deduplicate_and_skip_unknown_reverse() -> None:
    predicates = load_builtin_registry().predicates
    parent = StoredEdge(
        claim_id="p", subject="Ana", predicate="parent_of", object="Ben", evidence_ids=("e",)
    )
    unknown = StoredEdge(
        claim_id="u", subject="Ana", predicate="custom_relation", object="Ben", evidence_ids=("e",)
    )
    self_loop = StoredEdge(
        claim_id="s", subject="Ben", predicate="sibling_of", object="Ben", evidence_ids=("e",)
    )
    views = edge_views(predicates, (parent, parent, unknown, self_loop, self_loop), focus="Ben")
    assert [(v.claim_id, v.direction, v.label) for v in views] == [
        ("p", "reverse", "child_of"),
        ("s", "forward", "sibling_of"),
    ]
    assert len(edge_views(predicates, (unknown,), focus="Ana")) == 1
    second_claim = parent.model_copy(update={"claim_id": "p2", "evidence_ids": ("e2",)})
    assert [
        view.claim_id for view in edge_views(predicates, (parent, second_claim), focus="Ben")
    ] == ["p", "p2"]
    gave = StoredEdge(
        claim_id="g", subject="Ana", predicate="gave", object="Ben", evidence_ids=("e",)
    )
    assert edge_views(predicates, (gave,), focus="Ben") == ()


async def test_planner_failure_restores_focal_context(monkeypatch: pytest.MonkeyPatch) -> None:
    class Config:
        read = object()

    class PlannedEngine:
        def _config(self) -> Config:
            return Config()

    async def fail_plan(*args: object, **kwargs: object) -> None:
        raise RuntimeError("planner failed")

    monkeypatch.setattr(read_request, "request_features_on", lambda read: True)
    monkeypatch.setattr(read_request, "plan_read", fail_plan)
    before = _FOCAL_ENTITY.get()
    with pytest.raises(RuntimeError, match="planner failed"):
        await read_router.read(PlannedEngine(), "parent", namespace="a", focal_entity="Ben")
    assert _FOCAL_ENTITY.get() == before

    async def plan(*args: object, **kwargs: object) -> tuple[str, None]:
        return "parent", None

    async def early(*args: object, **kwargs: object) -> ReadResult:
        assert _FOCAL_ENTITY.get() == "Ben"
        return ReadResult("retrieve", AssembledContext(records=[]))

    monkeypatch.setattr(read_request, "plan_read", plan)
    monkeypatch.setattr(read_router, "_read_planned", early)
    assert (await read_router.read(PlannedEngine(), "parent", focal_entity="Ben")).graph_views == ()
    assert _FOCAL_ENTITY.get() == before


async def test_graph_off_keeps_canonical_read_and_empty_views() -> None:
    eng = Engine(
        template="core",
        dotenv_path=None,
        storage={"records": {"provider": "sqlite", "settings": {"path": ":memory:"}}},
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"semantic": {"enabled": True}},
        read={"record_access": False},
    )
    await eng.start()
    try:
        record = await eng.write("Ana parent_of Ben", namespace="a", entity="Ana")
        result = await eng.read(
            "Ana parent_of Ben", namespace="a", mode="retrieve", focal_entity="Ben"
        )
        assert record.record_id in {r.record_id for r in result.context.records}
        assert result.graph_views == ()
    finally:
        await eng.stop()


async def test_public_read_renders_inverse_from_compiled_canonical_claim() -> None:
    eng = Engine(
        template="core",
        dotenv_path=None,
        storage={"records": {"provider": "sqlite", "settings": {"path": ":memory:"}}},
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={
            "semantic": {"enabled": True},
            "episodic": {"enabled": True},
            "associative": {"enabled": True, "policies": {"entity_nodes": True}},
            "shared": {"enabled": True},
        },
        graph={"edge_compiler": True},
        read={
            "hybrid": True,
            "record_access": False,
            "graph_leg": True,
            "graph_leg_seed_hits": 0,
            "graph_leg_min_seeds": 1,
        },
    )
    await eng.start()
    try:
        _assert_import_contract()
        turn = await eng.write(
            "Ana is Ben's parent",
            namespace="a",
            memory_type="episodic",
            participants=["Ana"],
            visibility="private",
        )
        second_turn = await eng.write(
            "Ana confirms she is Ben's parent", namespace="a", memory_type="episodic"
        )
        fact = await eng.write(
            "Ana parent_of Ben",
            namespace="a",
            memory_type="semantic",
            entity="Ana",
            tags=["kind:relation", "rel:parent_of", "dst:Ben"],
            source=SourceInfo(
                role="derived",
                channel="extract_graph",
                parents=[turn.record_id, second_turn.record_id],
            ),
        )
        registry = load_builtin_registry()
        spec = registry.predicates["parent_of"]
        claim = to_envelope(fact).model_copy(
            update={
                "assertion_key": AssertionKey(
                    src="ana", rel="parent_of", dst="ben", kind="relation"
                ),
                "subject": Mention(surface="Ana", mention_id="m-ana", entity_id="ana"),
                "object": Mention(surface="Ben", mention_id="m-ben", entity_id="ben"),
                "attribute": "parent_of",
                "evidence": [
                    Evidence(
                        role="support",
                        turn=TurnRef(source_id=turn.record_id, source_version=1, seg_index=0),
                        source_family="turn",
                    ),
                    Evidence(
                        role="support",
                        turn=TurnRef(
                            source_id=second_turn.record_id, source_version=1, seg_index=0
                        ),
                        source_family="confirmation",
                    ),
                ],
                "registry": PredicateTyping(
                    predicate="parent_of",
                    predicate_version=spec.version,
                    registry_digest=registry.digest,
                    subject_type="person",
                    object_kind="entity",
                    object_entity_type="person",
                    cardinality=spec.cardinality,
                ),
            }
        )
        SemanticEnvelope.model_validate(claim.model_dump(mode="json"))
        typed = fact.model_copy(
            update={
                "fingerprint": fact.fingerprint.model_copy(
                    update={"envelope": claim.model_dump(mode="json")}
                )
            }
        )
        await eng._append_and_project(
            MemoryEvent(
                kind=EventKind.WRITE,
                namespace="a",
                actor="system",
                payload={"record": typed.model_dump(mode="json")},
            )
        )
        assert (await compile_graph_edges(eng._pipeline_ctx()))["status"] == "ok"
        result = await eng.read(
            "Ben Ana parent",
            namespace="a",
            mode="retrieve",
            focal_entity="Ben",
            graph_filter=QualifierFilter(
                assertion_modalities=frozenset({AssertionModality.ASSERTED})
            ),
        )
        assert result.graph_views, [r.record_id for r in result.context.records]
        (view,) = result.graph_views
        assert (view.subject, view.label, view.object) == ("Ben", "child_of", "Ana")
        assert view.claim_id == fact.record_id and set(view.evidence_ids) == {
            turn.record_id,
            second_turn.record_id,
        }
        assert view.direction == "reverse" and not view.asserted
        assert {r.record_id for r in result.context.records} >= {
            turn.record_id,
            second_turn.record_id,
        }
        assert len(await eng._graph.edge_list("a")) > 0
        denied = await eng.read(
            "Ben Ana parent",
            namespace="a",
            mode="retrieve",
            focal_entity="Ben",
            graph_filter=QualifierFilter(polarities=frozenset({Polarity.NEGATIVE})),
        )
        assert denied.graph_views == ()
        for denied_filter in (
            QualifierFilter(min_trust=0.99),
            QualifierFilter(min_independent_support=3),
            QualifierFilter(event_roles=frozenset({"recipient"})),
        ):
            filtered = await eng.read(
                "Ben Ana parent",
                namespace="a",
                mode="retrieve",
                focal_entity="Ben",
                graph_filter=denied_filter,
            )
            assert filtered.graph_views == ()
        unfiltered = await eng.read(
            "Ben Ana parent",
            namespace="a",
            mode="retrieve",
            focal_entity="Ben",
            graph_filter=QualifierFilter(),
        )
        assert [v.claim_id for v in unfiltered.graph_views] == [fact.record_id]
        hidden_support = await eng.read(
            "Ben Ana parent",
            namespace="a",
            mode="retrieve",
            focal_entity="Ben",
            viewer="Ben",
            graph_filter=QualifierFilter(),
        )
        assert hidden_support.graph_views == ()
        projection = next(
            edge
            for edge in await eng._graph.edge_list("a")
            if edge.properties.get("record_id") == fact.record_id
            and edge.properties.get("edge_kind") == "projection"
        )
        pruned_ids = [turn.record_id]
        pruned_qualifiers = {**projection.properties["qualifiers"], "evidence_ids": pruned_ids}
        await eng._graph.upsert_edge(
            projection.src,
            projection.dst,
            projection.rel_type,
            {**projection.properties, "evidence_ids": pruned_ids, "qualifiers": pruned_qualifiers},
            namespace="a",
        )
        pruned = await eng.read(
            "Ben Ana parent", namespace="a", mode="retrieve", focal_entity="Ben"
        )
        assert pruned.graph_views == ()  # both conjunctive parents still exist
        await eng._graph.upsert_edge(
            projection.src,
            projection.dst,
            projection.rel_type,
            {**projection.properties, "edge_key": "forged-key", "assertion_id": "forged-assertion"},
            namespace="a",
        )
        forged = await eng.read(
            "Ben Ana parent", namespace="a", mode="retrieve", focal_entity="Ben"
        )
        assert forged.graph_views == ()
        await eng._graph.upsert_edge(
            projection.src,
            projection.dst,
            projection.rel_type,
            projection.properties,
            namespace="a",
        )
        malformed = {**projection.properties, "qualifiers": {"claim_id": 3}}
        await eng._graph.upsert_edge(
            projection.src, projection.dst, projection.rel_type, malformed, namespace="a"
        )
        corrupted = await eng.read(
            "Ben Ana parent", namespace="a", mode="retrieve", focal_entity="Ben"
        )
        assert corrupted.graph_views == ()
        await eng._graph.upsert_edge(
            projection.src,
            projection.dst,
            projection.rel_type,
            projection.properties,
            namespace="a",
        )
        foreign_qualifiers = {**projection.properties["qualifiers"], "scope": "foreign"}
        await eng._graph.upsert_edge(
            projection.src,
            projection.dst,
            projection.rel_type,
            {**projection.properties, "qualifiers": foreign_qualifiers},
            namespace="a",
        )
        await eng.grant("a", namespace="foreign")
        granted_foreign = await eng.read(
            "Ben Ana parent", namespace="a", mode="retrieve", focal_entity="Ben"
        )
        assert granted_foreign.graph_views == ()  # projection source still belongs to a
        await eng.revoke("a", namespace="foreign")
        revoked_foreign = await eng.read(
            "Ben Ana parent", namespace="a", mode="retrieve", focal_entity="Ben"
        )
        assert revoked_foreign.graph_views == ()
        await eng._graph.upsert_edge(
            projection.src,
            projection.dst,
            projection.rel_type,
            projection.properties,
            namespace="a",
        )
        persisted = await eng._storage.get_record(fact.record_id)
        assert persisted is not None and persisted.fingerprint.envelope is not None
        original = persisted.fingerprint.envelope

        async def corrupt_claim(envelope: dict[str, object] | None) -> None:
            changed = persisted.model_copy(
                update={
                    "fingerprint": persisted.fingerprint.model_copy(update={"envelope": envelope})
                }
            )
            await eng._storage.upsert_record(changed)
            bad_read = await eng.read(
                "Ben Ana parent", namespace="a", mode="retrieve", focal_entity="Ben"
            )
            assert bad_read.graph_views == ()
            await eng._storage.upsert_record(persisted)

        await corrupt_claim(None)
        await corrupt_claim(
            {**original, "registry": {**original["registry"], "registry_digest": "f" * 64}}
        )
        await corrupt_claim({**original, "object": {**original["object"], "surface": "Cy"}})
        await corrupt_claim(
            {**original, "registry": {**original["registry"], "subject_type": "software"}}
        )
        bad_evidence = [dict(item) for item in original["evidence"]]
        bad_evidence[0]["turn"] = {**bad_evidence[0]["turn"], "source_version": 99}
        await corrupt_claim({**original, "evidence": bad_evidence})
        source_copy = await eng._storage.get_record(second_turn.record_id)
        assert source_copy is not None
        await eng._storage.delete_record(second_turn.record_id)
        missing_support = await eng.read(
            "Ben Ana parent", namespace="a", mode="retrieve", focal_entity="Ben"
        )
        assert missing_support.graph_views == ()
        await eng._storage.upsert_record(source_copy)
        # A real compiler projection of a canonical negative claim remains
        # eligible; only a graph-property-only polarity change is rejected.
        negative_claim = claim.model_copy(
            update={"assessment": claim.assessment.model_copy(update={"modality": "negated"})}
        )
        negative_record = typed.model_copy(
            update={
                "fingerprint": typed.fingerprint.model_copy(
                    update={"envelope": negative_claim.model_dump(mode="json")}
                )
            }
        )
        await eng._append_and_project(
            MemoryEvent(
                kind=EventKind.WRITE,
                namespace="a",
                actor="system",
                payload={"record": negative_record.model_dump(mode="json")},
            )
        )
        assert (await compile_graph_edges(eng._pipeline_ctx()))["status"] == "ok"
        negative = await eng.read(
            "Ben Ana parent",
            namespace="a",
            mode="retrieve",
            focal_entity="Ben",
            graph_filter=QualifierFilter(polarities=frozenset({Polarity.NEGATIVE})),
        )
        assert len(negative.graph_views) == 1
        assert negative.graph_views[0].qualifiers.polarity is Polarity.NEGATIVE
        assert negative.graph_views[0].qualifiers.assertion_modality is AssertionModality.ASSERTED
        await eng.forget(turn.record_id, namespace="a", hard=True, cascade=False)
        partial = await eng.read(
            "Ben Ana parent", namespace="a", mode="retrieve", focal_entity="Ben"
        )
        assert partial.graph_views == ()  # conjunctive premises: one erased, no proof
        await eng.forget(fact.record_id, namespace="a", hard=True)
        erased = await eng.read(
            "Ben Ana parent", namespace="a", mode="retrieve", focal_entity="Ben"
        )
        assert erased.graph_views == ()
        _assert_import_contract()
    finally:
        await eng.stop()
