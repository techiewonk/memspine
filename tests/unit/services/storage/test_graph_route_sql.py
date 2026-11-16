"""Durable SQL graph-route admission and activation (RM-165)."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from memspine.exceptions import ConfigError, StorageError
from memspine.services.storage import provider_graph_route_sql
from memspine.services.storage.graph_admission import GraphAdmissionGate
from memspine.services.storage.graph_rebuild_port import (
    GraphRebuildOperation,
    GraphRebuildQuiescenceProof,
    GraphRebuildRecoveryRequest,
    initial_graph_route,
)
from memspine.services.storage.provider_graph_route_sql import SqlGraphRouteStore
from memspine.services.storage.provider_metadata import SqlProjectionBindingStore
from memspine.services.storage.provider_tables import _graph_admission, _graph_rebuilds
from memspine.services.storage.records_port import ProjectionTargetBinding
from memspine.services.storage.sql_base import SqlStorage
from memspine.services.storage.sqlite.schema import (
    metadata,
    projector_offsets,
    provider_projector_bindings,
)


def _holder_identity() -> dict[str, str]:
    return {"holder_id": uuid4().hex, "owner_nonce": uuid4().hex}


@pytest.mark.asyncio
async def test_graph_route_fence_and_atomic_activation(tmp_path: Path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'route.db'}")
    source = initial_graph_route("deployment-a", "graph:neo4j:v1", "a" * 64, "source", 7)
    target = replace(
        source,
        generation_id="target",
        checkpoint_seq=9,
        epoch=1,
        proof_kind="rebuild",
        proof_id="operation-a",
        proof_sha256="c" * 64,
    )
    async with engine.begin() as connection:
        await connection.run_sync(metadata.create_all)
        await connection.execute(
            provider_projector_bindings.insert().values(
                deployment_id=source.deployment_id,
                projector_name="graph",
                provider=source.provider,
                target_fingerprint=source.target_fingerprint,
                generation_id=source.generation_id,
                route_certificate=asdict(source),
                updated_at="2026-11-16T00:00:00Z",
            )
        )
        await connection.execute(
            projector_offsets.insert().values(
                projector_name="graph", last_seq=7, updated_at="2026-11-16T00:00:00Z"
            )
        )
        await connection.execute(
            _graph_admission.insert().values(
                deployment_id=source.deployment_id,
                generation_id=source.generation_id,
                epoch=0,
                state="open",
                operation_id=None,
                revision=1,
            )
        )
        await connection.execute(
            _graph_rebuilds.insert().values(
                operation_id="operation-a",
                deployment_id=source.deployment_id,
                schema_version=1,
                revision=1,
                state="verified",
                payload=asdict(
                    GraphRebuildOperation(
                        "operation-a",
                        source.deployment_id,
                        source,
                        target.generation_id,
                        "verified",
                        1,
                        target_cursor_seq=9,
                        captured_head_seq=7,
                        source_head_seq=9,
                        erase_checkpoint_seq=9,
                        target=target,
                        verification_report_id="report-a",
                        verification_sha256=target.proof_sha256,
                    )
                ),
            )
        )
    store = SqlGraphRouteStore(engine)
    assert await store.active_route(source.deployment_id) == source
    async with engine.begin() as connection:
        await connection.execute(
            delete(_graph_admission).where(_graph_admission.c.deployment_id == source.deployment_id)
        )
    async with engine.begin() as connection:
        with pytest.raises(StorageError, match="no durable admission"):
            await SqlStorage(SimpleNamespace(engine=engine))._graph_source_guard_on(connection)
        await connection.execute(
            _graph_admission.insert().values(
                deployment_id=source.deployment_id,
                generation_id=source.generation_id,
                epoch=0,
                state="open",
                operation_id=None,
                revision=1,
            )
        )
    async with engine.begin() as connection:
        await connection.execute(
            update(provider_projector_bindings)
            .where(provider_projector_bindings.c.projector_name == "graph")
            .values(route_certificate={**asdict(source), "proof_sha256": "f" * 64})
        )
    with pytest.raises(ConfigError, match="initial graph route proof"):
        await store.active_route(source.deployment_id)
    async with engine.begin() as connection:
        await connection.execute(
            update(provider_projector_bindings)
            .where(provider_projector_bindings.c.projector_name == "graph")
            .values(route_certificate=asdict(source))
        )
    mutation = await store.enter(
        source.deployment_id, source.generation_id, 0, kind="mutation", **_holder_identity()
    )
    await store.validate_holder(mutation)
    assert await store.fence(source.deployment_id, source.generation_id, 0, "operation-a") == 1
    assert await store.fence(source.deployment_id, source.generation_id, 0, "operation-a") == 1
    with pytest.raises(ConfigError, match="fenced"):
        await store.enter(
            source.deployment_id, source.generation_id, 0, kind="mutation", **_holder_identity()
        )
    assert await store.active_mutation_holders(source.deployment_id, "operation-a") == 1
    with pytest.raises(ConfigError, match="holders"):
        await store.activate(source, target, "operation-a")
    await store.exit(mutation)
    assert mutation.released
    with pytest.raises(RuntimeError, match="released"):
        await store.validate_holder(mutation)
    assert await store.active_mutation_holders(source.deployment_id, "operation-a") == 0
    async with engine.begin() as connection:
        await connection.execute(
            update(projector_offsets)
            .where(projector_offsets.c.projector_name == "graph")
            .values(last_seq=target.checkpoint_seq + 1)
        )
    with pytest.raises(ConfigError, match="source checkpoint at the verified cut"):
        await store.activate(source, target, "operation-a")
    assert await store.active_route(source.deployment_id) == source
    async with engine.begin() as connection:
        await connection.execute(
            update(projector_offsets)
            .where(projector_offsets.c.projector_name == "graph")
            .values(last_seq=source.checkpoint_seq)
        )
    with pytest.raises(ConfigError, match="source checkpoint at the verified cut"):
        await store.activate(source, target, "operation-a")
    async with engine.begin() as connection:
        await connection.execute(
            update(projector_offsets)
            .where(projector_offsets.c.projector_name == "graph")
            .values(last_seq=target.checkpoint_seq)
        )
    await store.activate(source, target, "operation-a")
    assert await store.active_route(source.deployment_id) == target
    activated = await store.get_rebuild("operation-a")
    assert activated is not None and activated.state == "active" and activated.revision == 2
    await store.activate(source, target, "operation-a")  # unknown-commit retry is idempotent
    async with engine.begin() as connection:
        await connection.execute(
            delete(_graph_rebuilds).where(_graph_rebuilds.c.operation_id == "operation-a")
        )
    with pytest.raises(ConfigError, match="no durable verification journal"):
        await store.active_route(source.deployment_id)
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("winner", ["enter", "fence"])
async def test_sqlite_admission_fence_has_real_two_connection_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, winner: str
) -> None:
    """A SELECT cannot slip past a writer on another SQLite connection."""
    url = f"sqlite+aiosqlite:///{tmp_path / f'{winner}.db'}"
    first_engine = create_async_engine(url)
    second_engine = create_async_engine(url)
    async with first_engine.begin() as connection:
        await connection.run_sync(metadata.create_all)
    await SqlProjectionBindingStore(first_engine).ensure(
        ProjectionTargetBinding("deployment-race", "graph", "graph:neo4j:v1", "a" * 64)
    )
    first = SqlGraphRouteStore(first_engine)
    second = SqlGraphRouteStore(second_engine)
    acquired = asyncio.Event()
    release = asyncio.Event()
    original = provider_graph_route_sql._reserve_sqlite_writer

    async def pause_after_reservation(connection: AsyncConnection) -> None:
        await original(connection)
        task = asyncio.current_task()
        if task is not None and task.get_name() == f"{winner}-first":
            acquired.set()
            await release.wait()

    monkeypatch.setattr(provider_graph_route_sql, "_reserve_sqlite_writer", pause_after_reservation)
    if winner == "enter":
        leading = asyncio.create_task(
            first.enter("deployment-race", "active", 0, kind="mutation", **_holder_identity()),
            name="enter-first",
        )
        await asyncio.wait_for(acquired.wait(), 3)
        trailing = asyncio.create_task(
            second.fence("deployment-race", "active", 0, "operation-race")
        )
        await asyncio.sleep(0.05)
        assert not trailing.done()
        release.set()
        holder = await asyncio.wait_for(leading, 3)
        assert await asyncio.wait_for(trailing, 3) == 1
        assert await second.active_mutation_holders("deployment-race", "operation-race") == 1
        await first.exit(holder)
    else:
        leading = asyncio.create_task(
            first.fence("deployment-race", "active", 0, "operation-race"),
            name="fence-first",
        )
        await asyncio.wait_for(acquired.wait(), 3)
        trailing = asyncio.create_task(
            second.enter("deployment-race", "active", 0, kind="mutation", **_holder_identity())
        )
        await asyncio.sleep(0.05)
        assert not trailing.done()
        release.set()
        assert await asyncio.wait_for(leading, 3) == 1
        with pytest.raises(ConfigError, match="fenced"):
            await asyncio.wait_for(trailing, 3)
        assert await first.active_mutation_holders("deployment-race", "operation-race") == 0
    await first_engine.dispose()
    await second_engine.dispose()


@pytest.mark.asyncio
async def test_failed_rebuild_reopens_only_unchanged_source(tmp_path: Path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'abort.db'}")
    source = initial_graph_route("deployment-b", "graph:neo4j:v1", "a" * 64, "source", 3)
    async with engine.begin() as connection:
        await connection.run_sync(metadata.create_all)
        await connection.execute(
            provider_projector_bindings.insert().values(
                deployment_id=source.deployment_id,
                projector_name="graph",
                provider=source.provider,
                target_fingerprint=source.target_fingerprint,
                generation_id=source.generation_id,
                route_certificate=asdict(source),
                updated_at="2026-11-16T00:00:00Z",
            )
        )
        await connection.execute(
            projector_offsets.insert().values(
                projector_name="graph", last_seq=3, updated_at="2026-11-16T00:00:00Z"
            )
        )
        await connection.execute(
            _graph_admission.insert().values(
                deployment_id=source.deployment_id,
                generation_id=source.generation_id,
                epoch=0,
                state="open",
                operation_id=None,
                revision=1,
            )
        )
        await connection.execute(
            _graph_rebuilds.insert().values(
                operation_id="failed-a",
                deployment_id=source.deployment_id,
                schema_version=1,
                revision=1,
                state="failed",
                payload={"error_code": "target-replay-failed"},
            )
        )
    store = SqlGraphRouteStore(engine)
    mutation = await store.enter(
        source.deployment_id, source.generation_id, 0, kind="mutation", **_holder_identity()
    )
    assert await store.fence(source.deployment_id, source.generation_id, 0, "failed-a") == 1
    with pytest.raises(ConfigError, match="holders"):
        await store.abort(source, "failed-a")
    await store.exit(mutation)
    reopened = await store.abort(source, "failed-a")
    assert reopened == replace(source, epoch=1)
    assert await store.abort(source, "failed-a") == reopened
    assert await store.active_route(source.deployment_id) == reopened
    new_holder = await store.enter(
        source.deployment_id, source.generation_id, 1, kind="mutation", **_holder_identity()
    )
    await store.exit(new_holder)
    await engine.dispose()


@pytest.mark.asyncio
async def test_graph_rebuild_journal_is_current_and_cas_versioned(tmp_path: Path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'journal.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(metadata.create_all)
    await SqlProjectionBindingStore(engine).ensure(
        ProjectionTargetBinding("deployment-j", "graph", "graph:neo4j:v1", "a" * 64)
    )
    store = SqlGraphRouteStore(engine)
    source = await store.active_route("deployment-j")
    assert source is not None
    preparing = GraphRebuildOperation(
        "operation-j", "deployment-j", source, "target-j", "preparing", 1
    )
    assert await store.get_rebuild("operation-j") is None
    with pytest.raises(ConfigError, match="preparing revision one"):
        await store.save_rebuild(replace(preparing, state="failed"), expected_revision=None)
    await store.save_rebuild(preparing, expected_revision=None)
    await store.save_rebuild(preparing, expected_revision=None)
    assert await store.get_rebuild("operation-j") == preparing
    replaying = replace(preparing, state="replaying", revision=2, target_cursor_seq=3)
    await store.save_rebuild(replaying, expected_revision=1)
    await store.save_rebuild(replaying, expected_revision=1)
    assert await store.get_rebuild("operation-j") == replaying
    with pytest.raises(ConfigError, match="CAS"):
        await store.save_rebuild(
            replace(replaying, revision=3, target_cursor_seq=2), expected_revision=2
        )
    draining = replace(replaying, state="draining", revision=3, erase_checkpoint_seq=3)
    await store.save_rebuild(draining, expected_revision=2)
    with pytest.raises(ConfigError, match="CAS"):
        await store.save_rebuild(
            replace(draining, revision=4, erase_checkpoint_seq=4), expected_revision=3
        )
    assert [item.operation_id for item in await store.list_rebuilds("deployment-j")] == [
        "operation-j"
    ]
    await engine.dispose()


@pytest.mark.asyncio
async def test_child_read_forks_live_parent_and_outlives_cutover(tmp_path: Path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'read-fork.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(metadata.create_all)
    await SqlProjectionBindingStore(engine).ensure(
        ProjectionTargetBinding("deployment-read", "graph", "graph:neo4j:v1", "a" * 64)
    )
    store = SqlGraphRouteStore(engine)
    source = await store.active_route("deployment-read")
    assert source is not None
    gate = GraphAdmissionGate(store, source)
    child_entered = asyncio.Event()
    child_release = asyncio.Event()

    async def child_read() -> None:
        async with gate.hold("read"):
            child_entered.set()
            await child_release.wait()

    async with gate.hold("read"):
        await store.fence("deployment-read", "active", 0, "read-cutover")
        child = asyncio.create_task(child_read())
        await asyncio.wait_for(child_entered.wait(), 3)
        assert await store.live_holders("deployment-read", "active") == 2
    assert await store.live_holders("deployment-read", "active") == 1
    child_release.set()
    await child
    assert await store.live_holders("deployment-read", "active") == 0

    late = asyncio.Event()

    async def detached_read() -> None:
        await late.wait()
        async with gate.hold("read"):
            pytest.fail("released inherited parent must not be reused")

    async with gate.hold("read"):
        # A current source read can still enter during DRAINING.
        detached = asyncio.create_task(detached_read())
    late.set()
    with pytest.raises(RuntimeError, match="released"):
        await detached
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["backend", "cancel"])
async def test_coordinator_validation_failure_releases_owned_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'coordinator.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(metadata.create_all)
    await SqlProjectionBindingStore(engine).ensure(
        ProjectionTargetBinding("deployment-coordinator", "graph", "graph:neo4j:v1", "a" * 64)
    )
    store = SqlGraphRouteStore(engine)
    source = await store.active_route("deployment-coordinator")
    assert source is not None
    operation = GraphRebuildOperation(
        "operation-coordinator", source.deployment_id, source, "target", "preparing", 1
    )
    await store.save_rebuild(operation, expected_revision=None)
    operation = replace(operation, state="replaying", revision=2)
    await store.save_rebuild(operation, expected_revision=1)
    operation = replace(operation, state="draining", revision=3)
    await store.save_rebuild(operation, expected_revision=2)
    epoch = await store.fence(
        source.deployment_id, source.generation_id, source.epoch, operation.operation_id
    )
    token = await store.enter_coordinator(
        source.deployment_id,
        operation.operation_id,
        epoch,
        holder_id="coordinator-holder",
        owner_nonce="coordinator-owner",
    )
    assert await store.live_holders(source.deployment_id, source.generation_id) == 1

    async def fail_validation(_token: object) -> None:
        if failure == "cancel":
            raise asyncio.CancelledError
        raise OSError("validation unavailable")

    monkeypatch.setattr(store, "validate_holder", fail_validation)
    with pytest.raises(asyncio.CancelledError if failure == "cancel" else OSError):
        async with GraphAdmissionGate(store, source).coordinator(token, operation):
            pytest.fail("validation failure must prevent coordinator use")
    assert await store.live_holders(source.deployment_id, source.generation_id) == 0
    assert token.released
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("fenced", [False, True])
async def test_explicit_graph_recovery_invalidates_stale_holder_and_is_idempotent(
    tmp_path: Path, fenced: bool
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'recover.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(metadata.create_all)
    await SqlProjectionBindingStore(engine).ensure(
        ProjectionTargetBinding("deployment-recover", "graph", "graph:neo4j:v1", "a" * 64)
    )
    store = SqlGraphRouteStore(engine)
    source = await store.active_route("deployment-recover")
    assert source is not None
    operation = GraphRebuildOperation(
        "operation-recover", source.deployment_id, source, "target-recover", "preparing", 1
    )
    await store.save_rebuild(operation, expected_revision=None)
    stale = await store.enter(
        source.deployment_id,
        source.generation_id,
        source.epoch,
        kind="mutation",
        **_holder_identity(),
    )
    epoch = source.epoch
    if fenced:
        epoch = await store.fence(
            source.deployment_id, source.generation_id, epoch, operation.operation_id
        )
    now = datetime.now(UTC)
    request = GraphRebuildRecoveryRequest(
        deployment_id=source.deployment_id,
        operation_id=operation.operation_id,
        expected_operation_revision=operation.revision,
        expected_epoch=epoch,
        evidence_reference="owned-process-terminated",
        actor="test-controller",
    )
    proof = GraphRebuildQuiescenceProof(
        deployment_id=source.deployment_id,
        operation_id=operation.operation_id,
        operation_revision=operation.revision,
        epoch=epoch,
        evidence_reference=request.evidence_reference,
        proof_id="proof-recover",
        issued_at=now - timedelta(seconds=1),
        expires_at=now + timedelta(minutes=1),
    )
    with pytest.raises(ValueError, match="stale or misbound"):
        await store.recover_abandoned(
            request, proof.model_copy(update={"evidence_reference": "wrong-process"})
        )
    with pytest.raises(ValueError, match="stale or misbound"):
        await store.recover_abandoned(
            request, proof.model_copy(update={"expires_at": now - timedelta(seconds=1)})
        )
    assert await store.active_route(source.deployment_id) == source
    receipt = await store.recover_abandoned(request, proof)
    assert receipt.reopened_epoch == source.epoch + 1
    assert await store.recover_abandoned(request, proof) == receipt
    wrong_epoch_request = request.model_copy(update={"expected_epoch": epoch + 1})
    wrong_epoch_proof = proof.model_copy(update={"epoch": epoch + 1})
    with pytest.raises(ConfigError, match="changed"):
        await store.recover_abandoned(wrong_epoch_request, wrong_epoch_proof)
    wrong_revision_request = request.model_copy(
        update={"expected_operation_revision": operation.revision + 1}
    )
    wrong_revision_proof = proof.model_copy(update={"operation_revision": operation.revision + 1})
    with pytest.raises(ConfigError, match="changed"):
        await store.recover_abandoned(wrong_revision_request, wrong_revision_proof)
    with pytest.raises(ConfigError, match="changed"):
        await store.recover_abandoned(
            request.model_copy(update={"actor": "other-controller"}), proof
        )
    assert await store.active_route(source.deployment_id) == replace(source, epoch=source.epoch + 1)
    assert (await store.get_rebuild(operation.operation_id)).state == "failed"
    with pytest.raises(ConfigError, match="no longer exists"):
        await store.validate_holder(stale)
    await engine.dispose()
