"""Mongo graph route: durable admission and atomic activation on an owned replica set."""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from memspine.exceptions import ConfigError, StorageError
from memspine.services.storage.graph_admission import GraphAdmissionGate
from memspine.services.storage.graph_rebuild_port import (
    GraphAdmissionToken,
    GraphRebuildOperation,
    GraphRebuildQuiescenceProof,
    GraphRebuildRecoveryRequest,
    GraphRouteCertificate,
)
from memspine.services.storage.records_port import ProjectionTargetBinding
from memspine.store.events import EventKind, EventLogMode, MemoryEvent
from memspine.store.records import MemoryRecord

MONGO_URL = os.environ.get("MEMSPINE_TEST_MONGO_URL")
pytestmark = pytest.mark.skipif(
    not MONGO_URL
    or os.environ.get("MEMSPINE_TEST_MONGO_OWNED") != "1"
    or importlib.util.find_spec("pymongo") is None,
    reason="RM-165 Mongo route needs the owned RM-136 loopback replica set",
)


def _verify_owned(expected: tuple[str, str, int] | None = None) -> tuple[str, str, int]:
    path = Path(__file__).resolve().parents[4] / "scripts" / "local_services.py"
    spec = importlib.util.spec_from_file_location("local_services", path)
    assert spec is not None and spec.loader is not None
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    state = launcher.load_state()
    if state is None:
        pytest.skip("owned RM-136 MongoDB stack is absent")
    project, owner = str(state["project"]), str(state["owner"])
    port = launcher.ports_for(state)["MONGO"]
    if expected is not None and expected != (project, owner, port):
        raise RuntimeError("owned MongoDB target changed during test")
    ids = launcher.run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--filter",
            "label=com.docker.compose.service=mongo",
            "--format",
            "{{.ID}}",
        ]
    ).stdout.split()
    if len(ids) != 1:
        raise RuntimeError("owned MongoDB container is missing or ambiguous")
    inspected = (
        launcher.run(
            [
                "docker",
                "inspect",
                "--format",
                '{{index .Config.Labels "com.docker.compose.project"}}|'
                '{{index .Config.Labels "com.docker.compose.service"}}|'
                '{{index .Config.Labels "memspine.rm136.owner"}}|'
                "{{.State.Status}}|{{json .NetworkSettings.Ports}}",
                ids[0],
            ]
        )
        .stdout.strip()
        .split("|", 4)
    )
    if len(inspected) != 5 or inspected[:4] != [project, "mongo", owner, "running"]:
        raise RuntimeError("owned MongoDB container label/status mismatch")
    if json.loads(inspected[4]).get("27017/tcp") != [
        {"HostIp": "127.0.0.1", "HostPort": str(port)}
    ]:
        raise RuntimeError("owned MongoDB is not bound to the expected loopback port")
    if f"mongodb://127.0.0.1:{port}/?directConnection=true&replicaSet=rs0" != MONGO_URL:
        raise RuntimeError("MongoDB test URL does not match the owned replica set")
    return project, owner, port


@pytest.fixture
async def database() -> AsyncIterator[str]:
    from pymongo import AsyncMongoClient

    owned = _verify_owned()
    name = f"rm165_{uuid.uuid4().hex[:12]}"
    try:
        yield name
    finally:
        _verify_owned(owned)
        admin: AsyncMongoClient[dict[str, object]] = AsyncMongoClient(MONGO_URL)
        await admin.drop_database(name)
        await admin.close()


async def _store(database: str, **kw: Any) -> tuple[Any, Any]:
    from memspine.clients.mongodb import MongoConnector, MongoSpec
    from memspine.services.storage.mongodb import MongoRecordsStore

    assert MONGO_URL is not None
    connector = MongoConnector(MongoSpec(MONGO_URL, database=database))
    await connector.open()
    store = MongoRecordsStore(connector, **kw)
    await store.start()
    return connector, store


async def _bound(store: Any, deployment: str = "dep-a") -> GraphRouteCertificate:
    await store.claim_deployment_id(deployment)
    target = ProjectionTargetBinding(deployment, "graph", "graph:neo4j:v1", "a" * 64)
    assert await store.projection_bindings().ensure(target) == "active"
    route = await store.graph_routes().active_route(deployment)
    assert route is not None
    return route


async def _enter(
    route: Any,
    deployment_id: str,
    generation_id: str,
    epoch: int,
    *,
    kind: str,
) -> GraphAdmissionToken:
    return await route.enter(
        deployment_id,
        generation_id,
        epoch,
        kind=kind,
        holder_id=uuid.uuid4().hex,
        owner_nonce=uuid.uuid4().hex,
    )


async def _fork_read(route: Any, parent: GraphAdmissionToken) -> GraphAdmissionToken:
    return await route.fork_read(parent, holder_id=uuid.uuid4().hex, owner_nonce=uuid.uuid4().hex)


async def _prepare_operation(
    route: Any, source: GraphRouteCertificate, operation_id: str, generation_id: str
) -> GraphRebuildOperation:
    created = GraphRebuildOperation(
        operation_id, source.deployment_id, source, generation_id, "preparing", 1
    )
    await route.save_rebuild(created, expected_revision=None)
    return created


async def _failed_operation(route: Any, operation_id: str) -> None:
    created = await route.get_rebuild(operation_id)
    assert created is not None
    await route.save_rebuild(
        replace(created, state="failed", revision=created.revision + 1),
        expected_revision=created.revision,
    )


