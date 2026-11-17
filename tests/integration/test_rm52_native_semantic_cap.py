"""RM-52 native cap conformance on exact owned PostgreSQL/MongoDB scratch databases.

The fixture never discovers or starts a service. A pinned launcher verifies the
already-running loopback stack before creation and before exact owned teardown.
"""

from __future__ import annotations

import asyncio
import os
import re
import uuid
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from neo4j import GraphDatabase
from psycopg import connect, sql
from pymongo import MongoClient
from rm165_owned_launcher import (
    HASH_ENV,
    PATH_ENV,
    LauncherPin,
    assert_owned_services,
    require_pin,
    require_state,
    select_launcher,
)
from scenario_harness import ScriptedExtractor, candidate, claims, msg, send, settle, support
from sqlalchemy.engine import URL
from test_rm165_graph_rebuild_scale import _delete_owned_label, _owned_label, _owned_rel

from memspine import Engine
from memspine.services.llm.base import LLMRouter
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.semantic_cap import SemanticCapAttempt, SemanticCapRecordPin
from memspine.trust.pipeline.erasure_state import _prepare_conditional_cap
from memspine.trust.pipeline.retention import current_cap_policy_decision


@pytest.fixture(scope="session")
def event_loop_policy() -> asyncio.AbstractEventLoopPolicy:
    return asyncio.WindowsSelectorEventLoopPolicy()


@dataclass(repr=False)
class _NativeScratch:
    backend: str
    name: str
    nonce: str
    port: int
    password: str
    project: str
    owner: str
    pin: LauncherPin
    root: Path
    data_dir: Path
    oid: int | None = None
    mongo_marked: bool = False
    graph_deployment_id: str | None = None
    graph_scopes: list[tuple[str, str, str, str]] = field(default_factory=list)

    @property
    def mongo_url(self) -> str:
        return f"mongodb://127.0.0.1:{self.port}/?directConnection=true&replicaSet=rs0"

    def engine(self, *, native_graph: bool = False) -> Engine:
        if self.backend == "postgres":
            url = URL.create(
                "postgresql+psycopg",
                username="memspine_local",
                password=self.password,
                host="127.0.0.1",
                port=self.port,
                database=self.name,
            ).render_as_string(hide_password=False)
            settings: dict[str, object] = {
                "url": url,
                "connect_timeout_s": 10.0,
                "statement_timeout_s": 10.0,
            }
        else:
            settings = {"url": self.mongo_url, "database": self.name}
        graph_settings: dict[str, object] = {}
        if native_graph:
            graph_settings = {
                "graph": {
                    "provider": "neo4j",
                    "settings": {
                        "url_env": "MEMSPINE_TEST_NEO4J_URL",
                        "user_env": "MEMSPINE_TEST_NEO4J_USER",
                        "password_env": "MEMSPINE_TEST_NEO4J_PASSWORD",
                        "connect_timeout_s": 10.0,
                        "request_timeout_s": 10.0,
                    },
                }
            }
        return Engine(
            template="base",
            dotenv_path=None,
            deployment={
                "id": self.graph_deployment_id if native_graph else f"rm52-{self.name}",
                "data_dir": str(self.data_dir),
            },
            storage={"records": {"provider": self.backend, "settings": settings}, **graph_settings},
            model={
                "embedding": {"provider": "hash", "settings": {}},
                "rerank": {"chain": []},
            },
            memories={"associative": {"enabled": True, "policies": {"entity_nodes": True}}},
            graph={"edge_compiler": True},
            write={
                "window_async": False,
                "window_idle_s": 0.0,
                "window_max_turns": 1,
                "lineage_table": True,
            },
            workers={"outbox": True, "transport": "inline"},
            retention={"semantic_caps": {"location": 2}},
            audit={"actions": True},
        )

    def mark_mongo_after_bootstrap(self) -> None:
        if self.backend != "mongodb" or self.mongo_marked:
            return
        with MongoClient(self.mongo_url, serverSelectionTimeoutMS=3000) as admin:
            if self.name not in admin.list_database_names():
                raise RuntimeError("Mongo provider bootstrap did not create exact scratch database")
            admin[self.name]["rm52_owner"].insert_one(
                {"_id": self.nonce, "name": self.name, "project": self.project, "owner": self.owner}
            )
        self.mongo_marked = True
        print(f"RM52_MONGO_MARKED name={self.name} nonce={self.nonce}")


