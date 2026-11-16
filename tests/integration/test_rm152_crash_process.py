"""RM-152 process-kill recovery against the already owned local Mongo replica set.

Each worker is a real child interpreter. This parent independently reads committed
Mongo state before terminating the exact child PID, then reopens in a fresh child.
"""

from __future__ import annotations

import ctypes
import hashlib
import importlib.util
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from pymongo import MongoClient

ROOT = Path(__file__).resolve().parents[2]
PYTHON = Path(r"C:\Users\hembad\.codex\pa113-envs\candidate-aed6cbf3-refresh\Scripts\python.exe")
MAIN = Path(r"C:\Users\hembad\Documents\GitHub\memspine-restructure")
WORKER = Path(__file__).with_name("rm152_crash_worker.py")
NATIVE = os.environ.get("MEMSPINE_TEST_MONGO_OWNED") == "1"
EVIDENCE_DIR = Path(
    os.environ.get(
        "RM152_CRASH_EVIDENCE_DIR", str(Path(tempfile.gettempdir()) / "rm152-crash-diagnostics")
    )
)
AUDITS: dict[str, list[dict[str, Any]]] = {}
CLEANUPS: dict[str, list[dict[str, int]]] = {}


def _owned() -> tuple[tuple[str, str, int], str]:
    # The genuine MAIN launcher resolves its own root-bound state. No state is
    # forged, copied, or interpreted from this checkout.
    path = MAIN / "scripts" / "local_services.py"
    spec = importlib.util.spec_from_file_location("rm152_crash_owned_services", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert Path(module.ROOT).resolve(strict=True) == MAIN.resolve(strict=True)
    state = module.load_state()
    if state is None:
        pytest.skip("owned RM-136 MongoDB stack is absent")
    port = module.ports_for(state)["MONGO"]
    url = f"mongodb://127.0.0.1:{port}/?directConnection=true&replicaSet=rs0"
    # Reuse the existing exact project/service/owner/loopback verification.
    test_path = ROOT / "tests" / "unit" / "services" / "storage" / "test_intake_mongo.py"
    check = importlib.util.spec_from_file_location("rm152_crash_owned_check", test_path)
    assert check is not None and check.loader is not None
    unit = importlib.util.module_from_spec(check)
    old_url = os.environ.get("MEMSPINE_TEST_MONGO_URL")
    os.environ["MEMSPINE_TEST_MONGO_URL"] = url
    try:
        check.loader.exec_module(unit)
        identity = unit._verify_owned()
    finally:
        if old_url is None:
            os.environ.pop("MEMSPINE_TEST_MONGO_URL", None)
        else:
            os.environ["MEMSPINE_TEST_MONGO_URL"] = old_url
    assert identity == (state["project"], state["owner"], port)
    return identity, url


def _read_line(pipe: Any, lines: queue.Queue[str]) -> None:
    for line in pipe:
        lines.put(line)


def _next_json(
    lines: queue.Queue[str], process: subprocess.Popen[str], timeout: float = 40
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    other: list[str] = []
    while time.monotonic() < deadline:
        try:
            line = lines.get(timeout=min(1, deadline - time.monotonic()))
        except queue.Empty:
            if process.poll() is not None:
                break
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            other.append(line.strip()[:180])
            continue
        assert isinstance(value, dict)
        return value
    detail = (
        other[-8:]
        if os.environ.get("RM152_CRASH_DEBUG") == "1"
        else (other[-1] if other else "no child diagnostic")
    )
    raise AssertionError(f"child barrier absent; launcher exit={process.poll()}; detail={detail}")


def _runtime_handle(pid: int, *, terminate: bool = True) -> int:
    assert os.name == "nt"
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (ctypes.c_uint, ctypes.c_int, ctypes.c_uint)
    kernel.OpenProcess.restype = ctypes.c_void_p
    # Query-only first; termination rights are requested after OS identity checks.
    access = 0x00100000 | 0x1000 | (0x0001 if terminate else 0)
    handle = kernel.OpenProcess(access, 0, pid)
    if not handle:
        raise OSError(ctypes.get_last_error(), "cannot open exact owned runtime PID")
    return int(handle)


def _process_record(pid: int) -> dict[str, Any] | None:
    assert pid > 0
    script = (
        "Get-CimInstance Win32_Process -Filter 'ProcessId = "
        + str(pid)
        + "' | Select-Object ProcessId,ParentProcessId,CommandLine,ExecutablePath,CreationDate "
        "| ConvertTo-Json -Compress"
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode or not result.stdout.strip():
        return None
    row = json.loads(result.stdout)
    assert isinstance(row, dict) and int(row["ProcessId"]) == pid
    return row


def _command_args(command: str) -> list[str]:
    count = ctypes.c_int()
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    shell.CommandLineToArgvW.argtypes = (ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int))
    shell.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
    pointer = shell.CommandLineToArgvW(command, ctypes.byref(count))
    if not pointer:
        raise OSError(ctypes.get_last_error(), "cannot inspect owned worker argv")
    try:
        return [pointer[i] for i in range(count.value)]
    finally:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.LocalFree.argtypes = (ctypes.c_void_p,)
        kernel.LocalFree.restype = ctypes.c_void_p
        assert not kernel.LocalFree(ctypes.cast(pointer, ctypes.c_void_p))


def _creation_ticks(handle: int) -> int:
    class FileTime(ctypes.Structure):
        _fields_ = [("low", ctypes.c_uint32), ("high", ctypes.c_uint32)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetProcessTimes.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(FileTime),
        ctypes.POINTER(FileTime),
        ctypes.POINTER(FileTime),
        ctypes.POINTER(FileTime),
    )
    kernel.GetProcessTimes.restype = ctypes.c_int
    created, exited, kernel_time, user_time = FileTime(), FileTime(), FileTime(), FileTime()
    assert kernel.GetProcessTimes(
        handle,
        ctypes.byref(created),
        ctypes.byref(exited),
        ctypes.byref(kernel_time),
        ctypes.byref(user_time),
    )
    return (created.high << 32) | created.low


def _worker_identity(
    process: subprocess.Popen[str],
    pid: int,
    mode: str,
    database: str,
    launcher_created: str,
) -> dict[str, Any]:
    launcher = _process_record(process.pid)
    runtime = _process_record(pid)
    assert launcher is not None and runtime is not None
    assert str(launcher["CreationDate"]) == launcher_created
    assert pid == process.pid or int(runtime["ParentProcessId"]) == process.pid
    for row in (launcher, runtime):
        args = _command_args(str(row["CommandLine"]))
        assert len(args) >= 5 and args[-2:] == [mode, database]
        assert Path(args[-3]).resolve(strict=True) == WORKER.resolve(strict=True)
        assert "-u" in args[:-3]
        assert Path(str(row["ExecutablePath"])).name.lower() == "python.exe"
    return runtime


def _validated_runtime_handle(
    process: subprocess.Popen[str],
    pid: int,
    mode: str,
    database: str,
    launcher_created: str,
) -> tuple[int, dict[str, Any]]:
    first = _worker_identity(process, pid, mode, database, launcher_created)
    query = _runtime_handle(pid, terminate=False)
    try:
        query_ticks = _creation_ticks(query)
        second = _worker_identity(process, pid, mode, database, launcher_created)
        assert str(second["CreationDate"]) == str(first["CreationDate"])
        assert _creation_ticks(query) == query_ticks
        handle = _runtime_handle(pid)
        try:
            assert _creation_ticks(handle) == query_ticks
        except BaseException:
            _close_handle(handle)
            raise
        identity = {
            "pid": pid,
            "parent_pid": int(second["ParentProcessId"]),
            "creation_date": str(second["CreationDate"]),
            "creation_ticks": query_ticks,
        }
        return handle, identity
    finally:
        _close_handle(query)


def _verify_retained_runtime(
    process: subprocess.Popen[str],
    handle: int,
    identity: dict[str, Any],
    mode: str,
    database: str,
    launcher_created: str,
) -> None:
    current = _worker_identity(process, int(identity["pid"]), mode, database, launcher_created)
    assert str(current["CreationDate"]) == identity["creation_date"]
    assert int(current["ParentProcessId"]) == identity["parent_pid"]
    assert _creation_ticks(handle) == identity["creation_ticks"]


def _close_handle(handle: int) -> None:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    kernel.CloseHandle.restype = ctypes.c_int
    assert kernel.CloseHandle(handle)


def _owned_descendant(
    process: subprocess.Popen[str], expected_parts: tuple[str, ...]
) -> int | None:
    # Exceptional startup path only: query the exact launcher PID's children,
    # then verify the worker path and database in a candidate's command line.
    script = (
        "Get-CimInstance Win32_Process -Filter 'ParentProcessId = "
        + str(process.pid)
        + "' | Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode or not result.stdout.strip():
        return None
    rows = json.loads(result.stdout)
    if isinstance(rows, dict):
        rows = [rows]
    matching = [
        int(row["ProcessId"])
        for row in rows
        if all(part.lower() in str(row.get("CommandLine", "")).lower() for part in expected_parts)
    ]
    assert len(matching) <= 1
    return matching[0] if matching else None


def _kill_runtime(
    pid: int, parent_pid: int, process: subprocess.Popen[str], handle: int
) -> dict[str, int]:
    # The caller retains an OS-validated handle and rechecks creation identity.
    assert (pid == process.pid or parent_pid == process.pid) and pid != os.getpid() and pid > 0
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.TerminateProcess.argtypes = (ctypes.c_void_p, ctypes.c_uint)
    kernel.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint)
    kernel.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint))
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    assert kernel.TerminateProcess(handle, 0xE152)
    assert kernel.WaitForSingleObject(handle, 10000) == 0
    code = ctypes.c_uint()
    assert kernel.GetExitCodeProcess(handle, ctypes.byref(code))
    assert code.value == 0xE152
    process.wait(timeout=10)
    return {
        "runtime_pid": pid,
        "launcher_pid": process.pid,
        "runtime_exit": int(code.value),
        "launcher_exit": int(process.returncode),
    }


