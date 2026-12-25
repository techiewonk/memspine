"""Killed-process public Neo4j rebuild recovery on owned Mongo/Neo4j scratch."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from memspine.exceptions import ConfigError
from memspine.services.storage.graph_rebuild_port import (
    GraphRebuildQuiescenceProof,
    GraphRebuildRecoveryRequest,
)

pytest.importorskip("pymongo")
pytest.importorskip("neo4j")


def _support() -> Any:
    path = Path(__file__).with_name("test_rm165_engine_graph_rebuild.py")
    spec = importlib.util.spec_from_file_location("rm165_engine_support", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _child(control_path: Path) -> None:
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    control = json.loads(control_path.read_text(encoding="utf-8"))
    support = _support()
    scratch = support._Scratch(
        control["database"],
        control["deployment_id"],
        control["mongo_port"],
        Path(control["data_dir"]),
    )

    async def run() -> None:
        engine = scratch.engine()
        await engine.start()
        route_type = type(engine._graph_routes)
        phase = control["phase"]
        barrier = Path(control["barrier"])
        if phase == "fence":
            original = route_type.fence

            async def pause_fence(self: Any, *args: Any, **kwargs: Any) -> Any:
                epoch = await original(self, *args, **kwargs)
                barrier.write_text(json.dumps({"phase": phase, "epoch": epoch}), encoding="utf-8")
                await asyncio.Event().wait()

            route_type.fence = pause_fence
        elif phase == "activated":
            source = engine._graph_route
            port = engine._graph_routes
            assert source is not None and port is not None
            await port.enter(
                source.deployment_id,
                source.generation_id,
                source.epoch,
                kind="read",
                holder_id=uuid.uuid4().hex,
                owner_nonce=uuid.uuid4().hex,
            )  # deliberately abandoned by the killed process
            original = route_type.activate

            async def pause_activated(self: Any, *args: Any, **kwargs: Any) -> Any:
                await original(self, *args, **kwargs)
                record = await engine._storage.get_record(control["record_id"])
                barrier.write_text(
                    json.dumps({"phase": phase, "record_present": record is not None}),
                    encoding="utf-8",
                )
                await asyncio.Event().wait()

            route_type.activate = pause_activated
        else:
            original = route_type.save_rebuild

            async def pause_cursor(self: Any, operation: Any, **kwargs: Any) -> Any:
                result = await original(self, operation, **kwargs)
                if operation.state == "draining" and operation.target_cursor_seq > 0:
                    barrier.write_text(
                        json.dumps({"phase": phase, "cursor": operation.target_cursor_seq}),
                        encoding="utf-8",
                    )
                    await asyncio.Event().wait()
                return result

            route_type.save_rebuild = pause_cursor
        await engine.rebuild()
        raise RuntimeError("child rebuild unexpectedly completed before termination")

    try:
        asyncio.run(run())
    except BaseException as exc:
        Path(control["failure"]).write_text(type(exc).__name__, encoding="utf-8")
        raise


def _wait_for_barrier(child: subprocess.Popen[bytes], barrier: Path, failure: Path) -> None:
    deadline = time.monotonic() + 90
    while not barrier.exists() and child.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert barrier.exists(), "child ended before durable barrier: " + (
        failure.read_text(encoding="utf-8") if failure.exists() else "no status"
    )


class _TerminatedProcessGuard:
    def __init__(self, process: subprocess.Popen[bytes], evidence_reference: str) -> None:
        self.process = process
        self.evidence_reference = evidence_reference

    async def prove_quiescence(
        self, request: GraphRebuildRecoveryRequest
    ) -> GraphRebuildQuiescenceProof:
        if self.process.poll() is None or self.process.returncode is None:
            raise RuntimeError("the exact child graph writer has not terminated")
        if request.evidence_reference != self.evidence_reference:
            raise RuntimeError("recovery request names another process exit")
        now = datetime.now(UTC)
        return GraphRebuildQuiescenceProof(
            deployment_id=request.deployment_id,
            operation_id=request.operation_id,
            operation_revision=request.expected_operation_revision,
            epoch=request.expected_epoch,
            evidence_reference=request.evidence_reference,
            proof_id=f"terminated-child-{self.process.pid}",
            issued_at=now - timedelta(seconds=1),
            expires_at=now + timedelta(minutes=2),
        )


@pytest.fixture(scope="session")
def event_loop_policy() -> asyncio.AbstractEventLoopPolicy:
    return asyncio.WindowsSelectorEventLoopPolicy()


@pytest.fixture
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from neo4j import GraphDatabase
    from pymongo import MongoClient

    support = _support()
    state, owned = support._owned_services()
    monkeypatch.setenv("MEMSPINE_TEST_NEO4J_URL", f"bolt://127.0.0.1:{owned[3]}")
    monkeypatch.setenv("MEMSPINE_TEST_NEO4J_USER", "neo4j")
    monkeypatch.setenv("MEMSPINE_TEST_NEO4J_PASSWORD", str(state["password"]))
    suffix = uuid.uuid4().hex[:12]
    target = support._Scratch(
        f"rm165_recover_{suffix}", f"rm165-recover-{suffix}", owned[2], tmp_path
    )
    try:
        yield target
    finally:
        support._owned_services(owned)
        with MongoClient(target.mongo_url, serverSelectionTimeoutMS=3000) as admin:
            for row in admin[target.database]["graph_rebuilds"].find({}, {"payload": 1}):
                payload = row.get("payload")
                if isinstance(payload, dict) and isinstance(
                    payload.get("target_generation_id"), str
                ):
                    target.generations.add(payload["target_generation_id"])
            admin.drop_database(target.database)
        with GraphDatabase.driver(
            f"bolt://127.0.0.1:{owned[3]}", auth=("neo4j", str(state["password"]))
        ) as driver:
            with driver.session(database="neo4j") as session:
                for generation in target.generations:
                    scope = hashlib.sha256(
                        f"{target.deployment_id}:graph:{generation}".encode()
                    ).hexdigest()[:24]
                    label = f"MemNode_{scope}"
                    assert re.fullmatch(r"MemNode_[0-9a-f]{24}", label)
                    session.run(f"MATCH (n:`{label}`) DETACH DELETE n").consume()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["fence", "cursor"])
async def test_killed_coordinator_requires_proof_then_fresh_public_rebuild(
    scratch: Any, tmp_path: Path, phase: str
) -> None:
    from pymongo import MongoClient

    namespace = f"rm165/{scratch.database}"
    seed = scratch.engine()
    await seed.start()
    first = await seed.write("Durable cobalt source", namespace=namespace)
    second = await seed.write("Durable cobalt neighbour", namespace=namespace)
    erased = await seed.write("Erase this private material", namespace=namespace)
    await seed.associate(first.record_id, second.record_id, namespace=namespace)
    await seed.forget(erased.record_id, namespace=namespace, hard=True)
    source = seed._graph_route
    assert source is not None and source.checkpoint_seq >= 0
    graph = seed._graph
    assert graph is not None
    before = await graph.verification_digest()
    assert (await graph.node_count()) >= 2
    await seed.stop()

    barrier = tmp_path / "barrier.json"
    failure = tmp_path / "child-failure.txt"
    control = tmp_path / "control.json"
    control.write_text(
        json.dumps(
            {
                "phase": phase,
                "database": scratch.database,
                "deployment_id": scratch.deployment_id,
                "mongo_port": scratch.mongo_port,
                "data_dir": str(scratch.data_dir),
                "barrier": str(barrier),
                "failure": str(failure),
            }
        ),
        encoding="utf-8",
    )
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    child = await asyncio.to_thread(
        subprocess.Popen,
        [sys.executable, str(Path(__file__).resolve()), "--child", str(control)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        env=os.environ.copy(),
    )
    try:
        await asyncio.to_thread(_wait_for_barrier, child, barrier, failure)
        observed = json.loads(barrier.read_text(encoding="utf-8"))
        assert observed["phase"] == phase
        if phase == "cursor":
            assert observed["cursor"] > 0
        child.kill()
        await asyncio.to_thread(child.wait, timeout=10)
        assert child.poll() is not None

        with MongoClient(scratch.mongo_url, serverSelectionTimeoutMS=3000) as admin:
            journal = list(admin[scratch.database]["graph_rebuilds"].find({}))
            assert len(journal) == 1
            row = journal[0]
            admission = admin[scratch.database]["graph_admission"].find_one(
                {"_id": scratch.deployment_id}
            )
            assert admission is not None and admission["state"] == "draining"
            assert row["state"] in {"replaying", "draining"}
            if phase == "cursor":
                assert row["payload"]["target_cursor_seq"] > 0
        unproved = scratch.engine()
        try:
            with pytest.raises(ConfigError, match="quiescence proof"):
                await unproved.start()
        finally:
            await unproved.stop()
        request = GraphRebuildRecoveryRequest(
            deployment_id=scratch.deployment_id,
            operation_id=row["_id"],
            expected_operation_revision=row["revision"],
            expected_epoch=admission["epoch"],
            evidence_reference=f"terminated-pid-{child.pid}",
            actor="owned-test-controller",
        )
        guard = _TerminatedProcessGuard(child, request.evidence_reference)
        recovered = scratch.engine()
        try:
            counts = await recovered.recover_graph_rebuild(request, quiescence_guard=guard)
            assert counts["graph"] > 0
            target = recovered._graph_route
            assert target is not None and target.generation_id != source.generation_id
            scratch.generations.add(target.generation_id)
            assert await recovered._graph.verification_digest() == before
            assert erased.record_id not in {
                record.record_id for record in await recovered.retrieve(namespace)
            }
        finally:
            await recovered.stop()

        for changed, error in (
            ({"expected_epoch": request.expected_epoch + 1}, ConfigError),
            ({"expected_operation_revision": request.expected_operation_revision + 1}, ConfigError),
            ({"actor": "different-controller"}, ConfigError),
            ({"evidence_reference": "different-terminated-process"}, RuntimeError),
        ):
            wrong_request = GraphRebuildRecoveryRequest(**(request.model_dump() | changed))
            wrong = scratch.engine()
            try:
                with pytest.raises(error):
                    await wrong.recover_graph_rebuild(wrong_request, quiescence_guard=guard)
            finally:
                await wrong.stop()
            with MongoClient(scratch.mongo_url, serverSelectionTimeoutMS=3000) as admin:
                assert admin[scratch.database]["graph_rebuilds"].count_documents({}) == 2

        retried = scratch.engine()
        try:
            retry_counts = await retried.recover_graph_rebuild(request, quiescence_guard=guard)
            assert retry_counts["graph"] == target.checkpoint_seq
            assert retried._graph_route == target
        finally:
            await retried.stop()
        with MongoClient(scratch.mongo_url, serverSelectionTimeoutMS=3000) as admin:
            assert admin[scratch.database]["graph_rebuilds"].count_documents({}) == 2
    finally:
        if child.poll() is None:
            child.kill()
            await asyncio.to_thread(child.wait, timeout=10)


@pytest.mark.asyncio
@pytest.mark.parametrize("gap", ["after_fence", "before_activate"])
async def test_live_coordinator_cannot_be_recovered_in_zero_holder_gap(
    scratch: Any, monkeypatch: pytest.MonkeyPatch, gap: str
) -> None:
    from pymongo import MongoClient

    namespace = f"rm165/{scratch.database}"
    engine = scratch.engine()
    await engine.start()
    release = asyncio.Event()
    entered = asyncio.Event()
    rebuild_task: asyncio.Task[dict[str, int]] | None = None
    try:
        await engine.write("Live source writer A", namespace=namespace)
        await engine.write("Live source writer B", namespace=namespace)
        route_type = type(engine._graph_routes)
        method = "fence" if gap == "after_fence" else "activate"
        original = getattr(route_type, method)

        async def pause(self: Any, *args: Any, **kwargs: Any) -> Any:
            if gap == "after_fence":
                result = await original(self, *args, **kwargs)
                entered.set()
                await release.wait()
                return result
            entered.set()
            await release.wait()
            return await original(self, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(route_type, method, pause)
            rebuild_task = asyncio.create_task(engine.rebuild())
            await asyncio.wait_for(entered.wait(), timeout=30)
            assert not rebuild_task.done()
            with MongoClient(scratch.mongo_url, serverSelectionTimeoutMS=3000) as admin:
                row = admin[scratch.database]["graph_rebuilds"].find_one()
                admission = admin[scratch.database]["graph_admission"].find_one(
                    {"_id": scratch.deployment_id}
                )
                assert row is not None and admission is not None
                assert admission["state"] == "draining"
            if gap == "before_activate":
                port = engine._graph_routes
                assert port is not None
                assert (
                    await port.live_holders(
                        scratch.deployment_id, engine._graph_route.generation_id
                    )
                    == 0
                )
            observer = scratch.engine()
            try:
                with pytest.raises(ConfigError, match="quiescence proof"):
                    await observer.start()
            finally:
                await observer.stop()
            request = GraphRebuildRecoveryRequest(
                deployment_id=scratch.deployment_id,
                operation_id=row["_id"],
                expected_operation_revision=row["revision"],
                expected_epoch=admission["epoch"],
                evidence_reference="live-original-coordinator",
                actor="owned-test-controller",
            )

            class LiveGuard:
                async def prove_quiescence(
                    self, _request: GraphRebuildRecoveryRequest
                ) -> GraphRebuildQuiescenceProof:
                    assert rebuild_task is not None and not rebuild_task.done()
                    raise RuntimeError("original graph coordinator is still live")

            contender = scratch.engine()
            try:
                with pytest.raises(RuntimeError, match="still live"):
                    await contender.recover_graph_rebuild(request, quiescence_guard=LiveGuard())
            finally:
                await contender.stop()
            assert not rebuild_task.done()
            release.set()
            counts = await asyncio.wait_for(rebuild_task, timeout=60)
            assert counts["graph"] > 0
            scratch.generations.add(engine._graph_route.generation_id)
    finally:
        release.set()
        if rebuild_task is not None and not rebuild_task.done():
            rebuild_task.cancel()
            await asyncio.gather(rebuild_task, return_exceptions=True)
        await engine.stop()


@pytest.mark.asyncio
async def test_killed_after_activation_reopens_target_and_releases_only_dead_source_pin(
    scratch: Any, tmp_path: Path
) -> None:
    from pymongo import MongoClient

    namespace = f"rm165/{scratch.database}"
    seed = scratch.engine()
    await seed.start()
    kept = await seed.write("Activated target survives killed coordinator", namespace=namespace)
    assert await seed._storage.get_record(kept.record_id) is not None
    source = seed._graph_route
    before = await seed._graph.verification_digest()
    assert source is not None
    await seed.stop()
    barrier = tmp_path / "activated.json"
    failure = tmp_path / "child-failure.txt"
    control = tmp_path / "control.json"
    control.write_text(
        json.dumps(
            {
                "phase": "activated",
                "record_id": kept.record_id,
                "database": scratch.database,
                "deployment_id": scratch.deployment_id,
                "mongo_port": scratch.mongo_port,
                "data_dir": str(scratch.data_dir),
                "barrier": str(barrier),
                "failure": str(failure),
            }
        ),
        encoding="utf-8",
    )
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    child = await asyncio.to_thread(
        subprocess.Popen,
        [sys.executable, str(Path(__file__).resolve()), "--child", str(control)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        env=os.environ.copy(),
    )
    try:
        await asyncio.to_thread(_wait_for_barrier, child, barrier, failure)
        assert json.loads(barrier.read_text(encoding="utf-8"))["record_present"]
        child.kill()
        await asyncio.to_thread(child.wait, timeout=10)
        assert child.poll() is not None
        with MongoClient(scratch.mongo_url, serverSelectionTimeoutMS=3000) as admin:
            row = admin[scratch.database]["graph_rebuilds"].find_one()
            admission = admin[scratch.database]["graph_admission"].find_one(
                {"_id": scratch.deployment_id}
            )
            assert row is not None and row["state"] == "active"
            assert admission is not None and admission["state"] == "open"
            assert admin[scratch.database]["records"].count_documents({}) >= 1
            events_before = admin[scratch.database]["events"].count_documents({})
        request = GraphRebuildRecoveryRequest(
            deployment_id=scratch.deployment_id,
            operation_id=row["_id"],
            expected_operation_revision=row["revision"],
            expected_epoch=admission["epoch"],
            evidence_reference=f"terminated-pid-{child.pid}",
            actor="owned-test-controller",
        )
        guard = _TerminatedProcessGuard(child, request.evidence_reference)
        unproved = scratch.engine()
        try:
            await unproved.start()
            assert unproved._graph_route.generation_id != source.generation_id
            assert await unproved._storage.get_record(kept.record_id) is not None
            with pytest.raises(ConfigError, match="live readers"):
                await unproved.forget(kept.record_id, namespace=namespace, hard=True)
            assert await unproved._storage.get_record(kept.record_id) is not None
            with MongoClient(scratch.mongo_url, serverSelectionTimeoutMS=3000) as admin:
                assert admin[scratch.database]["events"].count_documents({}) == events_before
        finally:
            await unproved.stop()
        recovered = scratch.engine()
        try:
            counts = await recovered.recover_graph_rebuild(request, quiescence_guard=guard)
            target = recovered._graph_route
            assert target is not None and target.generation_id != source.generation_id
            scratch.generations.add(target.generation_id)
            assert counts["graph"] == target.checkpoint_seq
            assert await recovered._graph.verification_digest() == before
            record = await recovered._storage.get_record(kept.record_id)
            assert record is not None and record.namespace == namespace
            assert (
                await recovered._graph_routes.live_holders(
                    scratch.deployment_id, source.generation_id
                )
                == 0
            )
        finally:
            await recovered.stop()
        with MongoClient(scratch.mongo_url, serverSelectionTimeoutMS=3000) as admin:
            assert admin[scratch.database]["graph_rebuilds"].count_documents({}) == 1
    finally:
        if child.poll() is None:
            child.kill()
            await asyncio.to_thread(child.wait, timeout=10)


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--child":
    _child(Path(sys.argv[2]))