def _owned_stack(
    expected: _NativeScratch | None = None,
) -> tuple[Any, LauncherPin, dict[str, object]]:
    if PATH_ENV not in os.environ or HASH_ENV not in os.environ:
        pytest.skip("RM-52 native conformance needs an explicit pinned owned launcher")
    candidate_path = Path(__file__).resolve().parents[2] / "scripts" / "local_services.py"
    launcher, pin = select_launcher(candidate_path)
    require_pin(pin, expected.pin if expected is not None else None)
    state = require_state(launcher.load_state(), pin)
    assert state is not None
    project, owner, mongo_port, _neo4j_port = assert_owned_services(launcher, state)
    if expected is not None and (project, owner) != (expected.project, expected.owner):
        raise RuntimeError("owned stack project or owner changed during RM-52 scratch test")
    ports = launcher.ports_for(state)
    if expected is not None:
        actual_port = ports["POSTGRES"] if expected.backend == "postgres" else mongo_port
        if int(actual_port) != expected.port:
            raise RuntimeError("owned stack port changed during RM-52 scratch test")
    return launcher, pin, state


def _pg_admin(scratch: _NativeScratch):
    return connect(
        host="127.0.0.1",
        port=scratch.port,
        user="memspine_local",
        password=scratch.password,
        dbname="memspine_local",
        connect_timeout=3,
        autocommit=True,
    )


