"""Native Mongo + Temporal process-death acceptance for the public window path.

Create an ownership manifest with ``python this_file.py --manifest``. The native
gate consumes only that predeclared manifest after root coordinates its exact
Mongo databases, Temporal workflow IDs, and worker processes.
"""

from __future__ import annotations

import asyncio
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
WORKER = Path(__file__).with_name("rm152_temporal_worker.py")
PYTHON = Path(r"C:\Users\hembad\.codex\pa113-envs\candidate-aed6cbf3-refresh\Scripts\python.exe")
MAIN = Path(r"C:\Users\hembad\Documents\GitHub\memspine-restructure")
OWNED_PROJECT = "memspine-rm136-af88042ce6ae"
NATIVE = os.environ.get("RM152_TEMPORAL_NATIVE") == "1"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _crash_protocol() -> Any:
    """Reuse the reviewed OS handle/PID/creation-time proof without editing it."""
    path = Path(__file__).with_name("test_rm152_crash_process.py")
    spec = importlib.util.spec_from_file_location("rm152_reviewed_crash_protocol", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.WORKER = WORKER
    return module


def _owned() -> tuple[str, str, str, int, int]:
    protocol = _crash_protocol()
    old_root = os.environ.get("MEMSPINE_TEST_OWNED_STACK_ROOT")
    os.environ["MEMSPINE_TEST_OWNED_STACK_ROOT"] = str(MAIN)
    try:
        (project, owner, mongo_port), _url = protocol._owned()
    finally:
        if old_root is None:
            os.environ.pop("MEMSPINE_TEST_OWNED_STACK_ROOT", None)
        else:
            os.environ["MEMSPINE_TEST_OWNED_STACK_ROOT"] = old_root
    assert project == OWNED_PROJECT
    path = MAIN / "scripts" / "local_services.py"
    assert _sha(path) == "e6e3e24dff67d5ba2a375c79d6e051c910de9e1a66cdf22ece3c602c511234f1"
    spec = importlib.util.spec_from_file_location("rm152_temporal_main_services", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert Path(module.ROOT).resolve(strict=True) == MAIN.resolve(strict=True)
    state = module.load_state()
    assert state is not None and state["project"] == project and state["owner"] == owner
    assert len(module.owned_containers(state)) >= 2
    temporal_port = module.ports_for(state)["TEMPORAL"]
    temporal_ids = module.run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--filter",
            "label=com.docker.compose.service=temporal",
            "--format",
            "{{.ID}}",
        ]
    ).stdout.split()
    assert len(temporal_ids) == 1
    inspected = (
        module.run(
            [
                "docker",
                "inspect",
                "--format",
                '{{index .Config.Labels "com.docker.compose.project"}}|'
                '{{index .Config.Labels "com.docker.compose.service"}}|'
                '{{index .Config.Labels "memspine.rm136.owner"}}|'
                "{{.State.Status}}|{{json .NetworkSettings.Ports}}",
                temporal_ids[0],
            ]
        )
        .stdout.strip()
        .split("|", 4)
    )
    assert inspected[:4] == [project, "temporal", owner, "running"]
    assert json.loads(inspected[4]).get("7233/tcp") == [
        {"HostIp": "127.0.0.1", "HostPort": str(temporal_port)}
    ]
    assert mongo_port == 53090 and temporal_port == 53092
    return project, owner, _url, mongo_port, temporal_port


def _configuration(
    case_dir: Path, token: str, database: str, mongo_url: str, temporal_port: int
) -> dict[str, Any]:
    return {
        "deployment": {"id": f"rm152-temporal-{token}", "data_dir": str(case_dir / "data")},
        "storage": {
            "records": {"provider": "mongodb", "settings": {"url": mongo_url, "database": database}}
        },
        "model": {"embedding": {"provider": "hash", "settings": {}}},
        "memories": {"episodic": {"enabled": True}, "semantic": {"enabled": True}},
        "write": {
            "online_extractor": True,
            "window_extract": "facts",
            "window_async": False,
            "window_idle_s": 0.0,
            "window_max_turns": 64,
        },
        "workers": {
            "outbox": True,
            "transport": "inline",
            "runner": "temporal",
            "temporal": {
                "address": f"127.0.0.1:{temporal_port}",
                "namespace": "default",
                "task_queue": f"rm152-temporal-{token}",
                "deployment_id": f"rm152-temporal-{token}",
                "workflow_timeout_s": 1200,
                "activity_timeout_s": 30,
                "retry_max_attempts": 8,
            },
            "resonate": {
                "journal_path": str(case_dir / "journal.sqlite"),
                "task_timeout_s": 20,
                "step_timeout_s": 15,
                "step_lease_s": 90,
            },
        },
    }


def _fingerprint(config: dict[str, Any]) -> str:
    from memspine.config.loader import load_config
    from memspine.config.schema.root import freeze_effective_config
    from memspine.workers.temporal_runner import _configuration_fingerprint

    resolved = load_config(template="core", env=os.environ, overrides=config)
    return _configuration_fingerprint(freeze_effective_config(resolved.config))


