"""RM-165 canonical 39,999-node / 120,000-edge public Neo4j rebuild.

The large test is deliberately opt-in while native cleanup and recovery are being
calibrated.  Source events are appended through the records write door.  A small
real GraphProjector control proves the batched seed's physical representation
before the large projection is seeded.  The full oracle never reads the source
graph or invokes its verification exporter to derive expected values.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import re
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from memspine import Engine
from memspine.memories.associative.projector import GraphProjector
from memspine.services.graph.neo4j import DriverExecutor, Neo4jGraphStore
from memspine.services.graph.qualifier_columns import qualifier_columns
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import MemoryRecord

NODES = 39_999
EDGES = 120_000
STRIDE = 137
PAGE = 500
_SEP = "\x1f"
_QUALIFIERS = {"assertion_modality": "asserted", "trust": 0.8, "trust_tier": "high"}


def _id(i: int) -> str:
    return f"rm165-scale-{i:05d}"


def _edge_specs(count: int) -> Iterator[tuple[str, str, str, dict[str, object]]]:
    """Distinct directed keys; the hub omits its self-loop."""
    for i in range(count):
        src = _id(i)
        yield src, _id((i + 1) % count), "ring", {"weight": 1.0, "reason": "scale-ring"}
        if i:
            yield _id(0), src, "hub", {"weight": 0.9, "reason": "scale-hub"}
        yield (
            src,
            _id((i + STRIDE) % count),
            "stride",
            {
                "weight": 0.8,
                "reason": "scale-stride",
            },
        )
        if i < 4:
            yield (
                src,
                _id((i + 3) % count),
                "qualified",
                {
                    "weight": 0.75,
                    "reason": "scale-qualified",
                    "qualifiers": dict(_QUALIFIERS),
                },
            )


def _edge_key(namespace: str, src: str, dst: str, rel: str) -> str:
    return _SEP.join((namespace, src, dst, rel))


def _node_key(namespace: str, node_id: str) -> str:
    return _SEP.join((namespace, node_id))


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode() + b"\n"


def _edge_sort_rows(
    count: int, namespace: str
) -> Iterator[tuple[str, tuple[str, str, str, str, dict[str, object]]]]:
    # The hub's many edges share one source, so sort that bounded group once.
    hub = [
        (
            _edge_key(namespace, _id(0), _id(i), "hub"),
            (_id(0), _id(i), "hub", namespace, {"weight": 0.9, "reason": "scale-hub"}),
        )
        for i in range(1, count)
    ]
    for i in range(count):
        src = _id(i)
        local: list[tuple[str, tuple[str, str, str, str, dict[str, object]]]] = []
        if i == 0:
            local.extend(hub)
        for left, right, rel, props in _edge_specs_for_source(i, count):
            local.append(
                (_edge_key(namespace, left, right, rel), (left, right, rel, namespace, props))
            )
        yield from sorted(local)


def _edge_specs_for_source(i: int, count: int) -> Iterator[tuple[str, str, str, dict[str, object]]]:
    src = _id(i)
    yield src, _id((i + 1) % count), "ring", {"weight": 1.0, "reason": "scale-ring"}
    yield src, _id((i + STRIDE) % count), "stride", {"weight": 0.8, "reason": "scale-stride"}
    if i < 4:
        yield (
            src,
            _id((i + 3) % count),
            "qualified",
            {"weight": 0.75, "reason": "scale-qualified", "qualifiers": dict(_QUALIFIERS)},
        )


def _expected_digest(count: int, namespace: str) -> dict[str, object]:
    nodes = hashlib.sha256()
    edges = hashlib.sha256()
    for i in range(count):
        nodes.update(_canonical((_id(i), namespace, ["semantic"], {"namespace": namespace})))
    edge_count = 0
    for _, row in _edge_sort_rows(count, namespace):
        edges.update(_canonical(row))
        edge_count += 1
    return {
        "nodes_count": count,
        "nodes_sha256": nodes.hexdigest(),
        "edges_count": edge_count,
        "edges_sha256": edges.hexdigest(),
    }


def _expected_calibration_digest(namespace: str) -> dict[str, object]:
    ordinary = _expected_digest(249, namespace)
    extra = (
        _edge_key(namespace, _id(0), _id(1), "calibration-extra"),
        (
            _id(0),
            _id(1),
            "calibration-extra",
            namespace,
            {"weight": 0.7, "reason": "calibration-extra"},
        ),
    )
    edges = hashlib.sha256()
    rows = [*_edge_sort_rows(249, namespace), extra]
    for _, row in sorted(rows):
        edges.update(_canonical(row))
    return {**ordinary, "edges_count": 751, "edges_sha256": edges.hexdigest()}


def _diagnostic(phase: str, started: float, **counts: int) -> None:
    print(
        json.dumps(
            {"phase": phase, "elapsed_s": round(time.perf_counter() - started, 3), **counts},
            sort_keys=True,
        ),
        flush=True,
    )


def test_scale_oracle_arithmetic_keys_and_qualifiers() -> None:
    assert EDGES == 39_999 + 39_998 + 39_999 + 4
    assert NODES + 1 == 40_000
    assert EDGES + 1 == 120_001
    keys = {(s, d, r) for s, d, r, _ in _edge_specs(NODES)}
    assert len(keys) == EDGES
    digest = _expected_digest(NODES, "rm165-oracle")
    assert digest["nodes_count"] == NODES
    assert digest["edges_count"] == EDGES
    assert isinstance(digest["nodes_sha256"], str)
    assert isinstance(digest["edges_sha256"], str)
    assert len(digest["nodes_sha256"]) == len(digest["edges_sha256"]) == 64
    assert (
        sum(
            1
            for _, _, rel, props in _edge_specs(NODES)
            if rel == "qualified" and props.get("qualifiers") == _QUALIFIERS
        )
        == 4
    )


def _small_module() -> Any:
    path = Path(__file__).with_name("test_rm165_engine_graph_rebuild.py")
    spec = importlib.util.spec_from_file_location("rm165_small_fixtures", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def event_loop_policy() -> asyncio.AbstractEventLoopPolicy:
    return asyncio.WindowsSelectorEventLoopPolicy()


def _owned_label(deployment: str, generation: str) -> str:
    scope = hashlib.sha256(f"{deployment}:graph:{generation}".encode()).hexdigest()[:24]
    label = f"MemNode_{scope}"
    assert re.fullmatch(r"MemNode_[0-9a-f]{24}", label)
    return label


def _owned_rel(deployment: str, generation: str) -> str:
    return _owned_label(deployment, generation).replace("MemNode_", "MemRel_", 1)


def _delete_owned_label(session: Any, label: str) -> None:
    """Bound each Neo4j transaction even after a failed large scale assertion."""
    assert re.fullmatch(r"MemNode_[0-9a-f]{24}", label)
    while True:
        row = session.run(
            f"MATCH (n:`{label}`)-[r]-() WITH DISTINCT r LIMIT {PAGE} DELETE r RETURN count(r) AS c"
        ).single()
        if row is None or int(row["c"]) == 0:
            break
    while True:
        row = session.run(
            f"MATCH (n:`{label}`) WITH n LIMIT {PAGE} DELETE n RETURN count(n) AS c"
        ).single()
        if row is None or int(row["c"]) == 0:
            break
    session.run(f"DROP INDEX {label}_id IF EXISTS").consume()
    session.run(f"DROP CONSTRAINT {label}_key IF EXISTS").consume()


@pytest.fixture
def scale_scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    from neo4j import GraphDatabase
    from pymongo import MongoClient

    helpers = _small_module()
    state, owned = helpers._owned_services()
    monkeypatch.setenv("MEMSPINE_TEST_NEO4J_URL", f"bolt://127.0.0.1:{owned[3]}")
    monkeypatch.setenv("MEMSPINE_TEST_NEO4J_USER", "neo4j")
    monkeypatch.setenv("MEMSPINE_TEST_NEO4J_PASSWORD", str(state["password"]))
    suffix = uuid.uuid4().hex[:12]
    scratch = helpers._Scratch(f"rm165_scale_{suffix}", f"rm165-scale-{suffix}", owned[2], tmp_path)
    scratch.generations.add("control")
    scratch.generations.add("control_seed")
    foreign_deployment = f"{scratch.deployment_id}-foreign"
    from memspine.providers import graph_rebuild

    original_open_target = graph_rebuild._open_target

    async def track_target(engine: Engine, operation: Any) -> Any:
        scratch.generations.add(operation.target_generation_id)
        return await original_open_target(engine, operation)

    monkeypatch.setattr(graph_rebuild, "_open_target", track_target)
    try:
        yield scratch
    finally:
        helpers._owned_services(owned)
        mongo_client: Any = MongoClient(scratch.mongo_url, serverSelectionTimeoutMS=3000)
        with mongo_client as admin:
            for row in admin[scratch.database]["graph_rebuilds"].find({}, {"payload": 1}):
                payload = row.get("payload")
                if isinstance(payload, dict) and isinstance(
                    payload.get("target_generation_id"), str
                ):
                    scratch.generations.add(payload["target_generation_id"])
        with GraphDatabase.driver(
            f"bolt://127.0.0.1:{owned[3]}", auth=("neo4j", str(state["password"]))
        ) as driver:
            with driver.session(database="neo4j") as session:
                for generation in sorted(scratch.generations):
                    _delete_owned_label(session, _owned_label(scratch.deployment_id, generation))
                _delete_owned_label(session, _owned_label(foreign_deployment, "active"))
        mongo_client = MongoClient(scratch.mongo_url, serverSelectionTimeoutMS=3000)
        with mongo_client as admin:
            admin.drop_database(scratch.database)


def _write_event(namespace: str, record_id: str) -> MemoryEvent:
    record = MemoryRecord(
        record_id=record_id,
        namespace=namespace,
        content=f"Scale source {record_id}",
        memory_type="semantic",
    )
    return MemoryEvent(
        kind=EventKind.WRITE,
        namespace=namespace,
        actor="system",
        payload={"record": record.model_dump(mode="json")},
    )


def _executor(graph: Neo4jGraphStore) -> DriverExecutor:
    executor = graph._ex
    assert isinstance(executor, DriverExecutor)
    return executor


def _link_event(
    namespace: str, src: str, dst: str, rel: str, properties: dict[str, object]
) -> MemoryEvent:
    props = dict(properties)
    weight = props.pop("weight")
    reason = props.pop("reason")
    return MemoryEvent(
        kind=EventKind.LINK,
        namespace=namespace,
        actor="system",
        payload={
            "src": src,
            "dst": dst,
            "rel": rel,
            "weight": weight,
            "reason": reason,
            **({"props": props} if props else {}),
        },
    )


async def _graph_digest(graph: Neo4jGraphStore) -> dict[str, object]:
    result: dict[str, object] = {}
    for kind in ("nodes", "edges"):
        digest = hashlib.sha256()
        after: str | None = None
        count = 0
        while True:
            rows = await graph._run(f"verification_{kind}_page", after=after, limit=PAGE)
            if not rows:
                break
            for row in rows:
                key = row["key"]
                assert isinstance(key, str) and (after is None or key > after)
                normalized: tuple[object, ...]
                if kind == "nodes":
                    value = row["value"]
                    assert key == _node_key(value["namespace"], value["id"])
                    normalized = (
                        value["id"],
                        value["namespace"],
                        value["labels"],
                        json.loads(value["props"]),
                    )
                else:
                    value = row["value"]
                    parts = value["key"].split(_SEP)
                    assert len(parts) == 4
                    assert row["src"] == _node_key(value["namespace"], parts[1])
                    assert row["dst"] == _node_key(value["namespace"], parts[2])
                    normalized = (
                        parts[1],
                        parts[2],
                        value["rel_type"],
                        value["namespace"],
                        json.loads(value["props"]),
                    )
                    if normalized[2] == "qualified":
                        assert value["q_v"] == 2
                        assert value["q_assertion_modality"] == "asserted"
                        assert value["q_trust"] == 0.8
                digest.update(_canonical(normalized))
                after = key
                count += 1
            if len(rows) < PAGE:
                break
        result[f"{kind}_count"] = count
        result[f"{kind}_sha256"] = digest.hexdigest()
    assert result["nodes_count"] == await graph.node_count()
    assert result["edges_count"] == await graph.edge_count()
    return result


async def _seed_nodes(graph: Neo4jGraphStore, namespace: str, count: int) -> None:
    label = _executor(graph)._fmt["N"]
    assert re.fullmatch(r"MemNode_[0-9a-f]{24}", label)
    driver = _executor(graph)._driver
    async with driver.session(database="neo4j") as session:
        for start in range(0, count, PAGE):
            rows = [
                {
                    "key": _node_key(namespace, _id(i)),
                    "id": _id(i),
                    "ns": namespace,
                    "labels": ["semantic"],
                    "props": json.dumps({"namespace": namespace}, sort_keys=True),
                }
                for i in range(start, min(start + PAGE, count))
            ]
            result = await session.run(
                f"UNWIND $rows AS x MERGE (n:`{label}` {{key:x.key}}) "
                "SET n.id=x.id,n.namespace=x.ns,n.labels=x.labels,n.props=x.props,"
                "n.compiled='',n.bare=false",
                rows=rows,
            )
            await result.consume()


async def _seed_edges(
    graph: Neo4jGraphStore,
    namespace: str,
    specs: Iterator[tuple[str, str, str, dict[str, object]]],
) -> None:
    label = _executor(graph)._fmt["N"]
    assert re.fullmatch(r"MemNode_[0-9a-f]{24}", label)
    rel_type = _executor(graph)._fmt["R"]
    assert re.fullmatch(r"MemRel_[0-9a-f]{24}", rel_type)
    driver = _executor(graph)._driver
    batch: list[dict[str, object]] = []

    async def flush(session: Any) -> None:
        if not batch:
            return
        result = await session.run(
            f"UNWIND $rows AS x MATCH (a:`{label}` {{key:x.skey}}) "
            f"MATCH (b:`{label}` {{key:x.dkey}}) "
            f"MERGE (a)-[r:`{rel_type}` {{key:x.ekey}}]->(b) "
            "SET r.rel_type=x.rel,r.namespace=x.ns,r.weight=x.weight,r.kind='',"
            "r.props=x.props SET r += x.q",
            rows=batch,
        )
        await result.consume()
        batch.clear()

    async with driver.session(database="neo4j") as session:
        for src, dst, rel, props in specs:
            batch.append(
                {
                    "skey": _node_key(namespace, src),
                    "dkey": _node_key(namespace, dst),
                    "ekey": _edge_key(namespace, src, dst, rel),
                    "rel": rel,
                    "ns": namespace,
                    "weight": props["weight"],
                    "props": json.dumps(props, sort_keys=True),
                    "q": qualifier_columns(props),
                }
            )
            if len(batch) == PAGE:
                await flush(session)
        await flush(session)


async def _assert_small_projector_equivalence(graph: Neo4jGraphStore, scratch: Any) -> None:
    namespace = f"rm165-control/{scratch.database}"
    driver = _executor(graph)._driver
    control = Neo4jGraphStore(
        DriverExecutor(
            driver,
            database="neo4j",
            node_label=_owned_label(scratch.deployment_id, "control"),
            rel_type=_owned_rel(scratch.deployment_id, "control"),
        )
    )
    seeded = Neo4jGraphStore(
        DriverExecutor(
            driver,
            database="neo4j",
            node_label=_owned_label(scratch.deployment_id, "control_seed"),
            rel_type=_owned_rel(scratch.deployment_id, "control_seed"),
        )
    )
    projector = GraphProjector(control)
    for i in range(9):
        await projector.apply(_write_event(namespace, _id(i)))
    for spec in _edge_specs(9):
        await projector.apply(_link_event(namespace, *spec))
    assert await control.node_count() == 9
    assert await control.edge_count() == 30
    await seeded.node_count()  # establish the key constraint before batched MERGE
    await _seed_nodes(seeded, namespace, 9)
    await _seed_edges(seeded, namespace, _edge_specs(9))
    assert await _graph_digest(seeded) == await _graph_digest(control)
    assert await _graph_digest(seeded) == _expected_digest(9, namespace)


async def _materialize_other_projectors(engine: Engine, last_seq: int) -> None:
    """Keep every enabled projector's real state aligned before public hard forget."""
    storage = engine._storage
    assert storage is not None
    for projector in engine._projectors:
        if projector.name in {"records", "graph"}:
            continue
        offset = await storage.get_offset(projector.name)
        while offset < last_seq:
            events = await storage.read_events(offset, PAGE)
            assert events and events[0].seq == offset + 1
            projector.begin_batch()
            for event in events:
                await projector.apply(event)
            await projector.flush()
            event_seq = events[-1].seq
            assert event_seq is not None
            offset = event_seq
            if projector.name != "entity_index":
                await storage.set_offset(projector.name, offset)
        assert await storage.get_offset(projector.name) == last_seq