@pytest.fixture(params=["postgres", "mongodb"])
def native_scratch(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[_NativeScratch]:
    launcher, pin, state = _owned_stack()
    project, owner, mongo_port, _neo4j_port = assert_owned_services(launcher, state)
    backend = str(request.param)
    name = f"rm52_{uuid.uuid4().hex}"
    assert re.fullmatch(r"rm52_[0-9a-f]{32}", name)
    nonce = uuid.uuid4().hex
    port = int(launcher.ports_for(state)["POSTGRES"] if backend == "postgres" else mongo_port)
    scratch = _NativeScratch(
        backend,
        name,
        nonce,
        port,
        str(state["password"]),
        project,
        owner,
        pin,
        Path(launcher.ROOT).resolve(),
        tmp_path,
    )
    if backend == "postgres":
        with _pg_admin(scratch) as admin:
            if admin.execute("SELECT 1 FROM pg_database WHERE datname=%s", (name,)).fetchone():
                raise RuntimeError("exact RM-52 PostgreSQL scratch name already exists")
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            row = admin.execute("SELECT oid FROM pg_database WHERE datname=%s", (name,)).fetchone()
            if row is None:
                raise RuntimeError("created RM-52 PostgreSQL scratch database has no OID")
            scratch.oid = int(row[0])
            admin.execute(
                sql.SQL("COMMENT ON DATABASE {} IS {}").format(
                    sql.Identifier(name), sql.Literal(f"rm52:{nonce}:{project}:{owner}")
                )
            )
    else:
        with MongoClient(scratch.mongo_url, serverSelectionTimeoutMS=3000) as admin:
            if name in admin.list_database_names():
                raise RuntimeError("exact RM-52 MongoDB scratch name already exists")
    print(f"RM52_SCRATCH_CREATED backend={backend} name={name} oid={scratch.oid} nonce={nonce}")
    try:
        yield scratch
    finally:
        _owned_stack(scratch)
        if backend == "postgres":
            with _pg_admin(scratch) as admin:
                row = admin.execute(
                    "SELECT oid, shobj_description(oid, 'pg_database') FROM pg_database WHERE datname=%s",
                    (name,),
                ).fetchone()
                if row != (scratch.oid, f"rm52:{nonce}:{project}:{owner}"):
                    raise RuntimeError(
                        "RM-52 PostgreSQL scratch OID or nonce changed; refusing drop"
                    )
                admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
                if admin.execute("SELECT 1 FROM pg_database WHERE datname=%s", (name,)).fetchone():
                    raise RuntimeError("exact RM-52 PostgreSQL scratch database still exists")
                print(f"RM52_SCRATCH_REMOVED backend=postgres name={name} oid={scratch.oid}")
        else:
            with MongoClient(scratch.mongo_url, serverSelectionTimeoutMS=3000) as admin:
                exists = name in admin.list_database_names()
                if exists and not scratch.mongo_marked:
                    raise RuntimeError(f"unclaimed RM-52 MongoDB scratch orphan: {name}")
                if exists:
                    marker = admin[name]["rm52_owner"].find_one({"_id": nonce})
                    if marker != {"_id": nonce, "name": name, "project": project, "owner": owner}:
                        raise RuntimeError("RM-52 MongoDB scratch marker changed; refusing drop")
                    admin.drop_database(name)
                if name in admin.list_database_names():
                    raise RuntimeError("exact RM-52 MongoDB scratch database still exists")
                print(f"RM52_SCRATCH_REMOVED backend=mongodb name={name} nonce={nonce}")


@pytest.fixture
def graph_scratch(
    native_scratch: _NativeScratch, monkeypatch: pytest.MonkeyPatch
) -> Iterator[_NativeScratch]:
    scratch = native_scratch
    launcher, _pin, state = _owned_stack(scratch)
    neo4j_port = int(launcher.ports_for(state)["NEO4J"])
    scratch.graph_deployment_id = f"rm52-graph-{uuid.uuid4().hex}"
    monkeypatch.setenv("MEMSPINE_TEST_NEO4J_URL", f"bolt://127.0.0.1:{neo4j_port}")
    monkeypatch.setenv("MEMSPINE_TEST_NEO4J_USER", "neo4j")
    monkeypatch.setenv("MEMSPINE_TEST_NEO4J_PASSWORD", str(state["password"]))
    try:
        yield scratch
    finally:
        _owned_stack(scratch)
        if scratch.graph_scopes:
            with GraphDatabase.driver(
                f"bolt://127.0.0.1:{neo4j_port}", auth=("neo4j", str(state["password"]))
            ) as driver:
                with driver.session(database="neo4j") as session:
                    for deployment_id, generation, label, rel in scratch.graph_scopes:
                        if label != _owned_label(deployment_id, generation) or rel != _owned_rel(
                            deployment_id, generation
                        ):
                            raise RuntimeError(
                                "RM-52 tracked graph scope differs; refusing cleanup"
                            )
                        foreign = session.run(
                            f"MATCH (n:`{label}`)-[r]-(m) WHERE NOT m:`{label}` "
                            "RETURN count(DISTINCT r) AS c"
                        ).single()
                        if foreign is None or int(foreign["c"]) != 0:
                            raise RuntimeError(
                                "RM-52 graph scope has cross-label edges; refusing cleanup"
                            )
                        _delete_owned_label(session, label)
                        nodes = session.run(f"MATCH (n:`{label}`) RETURN count(n) AS c").single()
                        edges = session.run(
                            f"MATCH ()-[r:`{rel}`]->() RETURN count(r) AS c"
                        ).single()
                        if nodes is None or edges is None or int(nodes["c"]) or int(edges["c"]):
                            raise RuntimeError(
                                "RM-52 exact graph scope remains after bounded cleanup"
                            )
                        print(
                            "RM52_GRAPH_SCOPE_REMOVED "
                            f"deployment={deployment_id} generation={generation} label={label} rel={rel}"
                        )


async def _boot(
    scratch: _NativeScratch,
    monkeypatch: pytest.MonkeyPatch,
    extractor: ScriptedExtractor,
    *,
    native_graph: bool = False,
) -> Engine:
    async def router(_config: Any, _hooks: object = None, _wiring: object = None) -> LLMRouter:
        return LLMRouter({})

    monkeypatch.setattr("memspine.runtime.container.build_llm_router", router)
    engine = scratch.engine(native_graph=native_graph)
    await engine.start()
    scratch.mark_mongo_after_bootstrap()
    assert engine._windows is not None
    engine._windows._non_generative_extractor = extractor
    return engine


def _extractor() -> ScriptedExtractor:
    text = "Ana lives in Porto."
    extractor = ScriptedExtractor()
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="resides_in",
                subject="Ana",
                obj="Porto",
                object_entity_type="place",
                evidence=support(record, text),
            )
        ],
    )
    return extractor


