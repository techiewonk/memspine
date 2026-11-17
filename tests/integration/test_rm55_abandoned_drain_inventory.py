"""Exact recovery of a crashed SQLite exclusive drain."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError
from rm55_process_handle import (
    close_handle,
    command_args,
    creation_ticks,
    kill_runtime,
    process_record,
    runtime_exited,
    runtime_handle,
    terminate_retained_on_error,
    wait_runtime_exit,
)
from sqlalchemy.ext.asyncio import create_async_engine

from memspine import Engine
from memspine.exceptions import ConfigError
from memspine.services.storage.maintenance_port import (
    MaintenanceHolderSnapshot,
    MaintenanceQuiescenceProof,
    MaintenanceRecoveryInventory,
    MaintenanceRecoveryRequest,
    validate_maintenance_recovery_proof,
)
from memspine.services.storage.provider_maintenance_sql import SqlMaintenanceStore


def _engine(path: Path, graph_on: bool) -> Engine:
    return Engine(
        template="core",
        dotenv_path=None,
        storage={"records": {"provider": "sqlite", "settings": {"path": str(path)}}},
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"semantic": {"enabled": True}, "associative": {"enabled": graph_on}},
    )


def _request(inventory: MaintenanceRecoveryInventory) -> MaintenanceRecoveryRequest:
    return MaintenanceRecoveryRequest(
        deployment_id=inventory.deployment_id,
        operation_id=inventory.operation_id,
        expected_operation_revision=inventory.operation_revision,
        expected_epoch=inventory.epoch,
        evidence_reference="external-owner-and-all-descendants-confirmed-stopped",
        actor="operator",
        quiescence_scope="records_deployment_all_projectors",
        inventory=inventory,
    )


class _Guard:
    async def prove_quiescence(
        self, request: MaintenanceRecoveryRequest
    ) -> MaintenanceQuiescenceProof:
        now = datetime.now(UTC)
        return MaintenanceQuiescenceProof(
            deployment_id=request.deployment_id,
            operation_id=request.operation_id,
            operation_revision=request.expected_operation_revision,
            epoch=request.expected_epoch,
            evidence_reference=request.evidence_reference,
            proof_id="process-exit-plus-external-quiescence",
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


async def _state_bytes(path: Path) -> tuple[tuple[object, ...], tuple[tuple[object, ...], ...]]:
    def read() -> tuple[tuple[object, ...], tuple[tuple[object, ...], ...]]:
        with sqlite3.connect(path) as connection:
            row = connection.execute(
                "SELECT deployment_id, owner_nonce, epoch, revision, state "
                "FROM provider_inplace_rebuild"
            ).fetchone()
            holders = tuple(
                connection.execute(
                    "SELECT deployment_id, holder_id, owner_nonce, epoch, kind, "
                    "operation_id, created_at FROM provider_maintenance_holders ORDER BY holder_id"
                ).fetchall()
            )
            return row, holders

    return await asyncio.to_thread(read)


async def _after_process_exit_state(path: Path):
    # Windows can release a killed process's WAL shared-memory mapping after
    # WaitForSingleObject has reported process exit. Bound this OS handoff.
    for attempt in range(100):
        try:
            return await _state_bytes(path)
        except sqlite3.OperationalError as exc:
            if "disk I/O error" not in str(exc) or attempt == 99:
                raise
            await asyncio.sleep(0.05)
    raise AssertionError("unreachable")


def _verified_child_handle(
    proc: subprocess.Popen[bytes],
    runtime_pid: int,
    script: Path,
    path: Path,
    barrier: Path,
    reset_flag: Path,
    bootstrap: Path,
    graph_on: bool,
    launcher_created: str,
) -> tuple[int, dict[str, object]]:
    """Retain the exact runtime handle using the accepted RM-152 identity recipe."""
    launcher = process_record(proc.pid)
    runtime = process_record(runtime_pid)
    assert launcher is not None and runtime is not None
    assert str(launcher["CreationDate"]) == launcher_created
    assert runtime_pid == proc.pid or int(runtime["ParentProcessId"]) == proc.pid
    expected = [
        str(script),
        str(path),
        str(barrier),
        str(reset_flag),
        str(int(graph_on)),
        str(bootstrap),
    ]
    for row in (launcher, runtime):
        args = command_args(str(row["CommandLine"]))
        assert args[-6:] == expected
        assert Path(str(row["ExecutablePath"])).name.lower() == "python.exe"
    query = runtime_handle(runtime_pid, terminate=False)
    try:
        ticks = creation_ticks(query)
        again = process_record(runtime_pid)
        assert again is not None and str(again["CreationDate"]) == str(runtime["CreationDate"])
        assert int(again["ParentProcessId"]) == int(runtime["ParentProcessId"])
        assert creation_ticks(query) == ticks
        handle = runtime_handle(runtime_pid)
        try:
            assert creation_ticks(handle) == ticks
        except BaseException:
            close_handle(handle)
            raise
        return handle, {
            "pid": runtime_pid,
            "parent_pid": int(runtime["ParentProcessId"]),
            "creation_date": str(runtime["CreationDate"]),
            "creation_ticks": ticks,
        }
    finally:
        close_handle(query)


@pytest.mark.asyncio
@pytest.mark.parametrize("graph_on", [False, True], ids=["records-only", "graph-and-records"])
async def test_real_subprocess_death_recovers_abandoned_read_and_writer(
    tmp_path: Path, graph_on: bool
) -> None:
    path, barrier, reset_flag, bootstrap = (
        tmp_path / "crashed.sqlite",
        tmp_path / "committed.json",
        tmp_path / "reset.txt",
        tmp_path / "bootstrap.json",
    )
    root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join((str(root / "src"), str(root)))
    child = Path(__file__).with_name("rm55_crash_child.py")
    proc = subprocess.Popen(  # noqa: ASYNC220 - a real process handle is required for hard kill
        [
            sys.executable,
            str(child),
            str(path),
            str(barrier),
            str(reset_flag),
            str(int(graph_on)),
            str(bootstrap),
        ],
        cwd=root,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    bootstrap_data = None
    lifetime_handle = None
    handle = None
    identity = None
    kill = None
    fallback_exit = None
    eof_exit = None
    go_sent = False
    try:
        for _ in range(800):
            if bootstrap.exists():
                break
            if proc.poll() is not None:
                pytest.fail(f"crash child exited before owned shutdown armed: {proc.returncode}")
            await asyncio.sleep(0.025)
        else:
            pytest.fail("crash child did not arm owned shutdown")
        bootstrap_data = json.loads(bootstrap.read_text(encoding="utf-8"))
        assert bootstrap_data["script"] == str(child.resolve())
        assert bootstrap_data["database"] == str(path.resolve())
        assert bootstrap_data["shutdown_exit_code"] == 0xE156
        # Query-only lifetime observation and exact terminate authority are
        # established while the child blocks before importing the Engine.
        lifetime_handle = runtime_handle(int(bootstrap_data["pid"]), terminate=False)
        launcher = process_record(proc.pid)
        assert launcher is not None
        launcher_created = str(launcher["CreationDate"])
        handle, identity = _verified_child_handle(
            proc,
            int(bootstrap_data["pid"]),
            child,
            path,
            barrier,
            reset_flag,
            bootstrap,
            graph_on,
            launcher_created,
        )
        assert proc.stdin is not None
        proc.stdin.write(b"G")
        proc.stdin.flush()
        go_sent = True
        for _ in range(800):
            if barrier.exists():
                break
            if proc.poll() is not None:
                output, errors = proc.communicate()
                pytest.fail(f"crash child exited early: {output!r} {errors!r}")
            await asyncio.sleep(0.025)
        else:
            pytest.fail("crash child did not commit exclusive drain")
        evidence = json.loads(barrier.read_text(encoding="utf-8"))
        assert identity is not None and int(evidence["pid"]) == identity["pid"]
        assert Path(evidence["executable"]).resolve() == Path(sys.executable).resolve()
        assert Path(evidence["engine_source"]).is_relative_to(root / "src")
        assert len(evidence["module_paths"]) > 100 and evidence["import_mismatches"] == []
        assert all(
            Path(module_path).is_relative_to(root / "src")
            for module_path in evidence["module_paths"].values()
        )
        assert evidence["state"] == "exclusive"
        assert evidence["kinds"] == ["coordinator", "mutation", "read"]
        assert not reset_flag.exists()
    finally:
        native_error = None
        if handle is not None:
            try:
                assert identity is not None
                # This exact OS handle was retained before GO. No second CIM
                # verifier can fail between cleanup decision and termination.
                if not runtime_exited(handle):
                    kill = kill_runtime(
                        int(identity["pid"]), int(identity["parent_pid"]), proc, handle
                    )
            except BaseException as exc:
                native_error = exc
                fallback_exit = terminate_retained_on_error(handle, proc)
            finally:
                close_handle(handle)
        was_live_before_eof = proc.poll() is None
        if proc.stdin is None:
            raise RuntimeError("owned child shutdown pipe was not established")
        if not proc.stdin.closed:
            proc.stdin.close()
        if lifetime_handle is not None:
            try:
                expected = (
                    0xE155
                    if kill is not None
                    else (
                        fallback_exit
                        if fallback_exit is not None
                        else (0xE156 if handle is None and was_live_before_eof else None)
                    )
                )
                eof_exit = wait_runtime_exit(lifetime_handle, expected)
            finally:
                close_handle(lifetime_handle)
        proc.wait(timeout=10)
        output, errors = proc.communicate(timeout=10)
        assert proc.returncode is not None
        if not barrier.exists() and errors:
            print("RM55_CHILD_PREBARRIER_ERROR=" + errors.decode(errors="replace")[-1200:])
        if handle is None and was_live_before_eof:
            assert proc.returncode == 0xE156 and eof_exit == 0xE156
        if bootstrap_data is not None:
            assert process_record(int(bootstrap_data["pid"])) is None
        if bootstrap_data is not None and "evidence" not in locals():
            print(
                "RM55_BOOTSTRAP_ABORT="
                + json.dumps(
                    {
                        "pid": bootstrap_data["pid"],
                        "go_sent": go_sent,
                        "eof_exit": eof_exit,
                        "kill": kill,
                        "fallback_exit": fallback_exit,
                        "launcher_exit": proc.returncode,
                    },
                    sort_keys=True,
                )
            )
        if barrier.exists() and "evidence" in locals():
            print(
                "RM55_CRASH_RECEIPT="
                + json.dumps(
                    {
                        "graph_on": graph_on,
                        "identity": identity,
                        "kill": kill,
                        "fallback_exit": fallback_exit,
                        "eof_exit": eof_exit,
                        "go_sent": go_sent,
                        "launcher_exit": proc.returncode,
                        "barrier_sha256": hashlib.sha256(barrier.read_bytes()).hexdigest(),
                        "barrier_path": str(barrier),
                        "child_import_count": len(evidence["module_paths"]),
                        "child_import_mismatches": evidence["import_mismatches"],
                        "reset_before_death": reset_flag.exists(),
                    },
                    sort_keys=True,
                )
            )
        if native_error is not None:
            raise native_error

    assert kill is not None and kill["runtime_exit"] == 0xE155

    assert (await _after_process_exit_state(path))[0][-1] == "exclusive"
    observer = _engine(path, graph_on)
    # The SQL port is an observation capability; no Engine startup or worker runs here.
    sql = create_async_engine(f"sqlite+aiosqlite:///{path.as_posix()}")
    port = SqlMaintenanceStore(sql)
    try:
        inventory = await port.recovery_inventory()
        assert inventory.deployment_id == evidence["deployment"]
        assert inventory.state == "exclusive"
        assert sorted(holder.kind for holder in inventory.holders) == [
            "coordinator",
            "mutation",
            "read",
        ]
        before = await _state_bytes(path)
        stale = _request(inventory.model_copy(update={"holders": inventory.holders[:-1]}))
        with pytest.raises(ConfigError, match="inventory changed"):
            await observer.recover_inplace_rebuild(stale, quiescence_guard=_Guard())
        assert await _state_bytes(path) == before
        assert not reset_flag.exists()
        request = _request(inventory)
        counts = await observer.recover_inplace_rebuild(request, quiescence_guard=_Guard())
        assert counts["records"] >= 1
        assert len(await observer.list_records()) == 1
        assert len(await observer.search("durable crash recovery needle")) >= 1
        assert await observer._maintenance_gate.port.live_holders(inventory.deployment_id) == 0
        assert await observer._maintenance_gate.port.state(inventory.deployment_id) == "open"
        await observer.write("A second durable record")
        assert len(await observer.list_records()) == 2
        assert (await observer.rebuild())["records"] >= 2
    finally:
        await observer.stop()
        await sql.dispose()


@pytest.mark.asyncio
async def test_owned_eof_channel_stops_child_before_go(tmp_path: Path):
    root = Path(__file__).resolve().parents[2]
    child = Path(__file__).with_name("rm55_crash_child.py")
    path, barrier, reset_flag, bootstrap = (
        tmp_path / "never-started.sqlite",
        tmp_path / "no-barrier.json",
        tmp_path / "no-reset.txt",
        tmp_path / "bootstrap.json",
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join((str(root / "src"), str(root)))
    proc = subprocess.Popen(  # noqa: ASYNC220 - own pipe controls actual runtime lifetime
        [sys.executable, str(child), str(path), str(barrier), str(reset_flag), "0", str(bootstrap)],
        cwd=root,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    lifetime = None
    try:
        for _ in range(400):
            if bootstrap.exists():
                break
            if proc.poll() is not None:
                pytest.fail("blocked bootstrap exited before GO")
            await asyncio.sleep(0.025)
        else:
            pytest.fail("blocked bootstrap absent")
        pid = int(json.loads(bootstrap.read_text(encoding="utf-8"))["pid"])
        lifetime = runtime_handle(pid, terminate=False)
        assert not barrier.exists() and not reset_flag.exists()
    finally:
        assert proc.stdin is not None
        proc.stdin.close()
        if lifetime is not None:
            try:
                assert wait_runtime_exit(lifetime, 0xE156) == 0xE156
            finally:
                close_handle(lifetime)
        proc.wait(timeout=10)
        proc.communicate(timeout=10)
        assert proc.returncode == 0xE156
    assert process_record(pid) is None


@pytest.mark.asyncio
async def test_post_go_pre_engine_failure_exits_without_orphan(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("RM55_TEST_CHILD_FAIL_BEFORE_ENGINE", "1")
    with pytest.raises(BaseException, match="crash child exited early"):
        await test_real_subprocess_death_recovers_abandoned_read_and_writer(tmp_path, False)
    receipt = capsys.readouterr().out
    assert '"go_sent": true' in receipt and '"kill": null' in receipt
    pid = int(json.loads((tmp_path / "bootstrap.json").read_text(encoding="utf-8"))["pid"])
    assert process_record(pid) is None


@pytest.mark.asyncio
async def test_post_go_import_hang_cancel_uses_retained_handle(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("RM55_TEST_CHILD_HANG_BEFORE_ENGINE", "1")
    running = asyncio.create_task(
        test_real_subprocess_death_recovers_abandoned_read_and_writer(tmp_path, False)
    )
    stage = tmp_path / "bootstrap.stage"
    try:
        for _ in range(800):
            if stage.exists() and stage.read_text(encoding="utf-8") == "injected pre-Engine hang":
                break
            if running.done():
                await running
            await asyncio.sleep(0.025)
        else:
            pytest.fail("post-GO hang stage was not reached")
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
    finally:
        if not running.done():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
    receipt = capsys.readouterr().out
    assert '"go_sent": true' in receipt and '"runtime_exit": 57685' in receipt
    pid = int(json.loads((tmp_path / "bootstrap.json").read_text(encoding="utf-8"))["pid"])
    assert process_record(pid) is None


@pytest.mark.asyncio
async def test_live_identity_verifier_failure_uses_child_self_exit(
    tmp_path: Path, monkeypatch, capsys
):
    def fail_identity(*_args, **_kwargs):
        raise RuntimeError("injected exact runtime identity inspection failure")

    monkeypatch.setattr("test_rm55_abandoned_drain_inventory._verified_child_handle", fail_identity)
    with pytest.raises(RuntimeError, match="injected exact runtime identity inspection failure"):
        await test_real_subprocess_death_recovers_abandoned_read_and_writer(tmp_path, False)
    receipt = capsys.readouterr().out
    assert '"go_sent": false' in receipt and '"eof_exit": 57686' in receipt
    assert '"kill": null' in receipt
    pid = int(json.loads((tmp_path / "bootstrap.json").read_text(encoding="utf-8"))["pid"])
    assert process_record(pid) is None


@pytest.mark.asyncio
async def test_fake_r2_verifier_fault_uses_pipe_once_without_retry(tmp_path: Path, monkeypatch):
    """Adapt the independent R2 fault injection to the two-phase bootstrap."""
    module = sys.modules[__name__]
    child = Path(__file__).with_name("rm55_crash_child.py")
    path, barrier, bootstrap = (
        tmp_path / "crashed.sqlite",
        tmp_path / "committed.json",
        tmp_path / "bootstrap.json",
    )
    bootstrap.write_text(
        json.dumps(
            {
                "pid": 222,
                "script": str(child.resolve()),
                "database": str(path.resolve()),
                "shutdown_exit_code": 0xE156,
            }
        ),
        encoding="utf-8",
    )
    barrier.write_text('{"pid":222}', encoding="utf-8")
    calls = []

    class FakeProcess:
        pid = 111
        returncode = None

        def __init__(self):
            self.stdin = self
            self.closed = False

        def poll(self):
            return self.returncode

        def close(self):
            calls.append("pipe closed")
            self.closed = True
            self.returncode = 0xE156

        def wait(self, timeout=None):
            calls.append("launcher waited")
            return self.returncode

        def communicate(self, timeout=None):
            return b"", b""

    fake = FakeProcess()

    def inspect(pid):
        return {"CreationDate": "date"} if fake.returncode is None else None

    def verifier(*_args):
        calls.append("identity")
        raise RuntimeError("injected exact runtime identity inspection failure")

    monkeypatch.setattr(module.subprocess, "Popen", lambda *_args, **_kwargs: fake)
    monkeypatch.setattr(module, "runtime_handle", lambda *_args, **_kwargs: 77)
    monkeypatch.setattr(module, "process_record", inspect)
    monkeypatch.setattr(module, "_verified_child_handle", verifier)
    monkeypatch.setattr(module, "wait_runtime_exit", lambda *_args: 0xE156)
    monkeypatch.setattr(module, "close_handle", lambda *_args: calls.append("handle closed"))
    with pytest.raises(RuntimeError, match="injected exact runtime identity inspection failure"):
        await test_real_subprocess_death_recovers_abandoned_read_and_writer(tmp_path, False)
    assert calls.count("identity") == 1
    assert calls.count("pipe closed") == 1
    assert calls.count("launcher waited") == 1
    assert fake.returncode == 0xE156


@pytest.mark.asyncio
async def test_native_kill_helper_failure_uses_retained_fallback(
    tmp_path: Path, monkeypatch, capsys
):
    def fail_kill(*_args):
        raise RuntimeError("injected native kill helper failure")

    monkeypatch.setattr(sys.modules[__name__], "kill_runtime", fail_kill)
    with pytest.raises(RuntimeError, match="injected native kill helper failure"):
        await test_real_subprocess_death_recovers_abandoned_read_and_writer(tmp_path, False)
    receipt = capsys.readouterr().out
    assert '"fallback_exit": 57687' in receipt and '"kill": null' in receipt
    pid = int(json.loads((tmp_path / "bootstrap.json").read_text(encoding="utf-8"))["pid"])
    assert process_record(pid) is None


@pytest.mark.asyncio
async def test_native_state_query_failure_uses_retained_fallback(
    tmp_path: Path, monkeypatch, capsys
):
    def fail_state(*_args):
        raise RuntimeError("injected retained handle state query failure")

    monkeypatch.setattr(sys.modules[__name__], "runtime_exited", fail_state)
    with pytest.raises(RuntimeError, match="injected retained handle state query failure"):
        await test_real_subprocess_death_recovers_abandoned_read_and_writer(tmp_path, False)
    receipt = capsys.readouterr().out
    assert '"fallback_exit": 57687' in receipt and '"kill": null' in receipt
    pid = int(json.loads((tmp_path / "bootstrap.json").read_text(encoding="utf-8"))["pid"])
    assert process_record(pid) is None


def test_inventory_models_are_strict_canonical_and_bound() -> None:
    holder = MaintenanceHolderSnapshot(
        deployment_id="one",
        holder_id="b",
        owner_nonce="nonce",
        epoch=1,
        kind="read",
        operation_id=None,
        created_at="2026-11-17T00:00:00+00:00",
    )
    fields = dict(
        deployment_id="one",
        operation_id="owner",
        operation_revision=2,
        epoch=2,
        state="exclusive",
        holders=(holder,),
    )
    inventory = MaintenanceRecoveryInventory(**fields)
    with pytest.raises(ValidationError):
        MaintenanceRecoveryInventory(**{**fields, "holders": (holder, holder)})
    with pytest.raises(ValidationError):
        MaintenanceRecoveryInventory(
            **{**fields, "holders": (holder.model_copy(update={"holder_id": "z"}), holder)}
        )
    with pytest.raises(ValidationError):
        MaintenanceRecoveryInventory(
            **{**fields, "holders": (holder.model_copy(update={"deployment_id": "two"}),)}
        )
    with pytest.raises(ValidationError):
        MaintenanceRecoveryInventory(
            **{**fields, "holders": ({**holder.model_dump(), "epoch": "1"},)}
        )
    request = _request(inventory)
    proof = asyncio.run(_Guard().prove_quiescence(request))
    validate_maintenance_recovery_proof(request, proof)
    forged = MaintenanceRecoveryInventory.model_construct(**{**fields, "holders": ("bad",)})
    with pytest.warns(UserWarning), pytest.raises(ValueError, match="malformed"):
        validate_maintenance_recovery_proof(request.model_copy(update={"inventory": forged}), proof)
    with pytest.raises(ValueError, match="stale, misbound or incomplete"):
        validate_maintenance_recovery_proof(
            request,
            proof.model_copy(update={"inventory": inventory.model_copy(update={"holders": ()})}),
        )
    with pytest.raises(ValueError, match="malformed"):
        validate_maintenance_recovery_proof(
            request,
            proof.model_copy(update={"holder_attestation": "unknown"}),
        )


@pytest.mark.asyncio
async def test_cold_inventory_requires_one_deployment_without_bootstrap(tmp_path: Path):
    path = tmp_path / "cold.sqlite"
    source = _engine(path, False)
    await source.start()
    await source.stop()
    sql = create_async_engine(f"sqlite+aiosqlite:///{path.as_posix()}")
    port = SqlMaintenanceStore(sql)
    try:
        with sqlite3.connect(path) as connection:
            connection.execute(
                "INSERT INTO provider_inplace_rebuild "
                "(deployment_id, owner_nonce, epoch, revision, state) "
                "VALUES ('second-deployment', NULL, 0, 1, 'open')"
            )
        with pytest.raises(ConfigError, match="exactly one deployment"):
            await port.recovery_inventory()
        with sqlite3.connect(path) as connection:
            connection.execute("DELETE FROM provider_inplace_rebuild")
        with pytest.raises(ConfigError, match="exactly one deployment"):
            await port.recovery_inventory()
        with sqlite3.connect(path) as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM provider_inplace_rebuild"
            ).fetchone() == (0,)
    finally:
        await sql.dispose()


@pytest.mark.asyncio
async def test_exact_inventory_refuses_drift_and_ineligible_rows_without_mutation(tmp_path: Path):
    path = tmp_path / "inventory.sqlite"
    source = _engine(path, False)
    await source.start()
    await source.write("Exact inventory survives a refused recovery")
    gate = source._maintenance_gate
    assert gate is not None
    old = await gate.port.enter(
        gate.deployment_id, kind="read", holder_id="old-read", owner_nonce="old-read-owner"
    )
    coordinator = await gate.port.begin(
        gate.deployment_id, holder_id="old-coordinator", owner_nonce="old-operation"
    )
    await source.stop()
    inventory = await gate.port.recovery_inventory(gate.deployment_id)
    assert inventory.state == "exclusive" and len(inventory.holders) == 2
    baseline = await _state_bytes(path)

    async def refused(request: MaintenanceRecoveryRequest, message: str):
        attempt = _engine(path, False)
        with pytest.raises((ConfigError, ValueError), match=message):
            await attempt.recover_inplace_rebuild(request, quiescence_guard=_Guard())
        assert not attempt._started
        assert await _state_bytes(path) == baseline
        await attempt.stop()

    await refused(
        _request(inventory.model_copy(update={"holders": inventory.holders[1:]})),
        "inventory changed",
    )
    old_read = next(holder for holder in inventory.holders if holder.kind == "read")
    for changed_field, changed_value in (
        ("holder_id", "zz-changed-id"),
        ("owner_nonce", "changed-nonce"),
        ("kind", "mutation"),
        ("epoch", old_read.epoch + 1),
        ("operation_id", "changed-operation"),
        ("created_at", "changed-time"),
    ):
        changed_holder = old_read.model_copy(update={changed_field: changed_value})
        changed_inventory = inventory.model_copy(
            update={
                "holders": tuple(
                    changed_holder if holder.holder_id == old_read.holder_id else holder
                    for holder in inventory.holders
                )
            }
        )
        await refused(_request(changed_inventory), "inventory changed")
    await refused(
        _request(
            inventory.model_copy(
                update={
                    "holders": tuple(
                        holder.model_copy(update={"created_at": "changed"})
                        if holder.kind == "read"
                        else holder
                        for holder in inventory.holders
                    )
                }
            )
        ),
        "inventory changed",
    )
    await refused(
        _request(
            inventory.model_copy(update={"operation_revision": inventory.operation_revision + 1})
        ),
        "exact owner, epoch, revision or state changed",
    )
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO provider_maintenance_holders "
            "(holder_id, deployment_id, owner_nonce, epoch, kind, operation_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("extra-holder", gate.deployment_id, "extra-nonce", 0, "read", None, "extra-time"),
        )
    extra_bytes = await _state_bytes(path)
    extra_attempt = _engine(path, False)
    with pytest.raises(ConfigError, match="inventory changed"):
        await extra_attempt.recover_inplace_rebuild(_request(inventory), quiescence_guard=_Guard())
    assert await _state_bytes(path) == extra_bytes
    await extra_attempt.stop()
    with sqlite3.connect(path) as connection:
        connection.execute(
            "DELETE FROM provider_maintenance_holders WHERE holder_id = 'extra-holder'"
        )
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE provider_maintenance_holders SET operation_id = ? WHERE holder_id = ?",
            ("foreign-operation", "old-read"),
        )
    changed = await gate.port.recovery_inventory(gate.deployment_id)
    changed_bytes = await _state_bytes(path)
    attempt = _engine(path, False)
    with pytest.raises(ConfigError, match="ineligible old holders"):
        await attempt.recover_inplace_rebuild(_request(changed), quiescence_guard=_Guard())
    assert await _state_bytes(path) == changed_bytes
    await attempt.stop()
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE provider_maintenance_holders SET operation_id = NULL WHERE holder_id = 'old-read'"
        )
        connection.execute(
            "UPDATE provider_maintenance_holders SET epoch = ? WHERE holder_id = 'old-read'",
            (inventory.epoch,),
        )
    current_epoch = await gate.port.recovery_inventory(gate.deployment_id)
    epoch_bytes = await _state_bytes(path)
    epoch_attempt = _engine(path, False)
    with pytest.raises(ConfigError, match="ineligible old holders"):
        await epoch_attempt.recover_inplace_rebuild(
            _request(current_epoch), quiescence_guard=_Guard()
        )
    assert await _state_bytes(path) == epoch_bytes
    await epoch_attempt.stop()
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE provider_maintenance_holders SET epoch = ? WHERE holder_id = 'old-read'",
            (old.epoch,),
        )
    fresh = await gate.port.recovery_inventory(gate.deployment_id)
    recovered = _engine(path, False)
    try:
        assert (
            await recovered.recover_inplace_rebuild(_request(fresh), quiescence_guard=_Guard())
        )["records"] >= 1
        assert len(await recovered.list_records()) == 1
    finally:
        await recovered.stop()
    # These token objects belong to the terminated owner; recovery deleted the exact rows.
    assert old.holder_id == "old-read" and coordinator.holder_id == "old-coordinator"


@pytest.mark.asyncio
async def test_false_proof_cannot_reclaim_live_local_read_or_writer(tmp_path: Path):
    path = tmp_path / "live-holders.sqlite"
    first, second = _engine(path, False), _engine(path, False)
    await first.start()
    await second.start()
    gate, other_gate = first._maintenance_gate, second._maintenance_gate
    assert gate is not None and other_gate is not None
    ready = [asyncio.Event(), asyncio.Event()]
    release = asyncio.Event()

    async def holder(owner_gate, kind: str, index: int):
        async with owner_gate.hold(kind):
            ready[index].set()
            await release.wait()

    holders = [
        asyncio.create_task(holder(gate, "read", 0)),
        asyncio.create_task(holder(other_gate, "mutation", 1)),
    ]
    coordinator = None
    try:
        await asyncio.gather(*(event.wait() for event in ready))
        coordinator = await gate.port.begin(
            gate.deployment_id, holder_id="untracked-coordinator", owner_nonce="untracked-owner"
        )
        inventory = await gate.port.recovery_inventory(gate.deployment_id)
        before = await _state_bytes(path)
        attempt = _engine(path, False)
        with pytest.raises(ConfigError, match="live local holder"):
            await attempt.recover_inplace_rebuild(_request(inventory), quiescence_guard=_Guard())
        assert await _state_bytes(path) == before
        assert not attempt._started
        await attempt.stop()
    finally:
        release.set()
        await asyncio.gather(*holders)
        if coordinator is not None:
            await gate.port.discard(coordinator)
            await gate.port.end(coordinator, success=False)
        await second.stop()
        await first.stop()


@pytest.mark.asyncio
async def test_committed_enter_before_return_is_locally_protected(tmp_path: Path, monkeypatch):
    path = tmp_path / "in-flight.sqlite"
    original = _engine(path, False)
    await original.start()
    gate = original._maintenance_gate
    assert gate is not None
    entered_native, release_native = asyncio.Event(), asyncio.Event()
    native_enter = gate.port.enter

    async def committed_then_wait(*args, **kwargs):
        token = await native_enter(*args, **kwargs)
        entered_native.set()
        await release_native.wait()
        return token

    monkeypatch.setattr(gate.port, "enter", committed_then_wait)

    async def candidate():
        async with gate.hold("read"):
            pytest.fail("canceled candidate must not enter the operation body")

    pending = asyncio.create_task(candidate())
    coordinator = None
    try:
        await asyncio.wait_for(entered_native.wait(), 10)
        coordinator = await gate.port.begin(
            gate.deployment_id, holder_id="untracked-coordinator", owner_nonce="untracked-owner"
        )
        inventory = await gate.port.recovery_inventory(gate.deployment_id)
        before = await _state_bytes(path)
        attempt = _engine(path, False)
        with pytest.raises(ConfigError, match="live local holder"):
            await attempt.recover_inplace_rebuild(_request(inventory), quiescence_guard=_Guard())
        assert await _state_bytes(path) == before
        await attempt.stop()
        pending.cancel()
        pending.cancel()
        await asyncio.sleep(0)
        assert not pending.done()
        with pytest.raises(ConfigError, match="live local holder"):
            await _engine(path, False).recover_inplace_rebuild(
                _request(inventory), quiescence_guard=_Guard()
            )
    finally:
        release_native.set()
        await asyncio.gather(pending, return_exceptions=True)
        if coordinator is not None:
            assert await gate.port.live_holders(gate.deployment_id) == 1
            await gate.port.discard(coordinator)
            await gate.port.end(coordinator, success=False)
        await original.stop()


@pytest.mark.asyncio
async def test_finished_owner_with_failed_cleanup_can_be_exactly_recovered(
    tmp_path: Path, monkeypatch
):
    path = tmp_path / "failed-cleanup.sqlite"
    original = _engine(path, False)
    await original.start()
    await original.write("Preserved source after failed coordinator cleanup")
    gate = original._maintenance_gate
    assert gate is not None
    native_exit, native_discard = gate.port.exit, gate.port.discard

    async def fail_cleanup(_token):
        raise RuntimeError("native cleanup failed")

    monkeypatch.setattr(gate.port, "exit", fail_cleanup)
    monkeypatch.setattr(gate.port, "discard", fail_cleanup)

    async def abandoned_owner():
        async with gate.inplace():
            raise RuntimeError("original operation stopped")

    task = asyncio.create_task(abandoned_owner())
    with pytest.raises(RuntimeError, match="native cleanup failed"):
        await task
    assert task.done()
    monkeypatch.setattr(gate.port, "exit", native_exit)
    monkeypatch.setattr(gate.port, "discard", native_discard)
    inventory = await gate.port.recovery_inventory(gate.deployment_id)
    assert inventory.state == "exclusive"
    assert len(inventory.holders) == 1 and inventory.holders[0].kind == "coordinator"
    await original.stop()
    recovered = _engine(path, False)
    try:
        assert (
            await recovered.recover_inplace_rebuild(_request(inventory), quiescence_guard=_Guard())
        )["records"] >= 1
        assert len(await recovered.list_records()) == 1
    finally:
        await recovered.stop()


@pytest.mark.asyncio
async def test_exact_delete_failure_rolls_back_entire_recovery_then_retries(tmp_path: Path):
    path = tmp_path / "rollback.sqlite"
    source = _engine(path, False)
    await source.start()
    await source.write("Rollback proof data")
    gate = source._maintenance_gate
    assert gate is not None
    await gate.port.enter(
        gate.deployment_id, kind="mutation", holder_id="abandoned-write", owner_nonce="writer"
    )
    await gate.port.begin(
        gate.deployment_id, holder_id="abandoned-coordinator", owner_nonce="operation"
    )
    await source.stop()
    inventory = await gate.port.recovery_inventory(gate.deployment_id)
    request = _request(inventory)
    before = await _state_bytes(path)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TRIGGER refuse_holder_delete BEFORE DELETE ON provider_maintenance_holders "
            "WHEN OLD.holder_id = 'abandoned-write' "
            "BEGIN SELECT RAISE(ABORT, 'injected exact delete failure'); END"
        )
    attempt = _engine(path, False)
    with pytest.raises(Exception, match="injected exact delete failure"):
        await attempt.recover_inplace_rebuild(request, quiescence_guard=_Guard())
    assert not attempt._started
    assert await _state_bytes(path) == before
    await attempt.stop()
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TRIGGER refuse_holder_delete")
    recovered = _engine(path, False)
    try:
        assert (await recovered.recover_inplace_rebuild(request, quiescence_guard=_Guard()))[
            "records"
        ] >= 1
        assert len(await recovered.list_records()) == 1
    finally:
        await recovered.stop()


@pytest.mark.asyncio
async def test_proof_expiring_while_waiting_for_sql_reservation_cannot_recover(
    tmp_path: Path, monkeypatch
):
    path = tmp_path / "expiry.sqlite"
    source = _engine(path, False)
    await source.start()
    gate = source._maintenance_gate
    assert gate is not None
    await gate.port.begin(
        gate.deployment_id, holder_id="expired-coordinator", owner_nonce="expired-owner"
    )
    await source.stop()
    inventory = await gate.port.recovery_inventory(gate.deployment_id)
    request = _request(inventory)
    proof = await _Guard().prove_quiescence(request)
    proof = proof.model_copy(update={"expires_at": datetime.now(UTC) + timedelta(seconds=1)})
    before = await _state_bytes(path)
    reached, release = asyncio.Event(), asyncio.Event()
    native_reserve = gate.port._reserve

    async def paused_reserve(connection):
        reached.set()
        await release.wait()
        await native_reserve(connection)

    monkeypatch.setattr(gate.port, "_reserve", paused_reserve)
    recovering = asyncio.create_task(
        gate.port.recover(request, proof, holder_id="new-coordinator", owner_nonce="new-owner")
    )
    try:
        await asyncio.wait_for(reached.wait(), 10)
        await asyncio.sleep(1.05)
        release.set()
        with pytest.raises(ValueError, match="stale, misbound or incomplete"):
            await recovering
        assert await _state_bytes(path) == before
    finally:
        release.set()
        await asyncio.gather(recovering, return_exceptions=True)
