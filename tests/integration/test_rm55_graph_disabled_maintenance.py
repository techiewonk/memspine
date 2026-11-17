"""Records-side admission also covers SQL deployments without a graph route."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from memspine import Engine
from memspine.exceptions import ConfigError
from memspine.memories.shared import shared_identity
from memspine.services.storage.maintenance_port import (
    MaintenanceQuiescenceProof,
    MaintenanceRecoveryRequest,
)


def _engine(path):
    return Engine(
        template="core",
        dotenv_path=None,
        storage={"records": {"provider": "sqlite", "settings": {"path": str(path)}}},
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"semantic": {"enabled": True}, "associative": {"enabled": False}},
    )


@pytest.mark.asyncio
async def test_graph_disabled_records_reset_waits_for_old_and_new_reads(tmp_path, monkeypatch):
    path = tmp_path / "graph-disabled.sqlite"
    first, second = _engine(path), _engine(path)
    await first.start()
    await first.write("A durable needle in the haystack")
    await second.start()
    assert first._graph is None and first._graph_gate is None
    assert first._graph_route is None
    assert first._maintenance_gate is not None
    assert await first._graph_routes.active_route(first._provider_owner_id) is None
    storage = first._storage
    original_list = storage.list_records
    old_entered, release_old = asyncio.Event(), asyncio.Event()

    async def held_list(*args, **kwargs):
        old_entered.set()
        await release_old.wait()
        return await original_list(*args, **kwargs)

    monkeypatch.setattr(storage, "list_records", held_list)
    records = next(p for p in first._projectors if p.name == "records")
    original_reset = records.reset
    reset_started, release_reset = asyncio.Event(), asyncio.Event()

    async def paused_reset():
        await original_reset()
        reset_started.set()
        await release_reset.wait()

    monkeypatch.setattr(records, "reset", paused_reset)
    old = asyncio.create_task(first.list_records())
    await asyncio.wait_for(old_entered.wait(), 10)
    rebuild = asyncio.create_task(first.rebuild())
    try:
        assert not reset_started.is_set()
        release_old.set()
        assert len(await asyncio.wait_for(old, 10)) == 1
        await asyncio.wait_for(reset_started.wait(), 10)
        reads = [
            asyncio.create_task(second.list_records()),
            asyncio.create_task(second.get_record((await old)[0].record_id)),
            asyncio.create_task(second.search("durable needle")),
        ]
        await asyncio.sleep(0)
        assert all(not task.done() for task in reads)
        release_reset.set()
        listed, found, searched = await asyncio.gather(*reads)
        assert len(listed) == 1 and found is not None
        assert any(record.record_id == found.record_id for record, _ in searched)
        await rebuild
    finally:
        release_old.set()
        release_reset.set()
        await asyncio.gather(old, rebuild, return_exceptions=True)
        await second.stop()
        await first.stop()


class _ProofGuard:
    async def prove_quiescence(self, request):
        now = datetime.now(UTC)
        return MaintenanceQuiescenceProof(
            deployment_id=request.deployment_id,
            operation_id=request.operation_id,
            operation_revision=request.expected_operation_revision,
            epoch=request.expected_epoch,
            evidence_reference=request.evidence_reference,
            proof_id="operator-stopped-original",
            issued_at=now - timedelta(seconds=1),
            expires_at=now + timedelta(minutes=1),
            quiescence_scope="records_deployment_all_projectors",
            records_scope="all_records",
            projector_scope="all_projectors",
            reader_scope="all_readers",
            writer_scope="all_writers",
            worker_scope="all_workers",
            descendant_scope="coordinator_and_descendants",
            holder_attestation="listed_holders_and_coordinator_stopped_cannot_resume",
            inventory=request.inventory,
        )


@pytest.mark.asyncio
async def test_graph_disabled_failed_records_reset_requires_proved_replay(tmp_path, monkeypatch):
    path = tmp_path / "graph-disabled-recovery.sqlite"
    first = _engine(path)
    await first.start()
    await first.write("A durable needle")
    records = next(p for p in first._projectors if p.name == "records")
    original_reset = records.reset

    async def fail_after_clear():
        await original_reset()
        raise RuntimeError("records reset failed")

    monkeypatch.setattr(records, "reset", fail_after_clear)
    with pytest.raises(RuntimeError, match="records reset failed"):
        await first.rebuild()
    row = await first._maintenance_gate.port.snapshot(first._provider_owner_id)
    assert row["state"] == "failed"
    await first.stop()
    with pytest.raises(ConfigError, match="recovery is required"):
        await _engine(path).start()
    request = MaintenanceRecoveryRequest(
        deployment_id=str(row["deployment_id"]),
        operation_id=str(row["owner_nonce"]),
        expected_operation_revision=int(row["revision"]),
        expected_epoch=int(row["epoch"]),
        evidence_reference="operator-verified-all-workers-stopped",
        actor="operator",
        quiescence_scope="records_deployment_all_projectors",
        inventory=await first._maintenance_gate.port.recovery_inventory(str(row["deployment_id"])),
    )
    original_cleanup = shared_identity.cleanup_invalid_assertions

    async def failed_cleanup(_engine):
        raise RuntimeError("recovery privacy cleanup failed")

    monkeypatch.setattr(shared_identity, "cleanup_invalid_assertions", failed_cleanup)
    failed_recovery = _engine(path)
    with pytest.raises(RuntimeError, match="recovery privacy cleanup failed"):
        await failed_recovery.recover_inplace_rebuild(request, quiescence_guard=_ProofGuard())
    assert not failed_recovery._started
    row = await failed_recovery._maintenance_gate.port.snapshot(request.deployment_id)
    assert row["state"] == "failed"
    monkeypatch.setattr(shared_identity, "cleanup_invalid_assertions", original_cleanup)
    request = MaintenanceRecoveryRequest(
        deployment_id=str(row["deployment_id"]),
        operation_id=str(row["owner_nonce"]),
        expected_operation_revision=int(row["revision"]),
        expected_epoch=int(row["epoch"]),
        evidence_reference="operator-verified-recovery-worker-stopped",
        actor="operator",
        quiescence_scope="records_deployment_all_projectors",
        inventory=await failed_recovery._maintenance_gate.port.recovery_inventory(
            str(row["deployment_id"])
        ),
    )
    recovered = _engine(path)
    try:
        counts = await recovered.recover_inplace_rebuild(request, quiescence_guard=_ProofGuard())
        assert counts["records"] >= 1
        assert recovered._graph is None and recovered._graph_gate is None
        assert await recovered._graph_routes.active_route(recovered._provider_owner_id) is None
        assert len(await recovered.list_records()) == 1
    finally:
        await recovered.stop()


@pytest.mark.asyncio
async def test_non_sql_rebuild_refuses_before_any_reset():
    class Storage:
        async def assert_full_event_history(self):
            return None

    class Projector:
        name = "records"

        async def reset(self):
            raise AssertionError("unsupported rebuild reset a projector")

    eng = object.__new__(Engine)
    eng._started = True
    eng._storage = Storage()
    eng._graph = None
    eng._graph_gate = None
    eng._maintenance_gate = None
    eng._projectors = [Projector()]
    with pytest.raises(ConfigError, match="requires SQL records-side admission"):
        await eng.rebuild()
