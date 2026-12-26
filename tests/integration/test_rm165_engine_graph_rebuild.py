"""RM-165 public Engine rebuild with Mongo records and isolated Neo4j generations.

Runs only on the owned RM-136 loopback services. Every test owns a UUID Mongo
database and deployment-derived Neo4j labels; teardown touches those labels only.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from rm165_owned_launcher import (
    LauncherPin,
    assert_owned_services,
    require_pin,
    require_state,
    select_launcher,
)
from rm165_physical_fixture import (
    cleanup_allowlist,
    cleanup_scope,
    open_registered_target,
    register_generation,
    register_journal_payload,
)

from memspine import Engine
from memspine.exceptions import ConfigError
from memspine.services.graph.qualifiers import AssertionModality, EdgeQualifiers
from memspine.store.events import EventKind, MemoryEvent

pytest.importorskip("pymongo")
pytest.importorskip("neo4j")


OwnedIdentity = tuple[str, str, int, int, LauncherPin]


def _owned_services(
    expected: OwnedIdentity | None = None,
) -> tuple[dict[str, object], OwnedIdentity]:
    candidate = Path(__file__).resolve().parents[2] / "scripts" / "local_services.py"
    launcher, pin = select_launcher(candidate)
    # Recheck selection, bytes, ROOT and STATE before any teardown operation.
    require_pin(pin, None if expected is None else expected[4])
    state = require_state(launcher.load_state(), pin)
    if state is None:
        pytest.skip("owned RM-136 stack is absent")
    project, owner, mongo_port, neo4j_port = assert_owned_services(launcher, state)
    identity: OwnedIdentity = (project, owner, mongo_port, neo4j_port, pin)
    if expected is not None and identity != expected:
        raise RuntimeError("owned RM-136 target changed during scratch test")
    return state, identity


class _Scratch:
    def __init__(self, database: str, deployment_id: str, mongo_port: int, data_dir: Path) -> None:
        self.database = database
        self.deployment_id = deployment_id
        self.mongo_port = mongo_port
        self.data_dir = data_dir
        self.generations = {"active"}
        self.generation_operations: dict[str, str | None] = {"active": None}
        self.manual_scopes: set[tuple[str, str]] = set()
        self.operation_ids: set[str] = set()
        self.owned_identity: OwnedIdentity | None = None
        self.records_provider = "mongodb"
        self.records_settings: dict[str, object] = {
            "url": self.mongo_url,
            "database": self.database,
        }

    def __repr__(self) -> str:
        return "<owned RM-165 Mongo/Neo4j scratch>"

    @property
    def mongo_url(self) -> str:
        return f"mongodb://127.0.0.1:{self.mongo_port}/?directConnection=true&replicaSet=rs0"

    def engine(self, *, decompose: bool = False) -> Engine:
        return Engine(
            template="core",
            dotenv_path=None,
            deployment={"id": self.deployment_id, "data_dir": str(self.data_dir)},
            storage={
                "records": {"provider": self.records_provider, "settings": self.records_settings},
                "graph": {
                    "provider": "neo4j",
                    "settings": {
                        "url_env": "MEMSPINE_TEST_NEO4J_URL",
                        "user_env": "MEMSPINE_TEST_NEO4J_USER",
                        "password_env": "MEMSPINE_TEST_NEO4J_PASSWORD",
                        "connect_timeout_s": 10.0,
                        "request_timeout_s": 10.0,
                    },
                },
                "cache": {"provider": "memory", "settings": {}},
            },
            model={"embedding": {"provider": "hash", "settings": {"dim": 64}}},
            memories={
                "semantic": {"enabled": True},
                "associative": {"enabled": True},
                "episodic": {"enabled": decompose},
            },
            read={"decompose": decompose, "parallel_legs": decompose, "record_access": False},
        )


@pytest.fixture(scope="session")
def event_loop_policy() -> asyncio.AbstractEventLoopPolicy:
    return asyncio.WindowsSelectorEventLoopPolicy()


@pytest.fixture
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Scratch]:
    from neo4j import GraphDatabase
    from pymongo import MongoClient

    state, owned = _owned_services()
    mongo_port, neo4j_port = owned[2], owned[3]
    monkeypatch.setenv("MEMSPINE_TEST_NEO4J_URL", f"bolt://127.0.0.1:{neo4j_port}")
    monkeypatch.setenv("MEMSPINE_TEST_NEO4J_USER", "neo4j")
    monkeypatch.setenv("MEMSPINE_TEST_NEO4J_PASSWORD", str(state["password"]))
    suffix = uuid.uuid4().hex[:12]
    target = _Scratch(f"rm165_eng_{suffix}", f"rm165-engine-{suffix}", mongo_port, tmp_path)
    target.owned_identity = owned
    try:
        yield target
    finally:
        _owned_services(owned)
        with MongoClient(target.mongo_url, serverSelectionTimeoutMS=3000) as admin:
            journal = admin[target.database]["graph_rebuilds"].find({}, {"payload": 1})
            for row in journal:
                register_journal_payload(target, row.get("payload"))
            scopes = cleanup_allowlist(target)
        with GraphDatabase.driver(
            f"bolt://127.0.0.1:{neo4j_port}", auth=("neo4j", str(state["password"]))
        ) as driver:
            with driver.session(database="neo4j") as session:
                for scope in scopes:
                    cleanup_scope(session, scope, scopes)
        cleanup_client: Any = MongoClient(target.mongo_url, serverSelectionTimeoutMS=3000)
        with cleanup_client:
            cleanup_client.drop_database(target.database)


def _owned_postgres(expected: OwnedIdentity | None = None) -> tuple[int, str, str, str]:
    """Use the same pinned launcher and exact ownership checks as Mongo/Neo4j."""
    state, owned = _owned_services(expected)
    ports = state["ports"]
    assert isinstance(ports, dict)
    return int(ports["POSTGRES"]), str(state["password"]), owned[0], owned[1]


@pytest.fixture(params=["mongodb", "sqlite", "postgres"])
def backend_scratch(
    request: pytest.FixtureRequest, scratch: _Scratch, monkeypatch: pytest.MonkeyPatch
) -> Iterator[_Scratch]:
    from memspine.providers import graph_rebuild

    original_open_target = graph_rebuild._open_target

    async def track_private_target(engine: Engine, operation: Any) -> Any:
        scratch.operation_ids.add(operation.operation_id)
        return await open_registered_target(scratch, engine, operation, original_open_target)

    monkeypatch.setattr(graph_rebuild, "_open_target", track_private_target)
    backend = request.param
    if backend == "mongodb":
        yield scratch
        return
    if backend == "sqlite":
        scratch.records_provider = "sqlite"
        scratch.records_settings = {"path": str(scratch.data_dir / "records.db")}
        yield scratch
        return
    psycopg = pytest.importorskip("psycopg")
    port, password, project, owner = _owned_postgres(scratch.owned_identity)
    name = f"rm165_pg_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(
        host="127.0.0.1",
        port=port,
        user="memspine_local",
        password=password,
        dbname="postgres",
        connect_timeout=3,
        autocommit=True,
    ) as connection:
        connection.execute(f'CREATE DATABASE "{name}"')
    scratch.records_provider = "postgres"
    scratch.records_settings = {
        "url": f"postgresql+psycopg://memspine_local:{password}@127.0.0.1:{port}/{name}",
        "connect_timeout_s": 10.0,
        "statement_timeout_s": 10.0,
    }
    try:
        yield scratch
    finally:
        current_port, current_password, current_project, current_owner = _owned_postgres(
            scratch.owned_identity
        )
        if (current_port, current_project, current_owner) != (port, project, owner):
            raise RuntimeError("owned PostgreSQL target changed during scratch database lifetime")
        with psycopg.connect(
            host="127.0.0.1",
            port=port,
            user="memspine_local",
            password=current_password,
            dbname="postgres",
            connect_timeout=3,
            autocommit=True,
        ) as connection:
            connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


async def _snapshot(engine: Engine, namespace: str) -> tuple[int, list[tuple[str, str, str, str]]]:
    graph = engine._graph
    assert graph is not None
    edges = await graph.edge_list(namespace)
    return await graph.node_count(), [
        (edge.src, edge.dst, edge.rel_type, json.dumps(edge.properties, sort_keys=True))
        for edge in edges
    ]


@pytest.mark.asyncio
async def test_public_rebuild_replays_canonical_log_into_new_neo4j_generation(
    backend_scratch: _Scratch,
) -> None:
    scratch = backend_scratch
    namespace = f"rm165/{scratch.database}"
    engine = scratch.engine()
    await engine.start()
    try:
        kept_a = await engine.write("A study on cobalt memory", namespace=namespace)
        kept_b = await engine.write("B study on cobalt memory", namespace=namespace)
        erased = await engine.write("Sensitive code 4417", namespace=namespace)
        await engine.associate(kept_a.record_id, kept_b.record_id, namespace=namespace)
        await engine.associate(kept_a.record_id, erased.record_id, namespace=namespace)
        qualifiers = EdgeQualifiers(
            assertion_modality=AssertionModality.ASSERTED,
            trust=0.8,
            known_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        await engine._append_and_project(
            MemoryEvent(
                kind=EventKind.LINK,
                namespace=namespace,
                actor="system",
                payload={
                    "src": kept_a.record_id,
                    "dst": kept_b.record_id,
                    "rel": "qualified_related",
                    "weight": 0.75,
                    "reason": "rm165-qualified-source",
                    "props": {"qualifiers": qualifiers.to_properties()},
                },
            )
        )
        await engine.forget(erased.record_id, namespace=namespace, hard=True)
        storage = engine._storage
        assert storage is not None
        events = await storage.read_events(0, 100)
        assert len(events) >= 6
        assert {EventKind.WRITE, EventKind.LINK, EventKind.FORGET} <= {
            event.kind for event in events
        }
        before = await _snapshot(engine, namespace)
        assert before[0] >= 2 and len(before[1]) >= 1
        assert any(
            json.loads(edge[3]).get("qualifiers", {}).get("assertion_modality") == "asserted"
            for edge in before[1]
        )
        assert all(erased.record_id not in (edge[0], edge[1]) for edge in before[1])
        source_route = await storage.graph_routes().active_route(scratch.deployment_id)
        assert source_route is not None
        counts = await engine.rebuild()
        assert counts.get("graph", 0) > 0
        target_storage = engine._storage  # rebuild reopens the Engine and its Mongo connector
        assert target_storage is not None
        target_route = await target_storage.graph_routes().active_route(scratch.deployment_id)
        assert target_route is not None and target_route.generation_id != source_route.generation_id
        register_generation(scratch, target_route.generation_id, target_route.proof_id)
        assert await _snapshot(engine, namespace) == before
        assert erased.record_id not in {
            record.record_id for record in await engine.retrieve(namespace)
        }
    finally:
        await engine.stop()

    reopened = scratch.engine()
    await reopened.start()
    try:
        assert await _snapshot(reopened, namespace) == before
        assert erased.record_id not in {
            record.record_id for record in await reopened.retrieve(namespace)
        }
        assert (
            await reopened._storage.graph_routes().active_route(scratch.deployment_id)
            == target_route
        )
    finally:
        await reopened.stop()


@pytest.mark.asyncio
async def test_parallel_public_read_finishes_on_old_graph_before_rebuild_teardown(
    scratch: _Scratch, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real decomposition gather forks durable reads while its parent stays pinned."""
    namespace = f"rm165/{scratch.database}"
    engine = scratch.engine(decompose=True)
    await engine.start()
    release_children = asyncio.Event()
    both_children_entered = asyncio.Event()
    stop_started = asyncio.Event()
    read_task: asyncio.Task[Any] | None = None
    rebuild_task: asyncio.Task[Any] | None = None
    try:
        bram = await engine.write(
            "Bram: Bram visited Lisbon last spring", namespace=namespace, memory_type="episodic"
        )
        ilse = await engine.write(
            "Ilse: Ilse visited Lisbon last summer", namespace=namespace, memory_type="episodic"
        )
        await engine.associate(bram.record_id, ilse.record_id, namespace=namespace)
        old_graph = engine._graph
        old_storage = engine._storage
        assert old_graph is not None and old_storage is not None
        route_port = old_storage.graph_routes()
        source = await route_port.active_route(scratch.deployment_id)
        assert source is not None and await old_graph.node_count() >= 2

        original_read_leg = engine._read
        original_run_admitted = old_graph._run_admitted
        original_stop = engine.stop
        leg_tasks: set[asyncio.Task[Any]] = set()
        entered_tasks: set[asyncio.Task[Any]] = set()
        completed_counts: list[int] = []

        async def graph_read_leg(*args: Any, **kwargs: Any) -> Any:
            task = asyncio.current_task()
            assert task is not None
            leg_tasks.add(task)
            completed_counts.append(await old_graph.node_count())
            with pytest.raises(ConfigError):
                await old_graph.upsert_node("forbidden-child-mutation", namespace=namespace)
            return await original_read_leg(*args, **kwargs)

        async def hold_child_query(op: str, **params: Any) -> Any:
            task = asyncio.current_task()
            if op == "node_count" and task in leg_tasks:
                assert task is not None
                entered_tasks.add(task)
                if len(entered_tasks) == 2:
                    both_children_entered.set()
                await release_children.wait()
            return await original_run_admitted(op, **params)

        async def track_stop() -> None:
            stop_started.set()
            await original_stop()

        with monkeypatch.context() as patch:
            patch.setattr(engine, "_read", graph_read_leg)
            patch.setattr(old_graph, "_run_admitted", hold_child_query)
            patch.setattr(engine, "stop", track_stop)
            read_task = asyncio.create_task(
                engine.read(
                    "Which city have both Bram and Ilse visited?",
                    namespace=namespace,
                    mode="retrieve",
                    budget_tokens=400,
                )
            )
            await asyncio.wait_for(both_children_entered.wait(), timeout=30)
            assert await route_port.live_holders(scratch.deployment_id, source.generation_id) >= 3
            rebuild_task = asyncio.create_task(engine.rebuild())
            for _ in range(1200):
                if rebuild_task.done():
                    await rebuild_task  # surface a concrete rebuild failure
                    pytest.fail("rebuild finished while old read children were pinned")
                current = await route_port.active_route(scratch.deployment_id)
                if current is not None and current.generation_id != source.generation_id:
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail("rebuild did not activate while old read children were pinned")
            assert not stop_started.is_set()
            assert engine._graph is old_graph
            assert await route_port.live_holders(scratch.deployment_id, source.generation_id) >= 3
            release_children.set()
            result = await asyncio.wait_for(read_task, timeout=30)
            assert len(entered_tasks) == 2 and len(completed_counts) == 2
            assert all(count >= 2 for count in completed_counts)
            assert any("Lisbon" in record.content for record in result.context.records)
            assert await route_port.live_holders(scratch.deployment_id, source.generation_id) == 0
            await asyncio.wait_for(rebuild_task, timeout=60)
            assert stop_started.is_set()
            target_storage = engine._storage
            assert target_storage is not None
            target = await target_storage.graph_routes().active_route(scratch.deployment_id)
            assert target is not None and target.generation_id != source.generation_id
            register_generation(scratch, target.generation_id, target.proof_id)
    finally:
        release_children.set()
        for task in (read_task, rebuild_task):
            if task is not None and not task.done():
                task.cancel()
        pending = [task for task in (read_task, rebuild_task) if task is not None]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await engine.stop()


