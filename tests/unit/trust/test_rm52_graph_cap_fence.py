"""A graph copy remains erasure relevant until its durable cleanup state."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict
from types import SimpleNamespace
from typing import Any

import pytest

from memspine import Engine
from memspine.services.graph.neo4j import DriverExecutor
from memspine.services.storage.graph_rebuild_port import initial_graph_route
from memspine.store.semantic_cap import (
    SemanticCapGraphFence,
    semantic_cap_graph_fence_current,
)
from memspine.trust.pipeline import erasure_state as erasure_state_module


async def test_public_runtime_cap_resume_admits_maintenance_graph_before_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Gate:
        def __init__(self) -> None:
            self.lock = asyncio.Lock()
            self.owner: asyncio.Task[Any] | None = None
            self.waiting = asyncio.Event()

        @asynccontextmanager
        async def hold(self, _kind: str):
            task = asyncio.current_task()
            if self.owner is task:
                yield
                return
            if self.lock.locked():
                self.waiting.set()
            async with self.lock:
                self.owner = task
                try:
                    yield
                finally:
                    self.owner = None

    maintenance, graph = Gate(), Gate()
    namespace = asyncio.Lock()
    entered, release = asyncio.Event(), asyncio.Event()
    purge = {"namespace": "a", "state": "accepted"}

    @asynccontextmanager
    async def operation_hold(kind: str):
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(maintenance.hold(kind))
            await stack.enter_async_context(graph.hold(kind))
            yield

    eng = SimpleNamespace(
        _operation_hold=operation_hold,
        _write_locks={"a": namespace},
        _graph_gate=graph,
        _require_started=lambda: object(),
        _erasure_purges={"m": purge},
        _conditional_cap_completions={"m": object()},
    )

    async def replay(*_args: object) -> None:
        return None

    async def finish(*_args: object) -> None:
        purge["state"] = "done"

    monkeypatch.setattr(erasure_state_module, "_replay_conditional_cleanup", replay)
    monkeypatch.setattr(erasure_state_module, "_run_purge", finish)

    async def foreground() -> None:
        async with operation_hold("mutation"):
            entered.set()
            await release.wait()
            async with namespace:
                pass

    writer = asyncio.create_task(foreground())
    await entered.wait()
    resumed = asyncio.create_task(Engine.erasure_resume_purges(eng))
    try:
        async with asyncio.timeout(2):
            await maintenance.waiting.wait()
            assert not namespace.locked()
            release.set()
            await writer
            assert await resumed == ["m"]
    finally:
        release.set()
        for task in (writer, resumed):
            if not task.done():
                task.cancel()
        await asyncio.gather(writer, resumed, return_exceptions=True)


def test_cap_graph_fence_pins_every_retained_copy_and_zero_holders() -> None:
    old_route = asdict(initial_graph_route("deployment", "neo4j", "f" * 64, "old"))
    route = {
        **old_route,
        "generation_id": "current",
        "epoch": 1,
        "proof_kind": "rebuild",
        "proof_id": "old-source",
        "proof_sha256": "a" * 64,
    }
    admission = {
        "deployment_id": "deployment",
        "generation_id": "current",
        "epoch": 1,
        "state": "open",
        "operation_id": None,
    }
    source = {
        "operation_id": "old-source",
        "deployment_id": "deployment",
        "revision": 7,
        "state": "active",
        "source": old_route,
        "target_generation_id": "current",
        "target": route,
    }
    failed_target = {
        "operation_id": "failed-target",
        "deployment_id": "deployment",
        "revision": 4,
        "state": "failed",
        "source": route,
        "target_generation_id": "private-failed",
    }
    operations = [source, failed_target]
    physical = {"old-source": "a" * 64, "failed-target": "b" * 64}
    fence = SemanticCapGraphFence.prepare(
        route, admission, operations, physical_scope_digests=physical
    )
    assert [copy.operation_id for copy in fence.copies] == ["failed-target", "old-source"]
    assert {copy.copy_kind for copy in fence.copies} == {"source", "failed_target"}
    assert semantic_cap_graph_fence_current(
        fence,
        route,
        admission,
        list(reversed(operations)),
        retired_holders={"old-source": 0, "failed-target": 0},
    )
    assert not semantic_cap_graph_fence_current(
        fence,
        route,
        admission,
        [source],
        retired_holders={"old-source": 0, "failed-target": 0},
    )
    assert not semantic_cap_graph_fence_current(
        fence,
        route,
        admission,
        [source, {**failed_target, "revision": 5}],
        retired_holders={"old-source": 0, "failed-target": 0},
    )
    assert not semantic_cap_graph_fence_current(
        fence,
        route,
        admission,
        [*operations, {**failed_target, "operation_id": "another"}],
        retired_holders={"old-source": 0, "failed-target": 0},
    )
    assert not semantic_cap_graph_fence_current(
        fence,
        route,
        admission,
        operations,
        retired_holders={"old-source": 1, "failed-target": 0},
    )


async def test_retired_scope_inspection_uses_read_transaction_only() -> None:
    calls: list[str] = []

    class Result:
        async def __aiter__(self):
            yield {"c": 0}

    class Tx:
        async def run(self, _query: str, _params: dict[str, object]) -> Result:
            calls.append("query")
            return Result()

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def execute_read(self, work: Any) -> int:
            calls.append("read")
            return await work(Tx())

        async def execute_write(self, _work: Any) -> int:
            raise AssertionError("retired graph inspection entered a write transaction")

    class Driver:
        def session(self, *, database: str) -> Session:
            assert database == "neo4j"
            return Session()

    reader = DriverExecutor(
        Driver(), database="neo4j", node_label="MemNode_owned", rel_type="MemRel_owned"
    )
    assert await reader.retired_scope_count("retired_foreign_rel_count") == 0
    assert calls == ["read", "query"]