async def _verified_operation(
    route: Any, source: GraphRouteCertificate, target: GraphRouteCertificate
) -> GraphRebuildOperation:
    created = await route.get_rebuild(target.proof_id)
    assert created is not None
    replaying = replace(created, state="replaying", revision=2, captured_head_seq=7)
    await route.save_rebuild(replaying, expected_revision=1)
    draining = replace(replaying, state="draining", revision=3, target_cursor_seq=7)
    await route.save_rebuild(draining, expected_revision=2)
    verified = replace(
        draining,
        state="verified",
        revision=4,
        source_head_seq=target.checkpoint_seq,
        erase_checkpoint_seq=target.checkpoint_seq,
        target=target,
        verification_report_id="report-2",
        verification_sha256=target.proof_sha256,
    )
    await route.save_rebuild(verified, expected_revision=3)
    return verified


async def test_route_bootstrap_holder_fence_and_abort(database: str) -> None:
    connector, store = await _store(database)
    try:
        source = await _bound(store)
        route = store.graph_routes()
        await _prepare_operation(route, source, "op-1", "failed-target")
        assert source.epoch == 0 and source.checkpoint_seq == 0
        token = await _enter(route, "dep-a", "active", 0, kind="mutation")
        await route.validate_holder(token)
        fenced_epoch = await route.fence("dep-a", "active", 0, "op-1")
        assert fenced_epoch == 1
        snapshot = await route.admission_state("dep-a")
        assert snapshot is not None and snapshot.state == "draining"
        assert snapshot.operation_id == "op-1" and snapshot.epoch == 1
        await route.validate_holder(token)  # admitted writer may finish during drain
        draining_read = await _enter(route, "dep-a", "active", 0, kind="read")
        with pytest.raises(ConfigError, match="fenced or stale"):
            await _enter(route, "dep-a", "active", 0, kind="mutation")
        assert await route.active_mutation_holders("dep-a", "op-1") == 1
        await route.exit(token)
        with pytest.raises(RuntimeError, match="released"):
            await route.validate_holder(token)
        with pytest.raises(RuntimeError, match="released"):
            await route.exit(token)
        await _failed_operation(route, "op-1")
        reopened = await route.abort(source, "op-1")
        await route.validate_holder(draining_read)
        await route.exit(draining_read)
        assert reopened == await route.abort(source, "op-1")
        assert reopened.epoch == 1 and reopened.generation_id == "active"
        assert await route.active_route("dep-a") == reopened
        with pytest.raises(ConfigError, match="fenced or stale"):
            await _enter(route, "dep-a", "active", 0, kind="read")
        read = await _enter(route, "dep-a", "active", 1, kind="read")
        await route.exit(read)
    finally:
        await store.stop()
        await connector.close()