class Child:
    def __init__(
        self,
        mode: str,
        database: str,
        url: str,
        data_dir: Path,
        stale_epoch: int | None = None,
        spoof_pid: int | None = None,
    ) -> None:
        env = os.environ.copy()
        env.update(
            {
                "PYTHONPATH": str(ROOT / "src"),
                "MEMSPINE_TEST_MONGO_URL": url,
                "MEMSPINE_TEST_MONGO_OWNED": "1",
                "RM152_CRASH_SOURCE_ROOT": str(ROOT / "src"),
                "RM152_CRASH_DATA_DIR": str(data_dir),
            }
        )
        if stale_epoch is not None:
            env["RM152_CRASH_STALE_EPOCH"] = str(stale_epoch)
        if spoof_pid is not None:
            env["RM152_CRASH_SPOOF_PID"] = str(spoof_pid)
        self.audit_path = EVIDENCE_DIR / ("imports-" + uuid.uuid4().hex + ".json")
        self.audit_path.parent.mkdir(exist_ok=True)
        env["RM152_CRASH_IMPORT_AUDIT"] = str(self.audit_path)
        self.database = database
        self.mode = mode
        self.process = subprocess.Popen(
            [str(PYTHON), "-u", str(WORKER), mode, database],
            cwd=ROOT,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.lines: queue.Queue[str] = queue.Queue()
        self.runtime_handle: int | None = None
        self.runtime_identity: dict[str, Any] | None = None
        assert self.process.stdout is not None
        self.reader = threading.Thread(
            target=_read_line, args=(self.process.stdout, self.lines), daemon=True
        )
        self.reader.start()
        try:
            launcher = _process_record(self.process.pid)
            assert launcher is not None
            self.launcher_created = str(launcher["CreationDate"])
            hello = _next_json(self.lines, self.process, timeout=3 if mode == "bad_nohello" else 15)
            assert hello["hello"] is True
            self.hello = hello
            self.runtime_handle, self.runtime_identity = _validated_runtime_handle(
                self.process, int(hello["pid"]), mode, database, self.launcher_created
            )
            assert int(hello["parent_pid"]) == self.runtime_identity["parent_pid"]
            self.import_proof = _next_json(self.lines, self.process, timeout=40)
            assert self.import_proof["pid"] == hello["pid"]
            assert (
                Path(self.import_proof["import_proof"])
                .resolve(strict=True)
                .is_relative_to((ROOT / "src").resolve(strict=True))
            )
            assert self.process.stdin is not None
            self.process.stdin.write("continue\n")
            self.process.stdin.flush()
        except BaseException:
            self.close()
            raise

    def barrier(self, name: str, timeout: float = 40) -> dict[str, Any]:
        row = _next_json(self.lines, self.process, timeout=timeout)
        assert row["barrier"] == name
        assert row["pid"] == self.import_proof["pid"]
        return row

    def kill(self) -> dict[str, int]:
        assert self.runtime_handle is not None and self.runtime_identity is not None
        _verify_retained_runtime(
            self.process,
            self.runtime_handle,
            self.runtime_identity,
            self.mode,
            self.database,
            self.launcher_created,
        )
        proof = _kill_runtime(
            int(self.runtime_identity["pid"]),
            int(self.runtime_identity["parent_pid"]),
            self.process,
            self.runtime_handle,
        )
        proof["runtime_creation_ticks"] = int(self.runtime_identity["creation_ticks"])
        proof["os_parent_pid"] = int(self.runtime_identity["parent_pid"])
        return proof

    def result(self) -> dict[str, Any]:
        assert self.process.stdin is not None
        row = _next_json(self.lines, self.process)
        assert "result" in row
        assert self.process.wait(timeout=15) == 0
        return row

    def close(self) -> None:
        if self.process.poll() is None:
            if self.runtime_handle is not None:
                assert self.runtime_identity is not None
                _verify_retained_runtime(
                    self.process,
                    self.runtime_handle,
                    self.runtime_identity,
                    self.mode,
                    self.database,
                    self.launcher_created,
                )
                proof = _kill_runtime(
                    int(self.runtime_identity["pid"]),
                    int(self.runtime_identity["parent_pid"]),
                    self.process,
                    self.runtime_handle,
                )
                CLEANUPS.setdefault(self.database, []).append(proof)
            else:
                descendant = _owned_descendant(self.process, (str(WORKER), self.database))
                if descendant is not None:
                    handle, identity = _validated_runtime_handle(
                        self.process,
                        descendant,
                        self.mode,
                        self.database,
                        self.launcher_created,
                    )
                    try:
                        _verify_retained_runtime(
                            self.process,
                            handle,
                            identity,
                            self.mode,
                            self.database,
                            self.launcher_created,
                        )
                        proof = _kill_runtime(
                            descendant, identity["parent_pid"], self.process, handle
                        )
                        CLEANUPS.setdefault(self.database, []).append(proof)
                    finally:
                        _close_handle(handle)
                else:
                    self.process.kill()
                    self.process.wait(timeout=10)
        if self.process.stdin is not None:
            self.process.stdin.close()
        if self.process.stdout is not None:
            self.process.stdout.close()
        self.reader.join(timeout=5)
        assert not self.reader.is_alive()
        if self.runtime_handle is not None:
            _close_handle(self.runtime_handle)
            self.runtime_handle = None
        if self.audit_path.is_file():
            data = self.audit_path.read_bytes()
            parsed = json.loads(data)
            AUDITS.setdefault(self.database, []).append(
                {
                    "mode": self.mode,
                    "pid": getattr(self, "import_proof", {}).get("pid"),
                    "parent_pid": getattr(self, "import_proof", {}).get("parent_pid"),
                    "executable": getattr(self, "import_proof", {}).get("executable"),
                    "base_executable": getattr(self, "import_proof", {}).get("base_executable"),
                    "os_runtime_creation_ticks": None
                    if self.runtime_identity is None
                    else self.runtime_identity["creation_ticks"],
                    "import_audit": str(self.audit_path),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "module_count": len(parsed["modules"]),
                    "mismatches": parsed["mismatches"],
                }
            )


@pytest.fixture
def database(tmp_path: Path) -> Any:
    if not NATIVE:
        pytest.skip("explicit owned Mongo gate required")
    identity, url = _owned()
    name = "rm152_crash_" + uuid.uuid4().hex
    client: MongoClient[dict[str, Any]] = MongoClient(url, serverSelectionTimeoutMS=10000)
    sentinel = uuid.uuid4().hex
    db = client[name]
    control = client[name + "_owner"]
    control.rm152_crash_sentinel.insert_one({"_id": "owner", "marker": sentinel, "database": name})
    assert control.rm152_crash_sentinel.find_one({"_id": "owner"})["marker"] == sentinel
    import memspine

    parent_import = Path(memspine.__file__).resolve(strict=True)
    assert parent_import.is_relative_to((ROOT / "src").resolve(strict=True))
    evidence: dict[str, Any] = {
        "database": name,
        "scenario": "",
        "identity": identity,
        "parent_import": str(parent_import),
        "observations": [],
        "kill": None,
    }
    try:
        yield db, url, tmp_path / "projections", evidence
    finally:
        # Preserve no content or credentials in the diagnostic receipt.
        evidence_dir = EVIDENCE_DIR
        evidence_dir.mkdir(exist_ok=True)
        evidence["child_imports"] = AUDITS.pop(name, [])
        evidence["exceptional_cleanup"] = CLEANUPS.pop(name, [])
        (evidence_dir / f"{name}.json").write_text(
            json.dumps(evidence, indent=2, default=str), encoding="utf-8"
        )
        assert _owned()[0] == identity
        assert control.rm152_crash_sentinel.find_one({"_id": "owner"})["marker"] == sentinel
        client.drop_database(name)
        client.drop_database(control.name)
        client.close()


def _one(db: Any, collection: str) -> dict[str, Any]:
    rows = list(db[collection].find({}))
    assert len(rows) == 1
    return rows[0]


@pytest.mark.parametrize("mode", ["intake_accept", "intake_prefix"])
def test_intake_kill_reopen_exact_ids(database: Any, mode: str) -> None:
    db, url, data_dir, evidence = database
    evidence["scenario"] = mode
    child = Child(mode, db.name, url, data_dir)
    try:
        barrier = child.barrier(mode)
        intent = _one(db, "intake_intent")
        assert intent["status"] == "accepted" and intent.get("apply")
        manifest = json.loads(intent["required_derivation"])
        assert manifest["intent_id"] == intent["intent_id"]
        assert len(manifest["source_write_ids"]) == 2
        apply = json.loads(intent["apply"])
        order = list(apply["order"])
        assert order == list(manifest["source_write_ids"])
        fresh = sorted(apply["fresh"], key=lambda item: item["i"])
        assert [
            (row["i"], row["wid"], row["turn"]["_message_envelope"]["message_id"]) for row in fresh
        ] == [(i, order[i], f"turn-{i}") for i in range(2)]
        writes_before = {row["write_id"]: row for row in db.intake_write.find({})}
        messages_before = {row["message_id"]: row for row in db.intake_message_identity.find({})}
        assert set(writes_before) == set(order)
        assert set(messages_before) == {"turn-0", "turn-1"}
        assert all(row["record_id"] is None for row in writes_before.values())
        assert all(row["record_id"] is None for row in messages_before.values())
        for i, write_id in enumerate(order):
            assert writes_before[write_id]["source_id"] == intent["source_id"]
            assert messages_before[f"turn-{i}"]["write_id"] == write_id
            assert messages_before[f"turn-{i}"]["intent_id"] == intent["intent_id"]
        prefix = list(db.records.find({}, {"_id": 1}))
        assert len(prefix) == (0 if mode == "intake_accept" else 1)
        if mode == "intake_prefix":
            assert prefix[0]["_id"] == barrier["record_id"]
            assert db.events.count_documents({"kind": "memory.write"}) == 1
        evidence["observations"].append(
            {
                "boundary": mode,
                "intent_id": intent["intent_id"],
                "status": intent["status"],
                "prefix_ids": [r["_id"] for r in prefix],
                "write_ids": order,
                "message_write_ids": {mid: row["write_id"] for mid, row in messages_before.items()},
                "write_data_sha256": {
                    wid: hashlib.sha256(row["data"].encode()).hexdigest()
                    for wid, row in writes_before.items()
                },
            }
        )
        evidence["kill"] = child.kill()
    finally:
        child.close()
    recovery = Child("intake_recover", db.name, url, data_dir)
    try:
        result = recovery.result()
    finally:
        recovery.close()
    ids = result["ids"]
    assert len(ids) == 2 and len(set(ids)) == 2
    assert set(r["_id"] for r in db.records.find({}, {"_id": 1})) == set(ids)
    assert set(r["_id"] for r in prefix) <= set(ids)
    assert db.records.count_documents({}) == 2
    assert db.events.count_documents({"kind": "memory.write"}) == 2
    assert len({r["event_id"] for r in db.events.find({}, {"event_id": 1})}) == 2
    assert db.intake_intent.count_documents({}) == 1
    assert db.intake_message_identity.count_documents({}) == 2
    settled = _one(db, "intake_intent")
    assert settled["status"] == "applied" and settled["intent_id"] == intent["intent_id"]
    assert settled["source_id"] == intent["source_id"]
    settled_manifest = json.loads(settled["required_derivation"])
    assert settled_manifest["source_write_ids"] == order
    assert settled_manifest["source_record_ids"] == ids
    writes_after = {row["write_id"]: row for row in db.intake_write.find({})}
    messages_after = {row["message_id"]: row for row in db.intake_message_identity.find({})}
    assert set(writes_after) == set(writes_before)
    assert set(messages_after) == set(messages_before)
    for i, write_id in enumerate(order):
        before_write, after_write = writes_before[write_id], writes_after[write_id]
        before_message = messages_before[f"turn-{i}"]
        after_message = messages_after[f"turn-{i}"]
        assert after_write["record_id"] == ids[i]
        assert after_write["source_id"] == before_write["source_id"]
        assert after_write["data"] == before_write["data"]
        assert after_message["record_id"] == ids[i]
        assert all(
            after_message[key] == before_message[key]
            for key in (
                "message_id",
                "conversation_id",
                "session_id",
                "intent_id",
                "write_id",
                "data",
            )
        )
        record = db.records.find_one({"_id": ids[i]})
        assert record is not None
        source_message = json.loads(record["doc"])["source"]["message"]
        assert source_message["message_id"] == f"turn-{i}"
    retry = Child("intake_recover", db.name, url, data_dir)
    try:
        retried = retry.result()
    finally:
        retry.close()
    assert retried["ids"] == ids
    assert db.records.count_documents({}) == 2
    assert db.events.count_documents({"kind": "memory.write"}) == 2
    assert db.intake_intent.count_documents({}) == 1
    assert db.intake_message_identity.count_documents({}) == 2
    assert {row["write_id"]: row["record_id"] for row in db.intake_write.find({})} == {
        write_id: ids[i] for i, write_id in enumerate(order)
    }
    evidence["observations"].append(
        {
            "reopened_ids": ids,
            "retried_ids": retried["ids"],
            "status": settled["status"],
            "records": 2,
            "events": 2,
            "message_identities": 2,
        }
    )


def test_outbox_claim_kill_progress_hole_and_stale_epoch(database: Any) -> None:
    db, url, data_dir, evidence = database
    evidence["scenario"] = "outbox_claim"
    child = Child("outbox_claim", db.name, url, data_dir)
    try:
        barrier = child.barrier("outbox_claim")
        job = _one(db, "outbox_job")
        progress = _one(db, "outbox_progress")
        assert job["state"] == "running" and job["epoch"] == barrier["epoch"]
        assert progress["watermark"] == -1 and progress["target_offset"] == 2
        assert sorted(r["offset"] for r in db.outbox.find({})) == [0, 1, 2]
        evidence["observations"].append(
            {
                "boundary": "claim",
                "epoch": job["epoch"],
                "watermark": -1,
                "target": 2,
                "offsets": [0, 1, 2],
            }
        )
        evidence["kill"] = child.kill()
    finally:
        child.close()
    recovery = Child(
        "outbox_recover_claim", db.name, url, data_dir, stale_epoch=int(barrier["epoch"])
    )
    try:
        result = recovery.result()
    finally:
        recovery.close()
    assert result["epoch"] > barrier["epoch"]
    assert result["watermark"] == 2 and result["target"] is None
    assert result["jobs"] == 1
    assert [(h["offset"], h["reason"]) for h in result["holes"]] == [(1, "raised")]
    assert _one(db, "outbox_job")["state"] == "succeeded"
    evidence["observations"].append(result)


@pytest.mark.parametrize("mode", ["outbox_authorize", "outbox_effect_complete"])
def test_outbox_effect_kill_erasure_or_replay(database: Any, mode: str) -> None:
    db, url, data_dir, evidence = database
    evidence["scenario"] = mode
    child = Child(mode, db.name, url, data_dir)
    try:
        barrier = child.barrier(mode)
        row = _one(db, "outbox_effect")
        assert row["effect_id"] == "effect-a"
        assert row["state"] == ("authorized" if mode == "outbox_authorize" else "complete")
        assert _one(db, "outbox_job")["state"] == "running"
        evidence["observations"].append(
            {
                "boundary": mode,
                "effect_state": row["state"],
                "job_state": "running",
                "epoch": barrier["epoch"],
            }
        )
        evidence["kill"] = child.kill()
    finally:
        child.close()
    if mode == "outbox_authorize":
        # This is a separate Mongo client from the killed worker; erasure is
        # committed while that worker is dead, before fresh-process replay.
        from memspine.runtime.outbox_mongo import MongoOutboxStore
        from memspine.schemas.durable.common import OwnerScope

        book = MongoOutboxStore(db)
        assert book.erase_source(
            OwnerScope(tenant="rm152", owner="crash", owner_kind="user"), "window", "source-a"
        )
        assert db.outbox_effect.count_documents({}) == 0
        assert (
            book.get_item(
                OwnerScope(tenant="rm152", owner="crash", owner_kind="user"), "window", 0
            )["record_ids"]
            == []
        )
        recovery_mode = "outbox_recover_erased"
    else:
        recovery_mode = "outbox_recover_effect"
    recovery = Child(recovery_mode, db.name, url, data_dir)
    try:
        result = recovery.result()
    finally:
        recovery.close()
    if mode == "outbox_authorize":
        assert result["refused"] == ["source-a"]
        assert result["effects"] == 0 and result["erased"] == ["source-a"]
        assert db.outbox_effect.count_documents({}) == 0
    else:
        assert result["replay"] == "complete" and result["effects"] == 1
        assert result["state"] == "succeeded"
        assert result["watermark"] == 0 and result["target"] is None
        assert db.outbox_effect.count_documents({}) == 1
    evidence["observations"].append(result)


def test_uncommitted_transaction_rolls_back_after_kill(database: Any) -> None:
    db, url, data_dir, evidence = database
    evidence["scenario"] = "outbox_rollback"
    child = Child("outbox_rollback", db.name, url, data_dir)
    try:
        child.barrier("outbox_rollback")
        # The worker has inserted within its open Mongo transaction. A
        # separate client must still see no committed effect before the kill.
        assert db.outbox_effect.count_documents({}) == 0
        evidence["observations"].append({"boundary": "open_transaction", "visible_effects": 0})
        evidence["kill"] = child.kill()
    finally:
        child.close()
    recovery = Child("outbox_rollback_recover", db.name, url, data_dir)
    try:
        result = recovery.result()
    finally:
        recovery.close()
    assert result["effects"] == 0 and db.outbox_effect.count_documents({}) == 0
    evidence["observations"].append(result)


def test_noncrash_intake_and_outbox_controls(database: Any) -> None:
    db, url, data_dir, evidence = database
    evidence["scenario"] = "noncrash_controls"
    first = Child("intake_recover", db.name, url, data_dir)
    try:
        intake = first.result()
    finally:
        first.close()
    assert len(intake["ids"]) == 2 and db.records.count_documents({}) == 2
    again = Child("intake_recover", db.name, url, data_dir)
    try:
        retry = again.result()
    finally:
        again.close()
    assert retry["ids"] == intake["ids"] and db.records.count_documents({}) == 2
    control = Child("outbox_control", db.name, url, data_dir)
    try:
        job = control.result()
    finally:
        control.close()
    assert job["state"] == "succeeded" and job["watermark"] == 0
    assert job["jobs"] == 1 and db.outbox_job.count_documents({}) == 1
    evidence["observations"].extend((intake, retry, job))


def test_negative_startup_and_barrier_cleanup(
    database: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, url, data_dir, evidence = database
    evidence["scenario"] = "negative_cleanup"
    with pytest.raises(AssertionError):
        Child("bad_startup", db.name, url, data_dir)
    assert len(CLEANUPS[db.name]) == 1
    assert CLEANUPS[db.name][0]["runtime_exit"] == 0xE152
    with pytest.raises(AssertionError, match="barrier absent"):
        Child("bad_nohello", db.name, url, data_dir)
    assert len(CLEANUPS[db.name]) == 2
    child = Child("bad_barrier", db.name, url, data_dir)
    try:
        with pytest.raises(AssertionError, match="barrier absent"):
            child.barrier("missing", timeout=2)
    finally:
        child.close()
    assert len(CLEANUPS[db.name]) == 3
    assert all(row["runtime_exit"] == 0xE152 for row in CLEANUPS[db.name])
    decoy = subprocess.Popen(
        [
            sys._base_executable,
            "-u",
            "-c",
            "import os,sys;print(os.getpid(),flush=True);sys.stdin.readline()",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        assert decoy.stdout is not None
        decoy_pid = int(decoy.stdout.readline().strip())
        assert decoy_pid == decoy.pid
        original = _runtime_handle
        spoof_open_attempts: list[int] = []

        def guarded_handle(pid: int, *, terminate: bool = True) -> int:
            if pid == decoy_pid:
                spoof_open_attempts.append(pid)
                raise AssertionError("decoy process handle must never open")
            return original(pid, terminate=terminate)

        monkeypatch.setattr("test_rm152_crash_process._runtime_handle", guarded_handle)
        with pytest.raises(AssertionError):
            Child("bad_spoof_hello", db.name, url, data_dir, spoof_pid=decoy_pid)
        assert spoof_open_attempts == [] and decoy.poll() is None
        assert len(CLEANUPS[db.name]) == 4
        evidence["observations"].append(
            {
                "spoofed_decoy_pid": decoy_pid,
                "decoy_survived": True,
                "decoy_handle_open_attempts": 0,
            }
        )
    finally:
        if decoy.poll() is None:
            decoy.kill()
        decoy.wait(timeout=10)
        if decoy.stdin is not None:
            decoy.stdin.close()
        if decoy.stdout is not None:
            decoy.stdout.close()
    assert db.list_collection_names() == []