@pytest.mark.asyncio
async def test_small_native_projector_matches_batched_seed(scale_scratch: Any) -> None:
    engine: Engine = scale_scratch.engine()
    await engine.start()
    try:
        graph = engine._graph
        assert isinstance(graph, Neo4jGraphStore)
        await _assert_small_projector_equivalence(graph, scale_scratch)
        assert await graph.node_count() == 0
        assert await graph.edge_count() == 0
    finally:
        await engine.stop()


@pytest.mark.skipif(
    os.environ.get("MEMSPINE_RM165_CALIBRATE") != "1",
    reason="set MEMSPINE_RM165_CALIBRATE=1 only for supervised 1000-event calibration",
)
@pytest.mark.asyncio
async def test_supervised_thousand_event_rebuild_calibration(
    scale_scratch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = scale_scratch
    namespace = f"rm165-calibration/{scratch.database}"
    expected = _expected_calibration_digest(namespace)
    engine: Engine = scratch.engine()
    phase = time.perf_counter()
    await engine.start()
    _diagnostic("start", phase)
    try:
        storage = engine._storage
        graph = engine._graph
        assert storage is not None and isinstance(graph, Neo4jGraphStore)
        assert await graph.node_count() == 0 and await graph.edge_count() == 0
        foreign = Neo4jGraphStore(
            DriverExecutor(
                _executor(graph)._driver,
                database="neo4j",
                node_label=_owned_label(f"{scratch.deployment_id}-foreign", "active"),
                rel_type=_owned_rel(f"{scratch.deployment_id}-foreign", "active"),
            )
        )
        foreign_ns = f"foreign/{scratch.database}"
        foreign_projector = GraphProjector(foreign)
        for i in range(2):
            await foreign_projector.apply(_write_event(foreign_ns, f"foreign-{i}"))
        await foreign_projector.apply(
            _link_event(
                foreign_ns,
                "foreign-0",
                "foreign-1",
                "control",
                {"weight": 0.5, "reason": "foreign-control"},
            )
        )
        foreign_before = await _graph_digest(foreign)
        phase = time.perf_counter()
        last: MemoryEvent | None = None
        for i in range(249):
            last = await storage.append_event(_write_event(namespace, _id(i)))
        for spec in _edge_specs(249):
            last = await storage.append_event(_link_event(namespace, *spec))
        last = await storage.append_event(
            _link_event(
                namespace,
                _id(0),
                _id(1),
                "calibration-extra",
                {"weight": 0.7, "reason": "calibration-extra"},
            )
        )
        assert last is not None
        assert last.seq == 1000
        await storage.assert_full_event_history()
        assert (await storage.read_events(0, 1))[0].kind is EventKind.WRITE
        assert (await storage.read_events(999, 1))[0].kind is EventKind.LINK
        _diagnostic("authoritative_append", phase, events=1000)
        phase = time.perf_counter()
        records_projector = next(p for p in engine._projectors if p.name == "records")
        await records_projector.apply(last)
        assert await storage.get_offset("records") == 1000
        assert await storage.get_record(_id(0)) is not None
        _diagnostic("canonical_record_fold", phase, records=249)
        phase = time.perf_counter()
        gate = engine._graph_gate
        assert gate is not None
        async with gate.hold("mutation"):
            await graph.node_count()
            await _seed_nodes(graph, namespace, 249)
            await _seed_edges(graph, namespace, _edge_specs(249))
            await graph.upsert_edge(
                _id(0),
                _id(1),
                "calibration-extra",
                {"weight": 0.7, "reason": "calibration-extra"},
                namespace=namespace,
            )
            await storage.set_offset("graph", 1000)
        _diagnostic("graph_seed", phase, nodes=249, edges=751)
        phase = time.perf_counter()
        await _materialize_other_projectors(engine, 1000)
        _diagnostic("other_projectors", phase, events=1000)
        phase = time.perf_counter()
        source = await _graph_digest(graph)
        assert source == expected
        _diagnostic("source_oracle", phase, nodes=249, edges=751)
        route_before = await storage.graph_routes().active_route(scratch.deployment_id)
        assert route_before is not None
        source_label = _owned_label(scratch.deployment_id, route_before.generation_id)
        retired: list[tuple[str, int, int]] = []
        original_run = DriverExecutor.run

        async def observe_retirement(
            executor: DriverExecutor, op: str, params: Any
        ) -> list[dict[str, Any]]:
            rows = await original_run(executor, op, params)
            if executor._fmt["N"] == source_label and op in {
                "retired_rel_batch",
                "retired_node_batch",
            }:
                retired.append((op, int(params["limit"]), int(rows[0]["c"])))
            return rows

        phase = time.perf_counter()
        with monkeypatch.context() as patch:
            patch.setattr(DriverExecutor, "run", observe_retirement)
            counts = await engine.rebuild()
        _diagnostic("public_rebuild", phase, replayed=counts["graph"])
        assert counts["graph"] == 1000
        target_storage = engine._storage
        assert target_storage is not None
        route_after = await target_storage.graph_routes().active_route(scratch.deployment_id)
        assert route_after is not None
        assert route_after.generation_id != route_before.generation_id
        scratch.generations.add(route_after.generation_id)
        rel_batches = [row for row in retired if row[0] == "retired_rel_batch"]
        node_batches = [row for row in retired if row[0] == "retired_node_batch"]
        assert sum(row[2] for row in rel_batches) == 751
        assert sum(row[2] for row in node_batches) == 249
        assert all(0 <= removed <= limit <= 100 for _, limit, removed in retired)
        assert max(i for i, row in enumerate(retired) if row[0] == "retired_rel_batch") < min(
            i for i, row in enumerate(retired) if row[0] == "retired_node_batch"
        )
        _diagnostic(
            "bounded_retirement",
            phase,
            rel_batches=len(rel_batches),
            node_batches=len(node_batches),
        )
        target_graph = engine._graph
        assert isinstance(target_graph, Neo4jGraphStore)
        assert await _graph_digest(target_graph) == expected
        foreign_after = Neo4jGraphStore(
            DriverExecutor(
                _executor(target_graph)._driver,
                database="neo4j",
                node_label=_owned_label(f"{scratch.deployment_id}-foreign", "active"),
                rel_type=_owned_rel(f"{scratch.deployment_id}-foreign", "active"),
            )
        )
        assert await _graph_digest(foreign_after) == foreign_before
    finally:
        await engine.stop()

    reopened = scratch.engine()
    phase = time.perf_counter()
    await reopened.start()
    try:
        reopened_graph = reopened._graph
        reopened_storage = reopened._storage
        assert isinstance(reopened_graph, Neo4jGraphStore) and reopened_storage is not None
        assert await _graph_digest(reopened_graph) == expected
        tail_text = f"Calibration tail {scratch.database}"
        tail = await reopened.write(tail_text, namespace=namespace)
        await reopened._append_and_project(
            _link_event(
                namespace,
                tail.record_id,
                _id(0),
                "tail",
                {"weight": 1.0, "reason": "calibration-tail"},
            )
        )
        assert await reopened_graph.node_count() == 250
        assert await reopened_graph.edge_count() == 752
        await reopened.forget(tail.record_id, namespace=namespace, hard=True)
        assert await reopened_storage.get_record(tail.record_id) is None
        assert await _graph_digest(reopened_graph) == expected
        reopened_foreign = Neo4jGraphStore(
            DriverExecutor(
                _executor(reopened_graph)._driver,
                database="neo4j",
                node_label=_owned_label(f"{scratch.deployment_id}-foreign", "active"),
                rel_type=_owned_rel(f"{scratch.deployment_id}-foreign", "active"),
            )
        )
        assert await _graph_digest(reopened_foreign) == foreign_before
        _diagnostic("reopen_tail_erasure_sibling", phase, nodes=249, edges=751)
    finally:
        await reopened.stop()


@pytest.mark.skipif(
    os.environ.get("MEMSPINE_RM165_SCALE") != "1",
    reason="set MEMSPINE_RM165_SCALE=1 after owned native cleanup calibration",
)
@pytest.mark.asyncio
async def test_scale_public_rebuild_from_canonical_source(
    scale_scratch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = scale_scratch
    namespace = f"rm165/{scratch.database}"
    expected = _expected_digest(NODES, namespace)
    engine: Engine = scratch.engine()
    await engine.start()
    try:
        storage = engine._storage
        graph = engine._graph
        assert storage is not None and isinstance(graph, Neo4jGraphStore)
        source_route = await storage.graph_routes().active_route(scratch.deployment_id)
        assert source_route is not None and source_route.generation_id == "active"

        foreign = Neo4jGraphStore(
            DriverExecutor(
                _executor(graph)._driver,
                database="neo4j",
                node_label=_owned_label(f"{scratch.deployment_id}-foreign", "active"),
                rel_type=_owned_rel(f"{scratch.deployment_id}-foreign", "active"),
            )
        )
        foreign_projector = GraphProjector(foreign)
        foreign_namespace = f"foreign/{scratch.database}"
        for i in range(2):
            await foreign_projector.apply(_write_event(foreign_namespace, f"foreign-{i}"))
        await foreign_projector.apply(
            _link_event(
                foreign_namespace,
                "foreign-0",
                "foreign-1",
                "control",
                {"weight": 0.5, "reason": "foreign-control"},
            )
        )
        foreign_before = await _graph_digest(foreign)
        assert foreign_before["nodes_count"] == 2 and foreign_before["edges_count"] == 1

        # Actual projector equivalence is proven before any bulk source or graph seed.
        await _assert_small_projector_equivalence(graph, scratch)
        await graph.node_count()  # establish the native key constraint before batch MERGEs
        assert await graph.node_count() == 0 and await graph.edge_count() == 0

        # The canonical log is real, complete and sequenced; record folding owns
        # its durable checkpoint.  No graph-only or empty-event-log shortcut.
        last: MemoryEvent | None = None
        appended_count = 0
        append_started = time.perf_counter()

        async def append_source(event: MemoryEvent) -> None:
            nonlocal last, appended_count
            last = await storage.append_event(event)
            appended_count += 1
            if appended_count % 1000 == 0:
                _diagnostic(
                    "canonical_append_progress",
                    append_started,
                    appended=appended_count,
                    expected=NODES + EDGES + 2,
                )

        for i in range(NODES):
            await append_source(_write_event(namespace, _id(i)))
        sacrificial = f"rm165-scale-erased-{scratch.database}"
        await append_source(_write_event(namespace, sacrificial))
        for spec in _edge_specs(NODES):
            await append_source(_link_event(namespace, *spec))
        await append_source(
            _link_event(
                namespace,
                _id(0),
                sacrificial,
                "sacrificial",
                {"weight": 1.0, "reason": "scale-erased"},
            )
        )
        assert last is not None and last.seq == NODES + 1 + EDGES + 1
        _diagnostic("canonical_append_complete", append_started, appended=appended_count)
        await storage.assert_full_event_history()
        assert (await storage.read_events(0, 1))[0].kind is EventKind.WRITE
        final_source_event = (await storage.read_events(last.seq - 1, 1))[0]
        assert final_source_event.seq == last.seq and final_source_event.kind is EventKind.LINK
        phase = time.perf_counter()
        records_projector = next(p for p in engine._projectors if p.name == "records")
        await records_projector.apply(last)
        assert await storage.get_offset("records") == last.seq
        assert await storage.get_record(_id(0)) is not None
        assert await storage.get_record(sacrificial) is not None
        _diagnostic("canonical_record_fold", phase, records=NODES + 1)

        phase = time.perf_counter()
        gate = engine._graph_gate
        assert gate is not None
        async with gate.hold("mutation"):
            await _seed_nodes(graph, namespace, NODES)
            await graph.upsert_node(
                sacrificial, ["semantic"], {"namespace": namespace}, namespace=namespace
            )
            await _seed_edges(graph, namespace, _edge_specs(NODES))
            await graph.upsert_edge(
                _id(0),
                sacrificial,
                "sacrificial",
                {"weight": 1.0, "reason": "scale-erased"},
                namespace=namespace,
            )
            assert await graph.node_count() == NODES + 1
            assert await graph.edge_count() == EDGES + 1
            await storage.set_offset("graph", last.seq)
        _diagnostic("graph_seed", phase, nodes=NODES + 1, edges=EDGES + 1)
        phase = time.perf_counter()
        await _materialize_other_projectors(engine, last.seq)
        _diagnostic("other_projectors", phase, events=last.seq)
        phase = time.perf_counter()
        await engine.forget(sacrificial, namespace=namespace, hard=True)
        assert await storage.get_record(sacrificial) is None
        assert await _graph_digest(graph) == expected
        assert await storage.get_offset("records") >= last.seq
        assert await storage.get_offset("graph") >= last.seq
        _diagnostic("pre_rebuild_erasure_oracle", phase, nodes=NODES, edges=EDGES)

        source_label = _owned_label(scratch.deployment_id, source_route.generation_id)
        retired: list[tuple[str, int, int]] = []
        original_run = DriverExecutor.run
        route_port = engine._graph_routes
        assert route_port is not None
        route_type = type(route_port)
        original_save = route_type.save_rebuild
        replay_started = time.perf_counter()
        last_reported_cursor = 0

        async def observe_save(port: Any, operation: Any, *, expected_revision: int | None) -> None:
            nonlocal last_reported_cursor
            await original_save(port, operation, expected_revision=expected_revision)
            cursor = operation.target_cursor_seq
            if cursor - last_reported_cursor >= 1000 or (
                cursor == operation.source_head_seq and cursor != last_reported_cursor
            ):
                last_reported_cursor = cursor
                _diagnostic(
                    "replay_cursor_committed",
                    replay_started,
                    cursor=cursor,
                    head=operation.source_head_seq,
                )

        async def observe_retirement(
            executor: DriverExecutor, op: str, params: Any
        ) -> list[dict[str, Any]]:
            rows = await original_run(executor, op, params)
            if executor._fmt["N"] == source_label and op in {
                "retired_rel_batch",
                "retired_node_batch",
            }:
                retired.append((op, int(params["limit"]), int(rows[0]["c"])))
            return rows

        with monkeypatch.context() as patch:
            patch.setattr(DriverExecutor, "run", observe_retirement)
            patch.setattr(route_type, "save_rebuild", observe_save)
            counts = await engine.rebuild()
        _diagnostic("public_rebuild", replay_started, replayed=counts["graph"])
        assert counts["graph"] >= NODES + EDGES + 2
        rel_batches = [row for row in retired if row[0] == "retired_rel_batch"]
        node_batches = [row for row in retired if row[0] == "retired_node_batch"]
        assert len(rel_batches) > 1 and len(node_batches) > 1
        assert sum(row[2] for row in rel_batches) == EDGES
        assert sum(row[2] for row in node_batches) == NODES
        assert all(0 <= removed <= limit <= 100 for _, limit, removed in retired)
        assert max(i for i, row in enumerate(retired) if row[0] == "retired_rel_batch") < min(
            i for i, row in enumerate(retired) if row[0] == "retired_node_batch"
        )
        target_graph = engine._graph
        assert isinstance(target_graph, Neo4jGraphStore)
        async with _executor(target_graph)._driver.session(database="neo4j") as native:
            old_nodes = await native.run(f"MATCH (n:`{source_label}`) RETURN count(n) AS c")
            assert int((await old_nodes.single())["c"]) == 0
        target_storage = engine._storage
        assert target_storage is not None
        route = await target_storage.graph_routes().active_route(scratch.deployment_id)
        assert route is not None and route.generation_id != source_route.generation_id
        scratch.generations.add(route.generation_id)
        assert await _graph_digest(target_graph) == expected
        assert await target_storage.get_record(sacrificial) is None
        foreign_after = Neo4jGraphStore(
            DriverExecutor(
                _executor(target_graph)._driver,
                database="neo4j",
                node_label=_owned_label(f"{scratch.deployment_id}-foreign", "active"),
                rel_type=_owned_rel(f"{scratch.deployment_id}-foreign", "active"),
            )
        )
        assert await _graph_digest(foreign_after) == foreign_before
        _diagnostic("target_and_sibling_oracle", replay_started, nodes=NODES, edges=EDGES)
    finally:
        await engine.stop()

    reopened = scratch.engine()
    phase = time.perf_counter()
    await reopened.start()
    try:
        reopened_graph = reopened._graph
        reopened_storage = reopened._storage
        assert isinstance(reopened_graph, Neo4jGraphStore) and reopened_storage is not None
        assert await _graph_digest(reopened_graph) == expected
        assert await reopened_storage.get_record(sacrificial) is None
        assert await reopened_storage.graph_routes().active_route(scratch.deployment_id) == route
        reopened_foreign = Neo4jGraphStore(
            DriverExecutor(
                _executor(reopened_graph)._driver,
                database="neo4j",
                node_label=_owned_label(f"{scratch.deployment_id}-foreign", "active"),
                rel_type=_owned_rel(f"{scratch.deployment_id}-foreign", "active"),
            )
        )
        assert await _graph_digest(reopened_foreign) == foreign_before
        tail_text = f"Post-reopen hard-erasure tail {scratch.database}"
        before_tail_seq = await reopened_storage.get_offset("graph")
        tail = await reopened.write(tail_text, namespace=namespace)
        await reopened._append_and_project(
            _link_event(
                namespace,
                tail.record_id,
                _id(0),
                "tail",
                {"weight": 1.0, "reason": "scale-tail"},
            )
        )
        assert await reopened_storage.get_record(tail.record_id) is not None
        assert await reopened_graph.node_count() == NODES + 1
        assert await reopened_graph.edge_count() == EDGES + 1
        await reopened.forget(tail.record_id, namespace=namespace, hard=True)
        assert await reopened_storage.get_record(tail.record_id) is None
        assert await _graph_digest(reopened_graph) == expected
        tail_events = await reopened_storage.read_events(before_tail_seq, 1000)
        assert any(event.kind is EventKind.FORGET for event in tail_events)
        assert all(tail_text not in json.dumps(event.payload) for event in tail_events)
        assert await _graph_digest(reopened_foreign) == foreign_before
        _diagnostic("reopen_tail_erasure_sibling", phase, nodes=NODES, edges=EDGES)
    finally:
        await reopened.stop()