def make_manifest() -> Path:
    import memspine
    from memspine.runtime.temporal_outbox import outbox_workflow_id
    from memspine.schemas.durable.common import OwnerScope

    assert (
        Path(memspine.__file__)
        .resolve(strict=True)
        .is_relative_to((ROOT / "src").resolve(strict=True))
    )
    project, owner, mongo_url, mongo_port, temporal_port = _owned()
    batch = uuid.uuid4().hex
    base = Path(tempfile.gettempdir()) / f"rm152-temporal-acceptance-{batch}"
    base.mkdir(parents=True, exist_ok=False)
    cases = []
    for mode in ("control", "claim", "effect"):
        token = uuid.uuid4().hex
        database = f"rm152_temporal_{token}"
        namespace = f"rm152-temporal-{token}"
        case_dir = base / mode
        case_dir.mkdir()
        config = _configuration(case_dir, token, database, mongo_url, temporal_port)
        config_path = case_dir / "config.json"
        config_path.write_text(json.dumps(config, sort_keys=True), encoding="utf-8")
        fingerprint = _fingerprint(config)
        scope = OwnerScope(tenant="default", owner=namespace, owner_kind="user")
        workflow_ids = {
            stage: outbox_workflow_id(
                config["workers"]["temporal"]["deployment_id"], scope, stage, fingerprint
            )
            for stage in ("window.discovery", "window")
        }
        cases.append(
            {
                "mode": mode,
                "token": token,
                "database": database,
                "sentinel_database": database + "_owner",
                "namespace": namespace,
                "deployment_id": config["deployment"]["id"],
                "task_queue": config["workers"]["temporal"]["task_queue"],
                "config_path": str(config_path),
                "config_sha256": _sha(config_path),
                "config_fingerprint": fingerprint,
                "case_dir": str(case_dir),
                "sentinel": uuid.uuid4().hex,
                "workflow_ids": workflow_ids,
                "cleanup_allowlist": list(workflow_ids.values()),
                "cleanup_databases": [database, database + "_owner"],
            }
        )
    manifest = {
        "batch": batch,
        "project": project,
        "owner": owner,
        "mongo_port": mongo_port,
        "temporal_port": temporal_port,
        "temporal_namespace": "default",
        "main_launcher_sha256": _sha(MAIN / "scripts" / "local_services.py"),
        "candidate_commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "source_tree": subprocess.check_output(
            ["git", "rev-parse", "HEAD:src"], cwd=ROOT, text=True
        ).strip(),
        "worker_sha256": _sha(WORKER),
        "controller_sha256": _sha(Path(__file__)),
        "allow_terminate_exact_verified_runs_after_cancel_timeout": True,
        "fixture": {
            "messages": [
                {"message_id": "turn-0", "sender": "Mira", "content": "I work for Acme."},
                {"message_id": "turn-1", "sender": "Noor", "content": "I work for Beta."},
                {"message_id": "turn-2", "sender": "Tomasz", "content": "I work for Delta."},
            ],
            "required_first_fact": "Mira employed_by Acme",
            "first_fact_window_offset": 0,
            "facts": [
                {
                    "content": "Mira employed_by Acme",
                    "message_id": "turn-0",
                    "quote": "I work for Acme.",
                },
                {
                    "content": "Noor employed_by Beta",
                    "message_id": "turn-1",
                    "quote": "I work for Beta.",
                },
                {
                    "content": "Tomasz employed_by Delta",
                    "message_id": "turn-2",
                    "quote": "I work for Delta.",
                },
            ],
            "source_version": 1,
            "effect_layers_per_window": ["facts", "unresolved", "annotations"],
            "effect_layers_per_closed": ["facts", "unresolved"],
            "llm_roles": [],
        },
        "cases": cases,
    }
    manifest_path = base / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    return manifest_path


