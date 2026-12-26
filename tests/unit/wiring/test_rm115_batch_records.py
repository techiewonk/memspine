"""RM-115: the RM-88 caller check reads the admitted edges' source records in one batch
(``get_records``) instead of one ``get_record`` per edge, with identical results.

Proved on the RM-93 world (leg edges and ``Engine.search``) and on the RM-88 grant and
record-viewer worlds; a storage without the batch method still works one id at a time.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import test_rm88_rm91_graph_caller as caller_tests
from test_rm93_graph_filter import NS, QUERY, _build, _engine

from memspine.derive.pipeline.stages.knowledge.edge_compiler import compile_graph_edges
from memspine.read.legs.graph import HopEdge, one_hop
from memspine.read.pipeline.legs import graph as pipeline_legs
from memspine.services.graph.qualifiers import (
    AssertionModality,
    ClaimState,
    QualifierFilter,
    graph_filter_scope,
)
from memspine.store.records import MemoryRecord

LATER = datetime.now(UTC) + timedelta(days=1)

FILTERS: list[QualifierFilter] = [
    QualifierFilter(assertion_modalities=frozenset({AssertionModality.ASSERTED})),
    QualifierFilter(known_as_of=LATER),
    QualifierFilter(claim_states=frozenset(ClaimState)),
]


class _PerIdStorage:
    """Only ``get_record`` (the pre-RM-115 read), counting calls."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.calls = 0
        self.requested: list[str] = []

    async def get_record(self, record_id: str) -> MemoryRecord | None:
        self.calls += 1
        self.requested.append(record_id)
        result: MemoryRecord | None = await self._inner.get_record(record_id)
        return result


class _CountingStorage(_PerIdStorage):
    def __init__(self, inner: Any) -> None:
        super().__init__(inner)
        self.batches: list[list[str]] = []

    async def get_records(self, record_ids: list[str]) -> dict[str, MemoryRecord]:
        self.batches.append(list(record_ids))
        result: dict[str, MemoryRecord] = await self._inner.get_records(record_ids)
        return result


def _key(edges: list[Any]) -> list[tuple[str, str, str, str]]:
    return [(e.src, e.dst, e.rel_type, str(e.properties.get("record_id"))) for e in edges]


def _hop(edges: list[Any]) -> list[HopEdge]:
    return [
        HopEdge(
            e.src,
            e.dst,
            str(e.properties.get("record_id") or ""),
            bool(e.properties.get("tentative")),
            bool(e.properties.get("closed")),
        )
        for e in edges
    ]