async def test_verified_activation_is_atomic_and_deployment_scoped(
    database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector, store = await _store(database)
    try:
        source = await _bound(store)
        foreign = await _bound(store, "dep-b")
        route = store.graph_routes()
        async with GraphAdmissionGate(route, source).hold("mutation"):
            await store.set_offset("graph", 7)
        target = GraphRouteCertificate(
            "dep-a",
            source.provider,
            source.target_fingerprint,
            "gen-2",
            7,
            1,
            "rebuild",
            "op-2",
            "b" * 64,
        )
        await _prepare_operation(route, source, "op-2", "gen-2")
        await route.fence("dep-a", "active", 0, "op-2")
        draining_read = await _enter(route, "dep-a", "active", 0, kind="read")
        verified = await _verified_operation(route, source, target)
        assert await route.get_rebuild("op-2") == verified
        holder = await route.enter_coordinator(
            "dep-a", "op-2", 1, holder_id="coord-2", owner_nonce="coord-nonce-2"
        )
        retried_holder = await route.enter_coordinator(
            "dep-a", "op-2", 1, holder_id="coord-2", owner_nonce="coord-nonce-2"
        )
        assert retried_holder.holder_id == holder.holder_id
        with pytest.raises(ConfigError, match="another operation"):
            await route.enter_coordinator(
                "dep-a",
                "op-2",
                1,
                holder_id=draining_read.holder_id,
                owner_nonce="collision-nonce",
            )
        with pytest.raises(ConfigError, match="active mutation holders"):
            await route.activate(source, target, "op-2")
        assert await route.active_route("dep-a") == source
        await route.exit(holder)
        original_transaction = store._transaction

        async def committed_but_response_lost(body: Any) -> Any:
            result = await original_transaction(body)
            raise RuntimeError("activation response lost after commit")

        with monkeypatch.context() as patch:
            patch.setattr(store, "_transaction", committed_but_response_lost)
            with pytest.raises(RuntimeError, match="response lost after commit"):
                await route.activate(source, target, "op-2")
        assert await route.active_route("dep-a") == target
        active = replace(verified, state="active", revision=5)
        assert await route.get_rebuild("op-2") == active
        await route.activate(source, target, "op-2")
        await route.validate_holder(draining_read)
        child_read = await _fork_read(route, draining_read)
        await route.exit(draining_read)
        assert await route.live_holders("dep-a", "active") == 1
        await route.validate_holder(child_read)
        await route.exit(child_read)
        assert await route.active_route("dep-b") == foreign
        assert await store.get_offset("graph") == 7
        other_connector, other_store = await _store(database)
        try:
            assert await other_store.graph_routes().get_rebuild("op-2") == active
            assert await other_store.graph_routes().active_route("dep-a") == target
        finally:
            await other_store.stop()
            await other_connector.close()
        async with GraphAdmissionGate(route, target).hold("mutation"):
            await store.set_offset("graph", 9)
        await route.activate(source, target, "op-2")  # unknown-commit retry cannot rewind
        assert await store.get_offset("graph") == 9
        await route.save_rebuild(active, expected_revision=4)
        await route.activate(source, target, "op-2")
        cleaned = replace(active, state="cleaned", revision=6)
        await route.save_rebuild(cleaned, expected_revision=5)
        await route.save_rebuild(cleaned, expected_revision=5)
        await route.activate(source, target, "op-2")
        assert await route.get_rebuild("op-2") == cleaned
        with pytest.raises(ConfigError, match="fenced or stale"):
            await _enter(route, "dep-a", "active", 0, kind="read")
        new_read = await _enter(route, "dep-a", "gen-2", 1, kind="read")
        await route.exit(new_read)
    finally:
        await store.stop()
        await connector.close()


async def test_invalid_rebuild_proof_cannot_change_authoritative_route(database: str) -> None:
    connector, store = await _store(database)
    try:
        source = await _bound(store)
        route = store.graph_routes()
        async with GraphAdmissionGate(route, source).hold("mutation"):
            await store.set_offset("graph", 7)
        target = GraphRouteCertificate(
            "dep-a",
            source.provider,
            source.target_fingerprint,
            "gen-proof",
            7,
            1,
            "rebuild",
            "op-proof",
            "c" * 64,
        )
        await _prepare_operation(route, source, "op-proof", "gen-proof")
        await route.fence("dep-a", source.generation_id, source.epoch, "op-proof")
        await _verified_operation(route, source, target)
        collection = store._c("graph_rebuilds")
        valid = await collection.find_one({"_id": "op-proof"})
        assert valid is not None
        binding = await store._c("projector_bindings").find_one(route._key("dep-a"))
        admission = await route.admission_state("dep-a")
        assert admission is not None and admission.state == "draining"

        for field, bad_value in (
            ("target_cursor_seq", 0),
            ("erase_checkpoint_seq", 0),
            ("target.provider", "graph:other:v1"),
            ("target.epoch", 2),
        ):
            payload = copy.deepcopy(valid["payload"])
            if "." in field:
                outer, inner = field.split(".")
                payload[outer][inner] = bad_value
            else:
                payload[field] = bad_value
            await collection.update_one({"_id": "op-proof"}, {"$set": {"payload": payload}})
            damaged = await collection.find_one({"_id": "op-proof"})
            with pytest.raises(ConfigError):
                await route.activate(source, target, "op-proof")
            assert await collection.find_one({"_id": "op-proof"}) == damaged
            assert await route.active_route("dep-a") == source
            assert await store.get_offset("graph") == 7
            assert await route.admission_state("dep-a") == admission
            assert await store._c("projector_bindings").find_one(route._key("dep-a")) == binding
        await collection.update_one({"_id": "op-proof"}, {"$set": {"payload": valid["payload"]}})
        for bad_target in (
            replace(target, provider="graph:other:v1"),
            replace(target, target_fingerprint="d" * 64),
            replace(target, epoch=2),
        ):
            with pytest.raises(ConfigError):
                await route.activate(source, bad_target, "op-proof")
            assert await route.active_route("dep-a") == source
            assert await store.get_offset("graph") == 7
            assert await route.admission_state("dep-a") == admission
        assert await route.get_rebuild("op-proof") is not None
    finally:
        await store.stop()
        await connector.close()


async def test_concurrent_journal_create_reserves_one_pending_operation(database: str) -> None:
    connector, store = await _store(database)
    other_connector = None
    other_store = None
    try:
        source = await _bound(store)
        other_connector, other_store = await _store(database)
        first = GraphRebuildOperation("op-first", "dep-a", source, "gen-first", "preparing", 1)
        second = GraphRebuildOperation("op-second", "dep-a", source, "gen-second", "preparing", 1)
        outcomes = await asyncio.gather(
            store.graph_routes().save_rebuild(first, expected_revision=None),
            other_store.graph_routes().save_rebuild(second, expected_revision=None),
            return_exceptions=True,
        )
        assert sum(outcome is None for outcome in outcomes) == 1
        assert sum(isinstance(outcome, ConfigError) for outcome in outcomes) == 1
        pending = await store.graph_routes().list_rebuilds("dep-a")
        assert len(pending) == 1 and pending[0] in {first, second}
        assert await store.graph_routes().active_route("dep-a") == source
    finally:
        if other_store is not None:
            await other_store.stop()
        if other_connector is not None:
            await other_connector.close()
        await store.stop()
        await connector.close()


async def test_recovery_proof_reopens_exact_abandoned_operation_atomically(
    database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector, store = await _store(database)
    try:
        source = await _bound(store)
        foreign = await _bound(store, "dep-b")
        route = store.graph_routes()
        await _prepare_operation(route, source, "op-recover", "gen-private")
        abandoned = await _enter(route, "dep-a", source.generation_id, 0, kind="mutation")
        foreign_read = await _enter(route, "dep-b", foreign.generation_id, 0, kind="read")
        assert await route.fence("dep-a", source.generation_id, 0, "op-recover") == 1
        request = GraphRebuildRecoveryRequest(
            deployment_id="dep-a",
            operation_id="op-recover",
            expected_operation_revision=1,
            expected_epoch=1,
            evidence_reference="application-quiesced-workers",
            actor="rm165-test",
        )
        now = datetime.now(UTC)
        proof = GraphRebuildQuiescenceProof(
            deployment_id="dep-a",
            operation_id="op-recover",
            operation_revision=1,
            epoch=1,
            evidence_reference=request.evidence_reference,
            proof_id="proof-owned-recovery",
            issued_at=now - timedelta(seconds=1),
            expires_at=now + timedelta(minutes=5),
        )
        with pytest.raises(ValueError, match="stale or misbound"):
            await route.recover_abandoned(
                request, proof.model_copy(update={"evidence_reference": "other-evidence"})
            )
        with pytest.raises(ValueError, match="stale or misbound"):
            await route.recover_abandoned(
                request, proof.model_copy(update={"expires_at": now - timedelta(seconds=1)})
            )
        assert await route.active_route("dep-a") == source
        assert await route.live_holders("dep-a", source.generation_id) == 1
        original_transaction = store._transaction

        async def committed_but_response_lost(body: Any) -> Any:
            await original_transaction(body)
            raise RuntimeError("recovery response lost after commit")

        with monkeypatch.context() as patch:
            patch.setattr(store, "_transaction", committed_but_response_lost)
            with pytest.raises(RuntimeError, match="response lost after commit"):
                await route.recover_abandoned(request, proof)
        receipt = await route.recover_abandoned(request, proof)
        assert receipt.reopened_epoch == 1 and receipt.previous_epoch == 1
        with pytest.raises(ConfigError, match="changed"):
            await route.recover_abandoned(
                request.model_copy(update={"actor": "other-controller"}), proof
            )
        assert receipt.proof_id == proof.proof_id and not receipt.target_already_active
        reopened = await route.active_route("dep-a")
        assert reopened == replace(source, epoch=1)
        journal = await route.get_rebuild("op-recover")
        assert journal is not None and journal.state == "failed"
        assert journal.revision == 2 and journal.recovery_proof_id == proof.proof_id
        assert journal.recovery_evidence_reference == request.evidence_reference
        assert await route.live_holders("dep-a", source.generation_id) == 0
        with pytest.raises(ConfigError, match="no longer exists"):
            await route.validate_holder(abandoned)
        await route.validate_holder(foreign_read)
        assert await route.active_route("dep-b") == foreign
        await route.exit(foreign_read)
        with pytest.raises(ConfigError, match="request fresh proof"):
            stale = request.model_copy(update={"expected_operation_revision": 2})
            await route.recover_abandoned(stale, proof.model_copy(update={"operation_revision": 2}))
        with pytest.raises(ConfigError, match="request fresh proof"):
            wrong_epoch = request.model_copy(update={"expected_epoch": 0})
            await route.recover_abandoned(wrong_epoch, proof.model_copy(update={"epoch": 0}))
        child = GraphRebuildOperation(
            "op-continuation",
            "dep-a",
            reopened,
            "gen-next",
            "preparing",
            1,
            recovery_parent_operation_id="op-recover",
        )
        with pytest.raises(ConfigError, match="parent is not terminal"):
            await route.save_rebuild(child, expected_revision=None)
        await route.save_rebuild(
            replace(journal, state="target_cleaned", revision=3), expected_revision=2
        )
        with pytest.raises(ConfigError, match="parent is absent"):
            await route.save_rebuild(
                replace(child, operation_id="op-missing", recovery_parent_operation_id="missing"),
                expected_revision=None,
            )
        with pytest.raises(ConfigError, match="source is not the selected open route"):
            await route.save_rebuild(
                replace(child, operation_id="op-wrong-source", source=source),
                expected_revision=None,
            )
        await route.save_rebuild(child, expected_revision=None)
        assert await route.get_rebuild("op-continuation") == child
    finally:
        await store.stop()
        await connector.close()


async def test_recovery_proof_on_active_target_only_retires_source_holders(database: str) -> None:
    connector, store = await _store(database)
    try:
        source = await _bound(store)
        route = store.graph_routes()
        async with GraphAdmissionGate(route, source).hold("mutation"):
            await store.set_offset("graph", 7)
        target = GraphRouteCertificate(
            "dep-a",
            source.provider,
            source.target_fingerprint,
            "gen-active",
            7,
            1,
            "rebuild",
            "op-active",
            "a" * 64,
        )
        await _prepare_operation(route, source, "op-active", "gen-active")
        await route.fence("dep-a", source.generation_id, source.epoch, "op-active")
        old_read = await _enter(route, "dep-a", source.generation_id, 0, kind="read")
        await _verified_operation(route, source, target)
        await route.activate(source, target, "op-active")
        new_read = await _enter(route, "dep-a", target.generation_id, 1, kind="read")
        request = GraphRebuildRecoveryRequest(
            deployment_id="dep-a",
            operation_id="op-active",
            expected_operation_revision=5,
            expected_epoch=1,
            evidence_reference="application-quiesced-old-source",
            actor="rm165-test",
        )
        now = datetime.now(UTC)
        proof = GraphRebuildQuiescenceProof(
            deployment_id="dep-a",
            operation_id="op-active",
            operation_revision=5,
            epoch=1,
            evidence_reference=request.evidence_reference,
            proof_id="proof-active-owned",
            issued_at=now - timedelta(seconds=1),
            expires_at=now + timedelta(minutes=5),
        )
        receipt = await route.recover_abandoned(request, proof)
        assert receipt.target_already_active and receipt.operation_revision == 6
        assert await route.recover_abandoned(request, proof) == receipt
        with pytest.raises(ConfigError, match="request fresh proof"):
            wrong_revision = request.model_copy(update={"expected_operation_revision": 4})
            await route.recover_abandoned(
                wrong_revision, proof.model_copy(update={"operation_revision": 4})
            )
        assert await route.active_route("dep-a") == target
        assert await store.get_offset("graph") == 7
        assert await route.live_holders("dep-a", source.generation_id) == 0
        with pytest.raises(ConfigError, match="no longer exists"):
            await route.validate_holder(old_read)
        await route.validate_holder(new_read)
        await route.exit(new_read)
        journal = await route.get_rebuild("op-active")
        assert journal is not None and journal.state == "active"
        assert journal.recovery_proof_id == proof.proof_id and journal.revision == 6
    finally:
        await store.stop()
        await connector.close()


async def test_fork_read_serializes_with_parent_release(database: str) -> None:
    connector, store = await _store(database)
    try:
        source = await _bound(store)
        route = store.graph_routes()
        parent = await _enter(route, "dep-a", source.generation_id, source.epoch, kind="read")
        child = await _fork_read(route, parent)
        assert child.kind == "read" and child.holder_id != parent.holder_id
        assert await route.live_holders("dep-a", source.generation_id) == 2
        await route.exit(parent)
        assert await route.live_holders("dep-a", source.generation_id) == 1
        await route.validate_holder(child)
        await route.exit(child)
        next_parent = await _enter(route, "dep-a", source.generation_id, source.epoch, kind="read")
        stale_copy = copy.copy(next_parent)
        await route.exit(next_parent)
        with pytest.raises(ConfigError, match="already drained"):
            await _fork_read(route, stale_copy)
        with pytest.raises(RuntimeError, match="released"):
            await _fork_read(route, next_parent)
        assert await route.live_holders("dep-a", source.generation_id) == 0
    finally:
        await store.stop()
        await connector.close()


@pytest.mark.parametrize("acquisition", ["enter", "fork_read"])
@pytest.mark.parametrize("failure", ["cancelled", "response_lost"])
async def test_committed_acquisition_is_discarded_after_lost_result(
    database: str,
    monkeypatch: pytest.MonkeyPatch,
    acquisition: str,
    failure: str,
) -> None:
    connector, store = await _store(database)
    try:
        source = await _bound(store)
        route = store.graph_routes()
        gate = GraphAdmissionGate(route, source)
        original_transaction = store._transaction
        committed = False
        expected_count = 1 if acquisition == "enter" else 2

        async def commit_then_lose_result(body: Any) -> Any:
            nonlocal committed
            result = await original_transaction(body)
            committed = True
            assert await route.live_holders("dep-a", source.generation_id) == expected_count
            if failure == "cancelled":
                raise asyncio.CancelledError
            raise RuntimeError("acquisition response lost after commit")

        async def attempt() -> None:
            async with gate.hold("read"):
                pytest.fail("lost acquisition must not enter user work")

        if acquisition == "fork_read":
            async with gate.hold("read") as parent:
                with monkeypatch.context() as patch:
                    patch.setattr(store, "_transaction", commit_then_lose_result)
                    child = asyncio.create_task(attempt())
                    if failure == "cancelled":
                        with pytest.raises(asyncio.CancelledError):
                            await child
                    else:
                        with pytest.raises(RuntimeError, match="response lost after commit"):
                            await child
                assert committed
                await route.validate_holder(parent)
                assert await route.live_holders("dep-a", source.generation_id) == 1
        else:
            with monkeypatch.context() as patch:
                patch.setattr(store, "_transaction", commit_then_lose_result)
                if failure == "cancelled":
                    with pytest.raises(asyncio.CancelledError):
                        await attempt()
                else:
                    with pytest.raises(RuntimeError, match="response lost after commit"):
                        await attempt()
            assert committed
        assert await route.live_holders("dep-a", source.generation_id) == 0
    finally:
        await store.stop()
        await connector.close()


async def test_discard_acquisition_requires_exact_owned_identity(database: str) -> None:
    connector, store = await _store(database)
    try:
        source = await _bound(store)
        route = store.graph_routes()
        holder = await _enter(route, "dep-a", source.generation_id, source.epoch, kind="read")
        foreign = replace(holder, owner_nonce=uuid.uuid4().hex)
        await route.discard_acquisition(foreign)
        await route.validate_holder(holder)
        with pytest.raises(ConfigError, match="no longer exists"):
            await route.validate_holder(foreign)
        with pytest.raises(ConfigError, match="missing or already released"):
            await route.exit(foreign)
        await route.discard_acquisition(replace(holder, generation_id="other"))
        await route.validate_holder(holder)
        await route.discard_acquisition(holder)
        await route.discard_acquisition(holder)
        assert await route.live_holders("dep-a", source.generation_id) == 0
    finally:
        await store.stop()
        await connector.close()


async def test_direct_record_mutations_refuse_draining_graph_route(database: str) -> None:
    connector, store = await _store(database)
    try:
        source = await _bound(store)
        route = store.graph_routes()
        existing = MemoryRecord(
            record_id="record-before-drain",
            namespace="ns/a",
            memory_type="episodic",
            content="before",
        )
        await store.upsert_record(existing)
        await _prepare_operation(route, source, "op-direct-drain", "target-direct-drain")
        await route.fence("dep-a", source.generation_id, source.epoch, "op-direct-drain")
        before = await route.admission_state("dep-a")
        assert before is not None and before.state == "draining"

        new_record = MemoryRecord(
            record_id="record-after-drain",
            namespace="ns/a",
            memory_type="episodic",
            content="after",
        )
        with pytest.raises(ConfigError, match="blocked while the route drains"):
            await store.upsert_record(new_record)
        with pytest.raises(ConfigError, match="blocked while the route drains"):
            await store.delete_record(existing.record_id)
        with pytest.raises(ConfigError, match="blocked while the route drains"):
            await store.delete_all_records()
        assert await store.get_record(existing.record_id) == existing
        assert await store.get_record(new_record.record_id) is None
        assert await route.admission_state("dep-a") == before
    finally:
        await store.stop()
        await connector.close()


async def test_fork_read_and_parent_exit_native_transaction_contention(
    database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector, store = await _store(database)
    try:
        source = await _bound(store)
        route = store.graph_routes()
        original_c = store._c
        collection = original_c("graph_holders")

        class HoldersProxy:
            def __init__(self, pause_at: str) -> None:
                self.pause_at = pause_at
                self.at_barrier = asyncio.Event()
                self.release = asyncio.Event()
                self.exit_started = asyncio.Event()

            def __getattr__(self, name: str) -> Any:
                return getattr(collection, name)

            async def update_one(self, *args: Any, **kwargs: Any) -> Any:
                if self.pause_at == "before_fork_write" and "fork_revision" in str(args[1]):
                    self.at_barrier.set()
                    await self.release.wait()
                return await collection.update_one(*args, **kwargs)

            async def insert_one(self, doc: Any, **kwargs: Any) -> Any:
                if self.pause_at == "after_fork_write" and doc.get("kind") == "read":
                    self.at_barrier.set()
                    await self.release.wait()
                return await collection.insert_one(doc, **kwargs)

            async def delete_one(self, *args: Any, **kwargs: Any) -> Any:
                self.exit_started.set()
                return await collection.delete_one(*args, **kwargs)

        # Fork wins the parent document write. The exit must wait for the child
        # insert to commit, then can release only the parent pin.
        parent = await _enter(route, "dep-a", source.generation_id, source.epoch, kind="read")
        fork_first = HoldersProxy("after_fork_write")
        monkeypatch.setattr(
            store, "_c", lambda name: fork_first if name == "graph_holders" else original_c(name)
        )
        fork_task = asyncio.create_task(_fork_read(route, parent))
        await asyncio.wait_for(fork_first.at_barrier.wait(), timeout=10)
        exit_task = asyncio.create_task(route.exit(parent))
        await asyncio.wait_for(fork_first.exit_started.wait(), timeout=10)
        assert not exit_task.done()
        fork_first.release.set()
        child = await asyncio.wait_for(fork_task, timeout=10)
        await asyncio.wait_for(exit_task, timeout=10)
        assert await route.live_holders("dep-a", source.generation_id) == 1
        await route.validate_holder(child)
        await route.exit(child)

        # Exit wins the durable delete while the fork is paused before its
        # parent guard write. The resumed native transaction must reject it.
        monkeypatch.setattr(store, "_c", original_c)
        parent = await _enter(route, "dep-a", source.generation_id, source.epoch, kind="read")
        exit_first = HoldersProxy("before_fork_write")
        monkeypatch.setattr(
            store, "_c", lambda name: exit_first if name == "graph_holders" else original_c(name)
        )
        fork_task = asyncio.create_task(_fork_read(route, parent))
        await asyncio.wait_for(exit_first.at_barrier.wait(), timeout=10)
        await route.exit(parent)
        exit_first.release.set()
        with pytest.raises(ConfigError, match="already drained"):
            await asyncio.wait_for(fork_task, timeout=10)
        assert await route.live_holders("dep-a", source.generation_id) == 0
    finally:
        await store.stop()
        await connector.close()


async def test_journal_cas_retry_and_current_schema(database: str) -> None:
    connector, store = await _store(database)
    try:
        source = await _bound(store)
        route = store.graph_routes()
        created = GraphRebuildOperation("op-j", "dep-a", source, "gen-j", "preparing", 1)
        with pytest.raises(ConfigError, match="create conflicts"):
            await route.save_rebuild(
                replace(created, operation_id="bad-create", state="failed"),
                expected_revision=None,
            )
        await route.save_rebuild(created, expected_revision=None)
        await route.save_rebuild(created, expected_revision=None)
        assert await route.get_rebuild("op-j") == created
        progressed = replace(created, state="replaying", revision=2, target_cursor_seq=3)
        await route.save_rebuild(progressed, expected_revision=1)
        await route.save_rebuild(progressed, expected_revision=1)
        with pytest.raises(ConfigError, match="revision is stale"):
            await route.save_rebuild(replace(progressed, revision=3), expected_revision=1)
        with pytest.raises(ConfigError, match="immutable identity or cursor"):
            await route.save_rebuild(
                replace(progressed, revision=3, target_cursor_seq=2), expected_revision=2
            )
        with pytest.raises(ConfigError, match="immutable identity or cursor"):
            await route.save_rebuild(
                replace(progressed, revision=3, target_generation_id="other"),
                expected_revision=2,
            )
        assert await route.get_rebuild("op-j") == progressed
        assert await route.list_rebuilds("dep-a") == (progressed,)
        assert await route.list_rebuilds("dep-b") == ()
        draining = replace(
            progressed,
            revision=3,
            state="draining",
            captured_head_seq=5,
            source_head_seq=5,
            erase_checkpoint_seq=5,
        )
        await route.save_rebuild(draining, expected_revision=2)
        with pytest.raises(ConfigError, match="immutable evidence"):
            await route.save_rebuild(
                replace(draining, revision=4, captured_head_seq=6), expected_revision=3
            )
        failed = replace(draining, revision=4, state="failed")
        await route.save_rebuild(failed, expected_revision=3)
        target_cleaned = replace(failed, revision=5, state="target_cleaned")
        await route.save_rebuild(target_cleaned, expected_revision=4)
        await route.save_rebuild(target_cleaned, expected_revision=4)
        assert await route.list_rebuilds("dep-a") == (target_cleaned,)
        another = await _prepare_operation(route, source, "op-k", "gen-k")
        assert await route.list_rebuilds("dep-a", limit=1) == (target_cleaned,)
        assert await route.list_rebuilds("dep-a", after_operation_id="op-j", limit=1) == (another,)
        with pytest.raises(ValueError, match="page limit"):
            await route.list_rebuilds("dep-a", limit=101)
        await store._c("graph_rebuilds").update_one(
            {"_id": "op-j"}, {"$set": {"payload.schema_version": 2}}
        )
        with pytest.raises(ConfigError, match="payload is invalid"):
            await route.get_rebuild("op-j")
        with pytest.raises(ConfigError, match="payload is invalid"):
            await route.list_rebuilds("dep-a")
    finally:
        await store.stop()
        await connector.close()


async def test_source_append_fence_and_checkpoint_holder(database: str) -> None:
    connector, store = await _store(database)
    try:
        source = await _bound(store)
        route = store.graph_routes()
        await _prepare_operation(route, source, "op-source", "failed-target")
        event = MemoryEvent(
            kind=EventKind.MARKER, namespace="ns/a", payload={"marker": "test", "text": "old"}
        )
        with pytest.raises(ConfigError, match="durable writer holder"):
            await store.set_offset("graph", 1)
        async with GraphAdmissionGate(route, source).hold("mutation"):
            await store.set_offset("graph", 1)
            with pytest.raises(StorageError, match="cannot be reset"):
                await store.reset_offset("graph")
            await route.fence("dep-a", "active", 0, "op-source")
            written = await store.append_event(event)  # admitted writer may complete
            assert written.seq == 1
            await store.set_offset("graph", 1)
        with pytest.raises(ConfigError, match="route drains"):
            await store.append_event(
                MemoryEvent(kind=EventKind.MARKER, namespace="ns/a", payload={"marker": "later"})
            )
        with pytest.raises(ConfigError, match="route drains"):
            await store.scrub_marker_payloads(
                "test", lambda payload: payload.update(text="") or True, namespace="ns/a"
            )
        with pytest.raises(ConfigError, match="route drains"):
            await store.reset_records_projection()
        with pytest.raises(ConfigError, match="route drains"):
            await store.reset_entity_index()
        assert await store.get_offset("graph") == 1
        assert (await store.read_events())[0].payload["text"] == "old"
        await _failed_operation(route, "op-source")
        await route.abort(source, "op-source")
        assert await store.scrub_marker_payloads(
            "test", lambda payload: payload.update(text="") or True, namespace="ns/a"
        ) == [1]
    finally:
        await store.stop()
        await connector.close()


async def test_rolling_prune_is_fenced_with_source_transaction(database: str) -> None:
    connector, store = await _store(database, mode=EventLogMode.ROLLING)
    try:
        source = await _bound(store)
        route = store.graph_routes()
        await _prepare_operation(route, source, "op-prune", "failed-target")
        written = await store.append_event(
            MemoryEvent(kind=EventKind.MARKER, namespace="ns/a", payload={"marker": "old"})
        )
        async with GraphAdmissionGate(route, source).hold("mutation"):
            await store.set_offset("graph", written.seq)
        await route.fence("dep-a", "active", 0, "op-prune")
        with pytest.raises(ConfigError, match="route drains"):
            await store.prune_events(datetime.now(UTC) + timedelta(days=1))
        assert len(await store.read_events()) == 1
        await _failed_operation(route, "op-prune")
        await route.abort(source, "op-prune")
        assert await store.prune_events(datetime.now(UTC) + timedelta(days=1)) == 1
    finally:
        await store.stop()
        await connector.close()


async def test_append_transaction_serializes_with_fence(database: str) -> None:
    connector, store = await _store(database)
    try:
        source = await _bound(store)
        route = store.graph_routes()
        guard_entered, release_guard = asyncio.Event(), asyncio.Event()
        original_guard = store._graph_source_guard

        async def paused_guard(session: Any, *, require_holder: bool = False) -> None:
            await original_guard(session, require_holder=require_holder)
            guard_entered.set()
            await release_guard.wait()

        store._graph_source_guard = paused_guard
        append_task = asyncio.create_task(
            store.append_event(
                MemoryEvent(kind=EventKind.MARKER, namespace="ns/a", payload={"marker": "race"})
            )
        )
        await asyncio.wait_for(guard_entered.wait(), timeout=10)
        fence_task = asyncio.create_task(route.fence("dep-a", "active", 0, "op-barrier"))
        await asyncio.sleep(0.05)
        release_guard.set()
        written = await append_task
        assert written.seq == 1
        assert await fence_task == 1
        assert len(await store.read_events()) == 1
        with pytest.raises(ConfigError, match="route drains"):
            await store.append_event(
                MemoryEvent(kind=EventKind.MARKER, namespace="ns/a", payload={"marker": "late"})
            )
    finally:
        await store.stop()
        await connector.close()


async def test_cancelled_append_rolls_back_admission_and_event(database: str) -> None:
    connector, store = await _store(database)
    try:
        source = await _bound(store)
        route = store.graph_routes()
        before = await route.admission_state("dep-a")
        guard_entered, blocker = asyncio.Event(), asyncio.Event()
        original_guard = store._graph_source_guard

        async def paused_guard(session: Any, *, require_holder: bool = False) -> None:
            await original_guard(session, require_holder=require_holder)
            guard_entered.set()
            await blocker.wait()

        store._graph_source_guard = paused_guard
        append_task = asyncio.create_task(
            store.append_event(
                MemoryEvent(kind=EventKind.MARKER, namespace="ns/a", payload={"marker": "cancel"})
            )
        )
        await asyncio.wait_for(guard_entered.wait(), timeout=10)
        append_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await append_task
        assert await store.read_events() == []
        assert await route.admission_state("dep-a") == before
        assert await store.get_offset("graph") == 0
        assert await route.fence("dep-a", source.generation_id, source.epoch, "op-cancel") == 1
    finally:
        await store.stop()
        await connector.close()


async def test_enter_and_fence_serialize_in_native_transactions(database: str) -> None:
    connector, store = await _store(database)
    try:
        source = await _bound(store)
        route = store.graph_routes()
        await _prepare_operation(route, source, "op-race", "failed-target")

        async def enter_one() -> object | None:
            try:
                return await _enter(route, "dep-a", source.generation_id, 0, kind="mutation")
            except ConfigError as exc:
                assert "fenced or stale" in str(exc)
                return None

        results = await asyncio.gather(
            *(enter_one() for _ in range(12)),
            route.fence("dep-a", source.generation_id, 0, "op-race"),
        )
        tokens = [token for token in results[:-1] if token is not None]
        assert results[-1] == 1
        assert await route.active_mutation_holders("dep-a", "op-race") == len(tokens)
        with pytest.raises(ConfigError, match="fenced or stale"):
            await _enter(route, "dep-a", source.generation_id, 0, kind="mutation")
        for token in tokens:
            await route.exit(token)
        await _failed_operation(route, "op-race")
        assert (await route.abort(source, "op-race")).epoch == 1
    finally:
        await store.stop()
        await connector.close()


async def test_graph_switch_without_durable_manifest_is_rejected(database: str) -> None:
    connector, store = await _store(database)
    try:
        source = await _bound(store)
        switch = ProjectionTargetBinding(
            "dep-a",
            "graph",
            "graph:sql_adjacency:v1",
            "c" * 64,
            "gen-sql",
            source_provider="neo4j",
            source_target_fingerprint=source.target_fingerprint,
            source_generation_id=source.generation_id,
            verified_checkpoint_seq=0,
            verified_operation_id="switch-1",
            verification_sha256="d" * 64,
        )
        with pytest.raises(ConfigError, match="lacks a durable verified operation"):
            await store.projection_bindings().ensure(switch)
        assert await store.graph_routes().active_route("dep-a") == source
        assert await store._c("graph_rebuilds").count_documents({}) == 0
    finally:
        await store.stop()
        await connector.close()


async def test_route_certificate_rejects_unknown_schema_and_unverified_binding(
    database: str,
) -> None:
    connector, store = await _store(database)
    try:
        source = await _bound(store)
        key = {"_id": {"deployment": "dep-a", "projector": "graph"}}
        await store._c("projector_bindings").update_one(
            key, {"$set": {"route_certificate.schema_version": 2}}
        )
        with pytest.raises(ConfigError, match="certificate is invalid"):
            await store.graph_routes().active_route("dep-a")
        with pytest.raises(ConfigError, match="certificate is invalid"):
            await store.projection_bindings().ensure(
                ProjectionTargetBinding(
                    "dep-a", "graph", source.provider, source.target_fingerprint
                )
            )
    finally:
        await store.stop()
        await connector.close()


async def test_v1_schema_is_rejected_without_modifying_existing_binding(database: str) -> None:
    connector, store = await _store(database)
    try:
        await _bound(store)
        await store._c("meta").update_one(
            {"_id": "schema"}, {"$set": {"version": 1, "revision": "mongodb-records-v1"}}
        )
        await store._c("projector_bindings").update_one(
            {"_id": {"deployment": "dep-a", "projector": "graph"}},
            {"$unset": {"route_certificate": ""}},
        )
        await store._c("graph_admission").delete_one({"_id": "dep-a"})
        with pytest.raises(StorageError, match="unsupported old schema"):
            await store.start()
        assert (await store._c("meta").find_one({"_id": "schema"}))["version"] == 1
        assert (
            await store._c("projector_bindings").find_one(
                {"_id": {"deployment": "dep-a", "projector": "graph"}}
            )
        ).get("route_certificate") is None
    finally:
        await store.stop()
        await connector.close()
