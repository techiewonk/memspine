"""An uncertain private-target close leaves a durable pending rebuild obligation."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest

from memspine.exceptions import MemspineError
from memspine.providers import graph_rebuild
from memspine.providers.lifecycle import (
    LifecycleCloseReport,
    ProviderLifecycleManager,
    ResourceCloseFailure,
)

_fixture_path = Path(__file__).with_name("test_rm165_engine_graph_rebuild.py")
_spec = importlib.util.spec_from_file_location("rm165_owned_close_fixture", _fixture_path)
assert _spec is not None and _spec.loader is not None
_fixture_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_fixture_module)
scratch = _fixture_module.scratch


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_point", ["partial_open", "populated_target"])
async def test_uncertain_target_close_keeps_fence_and_pending_journal(
    scratch: Any, monkeypatch: pytest.MonkeyPatch, failure_point: str
) -> None:
    engine = scratch.engine()
    await engine.start()
    resources: list[ProviderLifecycleManager] = []
    opened_graphs: list[Any] = []
    original_close = ProviderLifecycleManager.close_all
    original_build = graph_rebuild.build_graph_store_for_route
    original_replay = graph_rebuild._replay_target
    original_open = graph_rebuild._open_target
    operations: list[Any] = []
    primary = RuntimeError("owned target injected primary failure")
    try:
        record = await engine.write("Target uncertainty sentinel", namespace="close-control")
        store = engine._require_started()
        port = engine._graph_routes
        assert port is not None

        async def track_open(eng: Any, operation: Any) -> Any:
            operations.append(operation)
            scratch.generations.add(operation.target_generation_id)
            return await original_open(eng, operation)

        async def fail_build(config: Any, wiring: Any, **kwargs: Any) -> Any:
            built = await original_build(config, wiring, **kwargs)
            resources.append(wiring.resources)
            opened_graphs.append(built)
            if failure_point == "partial_open":
                raise primary
            return built

        async def fail_replay(*args: Any, **kwargs: Any) -> Any:
            await original_replay(*args, **kwargs)
            assert opened_graphs and await opened_graphs[-1].node_count() > 0
            raise primary

        async def uncertain_close(manager: ProviderLifecycleManager) -> LifecycleCloseReport:
            if any(manager is resource for resource in resources):
                return LifecycleCloseReport(
                    (), (ResourceCloseFailure("owned-target", "InjectedCloseFailure", False),)
                )
            return await original_close(manager)

        with monkeypatch.context() as patch:
            patch.setattr(graph_rebuild, "_open_target", track_open)
            patch.setattr(graph_rebuild, "build_graph_store_for_route", fail_build)
            patch.setattr(graph_rebuild, "_replay_target", fail_replay)
            patch.setattr(ProviderLifecycleManager, "close_all", uncertain_close)
            with pytest.raises(BaseException) as caught:
                await engine.rebuild()
            assert caught.value is primary or caught.value.__cause__ is primary
            assert len(operations) == 1 and resources
            operation = await port.get_rebuild(operations[0].operation_id)
            assert operation is not None
            assert operation.state in {"preparing", "replaying", "draining", "verified"}
            admission = await port.admission_state(scratch.deployment_id)
            assert admission is not None and admission.state == "draining"
            selected = await port.active_route(scratch.deployment_id)
            assert selected is not None and selected.generation_id == operation.source.generation_id
            before_record = (await store.get_record(record.record_id)).model_dump()
            before_events = [event.model_dump() for event in await store.read_events()]
            with pytest.raises(MemspineError):
                await engine.forget(record.record_id, namespace="close-control", hard=True)
            assert (await store.get_record(record.record_id)).model_dump() == before_record
            assert [event.model_dump() for event in await store.read_events()] == before_events
            current = await port.get_rebuild(operation.operation_id)
            assert current is not None and current.state == operation.state
    finally:
        # The test owns every private target and awaited the injected work.
        # Actually close those resources before the UUID-scoped fixture cleanup.
        for resource in resources:
            assert not (await original_close(resource)).failures
        await engine.stop()
