"""Owned PostgreSQL/MongoDB two-owner pinned-intake ordering contracts.

Collection is offline. Execution requires the RM-52 pinned owned scratch fixture;
the gateway R2 author phase does not start those services or run these bodies.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.engine import URL

import memspine
from memspine import Engine
from memspine.ingest import intake_store
from memspine.ingest.gateway import _WRITE_RESULTS, SimulatedCrash, gateway_of
from memspine.runtime import container
from memspine.services.llm.base import LLMRouter
from memspine.services.storage.intake_mongo import MongoIntakeLedger
from memspine.services.storage.intake_port import intake_ledger_of
from memspine.services.storage.intake_sql import SqlIntakeLedger
from memspine.store.entity_pin import PinPreconditionError, PinProjectionLag

# The existing owned-scratch fixture imports its sibling scenario helper as a
# top-level module. Give that import its normal pytest test-directory path.
_scenario_dir = str(Path(__file__).resolve().parents[1] / "scenarios")
sys.path.insert(0, _scenario_dir)
try:
    from tests.integration import test_rm52_native_semantic_cap as rm52_native
finally:
    sys.path.remove(_scenario_dir)

_NativeScratch = rm52_native._NativeScratch
native_scratch = rm52_native.native_scratch


async def _engine(scratch: _NativeScratch, monkeypatch: pytest.MonkeyPatch, mode: str) -> Engine:
    assert Path(memspine.__file__).resolve() == (
        Path(__file__).resolve().parents[2] / "src" / "memspine" / "__init__.py"
    )

    async def empty_router(
        _config: Any, _hooks: object = None, _wiring: object = None
    ) -> LLMRouter:
        return LLMRouter({})

    monkeypatch.setattr(container, "build_llm_router", empty_router)
    if scratch.backend == "postgres":
        url = URL.create(
            "postgresql+psycopg",
            username="memspine_local",
            password=scratch.password,
            host="127.0.0.1",
            port=scratch.port,
            database=scratch.name,
        ).render_as_string(hide_password=False)
        settings: dict[str, object] = {
            "url": url,
            "connect_timeout_s": 10.0,
            "statement_timeout_s": 10.0,
        }
    else:
        settings = {"url": scratch.mongo_url, "database": scratch.name}
    engine = Engine(
        template="base",
        dotenv_path=None,
        deployment={"id": f"rm145-{scratch.name}", "data_dir": str(scratch.data_dir)},
        storage={"records": {"provider": scratch.backend, "settings": settings}},
        model={"embedding": {"provider": "hash", "settings": {}}, "rerank": {"chain": []}},
        memories={
            "semantic": {"enabled": True},
            "associative": {"enabled": True, "policies": {"entity_nodes": True}},
        },
        event_log={"mode": mode, **({"retention_days": 30} if mode == "rolling" else {})},
        write={"window_async": False, "window_extract": "off"},
        workers={"outbox": True, "transport": "inline"},
    )
    await engine.start()
    scratch.mark_mongo_after_bootstrap()
    return engine


async def _accepted(engine: Engine) -> tuple[dict[str, Any], dict[str, Any]]:
    gateway = gateway_of(engine)

    def crash(point: str) -> None:
        if point == "pre_mark":
            raise SimulatedCrash(point)

    gateway.fault = crash
    with pytest.raises(SimulatedCrash):
        await engine.write(
            "Mel: I sing",
            namespace="rm145/pin",
            memory_type="episodic",
            entity="Mel",
            tags=["entity_ref:new"],
        )
    gateway.fault = None
    ledger = intake_ledger_of(engine._require_started())
    assert ledger is not None
    [row] = await ledger.pending_intents()
    return row, json.loads(row["apply"])


@pytest.mark.parametrize("mode", ["full", "rolling"])
async def test_native_other_owner_erasure_wins_before_finalization(
    native_scratch: _NativeScratch,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    scratch = native_scratch
    first = await _engine(scratch, monkeypatch, mode)
    second: Engine | None = None
    try:
        second = await _engine(scratch, monkeypatch, mode)
        row, payload = await _accepted(first)
        ready, release = asyncio.Event(), asyncio.Event()
        native = intake_store.applied_pinned_intent

        async def paused(*args: Any, **kwargs: Any) -> Any:
            ready.set()
            await release.wait()
            return await native(*args, **kwargs)

        monkeypatch.setattr(intake_store, "applied_pinned_intent", paused)
        ledger = intake_ledger_of(first._require_started())
        assert isinstance(ledger, (SqlIntakeLedger, MongoIntakeLedger))
        slot: dict[str, Any] = {}
        token = _WRITE_RESULTS.set(slot)
        try:
            task = asyncio.create_task(
                gateway_of(first)._finish(ledger, row["intent_id"], payload, resume=True)
            )
            await asyncio.wait_for(ready.wait(), 15)
            await second.forget(payload["args"]["record_id"], namespace="rm145/pin", hard=True)
            release.set()
            with pytest.raises((PinPreconditionError, PinProjectionLag)):
                await task
        finally:
            _WRITE_RESULTS.reset(token)
            release.set()
        assert slot == {}
        assert (await ledger.intents_by_id((row["intent_id"],)))[row["intent_id"]][
            "status"
        ] == "accepted"
    finally:
        if second is not None:
            await second.stop()
        await first.stop()


@pytest.mark.parametrize("mode", ["full", "rolling"])
async def test_native_finalization_wins_before_other_owner_erasure(
    native_scratch: _NativeScratch,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    scratch = native_scratch
    first = await _engine(scratch, monkeypatch, mode)
    second: Engine | None = None
    try:
        second = await _engine(scratch, monkeypatch, mode)
        row, payload = await _accepted(first)
        ledger = intake_ledger_of(first._require_started())
        assert isinstance(ledger, (SqlIntakeLedger, MongoIntakeLedger))
        ready, release, attempted = asyncio.Event(), asyncio.Event(), asyncio.Event()
        native = ledger.apply_pinned_intent_on

        async def paused(*args: Any, **kwargs: Any) -> Any:
            ready.set()
            await release.wait()
            return await native(*args, **kwargs)

        monkeypatch.setattr(ledger, "apply_pinned_intent_on", paused)
        original_forget = second.forget

        async def observed_forget(*args: Any, **kwargs: Any) -> Any:
            attempted.set()
            return await original_forget(*args, **kwargs)

        monkeypatch.setattr(second, "forget", observed_forget)
        slot: dict[str, Any] = {}
        token = _WRITE_RESULTS.set(slot)
        try:
            task = asyncio.create_task(
                gateway_of(first)._finish(ledger, row["intent_id"], payload, resume=True)
            )
            await asyncio.wait_for(ready.wait(), 15)
            deleting = asyncio.create_task(
                second.forget(payload["args"]["record_id"], namespace="rm145/pin", hard=True)
            )
            await asyncio.wait_for(attempted.wait(), 15)
            assert not deleting.done()
            release.set()
            receipt, landed = await task
            assert landed == {payload["fresh"][0]["wid"]: payload["args"]["record_id"]}
            assert receipt.record_ids == [payload["args"]["record_id"]]
            assert slot[payload["fresh"][0]["wid"]][1] == "added"
            await deleting
        finally:
            _WRITE_RESULTS.reset(token)
            release.set()
        assert (await ledger.intents_by_id((row["intent_id"],)))[row["intent_id"]][
            "status"
        ] == "applied"
    finally:
        if second is not None:
            await second.stop()
        await first.stop()