class Child:
    def __init__(self, case: dict[str, Any], mode: str, mongo_url: str, audit: Path) -> None:
        self.protocol = _crash_protocol()
        self.case = case
        self.mode = mode
        self.audit = audit
        env = os.environ.copy()
        env.update(
            {
                "PYTHONPATH": str(ROOT / "src"),
                "MEMSPINE_TEST_MONGO_URL": mongo_url,
                "MEMSPINE_TEST_MONGO_OWNED": "1",
                "RM152_TEMPORAL_CONFIG": case["config_path"],
                "RM152_TEMPORAL_NAMESPACE": case["namespace"],
                "RM152_TEMPORAL_SOURCE_ROOT": str(ROOT / "src"),
                "RM152_TEMPORAL_IMPORT_AUDIT": str(self.audit),
            }
        )
        self.process = subprocess.Popen(
            [str(PYTHON), "-u", str(WORKER), mode, case["database"]],
            cwd=ROOT,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert self.process.stdout is not None
        self.lines: queue.Queue[str] = queue.Queue()
        self.reader = threading.Thread(
            target=self.protocol._read_line, args=(self.process.stdout, self.lines), daemon=True
        )
        self.reader.start()
        self.handle: int | None = None
        try:
            launcher = self.protocol._process_record(self.process.pid)
            assert launcher is not None
            self.launcher_created = str(launcher["CreationDate"])
            hello = self.next(timeout=20)
            assert hello["hello"] is True
            self.handle, self.identity = self.protocol._validated_runtime_handle(
                self.process, int(hello["pid"]), mode, case["database"], self.launcher_created
            )
            self.import_row = self.next(timeout=60)
            assert self.import_row["pid"] == hello["pid"]
            assert (
                Path(self.import_row["import_proof"])
                .resolve(strict=True)
                .is_relative_to((ROOT / "src").resolve(strict=True))
            )
            self.send("continue")
        except BaseException:
            self.close()
            raise

    def send(self, value: str) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(value + "\n")
        self.process.stdin.flush()

    def next(self, timeout: float = 1200) -> dict[str, Any]:
        return self.protocol._next_json(self.lines, self.process, timeout=timeout)

    def kill(self) -> dict[str, Any]:
        assert self.handle is not None
        self.protocol._verify_retained_runtime(
            self.process,
            self.handle,
            self.identity,
            self.mode,
            self.case["database"],
            self.launcher_created,
        )
        proof = self.protocol._kill_runtime(
            self.identity["pid"], self.identity["parent_pid"], self.process, self.handle
        )
        return {**proof, "creation_ticks": self.identity["creation_ticks"]}

    def close(self) -> None:
        if self.process.poll() is None:
            if self.handle is not None:
                self.kill()
            else:
                descendant = self.protocol._owned_descendant(
                    self.process, (str(WORKER), self.case["database"])
                )
                if descendant is not None:
                    launcher_created = getattr(self, "launcher_created", None)
                    if launcher_created is None:
                        launcher = self.protocol._process_record(self.process.pid)
                        assert launcher is not None
                        launcher_created = str(launcher["CreationDate"])
                    handle, identity = self.protocol._validated_runtime_handle(
                        self.process, descendant, self.mode, self.case["database"], launcher_created
                    )
                    try:
                        self.protocol._verify_retained_runtime(
                            self.process,
                            handle,
                            identity,
                            self.mode,
                            self.case["database"],
                            launcher_created,
                        )
                        self.protocol._kill_runtime(
                            descendant, identity["parent_pid"], self.process, handle
                        )
                    finally:
                        self.protocol._close_handle(handle)
                else:
                    self.process.kill()
                    self.process.wait(timeout=10)
        for pipe in (self.process.stdin, self.process.stdout):
            if pipe is not None:
                pipe.close()
        self.reader.join(timeout=5)
        if self.handle is not None:
            self.protocol._close_handle(self.handle)
            self.handle = None


async def _history_async(
    client: Any, case: dict[str, Any], stage: str, run_id: str | None = None
) -> dict[str, Any]:
    from temporalio.api.enums.v1 import EventType, PendingActivityState

    handle = client.get_workflow_handle(case["workflow_ids"][stage], run_id=run_id)
    description = await handle.describe()
    assert description.id == case["workflow_ids"][stage]
    assert description.run_id == (run_id or description.run_id)
    assert description.namespace == "default"
    assert description.workflow_type == "memspine.outbox.drain"
    assert description.task_queue == case["task_queue"]
    history = await handle.fetch_history()
    events = []
    input_identity: dict[str, Any] | None = None
    first_execution_run_id: str | None = None
    for event in history.events:
        kind = EventType.Name(event.event_type)
        row: dict[str, Any] = {"id": event.event_id, "type": kind}
        if kind == "EVENT_TYPE_WORKFLOW_EXECUTION_STARTED":
            attr = event.workflow_execution_started_event_attributes
            row["task_queue"] = attr.task_queue.name
            assert len(attr.input.payloads) >= 1
            request = json.loads(attr.input.payloads[0].data)
            input_identity = {
                key: request[key]
                for key in (
                    "deployment_id",
                    "config_fingerprint",
                    "tenant",
                    "owner",
                    "owner_kind",
                    "stage",
                )
            }
            assert input_identity == {
                "deployment_id": case["deployment_id"],
                "config_fingerprint": case["config_fingerprint"],
                "tenant": "default",
                "owner": case["namespace"],
                "owner_kind": "user",
                "stage": stage,
            }
            first_execution_run_id = attr.first_execution_run_id or description.run_id
        elif kind == "EVENT_TYPE_ACTIVITY_TASK_SCHEDULED":
            attr = event.activity_task_scheduled_event_attributes
            row.update(
                activity_id=attr.activity_id,
                activity_type=attr.activity_type.name,
                task_queue=attr.task_queue.name,
            )
        elif kind == "EVENT_TYPE_ACTIVITY_TASK_STARTED":
            attr = event.activity_task_started_event_attributes
            row.update(
                scheduled_event_id=attr.scheduled_event_id,
                attempt=attr.attempt,
                identity=attr.identity,
            )
        events.append(row)
    assert input_identity is not None and first_execution_run_id is not None
    pending = [
        {
            "activity_id": row.activity_id,
            "activity_type": row.activity_type.name,
            "state": PendingActivityState.Name(row.state),
            "attempt": row.attempt,
            "last_worker_identity": row.last_worker_identity,
            "last_started": row.HasField("last_started_time"),
        }
        for row in description.raw_description.pending_activities
    ]
    return {
        "workflow_id": case["workflow_ids"][stage],
        "run_id": description.run_id,
        "first_execution_run_id": first_execution_run_id,
        "input_identity": input_identity,
        "status": description.status.name,
        "events": events,
        "pending_activities": pending,
    }


def _history(
    case: dict[str, Any], *, stage: str = "window", run_id: str | None = None
) -> dict[str, Any]:
    from temporalio.client import Client

    async def inspect() -> dict[str, Any]:
        client = await Client.connect(
            f"127.0.0.1:{_manifest()['temporal_port']}", namespace="default"
        )
        return await _history_async(client, case, stage, run_id=run_id)

    return asyncio.run(inspect())


def _await_owned_workflow(
    case: dict[str, Any], run_id: str, first_execution_run_id: str, timeout_s: float = 1050
) -> dict[str, Any]:
    """Keep the replacement polling until the exact owned Temporal run settles."""
    from temporalio.client import Client

    async def wait() -> dict[str, Any]:
        client = await Client.connect(
            f"127.0.0.1:{_manifest()['temporal_port']}", namespace="default"
        )
        before = await _history_async(client, case, "window", run_id=run_id)
        assert before["first_execution_run_id"] == first_execution_run_id
        handle = client.get_workflow_handle(
            case["workflow_ids"]["window"],
            run_id=run_id,
            first_execution_run_id=first_execution_run_id,
        )
        result = await asyncio.wait_for(handle.result(), timeout=timeout_s)
        assert isinstance(result, dict)
        return result

    return asyncio.run(wait())


def _cleanup_temporal(
    case: dict[str, Any], allow_terminate: bool, expected_runs: dict[str, str]
) -> list[dict[str, Any]]:
    """Cancel only verified run IDs of the two predeclared workflow identities."""
    from temporalio.client import Client
    from temporalio.service import RPCError, RPCStatusCode

    async def clean() -> list[dict[str, Any]]:
        client = await Client.connect(
            f"127.0.0.1:{_manifest()['temporal_port']}", namespace="default"
        )
        outcomes: list[dict[str, Any]] = []
        for stage in ("window.discovery", "window"):
            wid = case["workflow_ids"][stage]
            assert wid in case["cleanup_allowlist"]
            try:
                # A unique predeclared ID may never have started. Verification is
                # mandatory before any mutation of a found execution.
                history = await _history_async(client, case, stage)
            except RPCError as exc:
                if exc.status == RPCStatusCode.NOT_FOUND:
                    outcomes.append({"workflow_id": wid, "status": "ABSENT"})
                    continue
                raise
            run_id = history["run_id"]
            if stage in expected_runs:
                assert run_id == expected_runs[stage], "owned run changed before cleanup"
            handle = client.get_workflow_handle(
                wid, run_id=run_id, first_execution_run_id=history["first_execution_run_id"]
            )
            status = history["status"]
            if status == "RUNNING":
                await handle.cancel(reason="RM-152 owned acceptance cleanup")
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline:
                    await asyncio.sleep(2)
                    current = await _history_async(client, case, stage, run_id=run_id)
                    status = current["status"]
                    if status != "RUNNING":
                        break
                if status == "RUNNING" and allow_terminate:
                    await handle.terminate(reason="RM-152 exact verified run cleanup")
                    current = await _history_async(client, case, stage, run_id=run_id)
                    status = current["status"]
            outcomes.append(
                {
                    "workflow_id": wid,
                    "run_id": run_id,
                    "first_execution_run_id": history["first_execution_run_id"],
                    "status": status,
                }
            )
        return outcomes

    return asyncio.run(clean())


def _manifest() -> dict[str, Any]:
    path = Path(os.environ["RM152_TEMPORAL_MANIFEST"]).resolve(strict=True)
    if NATIVE:
        assert _sha(path) == os.environ["RM152_TEMPORAL_MANIFEST_SHA256"].lower()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert (
        data["candidate_commit"]
        == subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    )
    assert data["worker_sha256"] == _sha(WORKER)
    assert data["controller_sha256"] == _sha(Path(__file__))
    assert data["project"] == OWNED_PROJECT
    return data


def _finish_case(
    case: dict[str, Any],
    manifest: dict[str, Any],
    receipt: dict[str, Any],
    sentinel_collection: Any,
    client: Any,
    project: str,
    owner: str,
    passed: bool,
    children: tuple[Child | None, ...],
    expected_runs: dict[str, str],
    expected_audits: tuple[Path, ...],
) -> list[BaseException]:
    """Always try exact Temporal cleanup, even if process or audit checks fail."""
    errors: list[BaseException] = []
    for child in children:
        if child is None:
            continue
        try:
            child.close()
        except BaseException as exc:
            errors.append(exc)

    evidence_path = Path(case["case_dir"]) / "receipt.json"
    receipt["imports"] = []
    receipt["expected_import_audits"] = [str(path) for path in expected_audits]
    if passed and len(expected_audits) != (1 if case["mode"] == "control" else 2):
        errors.append(AssertionError("successful case has the wrong number of child audits"))
    found_audits = set(Path(case["case_dir"]).glob("imports-*.json"))
    if found_audits != set(expected_audits):
        errors.append(AssertionError("owned child import audit set differs from expected paths"))
    for path in expected_audits:
        try:
            assert path.is_relative_to(Path(case["case_dir"]))
            audited = json.loads(path.read_text(encoding="utf-8"))
            assert audited["mismatches"] == []
            assert audited["modules"]
            source_root = (ROOT / "src").resolve(strict=True)
            assert all(
                Path(module_path).resolve(strict=True).is_relative_to(source_root)
                for module_path in audited["modules"].values()
            )
            receipt["imports"].append(
                {
                    "path": str(path),
                    "sha256": _sha(path),
                    "module_count": len(audited["modules"]),
                    "mismatches": audited["mismatches"],
                }
            )
        except BaseException as exc:
            errors.append(exc)
    try:
        receipt["worker_sha256_after"] = _sha(WORKER)
        receipt["controller_sha256_after"] = _sha(Path(__file__))
        assert receipt["worker_sha256_after"] == receipt["worker_sha256_before"]
        assert receipt["controller_sha256_after"] == receipt["controller_sha256_before"]
    except BaseException as exc:
        errors.append(exc)

    try:
        receipt["cleanup"] = _cleanup_temporal(
            case,
            manifest["allow_terminate_exact_verified_runs_after_cancel_timeout"],
            expected_runs,
        )
    except BaseException as exc:
        errors.append(exc)
        receipt["cleanup_error_type"] = type(exc).__name__
    terminal = (
        "cleanup" in receipt
        and {row["workflow_id"] for row in receipt["cleanup"]} == set(case["cleanup_allowlist"])
        and len(receipt["cleanup"]) == len(case["cleanup_allowlist"])
        and all(row["status"] not in {"RUNNING", "ABSENT_UNVERIFIED"} for row in receipt["cleanup"])
    )
    if not terminal:
        errors.append(RuntimeError("exact owned Temporal cleanup is unverified or nonterminal"))
    if passed and terminal and any(row["status"] != "COMPLETED" for row in receipt["cleanup"]):
        errors.append(RuntimeError("successful case requires completed owned workflows"))

    try:
        sentinel = sentinel_collection.find_one({"_id": "owner"})
        sentinel_ok = sentinel == {
            "_id": "owner",
            "token": case["sentinel"],
            "project": project,
            "database": case["database"],
        }
    except BaseException as exc:
        sentinel_ok = False
        errors.append(exc)
    receipt["sentinel_rechecked"] = sentinel_ok
    if not sentinel_ok:
        errors.append(RuntimeError("owned Mongo sentinel is absent or mismatched"))
    if passed and not errors and sentinel_ok:
        try:
            assert _owned()[:2] == (project, owner)
            assert case["cleanup_databases"] == [case["database"], case["sentinel_database"]]
            for exact_database in case["cleanup_databases"]:
                client.drop_database(exact_database)
        except BaseException as exc:
            errors.append(exc)
    remaining: list[str] | None = None
    try:
        remaining = [
            name for name in case["cleanup_databases"] if name in client.list_database_names()
        ]
        if passed and not errors and remaining:
            errors.append(RuntimeError("exact owned Mongo databases remain after cleanup"))
    except BaseException as exc:
        errors.append(exc)
    finally:
        try:
            client.close()
        except BaseException as exc:
            errors.append(exc)
    receipt["remaining_databases"] = remaining
    receipt["retained_database"] = remaining is None or bool(remaining)
    receipt["passed"] = passed and not errors and remaining == []
    receipt["cleanup_error_types"] = [type(exc).__name__ for exc in errors]
    evidence_path.write_text(
        json.dumps(receipt, indent=2, sort_keys=True, default=str), encoding="utf-8"
    )
    return errors


def test_cleanup_still_runs_after_process_and_import_audit_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed local audit cannot bypass exact-run Temporal cleanup."""
    audit = tmp_path / "imports-bad.json"
    audit.write_text(json.dumps({"modules": {}, "mismatches": ["foreign"]}), encoding="utf-8")
    called: list[str] = []

    class BrokenChild:
        def close(self) -> None:
            called.append("child")
            raise RuntimeError("owned child close failed")

    class FakeOwner:
        def find_one(self, _query: Any) -> dict[str, str]:
            return {
                "_id": "owner",
                "token": "token",
                "project": "project",
                "database": "rm152_temporal_test",
            }

    class FakeClient:
        def close(self) -> None:
            called.append("client")

        def drop_database(self, _name: str) -> None:
            raise AssertionError("failed case must retain Mongo evidence")

        def list_database_names(self) -> list[str]:
            return ["rm152_temporal_test", "rm152_temporal_test_owner"]

    def cleanup(_case: Any, _allowed: Any, _runs: Any) -> list[dict[str, str]]:
        called.append("temporal")
        return [{"workflow_id": "wf", "status": "CANCELED"}]

    monkeypatch.setattr(sys.modules[__name__], "_cleanup_temporal", cleanup)
    receipt: dict[str, Any] = {
        "worker_sha256_before": _sha(WORKER),
        "controller_sha256_before": _sha(Path(__file__)),
    }
    errors = _finish_case(
        {
            "mode": "control",
            "case_dir": str(tmp_path),
            "database": "rm152_temporal_test",
            "sentinel_database": "rm152_temporal_test_owner",
            "cleanup_databases": ["rm152_temporal_test", "rm152_temporal_test_owner"],
            "cleanup_allowlist": ["wf"],
            "sentinel": "token",
        },
        {"allow_terminate_exact_verified_runs_after_cancel_timeout": True},
        receipt,
        FakeOwner(),
        FakeClient(),
        "project",
        "owner",
        True,
        (BrokenChild(),),
        {},
        (audit,),
    )
    assert called == ["child", "temporal", "client"]
    assert len(errors) == 3
    saved = json.loads((tmp_path / "receipt.json").read_text(encoding="utf-8"))
    assert saved["retained_database"] is True
    assert saved["passed"] is False
    assert saved["cleanup"] == [{"workflow_id": "wf", "status": "CANCELED"}]
    assert saved["cleanup_error_types"] == ["RuntimeError", "AssertionError", "RuntimeError"]


@pytest.mark.parametrize(
    ("fault", "remaining"),
    [
        ("missing_sentinel", ["rm152_temporal_test", "rm152_temporal_test_owner"]),
        ("mismatched_sentinel", ["rm152_temporal_test", "rm152_temporal_test_owner"]),
        ("second_drop", ["rm152_temporal_test_owner"]),
        ("client_close", []),
        ("missing_audit", ["rm152_temporal_test", "rm152_temporal_test_owner"]),
    ],
)
def test_cleanup_faults_cannot_report_green(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, remaining: list[str]
) -> None:
    """Evidence is written after verified Temporal and Mongo cleanup, including close errors."""
    names = ["rm152_temporal_test", "rm152_temporal_test_owner"]
    audit = tmp_path / "imports-control-audit.json"
    if fault != "missing_audit":
        audit.write_text(
            json.dumps(
                {
                    "modules": {"memspine": str(ROOT / "src" / "memspine" / "__init__.py")},
                    "mismatches": [],
                }
            ),
            encoding="utf-8",
        )
    called: list[str] = []

    class Owner:
        def find_one(self, _query: Any) -> dict[str, str] | None:
            called.append("sentinel")
            if fault == "missing_sentinel":
                return None
            return {
                "_id": "owner",
                "token": "wrong" if fault == "mismatched_sentinel" else "token",
                "project": "project",
                "database": names[0],
            }

    class Client:
        def __init__(self) -> None:
            self.databases = names.copy()

        def drop_database(self, name: str) -> None:
            called.append("drop:" + name)
            if fault == "second_drop" and name == names[1]:
                raise RuntimeError("second exact drop failed")
            self.databases.remove(name)

        def list_database_names(self) -> list[str]:
            return self.databases.copy()

        def close(self) -> None:
            called.append("client")
            if fault == "client_close":
                raise RuntimeError("Mongo client close failed")

    def cleanup(_case: Any, _allowed: Any, _runs: Any) -> list[dict[str, str]]:
        called.append("temporal")
        return [{"workflow_id": "wf", "status": "COMPLETED"}]

    monkeypatch.setattr(sys.modules[__name__], "_cleanup_temporal", cleanup)
    monkeypatch.setattr(sys.modules[__name__], "_owned", lambda: ("project", "owner"))
    receipt: dict[str, Any] = {
        "worker_sha256_before": _sha(WORKER),
        "controller_sha256_before": _sha(Path(__file__)),
    }
    errors = _finish_case(
        {
            "mode": "control",
            "case_dir": str(tmp_path),
            "database": names[0],
            "sentinel_database": names[1],
            "cleanup_databases": names,
            "cleanup_allowlist": ["wf"],
            "sentinel": "token",
        },
        {"allow_terminate_exact_verified_runs_after_cancel_timeout": True},
        receipt,
        Owner(),
        Client(),
        "project",
        "owner",
        True,
        (),
        {},
        (audit,),
    )
    saved = json.loads((tmp_path / "receipt.json").read_text(encoding="utf-8"))
    assert errors and saved["passed"] is False
    assert saved["remaining_databases"] == remaining
    assert saved["retained_database"] is bool(remaining)
    assert called[0] == "temporal" and called[-1] == "client"
    if fault in {"missing_sentinel", "mismatched_sentinel", "missing_audit"}:
        assert not any(value.startswith("drop:") for value in called)


def test_worker_command_wait_keeps_asyncio_worker_loop_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replacement waiting for parent stop still services Temporal tasks."""
    spec = importlib.util.spec_from_file_location("rm152_temporal_command_probe", WORKER)
    assert spec is not None and spec.loader is not None
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    started = threading.Event()
    release = threading.Event()

    class GateInput:
        def readline(self) -> str:
            started.set()
            assert release.wait(timeout=5)
            return "stop\n"

    monkeypatch.setattr(sys, "stdin", GateInput())

    async def probe() -> None:
        try:
            command = asyncio.create_task(worker.control_line())
            assert await asyncio.to_thread(started.wait, 2)
            heartbeat = asyncio.Event()
            asyncio.get_running_loop().call_soon(heartbeat.set)
            await asyncio.wait_for(heartbeat.wait(), timeout=1)
            assert not command.done()
        finally:
            release.set()
        assert await command == "stop\n"

    asyncio.run(probe())


def _expected_effect_counts(
    scheduled: list[dict[str, Any]], fixture: dict[str, Any]
) -> dict[tuple[int, str], int]:
    """The rule-only window result contract for the three declared source turns."""
    assert fixture["effect_layers_per_window"] == ["facts", "unresolved", "annotations"]
    assert fixture["effect_layers_per_closed"] == ["facts", "unresolved"]
    assert [item["kind"] for item in scheduled] == ["window"] * 3 + ["closed"] * 3
    expected: dict[tuple[int, str], int] = {}
    for item in scheduled:
        layers = fixture[f"effect_layers_per_{item['kind']}"]
        for layer in layers:
            expected[(item["offset"], layer)] = int(item["kind"] == "window" and layer == "facts")
    assert len(expected) == 15
    return expected


def _assert_exact_effects(rows: list[dict[str, Any]], expected: dict[tuple[int, str], int]) -> None:
    actual = {(row["item_offset"], row["layer"]): row["result_count"] for row in rows}
    assert len(rows) == len(expected) and actual == expected
    assert all(row["state"] == "complete" for row in rows)
    assert len({row["effect_id"] for row in rows}) == len(rows)


def _assert_expected_facts(
    records: list[tuple[str, dict[str, Any]]],
    source_ids: list[str],
    fixture: dict[str, Any],
    owner: str,
) -> dict[str, str]:
    assert fixture["source_version"] == 1
    expected = fixture["facts"]
    assert expected == [
        {"content": "Mira employed_by Acme", "message_id": "turn-0", "quote": "I work for Acme."},
        {"content": "Noor employed_by Beta", "message_id": "turn-1", "quote": "I work for Beta."},
        {
            "content": "Tomasz employed_by Delta",
            "message_id": "turn-2",
            "quote": "I work for Delta.",
        },
    ]
    assert len(records) == 6
    raw = {record_id: doc for record_id, doc in records if doc["memory_type"] == "episodic"}
    assert set(raw) == set(source_ids)
    for offset, source_id in enumerate(source_ids):
        doc = raw[source_id]
        assert doc["content"] == fixture["messages"][offset]["content"]
        assert doc["version"] == fixture["source_version"]
        assert doc["source"]["message"]["message_id"] == expected[offset]["message_id"]
        assert doc["source"]["message"]["sender"]["id"] == fixture["messages"][offset]["sender"]
    facts = [(record_id, doc) for record_id, doc in records if doc["memory_type"] == "semantic"]
    assert len(facts) == len(expected)
    by_content = {doc["content"]: (record_id, doc) for record_id, doc in facts}
    assert set(by_content) == {row["content"] for row in expected}
    for offset, item in enumerate(expected):
        record_id, doc = by_content[item["content"]]
        source_id = source_ids[offset]
        assert doc["version"] == fixture["source_version"]
        assert doc["source"]["parents"] == [source_id]
        envelope = doc["fingerprint"]["envelope"]
        assert envelope["scope"] == {"tenant": "default", "owner": owner, "owner_kind": "user"}
        assert envelope["producer"]["kind"] == "rules"
        assert envelope["provenance"]["source_id"] == source_id
        assert envelope["provenance"]["source_version"] == fixture["source_version"]
        evidence = envelope["evidence"]
        assert len(evidence) == 1
        assert evidence[0]["role"] == "support"
        assert evidence[0]["turn"]["source_id"] == source_id
        assert evidence[0]["turn"]["source_version"] == fixture["source_version"]
        assert evidence[0]["span"] == {
            "start": 0,
            "end": len(item["quote"]),
            "quote": item["quote"],
        }
        assert raw[source_id]["content"] == item["quote"]
    return {item["content"]: by_content[item["content"]][0] for item in expected}


@pytest.mark.parametrize("mode", ["control", "claim", "effect"])
def test_public_temporal_worker_process_death(mode: str) -> None:
    if not NATIVE:
        pytest.skip("explicit root-coordinated native Temporal gate required")
    manifest = _manifest()
    assert manifest["fixture"]["messages"] == [
        {"message_id": "turn-0", "sender": "Mira", "content": "I work for Acme."},
        {"message_id": "turn-1", "sender": "Noor", "content": "I work for Beta."},
        {"message_id": "turn-2", "sender": "Tomasz", "content": "I work for Delta."},
    ]
    assert manifest["fixture"]["llm_roles"] == []
    case = next(row for row in manifest["cases"] if row["mode"] == mode)
    manifest_dir = Path(os.environ["RM152_TEMPORAL_MANIFEST"]).resolve(strict=True).parent
    case_dir = Path(case["case_dir"]).resolve(strict=True)
    assert case_dir.parent == manifest_dir and case_dir.name == mode
    assert case["database"] == "rm152_temporal_" + case["token"]
    assert case["sentinel_database"] == case["database"] + "_owner"
    import memspine

    parent_import = Path(memspine.__file__).resolve(strict=True)
    assert parent_import.is_relative_to((ROOT / "src").resolve(strict=True))
    project, owner, mongo_url, mongo_port, temporal_port = _owned()
    assert (project, owner, mongo_port, temporal_port) == (
        manifest["project"],
        manifest["owner"],
        manifest["mongo_port"],
        manifest["temporal_port"],
    )
    config_path = Path(case["config_path"]).resolve(strict=True)
    assert config_path.is_relative_to(Path(case["case_dir"]).resolve(strict=True))
    assert _sha(config_path) == case["config_sha256"]
    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert _fingerprint(config) == case["config_fingerprint"]
    assert config["workers"]["temporal"]["task_queue"] == case["task_queue"]
    db_name = case["database"]
    client: MongoClient[dict[str, Any]] = MongoClient(mongo_url, serverSelectionTimeoutMS=10000)
    db = client[db_name]
    sentinel_db = client[case["sentinel_database"]]
    receipt: dict[str, Any] = {
        "case": mode,
        "database": db_name,
        "sentinel_database": case["sentinel_database"],
        "workflow_id": case["workflow_ids"]["window"],
        "parent_import": str(parent_import),
        "source_tree": manifest["source_tree"],
        "worker_sha256_before": _sha(WORKER),
        "controller_sha256_before": _sha(Path(__file__)),
        "observations": [],
    }
    expected_runs: dict[str, str] = {}
    expected_audits: list[Path] = []

    def start_child(which: str) -> Child:
        audit = case_dir / f"imports-{which}-{uuid.uuid4().hex}.json"
        expected_audits.append(audit)
        return Child(case, which, mongo_url, audit)

    passed = False
    primary_error: BaseException | None = None
    first: Child | None = None
    replacement: Child | None = None
    try:
        assert db.list_collection_names() == []
        assert sentinel_db.list_collection_names() == []
        sentinel_db.rm152_owner.insert_one(
            {"_id": "owner", "token": case["sentinel"], "project": project, "database": db_name}
        )
        first = start_child(mode)
        assert first.next(timeout=120)["result"] == "ready"
        first.send("produce")
        accepted = first.next(timeout=180)
        assert accepted["result"] == "accepted"
        source_ids = accepted["ids"]
        assert len(source_ids) == 3 and len(set(source_ids)) == 3
        intent_rows = list(db.intake_intent.find({}))
        assert len(intent_rows) == 3 and all(row["status"] == "applied" for row in intent_rows)
        assert db.records.count_documents({"_id": {"$in": source_ids}}) == 3
        receipt["observations"].append(
            {"boundary": "accepted", "source_ids": source_ids, "intents": len(intent_rows)}
        )
        scheduled_barrier = first.next(timeout=180)
        assert scheduled_barrier["barrier"] == "scheduled"
        assert scheduled_barrier["stage"] == "window"
        assert scheduled_barrier["owner"] == case["namespace"]
        scheduled_rows = list(db.outbox.find({"stage": "window"}, sort=[("offset", 1)]))
        scheduled = [
            {
                "offset": row["offset"],
                "kind": json.loads(row["payload"])["kind"],
                "record_ids": json.loads(row["payload"]).get("record_ids"),
                "window_key": json.loads(row["payload"]).get("window_key"),
            }
            for row in scheduled_rows
        ]
        offsets = [row["offset"] for row in scheduled]
        assert offsets == list(range(len(scheduled)))
        windows = [row for row in scheduled if row["kind"] == "window"]
        closed = [row for row in scheduled if row["kind"] == "closed"]
        assert [row["record_ids"] for row in windows] == [[source] for source in source_ids]
        assert len(closed) == len(source_ids)
        assert all(row["record_ids"] is None for row in closed)
        expected_effects = _expected_effect_counts(scheduled, manifest["fixture"])
        assert db.outbox_effect.count_documents({"stage": "window"}) == 0
        preeffect_records = [(row["_id"], json.loads(row["doc"])) for row in db.records.find({})]
        assert {record_id for record_id, _ in preeffect_records} == set(source_ids)
        assert len(preeffect_records) == 3
        assert all(doc["memory_type"] == "episodic" for _, doc in preeffect_records)
        assert all(
            doc["version"] == manifest["fixture"]["source_version"] for _, doc in preeffect_records
        )
        sealed_top = offsets[-1]
        receipt["observations"].append(
            {
                "boundary": "scheduled_before_dispatch",
                "items": scheduled,
                "top": sealed_top,
                "effect_count": 0,
                "raw_record_ids": [record_id for record_id, _ in preeffect_records],
                "semantic_record_count": 0,
            }
        )
        first.send("continue")
        if mode == "control":
            assert first.next(timeout=120)["result"] == "flushed"
            history = _history(case)
            expected_runs["window"] = history["run_id"]
            assert history["status"] == "COMPLETED"
            assert any(
                row["type"] == "EVENT_TYPE_ACTIVITY_TASK_STARTED" for row in history["events"]
            )
            receipt["observations"].append(history)
            first.send("stop")
            assert first.process.wait(timeout=45) == 0
        else:
            barrier = first.next(timeout=180)
            assert barrier["barrier"] == mode and barrier["pid"] == first.identity["pid"]
            assert barrier["stage"] == "window"
            jobs = list(db.outbox_job.find({"stage": "window"}))
            matches = [row for row in jobs if row["_id"] == barrier["job_id"]]
            assert len(matches) == 1
            job = matches[0]
            assert job["_id"] == barrier["job_id"] and job["epoch"] == barrier["epoch"]
            assert job["state"] == "running" and job["owner"] == case["namespace"]
            assert sum(row["state"] == "running" for row in jobs) == 1
            progress = db.outbox_progress.find_one({"job_kind": "window"})
            assert progress is not None and progress["watermark"] == -1
            assert progress["target_offset"] == sealed_top
            items = list(db.outbox.find({"stage": "window"}, sort=[("offset", 1)]))
            assert [(row["offset"], json.loads(row["payload"])["kind"]) for row in items] == [
                (row["offset"], row["kind"]) for row in scheduled
            ]
            messages = list(db.intake_message_identity.find({}))
            assert len(messages) == 3
            assert {row["message_id"]: row["record_id"] for row in messages} == {
                f"turn-{offset}": source_ids[offset] for offset in range(3)
            }
            effects = list(db.outbox_effect.find({"stage": "window"}))
            if mode == "claim":
                assert effects == []
            else:
                first_window_effects = {
                    key: count
                    for key, count in expected_effects.items()
                    if key[0] == manifest["fixture"]["first_fact_window_offset"]
                }
                _assert_exact_effects(effects, first_window_effects)
                assert set(barrier["effect_ids"]) == {row["effect_id"] for row in effects}
                fact_effects = [row for row in effects if row["layer"] == "facts"]
                assert len(fact_effects) == 1
                assert (
                    fact_effects[0]["item_offset"]
                    == manifest["fixture"]["first_fact_window_offset"]
                )
                assert fact_effects[0]["result_count"] == 1
                semantic_before = [
                    (row["_id"], json.loads(row["doc"]))
                    for row in db.records.find({})
                    if json.loads(row["doc"])["memory_type"] == "semantic"
                ]
                first_fact = [
                    (record_id, doc)
                    for record_id, doc in semantic_before
                    if doc["content"] == manifest["fixture"]["required_first_fact"]
                ]
                assert len(first_fact) == 1
                first_fact_id = first_fact[0][0]
                assert first_fact[0][1]["source"]["parents"] == [source_ids[0]]
                first_fact_effect_id = fact_effects[0]["effect_id"]
                first_fact_result_count = fact_effects[0]["result_count"]
                fact_event_ids_before = [
                    row["event_id"] for row in db.events.find({"kind": "memory.write"})
                ]
                assert len(fact_event_ids_before) == len(set(fact_event_ids_before))
                first_fact_events = [
                    row
                    for row in db.events.find({"kind": "memory.write"})
                    if json.loads(row["payload"])["record"]["record_id"] == first_fact_id
                ]
                assert len(first_fact_events) == 1
                first_fact_event_id = first_fact_events[0]["event_id"]
            history = _history(case)
            expected_runs["window"] = history["run_id"]
            assert history["status"] == "RUNNING"
            scheduled = [
                row
                for row in history["events"]
                if row["type"] == "EVENT_TYPE_ACTIVITY_TASK_SCHEDULED"
            ]
            pending = history["pending_activities"]
            assert scheduled and len(pending) == 1
            assert scheduled[0]["activity_type"] == "memspine.outbox.drain_step"
            assert scheduled[0]["task_queue"] == case["task_queue"]
            assert pending[0]["activity_id"] == scheduled[0]["activity_id"]
            assert pending[0]["activity_type"] == "memspine.outbox.drain_step"
            assert pending[0]["state"] == "PENDING_ACTIVITY_STATE_STARTED"
            assert pending[0]["attempt"] >= 1 and pending[0]["last_started"]
            assert pending[0]["last_worker_identity"].split("@", 1)[0] == str(first.identity["pid"])
            receipt["observations"].append(
                {
                    "boundary": mode,
                    "job": job["_id"],
                    "epoch": job["epoch"],
                    "watermark": -1,
                    "offsets": offsets,
                    "job_rows": len(jobs),
                    "ordered_source_ids": source_ids,
                    "effect_states": [row["state"] for row in effects],
                    "first_fact_id": first_fact_id if mode == "effect" else None,
                    "first_fact_effect_id": first_fact_effect_id if mode == "effect" else None,
                    "first_fact_event_id": first_fact_event_id if mode == "effect" else None,
                    "first_fact_result_count": first_fact_result_count
                    if mode == "effect"
                    else None,
                    "fact_event_ids_before": fact_event_ids_before if mode == "effect" else [],
                    "temporal": history,
                }
            )
            receipt["kill"] = first.kill()
            dead_history = _history(case, run_id=history["run_id"])
            assert dead_history["status"] == "RUNNING"
            assert dead_history["first_execution_run_id"] == history["first_execution_run_id"]
            receipt["observations"].append({"boundary": "worker_dead", "temporal": dead_history})
            first.close()
            first = None
            replacement = start_child("replacement")
            assert replacement.next(timeout=1100)["result"] == "ready"
            workflow_result = _await_owned_workflow(
                case, history["run_id"], history["first_execution_run_id"]
            )
            receipt["observations"].append(
                {"boundary": "replacement_workflow_result", "result": workflow_result}
            )
            after = _history(case, run_id=history["run_id"])
            assert after["first_execution_run_id"] == history["first_execution_run_id"]
            assert after["status"] == "COMPLETED"
            replacement.send("stop")
            assert replacement.process.wait(timeout=45) == 0
            new_starts = [
                row for row in after["events"] if row["type"] == "EVENT_TYPE_ACTIVITY_TASK_STARTED"
            ]
            assert new_starts
            assert new_starts[-1]["attempt"] > pending[0]["attempt"]
            assert new_starts[-1]["identity"] != pending[0]["last_worker_identity"]
            assert db.outbox_job.find_one({"_id": job["_id"]})["epoch"] > job["epoch"]
            receipt["observations"].append({"boundary": "recovered", "temporal": after})
        settled = db.outbox_progress.find_one({"job_kind": "window"})
        assert settled is not None and settled["watermark"] == sealed_top
        assert settled["target_offset"] is None and settled["holes"] == []
        assert db.outbox_job.count_documents({"stage": "window", "state": "succeeded"}) >= 1
        effects_after = list(db.outbox_effect.find({"stage": "window"}))
        _assert_exact_effects(effects_after, expected_effects)
        all_records = [(row["_id"], json.loads(row["doc"])) for row in db.records.find({})]
        assert len({record_id for record_id, _ in all_records}) == len(all_records)
        fact_ids = _assert_expected_facts(
            all_records, source_ids, manifest["fixture"], case["namespace"]
        )
        if mode == "effect":
            assert fact_ids[manifest["fixture"]["required_first_fact"]] == first_fact_id
            first_fact_effects_after = [
                row
                for row in effects_after
                if row["item_offset"] == manifest["fixture"]["first_fact_window_offset"]
                and row["layer"] == "facts"
            ]
            assert len(first_fact_effects_after) == 1
            assert first_fact_effects_after[0]["effect_id"] == first_fact_effect_id
            assert first_fact_effects_after[0]["result_count"] == first_fact_result_count
            first_fact_events_after = [
                row
                for row in db.events.find({"kind": "memory.write"})
                if json.loads(row["payload"])["record"]["record_id"] == first_fact_id
            ]
            assert len(first_fact_events_after) == 1
            assert first_fact_events_after[0]["event_id"] == first_fact_event_id
            event_ids_after = [row["event_id"] for row in db.events.find({"kind": "memory.write"})]
            assert set(fact_event_ids_before) <= set(event_ids_after)
            assert len(event_ids_after) == len(set(event_ids_after))
        assert db.records.count_documents({"_id": {"$in": source_ids}}) == 3
        assert db.intake_intent.count_documents({}) == 3
        receipt["observations"].append(
            {
                "boundary": "settled",
                "watermark": sealed_top,
                "complete_effects": len(effects_after),
                "canonical_records": db.records.count_documents({}),
                "fact_ids": fact_ids,
                "exact_effect_counts": [
                    {"offset": offset, "layer": layer, "count": count}
                    for (offset, layer), count in sorted(expected_effects.items())
                ],
            }
        )
        passed = True
    except BaseException as exc:
        primary_error = exc
    finally:
        finish_errors = _finish_case(
            case,
            manifest,
            receipt,
            sentinel_db.rm152_owner,
            client,
            project,
            owner,
            passed and primary_error is None,
            (replacement, first),
            expected_runs,
            tuple(expected_audits),
        )
    if primary_error is not None:
        if finish_errors:
            primary_error.add_note(
                "Owned cleanup also reported: "
                + ", ".join(type(exc).__name__ for exc in finish_errors)
            )
        raise primary_error
    if finish_errors:
        raise ExceptionGroup("RM-152 owned cleanup failed", finish_errors)


if __name__ == "__main__" and sys.argv[1:] == ["--manifest"]:
    print(make_manifest())