@pytest.mark.asyncio
async def test_hard_forget_waits_for_retained_source_reader(
    scratch: _Scratch, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = scratch.engine()
    second: Engine | None = None
    held = asyncio.Event()
    release = asyncio.Event()
    activated = asyncio.Event()
    reader: asyncio.Task[Any] | None = None
    rebuild: asyncio.Task[Any] | None = None
    await first.start()
    try:
        namespace = f"rm165/{scratch.database}"
        secret = await first.write("Retained source erasure sentinel", namespace=namespace)
        old_graph = first._graph
        old_gate = first._graph_gate
        old_route = first._graph_route
        old_port = first._graph_routes
        assert old_graph is not None and old_gate is not None
        assert old_route is not None and old_port is not None

        async def read_old() -> None:
            async with old_gate.hold("read"):
                assert await old_graph.node_count() > 0
                held.set()
                await release.wait()
                assert await old_graph.node_count() > 0

        reader = asyncio.create_task(read_old())
        await asyncio.wait_for(held.wait(), timeout=10)
        assert await old_port.live_holders(scratch.deployment_id, old_route.generation_id) >= 1
        route_type = type(old_port)
        original_activate = route_type.activate

        async def observe_activation(self: Any, *args: Any, **kwargs: Any) -> Any:
            result = await original_activate(self, *args, **kwargs)
            activated.set()
            return result

        with monkeypatch.context() as patch:
            patch.setattr(route_type, "activate", observe_activation)
            rebuild = asyncio.create_task(first.rebuild())
            await asyncio.wait_for(activated.wait(), timeout=30)
            assert not rebuild.done()
            second = scratch.engine()
            await second.start()
            target = second._graph_route
            assert target is not None and target.generation_id != old_route.generation_id
            register_generation(scratch, target.generation_id, target.proof_id)
            with pytest.raises(ConfigError, match="live readers|erasure is pending"):
                await second.forget(secret.record_id, namespace=namespace, hard=True)
            release.set()
            await asyncio.wait_for(reader, timeout=15)
            await asyncio.wait_for(rebuild, timeout=30)
        assert second is not None
        await second.forget(secret.record_id, namespace=namespace, hard=True)
        assert secret.record_id not in {
            record.record_id for record in await second.retrieve(namespace)
        }
        journal = await second._graph_routes.get_rebuild(target.proof_id)
        assert journal is not None and journal.state == "cleaned"
    finally:
        release.set()
        tasks = [task for task in (reader, rebuild) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if second is not None:
            await second.stop()
        await first.stop()


@pytest.mark.asyncio
async def test_target_replay_failure_reopens_old_route_and_checkpoint(
    backend_scratch: _Scratch, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memspine.providers import graph_rebuild

    scratch = backend_scratch
    namespace = f"rm165/{scratch.database}"
    engine = scratch.engine()
    await engine.start()
    try:
        left = await engine.write("Left source evidence", namespace=namespace)
        right = await engine.write("Right source evidence", namespace=namespace)
        await engine.associate(left.record_id, right.record_id, namespace=namespace)
        before = await _snapshot(engine, namespace)
        storage = engine._storage
        assert storage is not None
        source = await storage.graph_routes().active_route(scratch.deployment_id)
        checkpoint = await storage.get_offset("graph")
        assert source is not None and checkpoint > 0 and before[1]

        async def fail_target_replay(*_args: Any) -> Any:
            raise RuntimeError("forced private target replay failure")

        with monkeypatch.context() as patch:
            patch.setattr(graph_rebuild, "_replay_target", fail_target_replay)
            with pytest.raises(RuntimeError, match="forced private target replay failure"):
                await engine.rebuild()
        recovered = engine._storage
        assert recovered is not None
        route = await recovered.graph_routes().active_route(scratch.deployment_id)
        assert route is not None and route.generation_id == source.generation_id
        assert route.epoch == source.epoch + 1
        assert await recovered.get_offset("graph") == checkpoint
        assert await _snapshot(engine, namespace) == before
        assert len(scratch.operation_ids) == 1
        journal = await recovered.graph_routes().get_rebuild(next(iter(scratch.operation_ids)))
        assert journal is not None and journal.state == "target_cleaned"
        added = await engine.write("Write after recovered graph route", namespace=namespace)
        assert added.record_id in {record.record_id for record in await engine.retrieve(namespace)}
    finally:
        await engine.stop()

    reopened = scratch.engine()
    await reopened.start()
    try:
        current = await reopened._storage.graph_routes().active_route(scratch.deployment_id)
        assert current == route
        assert await reopened._graph.node_count() >= before[0]
    finally:
        await reopened.stop()


@pytest.mark.asyncio
async def test_hard_forget_covers_populated_failed_private_target(
    scratch: _Scratch, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memspine.providers import graph_rebuild

    namespace = f"rm165/{scratch.database}"
    engine = scratch.engine()
    await engine.start()
    target_operations: list[Any] = []
    try:
        secret = await engine.write("Private target erasure sentinel", namespace=namespace)
        original_replay = graph_rebuild._replay_target

        async def replay_then_fail(*args: Any) -> Any:
            operation = args[2]
            result = await original_replay(*args)
            target_operations.append(result)
            register_generation(scratch, operation.target_generation_id, operation.operation_id)
            target_graph = args[1]._store
            before = await target_graph._run("verification_nodes_page", after=None, limit=500)
            assert any(row["value"].get("id") == secret.record_id for row in before)
            raise RuntimeError("private target populated; verification interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(graph_rebuild, "_replay_target", replay_then_fail)
            with pytest.raises(RuntimeError, match="verification interrupted"):
                await engine.rebuild()
        assert len(target_operations) == 1
        operation = target_operations[0]
        private_identity = replace(
            operation.source,
            generation_id=operation.target_generation_id,
            proof_kind="rebuild",
            proof_id=operation.operation_id,
        )
        graph, resources = await graph_rebuild._open_retired_source(engine, private_identity)
        try:
            before = await graph._run("verification_nodes_page", after=None, limit=500)
            assert all(row["value"].get("id") != secret.record_id for row in before)
            await engine.forget(secret.record_id, namespace=namespace, hard=True)
            after = await graph._run("verification_nodes_page", after=None, limit=500)
            assert all(row["value"].get("id") != secret.record_id for row in after)
        finally:
            report = await resources.close_all()
            assert not report.failures
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_fence_commit_then_response_error_recovers_public_engine(
    scratch: _Scratch, monkeypatch: pytest.MonkeyPatch
) -> None:
    namespace = f"rm165/{scratch.database}"
    engine = scratch.engine()
    await engine.start()
    try:
        first = await engine.write("Source before uncertain graph fence", namespace=namespace)
        storage = engine._storage
        assert storage is not None
        source = await storage.graph_routes().active_route(scratch.deployment_id)
        checkpoint = await storage.get_offset("graph")
        before = await _snapshot(engine, namespace)
        assert source is not None and checkpoint > 0 and before[0] > 0
        route_type = type(engine._graph_routes)
        original_fence = route_type.fence

        async def commit_then_response_error(self: Any, *args: Any, **kwargs: Any) -> Any:
            await original_fence(self, *args, **kwargs)  # native transaction committed
            raise RuntimeError("graph fence committed; response lost")

        with monkeypatch.context() as patch:
            patch.setattr(route_type, "fence", commit_then_response_error)
            with pytest.raises(RuntimeError, match="response lost"):
                await engine.rebuild()
        recovered = engine._storage
        assert recovered is not None
        route = await recovered.graph_routes().active_route(scratch.deployment_id)
        assert route is not None and route.generation_id == source.generation_id
        assert route.epoch == source.epoch + 1
        assert await recovered.get_offset("graph") == checkpoint
        assert await _snapshot(engine, namespace) == before
        second = await engine.write("Write after uncertain fence recovery", namespace=namespace)
        assert {first.record_id, second.record_id} <= {
            record.record_id for record in await engine.retrieve(namespace)
        }
    finally:
        await engine.stop()

    reopened = scratch.engine()
    await reopened.start()
    try:
        assert await reopened._storage.graph_routes().active_route(scratch.deployment_id) == route
        assert second.record_id in {
            record.record_id for record in await reopened.retrieve(namespace)
        }
    finally:
        await reopened.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError])
async def test_activation_commit_then_response_error_reopens_active_journal(
    scratch: _Scratch, monkeypatch: pytest.MonkeyPatch, error_type: type[BaseException]
) -> None:
    namespace = f"rm165/{scratch.database}"
    engine = scratch.engine()
    await engine.start()
    try:
        left = await engine.write("Left source evidence", namespace=namespace)
        right = await engine.write("Right source evidence", namespace=namespace)
        await engine.associate(left.record_id, right.record_id, namespace=namespace)
        source = engine._graph_route
        assert source is not None
        before = await _snapshot(engine, namespace)
        route_type = type(engine._graph_routes)
        original_activate = route_type.activate

        async def committed_but_response_lost(self: Any, *args: Any, **kwargs: Any) -> Any:
            await original_activate(self, *args, **kwargs)  # native cutover transaction committed
            raise error_type("activation committed; response lost")

        with monkeypatch.context() as patch:
            patch.setattr(route_type, "activate", committed_but_response_lost)
            with pytest.raises(error_type, match="response lost"):
                await engine.rebuild()
        recovered = engine._storage
        assert recovered is not None
        target = await recovered.graph_routes().active_route(scratch.deployment_id)
        assert target is not None and target.generation_id != source.generation_id
        register_generation(scratch, target.generation_id, target.proof_id)
        assert await _snapshot(engine, namespace) == before
        journal = await recovered.graph_routes().get_rebuild(target.proof_id)
        assert journal is not None and journal.state in {"active", "cleaned"}
        added = await engine.write("Write after uncertain activation", namespace=namespace)
        assert added.record_id in {record.record_id for record in await engine.retrieve(namespace)}
    finally:
        await engine.stop()

    reopened = scratch.engine()
    await reopened.start()
    try:
        current = await reopened._storage.graph_routes().active_route(scratch.deployment_id)
        assert current == target
        assert (await _snapshot(reopened, namespace))[0] >= before[0]
        journal = await reopened._storage.graph_routes().get_rebuild(target.proof_id)
        assert journal is not None and journal.state in {"active", "cleaned"}
    finally:
        await reopened.stop()
