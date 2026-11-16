"""Owned PostgreSQL controls for claim/target progress serialization (RM-152)."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import create_engine, insert
from sqlalchemy.engine import URL, Connection, Engine

from memspine.runtime.jobs import JobBook, ManualClock
from memspine.runtime.outbox import SqlJobStore
from memspine.schemas.durable.common import OwnerScope
from memspine.services.storage.outbox_tables import outbox_progress

pytestmark = pytest.mark.skipif(
    not os.environ.get("MEMSPINE_TEST_OWNED_STACK_ROOT"),
    reason="set MEMSPINE_TEST_OWNED_STACK_ROOT to the owned stack root",
)


@dataclass(frozen=True)
class _PgInfo:
    port: int
    password: str
    raise_app: str


def _admin(info: _PgInfo) -> psycopg.Connection[tuple[Any, ...]]:
    return psycopg.connect(
        host="127.0.0.1",
        port=info.port,
        user="memspine_local",
        password=info.password,
        dbname="memspine_local",
        connect_timeout=3,
        autocommit=True,
    )


def _owned_postgres() -> tuple[int, str, str, str]:
    selected = Path(os.environ["MEMSPINE_TEST_OWNED_STACK_ROOT"]).resolve(strict=True)
    path = selected / "scripts" / "local_services.py"
    spec = importlib.util.spec_from_file_location("rm152_owned_local_services", path)
    assert spec is not None and spec.loader is not None
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    if Path(launcher.ROOT).resolve(strict=True) != selected:
        raise RuntimeError("owned launcher root mismatch")
    state = launcher.load_state()
    if state is None or Path(str(state["root"])).resolve(strict=True) != selected:
        raise RuntimeError("owned stack state absent or bound to another root")
    project, owner = str(state["project"]), str(state["owner"])
    port = launcher.ports_for(state)["POSTGRES"]
    ids = launcher.owned_containers(state)
    inspected = []
    for cid in ids:
        result = subprocess.run(
            ["docker", "inspect", cid], capture_output=True, text=True, check=True, timeout=10
        )
        inspected.extend(json.loads(result.stdout))
    matched = [
        c
        for c in inspected
        if c.get("Config", {}).get("Labels", {}).get("com.docker.compose.service") == "postgres"
    ]
    if len(matched) != 1:
        raise RuntimeError("owned PostgreSQL container is missing or ambiguous")
    container = matched[0]
    labels = container["Config"]["Labels"]
    bound = container["NetworkSettings"]["Ports"].get("5432/tcp")
    if (
        labels.get("com.docker.compose.project") != project
        or labels.get("memspine.rm136.owner") != owner
        or container["State"]["Status"] != "running"
        or bound != [{"HostIp": "127.0.0.1", "HostPort": str(port)}]
    ):
        raise RuntimeError("owned PostgreSQL identity or loopback binding changed")
    return port, str(state["password"]), project, owner


@pytest.fixture
def pg_stores() -> Iterator[tuple[SqlJobStore, SqlJobStore, _PgInfo]]:
    port, password, project, owner = _owned_postgres()
    name = f"rm152_target_{uuid.uuid4().hex}"
    assert re.fullmatch(r"rm152_target_[0-9a-f]{32}", name)
    marker = f"rm152-target:{project}:{owner}:{name}"
    info = _PgInfo(port, password, f"rm152_raise_{name[-20:]}")
    engines: list[Engine] = []
    stores: list[SqlJobStore] = []
    created = False
    try:
        with _admin(info) as admin:
            assert (
                admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone()
                is None
            )
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            created = True
            admin.execute(
                sql.SQL("COMMENT ON DATABASE {} IS {}").format(
                    sql.Identifier(name), sql.Literal(marker)
                )
            )
        url = URL.create(
            "postgresql+psycopg",
            username="memspine_local",
            password=password,
            host="127.0.0.1",
            port=port,
            database=name,
        )
        for role in ("claim", "raise"):
            engine = create_engine(
                url,
                connect_args={
                    "application_name": (
                        info.raise_app if role == "raise" else f"rm152_claim_{name[-20:]}"
                    ),
                    "options": "-c statement_timeout=12000",
                    "connect_timeout": 3,
                },
            )
            engines.append(engine)
            stores.append(SqlJobStore(engine, close_engine=False))
        stores[0].ensure_schema()
        yield stores[0], stores[1], info
    finally:
        for store in stores:
            store.close()
        for engine in engines:
            engine.dispose()
        if created:
            current_port, _, current_project, current_owner = _owned_postgres()
            if (current_port, current_project, current_owner) != (port, project, owner):
                raise RuntimeError("owned PostgreSQL endpoint changed before cleanup")
            with _admin(info) as admin:
                row = admin.execute(
                    "SELECT d.datname, shobj_description(d.oid, 'pg_database') "
                    "FROM pg_database d WHERE d.datname = %s",
                    (name,),
                ).fetchone()
                if row != (name, marker):
                    raise RuntimeError("owned database marker mismatch; refusing cleanup")
                admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
                assert (
                    admin.execute(
                        "SELECT 1 FROM pg_database WHERE datname = %s", (name,)
                    ).fetchone()
                    is None
                )


def _setup(store: SqlJobStore, owner: str) -> tuple[JobBook, ManualClock, OwnerScope, str]:
    clock = ManualClock(datetime(2026, 1, 1, tzinfo=UTC))
    scope = OwnerScope(tenant="rm152", owner=owner)
    book = JobBook(store, clock=clock)
    handle = book.enqueue(scope, "derive", 0)
    return book, clock, scope, handle.job_id


def _target(store: SqlJobStore, scope: OwnerScope) -> int | None:
    progress = store.get_progress(((scope.tenant, scope.owner, scope.owner_kind), "derive"))
    return None if progress is None else progress.target_offset


def _claim(store: SqlJobStore, clock: ManualClock, job_id: str) -> object:
    return store.claim_job("worker", clock(), clock() + timedelta(minutes=5), job_id=job_id)


def _thread(fn: Any, name: str) -> tuple[threading.Thread, dict[str, Any]]:
    result: dict[str, Any] = {}

    def run() -> None:
        try:
            result["value"] = fn()
        except BaseException as exc:
            result["error"] = exc

    thread = threading.Thread(target=run, name=name)
    thread.start()
    return thread, result


def _join(thread: threading.Thread, result: dict[str, Any]) -> Any:
    thread.join(15)
    assert not thread.is_alive(), f"{thread.name} exceeded bounded deadline"
    if "error" in result:
        raise result["error"]
    return result.get("value")


def _progress_select(statement: object) -> bool:
    sql_text = str(statement)
    return "outbox_progress.watermark, outbox_progress.target_offset" in sql_text and (
        "FROM outbox_progress" in sql_text
    )


def test_claim_holds_progress_lock_until_target_raise_merges(
    pg_stores: tuple[SqlJobStore, SqlJobStore, _PgInfo],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claim_store, raise_store, info = pg_stores
    _, clock, scope, job_id = _setup(claim_store, "existing")
    with claim_store.engine.begin() as conn:
        conn.execute(
            insert(outbox_progress).values(
                tenant=scope.tenant,
                owner=scope.owner,
                owner_kind=scope.owner_kind,
                job_kind="derive",
                watermark=-1,
                target_offset=0,
                holes="[]",
            )
        )
    selected = threading.Event()
    release = threading.Event()
    original = Connection.execute

    def gated(conn: Connection, statement: Any, *args: Any, **kwargs: Any) -> Any:
        result = original(conn, statement, *args, **kwargs)
        if threading.current_thread().name == "rm152-claim" and _progress_select(statement):
            selected.set()
            if not release.wait(10):
                raise TimeoutError("claim lock barrier timed out")
        return result

    monkeypatch.setattr(Connection, "execute", gated)
    claim, claim_result = _thread(lambda: _claim(claim_store, clock, job_id), "rm152-claim")
    raiser: threading.Thread | None = None
    raise_result: dict[str, Any] = {}
    try:
        assert selected.wait(10), "claim never locked progress row"
        raiser, raise_result = _thread(
            lambda: raise_store.raise_target(scope, "derive", 2), "rm152-raise"
        )
        with _admin(info) as admin:
            deadline = time.monotonic() + 8
            blocked = False
            while time.monotonic() < deadline:
                blocked_row = admin.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                    "WHERE application_name = %s AND cardinality(pg_blocking_pids(pid)) > 0)",
                    (info.raise_app,),
                ).fetchone()
                assert blocked_row is not None
                blocked = bool(blocked_row[0])
                if blocked:
                    break
                time.sleep(0.05)
            assert blocked, "target raise did not block on the claimed progress row"
    finally:
        release.set()
    assert _join(claim, claim_result) is not None
    assert raiser is not None
    _join(raiser, raise_result)
    assert _target(claim_store, scope) == 2


@pytest.mark.parametrize("winner", ["claim", "raise"])
def test_absent_progress_insert_conflict_retries_and_keeps_maximum(
    pg_stores: tuple[SqlJobStore, SqlJobStore, _PgInfo],
    monkeypatch: pytest.MonkeyPatch,
    winner: str,
) -> None:
    claim_store, raise_store, _ = pg_stores
    _, clock, scope, job_id = _setup(claim_store, f"absent-{winner}")
    assert _target(claim_store, scope) is None
    selected = {"claim": threading.Event(), "raise": threading.Event()}
    release = {"claim": threading.Event(), "raise": threading.Event()}
    original = Connection.execute

    def gated(conn: Connection, statement: Any, *args: Any, **kwargs: Any) -> Any:
        result = original(conn, statement, *args, **kwargs)
        role = threading.current_thread().name.removeprefix("rm152-")
        if role in selected and _progress_select(statement) and not selected[role].is_set():
            selected[role].set()
            if not release[role].wait(10):
                raise TimeoutError(f"{role} absent-row barrier timed out")
        return result

    monkeypatch.setattr(Connection, "execute", gated)
    claim, claim_result = _thread(lambda: _claim(claim_store, clock, job_id), "rm152-claim")
    raiser, raise_result = _thread(
        lambda: raise_store.raise_target(scope, "derive", 2), "rm152-raise"
    )
    try:
        assert selected["claim"].wait(10)
        assert selected["raise"].wait(10)
        release[winner].set()
        if winner == "claim":
            assert _join(claim, claim_result) is not None
        else:
            _join(raiser, raise_result)
        release["raise" if winner == "claim" else "claim"].set()
    finally:
        release["claim"].set()
        release["raise"].set()
    assert _join(claim, claim_result) is not None
    _join(raiser, raise_result)
    assert _target(claim_store, scope) == 2


def test_raise_before_claim_sequential_control(
    pg_stores: tuple[SqlJobStore, SqlJobStore, _PgInfo],
) -> None:
    claim_store, raise_store, _ = pg_stores
    _, clock, scope, job_id = _setup(claim_store, "sequential")
    raise_store.raise_target(scope, "derive", 2)
    assert _claim(claim_store, clock, job_id) is not None
    assert _target(claim_store, scope) == 2
