"""The records-side in-place fence survives a failed destructive replay."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from memspine import Engine
from memspine.exceptions import ConfigError
from memspine.memories.shared import shared_identity
from memspine.services.storage.graph_rebuild_port import (
    GraphRebuildQuiescenceProof,
    GraphRebuildRecoveryRequest,
)
from memspine.services.storage.maintenance_port import (
    MaintenanceQuiescenceProof,
    MaintenanceRecoveryInventory,
    MaintenanceRecoveryRequest,
    validate_maintenance_recovery_proof,
)


def _engine(path):
    return Engine(
        template="core",
        dotenv_path=None,
        storage={"records": {"provider": "sqlite", "settings": {"path": str(path)}}},
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"semantic": {"enabled": True}, "associative": {"enabled": True}},
    )


class _ProofGuard:
    async def prove_quiescence(self, request):
        now = datetime.now(UTC)
        return MaintenanceQuiescenceProof(
            deployment_id=request.deployment_id,
            operation_id=request.operation_id,
            operation_revision=request.expected_operation_revision,
            epoch=request.expected_epoch,
            evidence_reference=request.evidence_reference,
            proof_id="operator-verified-quiescence",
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


class _ExpiredProofGuard(_ProofGuard):
    async def prove_quiescence(self, request):
        proof = await super().prove_quiescence(request)
        return proof.model_copy(update={"expires_at": datetime.now(UTC) - timedelta(seconds=1)})


class _GraphOnlyProofGuard(_ProofGuard):
    async def prove_quiescence(self, request):
        proof = await super().prove_quiescence(request)
        return proof.model_copy(update={"projector_scope": "graph_only"})


def test_recovery_proof_requires_all_records_projectors_and_workers():
    now = datetime.now(UTC)
    request_fields = dict(
        deployment_id="deployment",
        operation_id="owner",
        expected_operation_revision=3,
        expected_epoch=2,
        evidence_reference="operator-check",
        actor="operator",
        inventory=MaintenanceRecoveryInventory(
            deployment_id="deployment",
            operation_id="owner",
            operation_revision=3,
            epoch=2,
            state="failed",
            holders=(),
        ),
    )
    with pytest.raises(ValidationError):
        MaintenanceRecoveryRequest(**request_fields)
    request = MaintenanceRecoveryRequest(
        **request_fields,
        quiescence_scope="records_deployment_all_projectors",
    )
    fields = dict(
        deployment_id="deployment",
        operation_id="owner",
        operation_revision=3,
        epoch=2,
        evidence_reference="operator-check",
        proof_id="verified",
        issued_at=now - timedelta(seconds=1),
        expires_at=now + timedelta(minutes=1),
        inventory=request.inventory,
    )
    with pytest.raises(ValidationError):
        MaintenanceQuiescenceProof(**fields)
    with pytest.raises(ValidationError):
        MaintenanceQuiescenceProof(
            **fields,
            quiescence_scope="records_deployment_all_projectors",
            records_scope="all_records",
            projector_scope=False,
            reader_scope="all_readers",
            writer_scope="all_writers",
            worker_scope="all_workers",
            descendant_scope="coordinator_and_descendants",
            holder_attestation="listed_holders_and_coordinator_stopped_cannot_resume",
        )
    graph_only = GraphRebuildQuiescenceProof(
        **{key: value for key, value in fields.items() if key != "inventory"}
    )
    with pytest.raises(ValueError, match="malformed"):
        validate_maintenance_recovery_proof(request, graph_only)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="malformed"):
        validate_maintenance_recovery_proof(
            GraphRebuildRecoveryRequest(
                **{key: value for key, value in request_fields.items() if key != "inventory"}
            ),  # type: ignore[arg-type]
            graph_only,  # type: ignore[arg-type]
        )
    proof = MaintenanceQuiescenceProof(
        **fields,
        quiescence_scope="records_deployment_all_projectors",
        records_scope="all_records",
        projector_scope="all_projectors",
        reader_scope="all_readers",
        writer_scope="all_writers",
        worker_scope="all_workers",
        descendant_scope="coordinator_and_descendants",
        holder_attestation="listed_holders_and_coordinator_stopped_cannot_resume",
    )
    validate_maintenance_recovery_proof(request, proof)
    with pytest.raises(ValueError, match="malformed"):
        validate_maintenance_recovery_proof(
            request, proof.model_copy(update={"records_scope": "some_records"})
        )
    with pytest.raises(ValueError, match="malformed"):
        validate_maintenance_recovery_proof(
            request.model_copy(update={"quiescence_scope": "graph_only"}), proof
        )
    with pytest.raises(ValueError, match="malformed"):
        validate_maintenance_recovery_proof(
            request, proof.model_copy(update={"projector_scope": "graph_only"})
        )
    with pytest.raises(ValueError, match="malformed"):
        validate_maintenance_recovery_proof(
            request, proof.model_copy(update={"worker_scope": "some_workers"})
        )


@pytest.mark.asyncio
async def test_failed_destructive_rebuild_requires_exact_proved_replay(tmp_path, monkeypatch):
    path = tmp_path / "recovery.sqlite"
    eng = _engine(path)
    await eng.start()
    try:
        await eng.write("A durable record", entity="A")
        projector = next(p for p in eng._projectors if p.name == "graph")
        original = projector.reset

        async def fail_after_clear():
            await original()
            raise RuntimeError("injected reset failure")

        monkeypatch.setattr(projector, "reset", fail_after_clear)
        with pytest.raises(RuntimeError, match="injected reset failure"):
            await eng.rebuild()
        assert eng._graph_routes is not None and eng._provider_owner_id is not None
        row = await eng._maintenance_gate.port.snapshot(eng._provider_owner_id)
        assert row is not None and row["state"] == "failed"
    finally:
        await eng.stop()

    reopened = _engine(path)
    with pytest.raises(ConfigError, match="recovery is required"):
        await reopened.start()

    request = MaintenanceRecoveryRequest(
        deployment_id=str(row["deployment_id"]),
        operation_id=str(row["owner_nonce"]),
        expected_operation_revision=int(row["revision"]),
        expected_epoch=int(row["epoch"]),
        evidence_reference="operator-stopped-original-engine",
        actor="operator",
        quiescence_scope="records_deployment_all_projectors",
        inventory=await eng._maintenance_gate.port.recovery_inventory(str(row["deployment_id"])),
    )
    wrong = request.model_copy(update={"expected_epoch": request.expected_epoch + 1})
    with pytest.raises(ValueError, match="stale, misbound or incomplete"):
        await reopened.recover_inplace_rebuild(request, quiescence_guard=_ExpiredProofGuard())
    with pytest.raises(ValueError, match="malformed"):
        await reopened.recover_inplace_rebuild(request, quiescence_guard=_GraphOnlyProofGuard())
    with pytest.raises(ValueError, match="inventory is misbound"):
        await reopened.recover_inplace_rebuild(wrong, quiescence_guard=_ProofGuard())
    assert not reopened._started
    assert (await reopened._maintenance_gate.port.snapshot(request.deployment_id))[
        "state"
    ] == "failed"
    await reopened.stop()

    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO provider_maintenance_holders "
            "(holder_id, deployment_id, owner_nonce, epoch, kind, operation_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "foreign-holder",
                request.deployment_id,
                "foreign-owner",
                request.expected_epoch,
                "read",
                None,
                datetime.now(UTC).isoformat(),
            ),
        )
    foreign_attempt = _engine(path)
    with pytest.raises(ConfigError, match="inventory changed"):
        await foreign_attempt.recover_inplace_rebuild(request, quiescence_guard=_ProofGuard())
    assert not foreign_attempt._started
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT state FROM provider_inplace_rebuild WHERE deployment_id = ?",
            (request.deployment_id,),
        ).fetchone() == ("failed",)
        connection.execute(
            "DELETE FROM provider_maintenance_holders WHERE holder_id = ?",
            ("foreign-holder",),
        )

    recovered = _engine(path)
    try:
        counts = await recovered.recover_inplace_rebuild(request, quiescence_guard=_ProofGuard())
        assert counts["graph"] >= 1
        assert len(await recovered.list_records()) == 1
        assert (await recovered._maintenance_gate.port.snapshot(request.deployment_id))[
            "state"
        ] == "open"
    finally:
        await recovered.stop()


@pytest.mark.asyncio
async def test_live_original_coordinator_cannot_be_recovered(tmp_path, monkeypatch):
    path = tmp_path / "live.sqlite"
    first = _engine(path)
    await first.start()
    await first.write("A durable record")
    projector = next(p for p in first._projectors if p.name == "graph")
    original = projector.reset
    cleared, release = asyncio.Event(), asyncio.Event()

    async def paused_reset():
        await original()
        cleared.set()
        await release.wait()

    monkeypatch.setattr(projector, "reset", paused_reset)
    rebuilding = asyncio.create_task(first.rebuild())
    try:
        await asyncio.wait_for(cleared.wait(), 10)
        row = await first._maintenance_gate.port.snapshot(first._provider_owner_id)
        request = MaintenanceRecoveryRequest(
            deployment_id=str(row["deployment_id"]),
            operation_id=str(row["owner_nonce"]),
            expected_operation_revision=int(row["revision"]),
            expected_epoch=int(row["epoch"]),
            evidence_reference="test-proof",
            actor="operator",
            quiescence_scope="records_deployment_all_projectors",
            inventory=await first._maintenance_gate.port.recovery_inventory(
                str(row["deployment_id"])
            ),
        )
        second = _engine(path)
        try:
            with pytest.raises(ConfigError, match="still live"):
                await second.recover_inplace_rebuild(request, quiescence_guard=_ProofGuard())
            assert (await first._maintenance_gate.port.snapshot(first._provider_owner_id))[
                "state"
            ] == "destructive"
        finally:
            await second.stop()
    finally:
        release.set()
        await rebuilding
        await first.stop()


@pytest.mark.asyncio
async def test_cancel_after_reset_stays_unavailable(tmp_path, monkeypatch):
    path = tmp_path / "cancel-after.sqlite"
    eng = _engine(path)
    await eng.start()
    await eng.write("A durable record")
    projector = next(p for p in eng._projectors if p.name == "graph")
    original = projector.reset
    cleared = asyncio.Event()

    async def paused_reset():
        await original()
        cleared.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(projector, "reset", paused_reset)
    rebuilding = asyncio.create_task(eng.rebuild())
    try:
        await asyncio.wait_for(cleared.wait(), 10)
        rebuilding.cancel()
        with pytest.raises(asyncio.CancelledError):
            await rebuilding
        assert await eng._maintenance_gate.port.state(eng._provider_owner_id) == "failed"
    finally:
        await eng.stop()
    with pytest.raises(ConfigError, match="recovery is required"):
        await _engine(path).start()


@pytest.mark.asyncio
async def test_final_privacy_cleanup_failure_keeps_fence(tmp_path, monkeypatch):
    path = tmp_path / "cleanup.sqlite"
    eng = _engine(path)
    await eng.start()
    try:
        await eng.write("A durable record")

        async def failed_cleanup(_engine):
            raise RuntimeError("injected privacy cleanup failure")

        monkeypatch.setattr(shared_identity, "cleanup_invalid_assertions", failed_cleanup)
        with pytest.raises(RuntimeError, match="privacy cleanup failure"):
            await eng.rebuild()
        assert await eng._maintenance_gate.port.state(eng._provider_owner_id) == "failed"
    finally:
        await eng.stop()
