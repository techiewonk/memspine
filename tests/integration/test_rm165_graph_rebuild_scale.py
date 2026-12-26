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
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest
from rm165_physical_fixture import (
    DigestObserver,
    assert_bound_scope,
    cleanup_allowlist,
    cleanup_scope,
    manual_scope,
    open_registered_target,
    register_generation,
    register_journal_payload,
    route_scope,
)
from rm165_scale_evidence import ENV, Evidence, prior_provenance, proof_preimage, proof_sha256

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


@pytest.fixture
def scale_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[Any]:
    if request.node.name in {
        "test_scale_public_rebuild_from_canonical_source",
        "test_supervised_thousand_event_rebuild_calibration",
    } and not os.environ.get(ENV):
        raise RuntimeError(f"RM-165 acceptance requires {ENV} before native fixture setup")
    evidence = (
        request.getfixturevalue("scale_evidence")
        if request.node.name
        in {
            "test_scale_public_rebuild_from_canonical_source",
            "test_supervised_thousand_event_rebuild_calibration",
        }
        else None
    )
    from neo4j import GraphDatabase
    from pymongo import MongoClient

    helpers = _small_module()
    state, owned = helpers._owned_services()
    if evidence is not None:
        evidence.add("owned_launcher", **owned[4].public_record())
    monkeypatch.setenv("MEMSPINE_TEST_NEO4J_URL", f"bolt://127.0.0.1:{owned[3]}")
    monkeypatch.setenv("MEMSPINE_TEST_NEO4J_USER", "neo4j")
    monkeypatch.setenv("MEMSPINE_TEST_NEO4J_PASSWORD", str(state["password"]))
    suffix = uuid.uuid4().hex[:12]
    scratch = helpers._Scratch(f"rm165_scale_{suffix}", f"rm165-scale-{suffix}", owned[2], tmp_path)
    foreign_deployment = f"{scratch.deployment_id}-foreign"
    scratch.manual_scopes.update(
        {
            (scratch.deployment_id, "control"),
            (scratch.deployment_id, "control_seed"),
            (foreign_deployment, "active"),
        }
    )
    from memspine.providers import graph_rebuild

    original_open_target = graph_rebuild._open_target

    async def track_target(engine: Engine, operation: Any) -> Any:
        return await open_registered_target(scratch, engine, operation, original_open_target)

    monkeypatch.setattr(graph_rebuild, "_open_target", track_target)
    try:
        yield scratch
    finally:
        helpers._owned_services(owned)
        mongo_client: Any = MongoClient(scratch.mongo_url, serverSelectionTimeoutMS=3000)
        with mongo_client as admin:
            for row in admin[scratch.database]["graph_rebuilds"].find({}, {"payload": 1}):
                register_journal_payload(scratch, row.get("payload"))
        scopes = cleanup_allowlist(scratch)
        with GraphDatabase.driver(
            f"bolt://127.0.0.1:{owned[3]}", auth=("neo4j", str(state["password"]))
        ) as driver:
            with driver.session(database="neo4j") as session:
                checked_scopes = [cleanup_scope(session, scope, scopes) for scope in scopes]
        owned_labels = [scope.node_label for scope in scopes]
        mongo_client = MongoClient(scratch.mongo_url, serverSelectionTimeoutMS=3000)
        with mongo_client as admin:
            admin.drop_database(scratch.database)
            if evidence is not None:
                assert scratch.database not in admin.list_database_names()
        if evidence is not None:
            evidence.add(
                "cleanup_complete",
                owned_labels=owned_labels,
                physical_scopes=checked_scopes,
                owned_labels_zero=True,
                mongo_database=scratch.database,
                mongo_database_absent=True,
            )