async def test_native_public_cap_expiry_and_restart(
    native_scratch: _NativeScratch, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = native_scratch
    extractor = _extractor()
    engine = await _boot(scratch, monkeypatch, extractor)
    restarted: Engine | None = None
    try:
        [source] = await send(
            engine, [msg("m1", "Ana", "Ana lives in Porto.", "2026-10-01T09:00:00+00:00")]
        )
        await settle(engine)
        [claim] = await claims(engine)
        storage = engine._require_started()
        target = await storage.get_record(claim.record_id)
        assert target is not None
        assert target.fingerprint.envelope["registry"]["predicate"] == "resides_in"
        result = await engine.expire_retention(target.recorded_at + timedelta(days=3))
        assert result["expired"] == 1
        assert await storage.get_record(claim.record_id) is None
        assert await storage.get_record(source.record_id) is not None
        events = await storage.read_events(after_seq=0)
        assert (
            sum(
                event.kind is EventKind.MARKER
                and event.payload.get("marker") == "erasure_manifest"
                and "conditional_semantic_cap" in event.payload
                for event in events
            )
            == 1
        )
        await engine.stop()
        restarted = await _boot(scratch, monkeypatch, extractor)
        assert await restarted._require_started().get_record(claim.record_id) is None
        assert await restarted._require_started().get_record(source.record_id) is not None
        assert await claims(restarted) == []
        assert all(
            entry["state"] == "done" for entry in restarted.erasure_status()["purges"].values()
        )
    finally:
        if restarted is not None:
            await restarted.stop()
        else:
            await engine.stop()


async def test_native_graph_cap_removes_only_owned_claim_support(
    graph_scratch: _NativeScratch, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = graph_scratch
    assert scratch.graph_deployment_id is not None
    extractor = _extractor()
    engine = await _boot(scratch, monkeypatch, extractor, native_graph=True)
    reopened: Engine | None = None
    namespace = f"rm52/{uuid.uuid4().hex}"
    try:
        route_port = engine._graph_routes
        graph = engine._graph
        assert route_port is not None and graph is not None
        route = await route_port.active_route(scratch.graph_deployment_id)
        assert route is not None and route.deployment_id == scratch.graph_deployment_id
        graph.assert_current_physical_scope(route)
        scope = graph._physical_scope
        assert scope is not None
        generation = scope.physical_generation_id
        label = _owned_label(scratch.graph_deployment_id, generation)
        rel = _owned_rel(scratch.graph_deployment_id, generation)
        assert scope.node_label == label and graph._ex._fmt == {"N": label, "R": rel}
        assert await route_port.list_rebuilds(scratch.graph_deployment_id, limit=2) == ()
        scratch.graph_scopes.append((scratch.graph_deployment_id, generation, label, rel))
        sibling_deployment = f"rm52-sibling-{uuid.uuid4().hex}"
        sibling_label = _owned_label(sibling_deployment, generation)
        sibling_rel = _owned_rel(sibling_deployment, generation)
        scratch.graph_scopes.append((sibling_deployment, generation, sibling_label, sibling_rel))
        launcher, _pin, state = _owned_stack(scratch)
        neo4j_port = int(launcher.ports_for(state)["NEO4J"])
        with GraphDatabase.driver(
            f"bolt://127.0.0.1:{neo4j_port}", auth=("neo4j", str(state["password"]))
        ) as driver:
            with driver.session(database="neo4j") as session:
                for owned_label in (label, sibling_label):
                    count = session.run(f"MATCH (n:`{owned_label}`) RETURN count(n) AS c").single()
                    assert count is not None and int(count["c"]) == 0
                session.run(
                    f"CREATE (n:`{sibling_label}` {{id: $id, key: $id}})",
                    id="rm52-sibling-control",
                ).consume()
        print(
            "RM52_GRAPH_SCOPE_CREATED "
            f"deployment={scratch.graph_deployment_id} namespace={namespace} "
            f"route={route.generation_id} generation={generation} label={label} rel={rel} "
            f"sibling={sibling_label}"
        )
        [source] = await send(
            engine,
            [msg("m1", "Ana", "Ana lives in Porto.", "2026-10-01T09:00:00+00:00")],
            ns=namespace,
        )
        await settle(engine)
        [claim] = await claims(engine, ns=namespace)
        storage = engine._require_started()
        target = await storage.get_record(claim.record_id)
        assert target is not None
        with GraphDatabase.driver(
            f"bolt://127.0.0.1:{neo4j_port}", auth=("neo4j", str(state["password"]))
        ) as driver:
            with driver.session(database="neo4j") as session:
                before = session.run(
                    f"MATCH (n:`{label}` {{id: $id}}) RETURN count(n) AS c",
                    id=claim.record_id,
                ).single()
                assert before is not None and int(before["c"]) > 0
        result = await engine.expire_retention(target.recorded_at + timedelta(days=3))
        assert result["expired"] == 1
        assert await storage.get_record(claim.record_id) is None
        assert await storage.get_record(source.record_id) is not None
        with GraphDatabase.driver(
            f"bolt://127.0.0.1:{neo4j_port}", auth=("neo4j", str(state["password"]))
        ) as driver:
            with driver.session(database="neo4j") as session:
                gone = session.run(
                    f"MATCH (n:`{label}` {{id: $id}}) RETURN count(n) AS c",
                    id=claim.record_id,
                ).single()
                sibling = session.run(
                    f"MATCH (n:`{sibling_label}` {{id: $id}}) RETURN count(n) AS c",
                    id="rm52-sibling-control",
                ).single()
                assert gone is not None and int(gone["c"]) == 0
                assert sibling is not None and int(sibling["c"]) == 1
        await engine.stop()
        reopened = await _boot(scratch, monkeypatch, extractor, native_graph=True)
        assert await reopened._require_started().get_record(claim.record_id) is None
        assert await claims(reopened, ns=namespace) == []
        assert await reopened._require_started().get_record(source.record_id) is not None
        assert reopened._graph_routes is not None
        assert (
            await reopened._graph_routes.list_rebuilds(scratch.graph_deployment_id, limit=2) == ()
        )
    finally:
        if reopened is not None:
            await reopened.stop()
        else:
            await engine.stop()


async def _prepared_cap(engine: Engine, claim_id: str):
    storage = engine._require_started()
    target = await storage.get_record(claim_id)
    assert target is not None
    prepared = await _prepare_conditional_cap(
        engine,
        storage,
        "a",
        claim_id,
        SemanticCapAttempt(
            SemanticCapRecordPin.of(target),
            await storage.event_head_seq(),
            await storage.get_offset("records"),
            target.recorded_at + timedelta(days=3),
        ),
    )
    assert prepared is not None and prepared.audit is not None
    return target, prepared


def _accept_kwargs(engine: Engine, prepared: Any, rows: dict[str, Any]) -> dict[str, Any]:
    return {
        "current_caps": engine.config.retention.semantic_caps,
        "current_policy_holds": prepared.precondition.policy_holds,
        "current_policy_decision": current_cap_policy_decision(
            engine,
            rows[prepared.precondition.target.record_id],
            rows,
            prepared.precondition.planned_at,
        ),
    }


@pytest.mark.parametrize(
    "change", ["source_consent", "claim_envelope", "unprojected_head", "lineage_delete"]
)
async def test_native_cap_rejects_current_authority_change(
    native_scratch: _NativeScratch, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    scratch = native_scratch
    extractor = _extractor()
    engine = await _boot(scratch, monkeypatch, extractor)
    other: Engine | None = None
    try:
        [source] = await send(
            engine, [msg("m1", "Ana", "Ana lives in Porto.", "2026-10-01T09:00:00+00:00")]
        )
        await settle(engine)
        [claim] = await claims(engine)
        other = await _boot(scratch, monkeypatch, extractor)
        storage = engine._require_started()
        target, prepared = await _prepared_cap(engine, claim.record_id)
        head = await storage.event_head_seq()
        other_storage = other._require_started()
        if change == "source_consent":
            await other_storage.upsert_record(
                source.model_copy(update={"consent_tags": ["changed"]})
            )
        elif change == "claim_envelope":
            envelope = deepcopy(target.fingerprint.envelope)
            assert isinstance(envelope, dict)
            envelope["registry"]["registry_digest"] = "0" * 64
            await other_storage.upsert_record(
                target.model_copy(
                    update={
                        "fingerprint": target.fingerprint.model_copy(update={"envelope": envelope})
                    }
                )
            )
        elif change == "lineage_delete":
            edges = await storage.lineage_parents([claim.record_id])
            assert edges[claim.record_id]
            assert await other_storage.delete_lineage(edges[claim.record_id][:1]) == 1
        else:
            records_projector = next(p for p in other._projectors if p.name == "records")

            async def stop_after_commit(_event: MemoryEvent) -> None:
                raise RuntimeError("injected failure after committed source correction")

            with monkeypatch.context() as local_patch:
                local_patch.setattr(records_projector, "apply", stop_after_commit)
                with pytest.raises(RuntimeError, match="committed source correction"):
                    await other.correct(source.record_id, "Ana lives in Lisbon.", namespace="a")
            assert await storage.get_offset("records") < await storage.event_head_seq()
        if change != "unprojected_head":
            assert await storage.event_head_seq() == head
        rows = {row.record_id: row for row in await storage.list_records("a")}
        receipt = await storage.accept_semantic_cap_erasure(
            prepared.precondition,
            prepared.event,
            prepared.completion,
            prepared.audit,
            **_accept_kwargs(engine, prepared, rows),
        )
        assert receipt.status == "stale"
        assert await storage.get_record(claim.record_id) is not None
        assert await storage.get_record(source.record_id) is not None
        events = await storage.read_events(after_seq=0)
        assert not any(
            event.kind is EventKind.MARKER
            and event.payload.get("marker") == "erasure_manifest"
            and "conditional_semantic_cap" in event.payload
            for event in events
        )
    finally:
        if other is not None:
            await other.stop()
        await engine.stop()


async def test_native_cap_rollback_lost_ack_and_exact_retry(
    native_scratch: _NativeScratch, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = native_scratch
    extractor = _extractor()
    engine = await _boot(scratch, monkeypatch, extractor)
    restarted: Engine | None = None
    try:
        [source] = await send(
            engine, [msg("m1", "Ana", "Ana lives in Porto.", "2026-10-01T09:00:00+00:00")]
        )
        await settle(engine)
        [claim] = await claims(engine)
        storage = engine._require_started()
        _target, prepared = await _prepared_cap(engine, claim.record_id)
        rows = {row.record_id: row for row in await storage.list_records("a")}
        kwargs = _accept_kwargs(engine, prepared, rows)
        head = await storage.event_head_seq()
        cursor = await storage.get_offset("records")
        with monkeypatch.context() as local_patch:
            if scratch.backend == "postgres":
                original_insert = storage._event_insert

                def reject_audit(event: MemoryEvent):
                    if event.event_id.endswith(":audit"):
                        raise RuntimeError("injected audit transaction rollback")
                    return original_insert(event)

                local_patch.setattr(storage, "_event_insert", reject_audit)
            else:
                original_doc = storage._event_doc

                def reject_audit(event: MemoryEvent, seq: int):
                    if event.event_id.endswith(":audit"):
                        raise RuntimeError("injected audit transaction rollback")
                    return original_doc(event, seq)

                local_patch.setattr(storage, "_event_doc", reject_audit)
            with pytest.raises(RuntimeError, match="audit transaction rollback"):
                await storage.accept_semantic_cap_erasure(
                    prepared.precondition,
                    prepared.event,
                    prepared.completion,
                    prepared.audit,
                    **kwargs,
                )
        assert await storage.event_head_seq() == head
        assert await storage.get_offset("records") == cursor
        assert await storage.get_record(claim.record_id) is not None

        with monkeypatch.context() as local_patch:
            if scratch.backend == "postgres":

                def lose_ack(_view: Any) -> None:
                    raise RuntimeError("injected lost commit acknowledgment")

                local_patch.setattr(storage, "_records_committed", lose_ack)
            else:
                original_transaction = storage._transaction

                async def lose_ack(body: Any) -> Any:
                    await original_transaction(body)
                    raise RuntimeError("injected lost commit acknowledgment")

                local_patch.setattr(storage, "_transaction", lose_ack)
            first = await storage.accept_semantic_cap_erasure(
                prepared.precondition, prepared.event, prepared.completion, prepared.audit, **kwargs
            )
        assert first.status == "already_accepted"
        assert await storage.get_record(claim.record_id) is None
        committed_head = await storage.event_head_seq()
        retry = await storage.accept_semantic_cap_erasure(
            prepared.precondition, prepared.event, prepared.completion, prepared.audit, **kwargs
        )
        assert retry.status == "already_accepted"
        assert retry.event == first.event
        assert await storage.event_head_seq() == committed_head
        await engine.stop()
        restarted = await _boot(scratch, monkeypatch, extractor)
        assert await restarted._require_started().get_record(claim.record_id) is None
        assert await restarted._require_started().get_record(source.record_id) is not None
        assert all(
            entry["state"] == "done" for entry in restarted.erasure_status()["purges"].values()
        )
    finally:
        if restarted is not None:
            await restarted.stop()
        else:
            await engine.stop()