@pytest.mark.parametrize("flt", FILTERS, ids=[f"f{i}" for i in range(len(FILTERS))])
@pytest.mark.parametrize("frontier", [True, False], ids=["seeds", "namespace"])
@pytest.mark.parametrize("reverse_second_read", [False, True], ids=["native", "reordered"])
async def test_batch_lookup_matches_per_id_lookup(
    flt: QualifierFilter,
    frontier: bool,
    reverse_second_read: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eng = await _engine()
    try:
        await _build(eng)
        seeds = list(await eng._graph_seeds(NS, QUERY))
        if reverse_second_read:
            # The graph port promises an unordered frontier. Both reads use one
            # frozen graph snapshot, presented in opposite enumeration orders.
            method = "frontier_edges" if frontier else "edge_list"
            graph_read = getattr(eng._graph, method)
            raw = await graph_read(seeds, namespace=NS) if frontier else await graph_read(NS)
            reads = 0

            async def enumerate_snapshot(*args: Any, **kwargs: Any) -> list[Any]:
                nonlocal reads
                reads += 1
                return list(reversed(raw)) if reads % 2 == 0 else list(raw)

            monkeypatch.setattr(eng._graph, method, enumerate_snapshot)
        batch = _CountingStorage(eng._storage)
        per_id = _PerIdStorage(eng._storage)
        results = {}
        for name, storage in (("batch", batch), ("per_id", per_id)):
            view = SimpleNamespace(
                _graph=eng._graph,
                _shared=eng._shared,
                _storage=storage,
                _consent_ok=eng._consent_ok,
                _live_view=eng._live_view,
            )
            with graph_filter_scope(flt):
                results[name] = await pipeline_legs._graph_leg_edges(
                    view, NS, seeds, {}, flt, use_frontier=frontier
                )
    finally:
        await eng.stop()
    a, b = results["batch"], results["per_id"]
    if reverse_second_read:
        assert reads == 2 and len(set(_key(a.edges))) > 1
        assert _key(b.edges) == list(reversed(_key(a.edges)))
    assert Counter(_key(a.edges)) == Counter(_key(b.edges))
    assert (a.compiled, a.hidden, a.scope) == (b.compiled, b.hidden, b.scope)
    admitted = {rid for _, _, _, rid in _key(a.edges)}
    ah, bh = (
        one_hop(seeds, _hop(a.edges), admit_record=admitted),
        one_hop(seeds, _hop(b.edges), admit_record=admitted),
    )
    assert (ah.scores, ah.convergent, ah.dropped_tentative) == (
        bh.scores,
        bh.convergent,
        bh.dropped_tentative,
    )
    assert sorted(ah.scores.items(), key=lambda hit: (-hit[1], hit[0])) == sorted(
        bh.scores.items(), key=lambda hit: (-hit[1], hit[0])
    )
    assert batch.calls == 0  # no per-edge read
    distinct = {str(e.properties.get("record_id")) for e in a.edges}
    if per_id.calls:  # something was admitted by the filter
        assert len(batch.batches) == 1 and len(batch.batches[0]) == per_id.calls
        assert set(batch.batches[0]) == set(per_id.requested)
        assert len(set(per_id.requested)) == per_id.calls
        assert distinct <= set(batch.batches[0])
    else:
        assert batch.batches == []


async def test_records_in_the_read_are_not_fetched() -> None:
    eng = await _engine()
    flt = QualifierFilter(known_as_of=LATER)
    try:
        await _build(eng)
        seeds = list(await eng._graph_seeds(NS, QUERY))
        by_id = {r.record_id: r for r in await eng._storage.list_records(NS)}
        storage = _CountingStorage(eng._storage)
        view = SimpleNamespace(
            _graph=eng._graph,
            _shared=eng._shared,
            _storage=storage,
            _consent_ok=eng._consent_ok,
            _live_view=eng._live_view,
        )
        with graph_filter_scope(flt):
            selected = await pipeline_legs._graph_leg_edges(view, NS, seeds, by_id, flt)
    finally:
        await eng.stop()
    assert selected.edges
    assert storage.batches == [] and storage.calls == 0


async def test_search_identical_with_batch_and_per_id_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flt = QualifierFilter(
        assertion_modalities=frozenset({AssertionModality.ASSERTED}), known_as_of=LATER
    )
    real = pipeline_legs._fetch_records

    visible = pipeline_legs._caller_visible_edges
    fetched: list[int] = []

    async def batch(storage: Any, record_ids: Any) -> dict[str, MemoryRecord]:
        fetched.append(len(record_ids))
        return dict(await real(storage, record_ids))

    async def per_id(storage: Any, record_ids: Any) -> dict[str, MemoryRecord]:
        fetched.append(len(record_ids))
        return dict(await real(_PerIdStorage(storage), record_ids))

    async def nothing_loaded(eng: Any, ns: str, edges: Any, by_id: Any) -> Any:
        return await visible(eng, ns, edges, {})  # a search has them all: force the lookup

    eng = await _engine()
    runs: list[list[Any]] = []
    try:
        await _build(eng)
        eng._clock = lambda: LATER
        monkeypatch.setattr(pipeline_legs, "_caller_visible_edges", nothing_loaded)
        for fetch in (batch, per_id, batch):
            monkeypatch.setattr(pipeline_legs, "_fetch_records", fetch)
            hits = await eng.search(QUERY, namespace=NS, top_k=8, graph_filter=flt)
            runs.append([(rec.record_id, score) for rec, score in hits])
    finally:
        await eng.stop()
    assert runs[0] and runs[0] == runs[1] == runs[2]
    assert len(fetched) == 3 and all(fetched)


async def test_grant_and_viewer_layers_unchanged_with_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RM-88 both layers on the batch path: another scope's edge needs a grant, and a
    participants-only source record hides its edges from an outsider."""
    eng = await caller_tests._engine()
    spy = caller_tests._Spy(monkeypatch)
    try:
        private = await caller_tests._fact(
            eng,
            "a",
            "Ilse",
            "knows",
            "Bram",
            "Ilse introduced Bram to the chess club",
            participants=["Ilse", "Tomasz"],
            visibility="participants",
        )
        await caller_tests._fact(
            eng, "a", "Tomasz", "employs", "Bram", "Tomasz hired Bram as a carpenter"
        )
        await compile_graph_edges(eng._pipeline_ctx())
        assert eng._graph is not None
        private_edges = sum(
            1
            for e in await eng._graph.frontier_edges(
                [await caller_tests._ent(eng, "a", n) for n in ("Ilse", "Tomasz")], namespace="a"
            )
            if e.properties.get("record_id") == private
        )
        flt = caller_tests._flt()
        await eng.search(QUERY, namespace="a", top_k=4, graph_filter=flt, viewer="Ilse")
        member = spy.last()
        await eng.search(QUERY, namespace="a", top_k=4, graph_filter=flt, viewer="Dana")
        outsider = spy.last()
    finally:
        await eng.stop()
    assert private_edges > 0
    assert member["caller_hidden"] == 0 and outsider["caller_hidden"] == private_edges


async def test_sql_storage_get_records_round_trip() -> None:
    eng = await _engine()
    try:
        await _build(eng)
        live = await eng._storage.list_records(NS)
        ids = [r.record_id for r in live] + ["missing", live[0].record_id]
        batch = await eng._storage.get_records(ids)
        single = {r.record_id: await eng._storage.get_record(r.record_id) for r in live}
    finally:
        await eng.stop()
    assert set(batch) == set(single)
    assert all(
        batch[k].model_dump(mode="json") == v.model_dump(mode="json")
        for k, v in single.items()
        if v
    )