@pytest.fixture
def scale_evidence(request: pytest.FixtureRequest) -> Iterator[Evidence]:
    profile = (
        "calibration"
        if request.node.name == "test_supervised_thousand_event_rebuild_calibration"
        else "full"
    )
    evidence = Evidence.required_from_env(profile=profile, provenance=prior_provenance())
    try:
        yield evidence
    finally:
        evidence.finish()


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
                        assert value["q_v"] == 3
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
    control_scope = manual_scope(scratch.deployment_id, "control")
    seeded_scope = manual_scope(scratch.deployment_id, "control_seed")
    assert control_scope.node_label == _owned_label(scratch.deployment_id, "control")
    assert seeded_scope.node_label == _owned_label(scratch.deployment_id, "control_seed")
    control = Neo4jGraphStore(
        DriverExecutor(
            driver,
            database="neo4j",
            node_label=control_scope.node_label,
            rel_type=control_scope.relationship_type,
        )
    )
    seeded = Neo4jGraphStore(
        DriverExecutor(
            driver,
            database="neo4j",
            node_label=seeded_scope.node_label,
            rel_type=seeded_scope.relationship_type,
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


async def _record_graph_oracle(
    evidence: Evidence, phase: str, graph: Neo4jGraphStore, expected: dict[str, object]
) -> dict[str, object]:
    actual = await _graph_digest(graph)
    evidence.add(
        "graph_oracle",
        phase=phase,
        label=_executor(graph)._fmt["N"],
        database=_executor(graph)._database,
        expected=expected,
        actual=actual,
        equal=actual == expected,
    )
    return actual


async def _record_offsets(evidence: Evidence, phase: str, engine: Engine) -> None:
    storage = engine._storage
    assert storage is not None
    names = sorted({projector.name for projector in engine._projectors})
    offsets = {name: await storage.get_offset(name) for name in names}
    evidence.add(
        "projector_offsets",
        phase=phase,
        enabled=names,
        offsets=offsets,
        canonical_head=await storage.event_head_seq(),
    )


async def _record_foreign(
    evidence: Evidence, phase: str, graph: Neo4jGraphStore
) -> dict[str, object]:
    actual = await _graph_digest(graph)
    evidence.add(
        "foreign_oracle",
        phase=phase,
        actual=actual,
        label=_executor(graph)._fmt["N"],
        database=_executor(graph)._database,
    )
    return actual


async def _observed_public_rebuild(
    engine: Engine,
    scratch: Any,
    source_route: Any,
    evidence: Evidence,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[str, int], list[tuple[str, int, int]]]:
    source_scope = route_scope(
        scratch.deployment_id,
        source_route.generation_id,
        operation_id=None if source_route.generation_id == "active" else source_route.proof_id,
        provenance="source_route",
    )
    source_label = source_scope.node_label
    assert_bound_scope(engine._graph, source_scope)
    retired: list[tuple[str, int, int]] = []
    original_run = DriverExecutor.run
    original_digest = Neo4jGraphStore.verification_digest
    route_port = engine._graph_routes
    assert route_port is not None
    route_type = type(route_port)
    original_save = route_type.save_rebuild
    digests = DigestObserver(source_scope)
    started = time.perf_counter()
    last_reported_cursor = 0

    async def observe_save(port: Any, operation: Any, *, expected_revision: int | None) -> None:
        nonlocal last_reported_cursor
        await original_save(port, operation, expected_revision=expected_revision)
        target_scope = route_scope(
            scratch.deployment_id,
            operation.target_generation_id,
            operation_id=operation.operation_id,
            provenance="target_journal",
        )
        digests.set_target(target_scope)
        evidence.add(
            "journal_state", operation=asdict(operation), expected_revision=expected_revision
        )
        if operation.state == "verified":
            observed = digests.require_complete()
            lost = engine.__dict__.get("_erasure_state")
            lost_count = 0 if lost is None else len(lost.lost)
            evidence.add(
                "loss_observation", operation_id=operation.operation_id, lost_count=lost_count
            )
            preimage = proof_preimage(operation, observed["target"], lost_count)
            computed = proof_sha256(preimage)
            evidence.add(
                "verified_proof",
                preimage=preimage,
                computed_sha256=computed,
                persisted_sha256=operation.verification_sha256,
                report_id=operation.verification_report_id,
                source_digest=observed["source"],
                target_digest=observed["target"],
            )
            assert observed["source"] == observed["target"]
            assert computed == operation.verification_sha256
        cursor = operation.target_cursor_seq
        if cursor - last_reported_cursor >= 1000 or (
            cursor == operation.source_head_seq and cursor != last_reported_cursor
        ):
            last_reported_cursor = cursor
            _diagnostic(
                "replay_cursor_committed", started, cursor=cursor, head=operation.source_head_seq
            )

    async def observe_digest(
        observed_graph: Neo4jGraphStore, *, page_size: int = 500
    ) -> dict[str, object]:
        actual = await original_digest(observed_graph, page_size=page_size)
        record = digests.record(observed_graph, actual)
        if record is not None:
            role, expected_scope, bound = record
            evidence.add(
                "production_verification_digest",
                role=role,
                label=expected_scope.node_label,
                database=_executor(observed_graph)._database,
                actual=actual,
                physical_scope=expected_scope.public_record(),
                bound_scope=bound,
            )
        return actual

    async def observe_retirement(
        executor: DriverExecutor, op: str, params: Any
    ) -> list[dict[str, Any]]:
        rows = await original_run(executor, op, params)
        if executor._fmt["N"] == source_label and op in {
            "retired_rel_batch",
            "retired_node_batch",
        }:
            limit, removed = int(params["limit"]), int(rows[0]["c"])
            retired.append((op, limit, removed))
            evidence.add(
                "retired_batch",
                op=op,
                label=executor._fmt["N"],
                database=executor._database,
                requested_limit=limit,
                returned_removed=removed,
            )
        return rows

    with monkeypatch.context() as patch:
        patch.setattr(DriverExecutor, "run", observe_retirement)
        patch.setattr(route_type, "save_rebuild", observe_save)
        patch.setattr(Neo4jGraphStore, "verification_digest", observe_digest)
        counts = await engine.rebuild()
    evidence.add("public_rebuild_return", counts=counts)
    return counts, retired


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
    os.environ.get("MEMSPINE_TEST_RM165_CALIBRATE") != "1",
    reason="set MEMSPINE_TEST_RM165_CALIBRATE=1 only for supervised 1000-event calibration",
)
@pytest.mark.asyncio
async def test_supervised_thousand_event_rebuild_calibration(
    scale_evidence: Evidence, scale_scratch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence = scale_evidence
    scratch = scale_scratch
    namespace = f"rm165-calibration/{scratch.database}"
    expected = _expected_calibration_digest(namespace)
    evidence.add("expected_oracle", digest=expected, namespace=namespace, nodes=249, edges=751)
    engine: Engine = scratch.engine()
    phase = time.perf_counter()
    await engine.start()
    _diagnostic("start", phase)
    try:
        storage = engine._storage
        graph = engine._graph
        assert storage is not None and isinstance(graph, Neo4jGraphStore)
        assert await graph.node_count() == 0 and await graph.edge_count() == 0
        route_before = await storage.graph_routes().active_route(scratch.deployment_id)
        assert route_before is not None and route_before.generation_id == "active"
        evidence.add("source_route", route=asdict(route_before))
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
        foreign_before = await _record_foreign(evidence, "before_rebuild", foreign)
        assert foreign_before["nodes_count"] == 2 and foreign_before["edges_count"] == 1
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
        evidence.add(
            "canonical_source",
            appended=1000,
            source_head=last.seq,
            first_kind=EventKind.WRITE.value,
            last_kind=EventKind.LINK.value,
        )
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
        source = await _record_graph_oracle(evidence, "pre_rebuild", graph, expected)
        assert source == expected
        await _record_offsets(evidence, "before_rebuild", engine)
        _diagnostic("source_oracle", phase, nodes=249, edges=751)
        source_label = route_scope(
            scratch.deployment_id,
            route_before.generation_id,
            operation_id=None if route_before.generation_id == "active" else route_before.proof_id,
        ).node_label
        phase = time.perf_counter()
        counts, retired = await _observed_public_rebuild(
            engine, scratch, route_before, evidence, monkeypatch
        )
        _diagnostic("public_rebuild", phase, replayed=counts["graph"])
        assert counts["graph"] == 1000
        target_storage = engine._storage
        assert target_storage is not None
        route_after = await target_storage.graph_routes().active_route(scratch.deployment_id)
        assert route_after is not None
        assert route_after.generation_id != route_before.generation_id
        register_generation(scratch, route_after.generation_id, route_after.proof_id)
        rel_batches = [row for row in retired if row[0] == "retired_rel_batch"]
        node_batches = [row for row in retired if row[0] == "retired_node_batch"]
        assert sum(row[2] for row in rel_batches) == 751
        assert sum(row[2] for row in node_batches) == 249
        assert all(0 <= removed <= limit <= 100 for _, limit, removed in retired)
        assert max(i for i, row in enumerate(retired) if row[0] == "retired_rel_batch") < min(
            i for i, row in enumerate(retired) if row[0] == "retired_node_batch"
        )
        evidence.add(
            "retirement_assertions",
            relationship_batches=len(rel_batches),
            node_batches=len(node_batches),
            relationships_removed=sum(row[2] for row in rel_batches),
            nodes_removed=sum(row[2] for row in node_batches),
            edge_first=True,
            bound=100,
        )
        _diagnostic(
            "bounded_retirement",
            phase,
            rel_batches=len(rel_batches),
            node_batches=len(node_batches),
        )
        target_graph = engine._graph
        assert isinstance(target_graph, Neo4jGraphStore)
        async with _executor(target_graph)._driver.session(database="neo4j") as native:
            old_nodes = await native.run(f"MATCH (n:`{source_label}`) RETURN count(n) AS c")
            old_zero = int((await old_nodes.single())["c"])
            evidence.add("retired_old_zero", label=source_label, database="neo4j", nodes=old_zero)
            assert old_zero == 0
        evidence.add("active_route", route=asdict(route_after))
        assert (
            await _record_graph_oracle(evidence, "post_rebuild", target_graph, expected) == expected
        )
        await _record_offsets(evidence, "after_rebuild", engine)
        foreign_after = Neo4jGraphStore(
            DriverExecutor(
                _executor(target_graph)._driver,
                database="neo4j",
                node_label=_owned_label(f"{scratch.deployment_id}-foreign", "active"),
                rel_type=_owned_rel(f"{scratch.deployment_id}-foreign", "active"),
            )
        )
        assert await _record_foreign(evidence, "after_rebuild", foreign_after) == foreign_before
    finally:
        await engine.stop()

    reopened = scratch.engine()
    phase = time.perf_counter()
    await reopened.start()
    try:
        reopened_graph = reopened._graph
        reopened_storage = reopened._storage
        assert isinstance(reopened_graph, Neo4jGraphStore) and reopened_storage is not None
        assert (
            await _record_graph_oracle(evidence, "after_reopen", reopened_graph, expected)
            == expected
        )
        await _record_offsets(evidence, "after_reopen", reopened)
        reopened_route = await reopened_storage.graph_routes().active_route(scratch.deployment_id)
        evidence.add("reopened_route", route=asdict(reopened_route) if reopened_route else None)
        assert reopened_route == route_after
        reopened_foreign = Neo4jGraphStore(
            DriverExecutor(
                _executor(reopened_graph)._driver,
                database="neo4j",
                node_label=_owned_label(f"{scratch.deployment_id}-foreign", "active"),
                rel_type=_owned_rel(f"{scratch.deployment_id}-foreign", "active"),
            )
        )
        assert await _record_foreign(evidence, "after_reopen", reopened_foreign) == foreign_before
        tail_text = f"Calibration tail {scratch.database}"
        before_tail_seq = await reopened_storage.get_offset("graph")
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
        assert await reopened_storage.get_record(tail.record_id) is not None
        evidence.add(
            "tail_present",
            record_id=tail.record_id,
            record_present=True,
            nodes=await reopened_graph.node_count(),
            edges=await reopened_graph.edge_count(),
            graph_offset=await reopened_storage.get_offset("graph"),
        )
        await reopened.forget(tail.record_id, namespace=namespace, hard=True)
        assert await reopened_storage.get_record(tail.record_id) is None
        assert (
            await _record_graph_oracle(evidence, "after_tail_erasure", reopened_graph, expected)
            == expected
        )
        tail_events = await reopened_storage.read_events(before_tail_seq, 1000)
        assert any(event.kind is EventKind.FORGET for event in tail_events)
        assert all(tail_text not in json.dumps(event.payload) for event in tail_events)
        evidence.add(
            "tail_erased",
            record_id=tail.record_id,
            record_absent=True,
            event_kinds=[event.kind.value for event in tail_events],
            forget_present=True,
            payload_redacted=True,
            before_tail_seq=before_tail_seq,
            graph_offset=await reopened_storage.get_offset("graph"),
        )
        await _record_offsets(evidence, "after_tail_erasure", reopened)
        assert (
            await _record_foreign(evidence, "after_tail_erasure", reopened_foreign)
            == foreign_before
        )
        terminal = await reopened_storage.graph_routes().get_rebuild(route_after.proof_id)
        assert terminal is not None
        evidence.add("terminal_journal", operation=asdict(terminal))
        assert terminal.state == "cleaned"
        _diagnostic("reopen_tail_erasure_sibling", phase, nodes=249, edges=751)
    finally:
        await reopened.stop()
    evidence.add("test_body_checks_complete", cleanup_pending=True)


@pytest.mark.skipif(
    os.environ.get("MEMSPINE_TEST_RM165_SCALE") != "1",
    reason="set MEMSPINE_TEST_RM165_SCALE=1 after owned native cleanup calibration",
)
@pytest.mark.asyncio
async def test_scale_public_rebuild_from_canonical_source(
    scale_evidence: Evidence, scale_scratch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence = scale_evidence
    scratch = scale_scratch
    namespace = f"rm165/{scratch.database}"
    expected = _expected_digest(NODES, namespace)
    evidence.add("expected_oracle", digest=expected, namespace=namespace, nodes=NODES, edges=EDGES)

    engine: Engine = scratch.engine()
    await engine.start()
    try:
        storage = engine._storage
        graph = engine._graph
        assert storage is not None and isinstance(graph, Neo4jGraphStore)
        source_route = await storage.graph_routes().active_route(scratch.deployment_id)
        assert source_route is not None and source_route.generation_id == "active"
        evidence.add("source_route", route=asdict(source_route))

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
        foreign_before = await _record_foreign(evidence, "before_rebuild", foreign)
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
        evidence.add(
            "canonical_source",
            appended=appended_count,
            source_head=last.seq,
            sacrificial_record_id=sacrificial,
            first_kind=EventKind.WRITE.value,
            last_kind=EventKind.LINK.value,
        )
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
        pre_rebuild = await _record_graph_oracle(
            evidence, "pre_rebuild_after_erasure", graph, expected
        )
        assert pre_rebuild == expected
        assert await storage.get_offset("records") >= last.seq
        assert await storage.get_offset("graph") >= last.seq
        evidence.add(
            "sacrificial_erasure",
            record_absent=True,
            graph_offset=await storage.get_offset("graph"),
            records_offset=await storage.get_offset("records"),
        )
        await _record_offsets(evidence, "before_rebuild", engine)
        _diagnostic("pre_rebuild_erasure_oracle", phase, nodes=NODES, edges=EDGES)

        source_label = route_scope(
            scratch.deployment_id,
            source_route.generation_id,
            operation_id=None if source_route.generation_id == "active" else source_route.proof_id,
        ).node_label
        replay_started = time.perf_counter()
        counts, retired = await _observed_public_rebuild(
            engine, scratch, source_route, evidence, monkeypatch
        )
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
        evidence.add(
            "retirement_assertions",
            relationship_batches=len(rel_batches),
            node_batches=len(node_batches),
            relationships_removed=sum(row[2] for row in rel_batches),
            nodes_removed=sum(row[2] for row in node_batches),
            edge_first=True,
            bound=100,
        )
        target_graph = engine._graph
        assert isinstance(target_graph, Neo4jGraphStore)
        async with _executor(target_graph)._driver.session(database="neo4j") as native:
            old_nodes = await native.run(f"MATCH (n:`{source_label}`) RETURN count(n) AS c")
            old_zero = int((await old_nodes.single())["c"])
            evidence.add("retired_old_zero", label=source_label, database="neo4j", nodes=old_zero)
            assert old_zero == 0
        target_storage = engine._storage
        assert target_storage is not None
        route = await target_storage.graph_routes().active_route(scratch.deployment_id)
        assert route is not None and route.generation_id != source_route.generation_id
        register_generation(scratch, route.generation_id, route.proof_id)
        evidence.add("active_route", route=asdict(route))
        target_actual = await _record_graph_oracle(evidence, "post_rebuild", target_graph, expected)
        assert target_actual == expected
        await _record_offsets(evidence, "after_rebuild", engine)
        assert await target_storage.get_record(sacrificial) is None
        evidence.add("sacrificial_after_rebuild", record_absent=True)
        foreign_after = Neo4jGraphStore(
            DriverExecutor(
                _executor(target_graph)._driver,
                database="neo4j",
                node_label=_owned_label(f"{scratch.deployment_id}-foreign", "active"),
                rel_type=_owned_rel(f"{scratch.deployment_id}-foreign", "active"),
            )
        )
        foreign_after_actual = await _record_foreign(evidence, "after_rebuild", foreign_after)
        assert foreign_after_actual == foreign_before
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
        reopened_actual = await _record_graph_oracle(
            evidence, "after_reopen", reopened_graph, expected
        )
        assert reopened_actual == expected
        await _record_offsets(evidence, "after_reopen", reopened)
        assert await reopened_storage.get_record(sacrificial) is None
        reopened_route = await reopened_storage.graph_routes().active_route(scratch.deployment_id)
        evidence.add("reopened_route", route=asdict(reopened_route) if reopened_route else None)
        assert reopened_route == route
        reopened_foreign = Neo4jGraphStore(
            DriverExecutor(
                _executor(reopened_graph)._driver,
                database="neo4j",
                node_label=_owned_label(f"{scratch.deployment_id}-foreign", "active"),
                rel_type=_owned_rel(f"{scratch.deployment_id}-foreign", "active"),
            )
        )
        reopened_foreign_actual = await _record_foreign(evidence, "after_reopen", reopened_foreign)
        assert reopened_foreign_actual == foreign_before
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
        evidence.add(
            "tail_present",
            record_id=tail.record_id,
            record_present=True,
            nodes=await reopened_graph.node_count(),
            edges=await reopened_graph.edge_count(),
            graph_offset=await reopened_storage.get_offset("graph"),
        )
        await reopened.forget(tail.record_id, namespace=namespace, hard=True)
        assert await reopened_storage.get_record(tail.record_id) is None
        tail_erased_actual = await _record_graph_oracle(
            evidence, "after_tail_erasure", reopened_graph, expected
        )
        assert tail_erased_actual == expected
        tail_events = await reopened_storage.read_events(before_tail_seq, 1000)
        assert any(event.kind is EventKind.FORGET for event in tail_events)
        assert all(tail_text not in json.dumps(event.payload) for event in tail_events)
        evidence.add(
            "tail_erased",
            record_id=tail.record_id,
            record_absent=True,
            event_kinds=[str(event.kind.value) for event in tail_events],
            forget_present=True,
            payload_redacted=True,
            before_tail_seq=before_tail_seq,
            graph_offset=await reopened_storage.get_offset("graph"),
        )
        await _record_offsets(evidence, "after_tail_erasure", reopened)
        tail_foreign_actual = await _record_foreign(
            evidence, "after_tail_erasure", reopened_foreign
        )
        assert tail_foreign_actual == foreign_before
        terminal = await reopened_storage.graph_routes().get_rebuild(route.proof_id)
        assert terminal is not None
        evidence.add("terminal_journal", operation=asdict(terminal))
        assert terminal.state == "cleaned"
        _diagnostic("reopen_tail_erasure_sibling", phase, nodes=NODES, edges=EDGES)
    finally:
        await reopened.stop()
    evidence.add("test_body_checks_complete", cleanup_pending=True)
