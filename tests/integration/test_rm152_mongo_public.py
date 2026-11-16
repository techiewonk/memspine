"""RM-152 public Mongo intake, discovery, inline drain, and restart readiness."""

from __future__ import annotations

import importlib.util
import os
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from memspine import Engine
from memspine.ingest.gateway import gateway_of
from memspine.services.llm.base import LLMRouter
from memspine.services.storage.mongodb import MongoRecordsStore

MONGO_URL = os.environ.get("MEMSPINE_TEST_MONGO_URL")
NATIVE = bool(MONGO_URL and os.environ.get("MEMSPINE_TEST_MONGO_OWNED") == "1")
NS = "rm152/public"
TURNS = [
    {"message_id": "turn-0", "role": "user", "content": "Ilse keeps three beehives"},
    {"message_id": "turn-1", "role": "assistant", "content": "The beehive boxes are green"},
]


def _load_test(path: Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _owned_identity() -> tuple[str, str, int]:
    path = (
        Path(__file__).resolve().parents[1]
        / "unit"
        / "services"
        / "storage"
        / "test_intake_mongo.py"
    )
    module = _load_test(path, "rm152_intake_owned_public")
    value = module._verify_owned()
    return str(value[0]), str(value[1]), int(value[2])


def _stub() -> Any:
    path = Path(__file__).resolve().parents[1] / "unit" / "wiring" / "test_w2_01_intake.py"
    module = _load_test(path, "rm152_w2_stub_public")
    return module._StubWindowLLM()


@pytest.fixture
async def mongo_database() -> AsyncIterator[str]:
    if not NATIVE:
        pytest.skip("RM-152 public native gate requires explicit owned MongoDB env")
    from pymongo import AsyncMongoClient

    owned = _owned_identity()
    assert MONGO_URL is not None
    name = f"rm152_public_{uuid.uuid4().hex[:12]}"
    try:
        yield name
    finally:
        assert _owned_identity() == owned
        admin: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(MONGO_URL)
        try:
            await admin.drop_database(name)
        finally:
            await admin.close()
        assert _owned_identity() == owned


def _engine(database: str, data_dir: Path) -> Engine:
    assert MONGO_URL is not None
    return Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": f"rm152-{database}", "data_dir": str(data_dir)},
        storage={
            "records": {
                "provider": "mongodb",
                "settings": {
                    "url": MONGO_URL,
                    "database": database,
                },
            }
        },
        model={
            "embedding": {"provider": "hash", "settings": {}},
            "llm": {
                "window_extract": {
                    "provider": "openai_compatible",
                    "timeout_s": 60.0,
                    "settings": {"api_base": "http://test.invalid/v1", "model": "stub/window"},
                }
            },
        },
        memories={"episodic": {"enabled": True}, "semantic": {"enabled": True}},
        write={
            "window_extract": "facts",
            "window_async": False,
            "window_idle_s": 0.0,
            "window_max_turns": 64,
        },
        workers={"outbox": True, "transport": "inline"},
    )


@pytest.mark.skipif(not NATIVE, reason="owned MongoDB public native gate")
async def test_public_ingest_discovery_inline_drain_and_reopen(
    mongo_database: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def router(_config: Any, _hooks: object = None, _wiring: object = None) -> LLMRouter:
        return LLMRouter({"window_extract": _stub()})

    monkeypatch.setattr("memspine.runtime.container.build_llm_router", router)
    data_dir = tmp_path / "local-projections"
    engine = _engine(mongo_database, data_dir)
    await engine.start()
    try:
        records = await engine.ingest_messages(TURNS, namespace=NS, session_id="s1")
        assert len(records) == len(TURNS)
        gateway = gateway_of(engine)
        receipt = gateway.last_receipt
        assert receipt is not None and receipt.readiness.raw_search == "ready"
        assert receipt.readiness.facts == "pending"
        manifest = await gateway.required_derivation(receipt.intent_id)
        assert manifest is not None and manifest.source_record_ids
        await engine.flush_windows(NS, final=True)
        ready = await gateway.status(receipt.intent_id)
        assert ready.readiness.facts == "ready"
        first_ids = {row.record_id for row in records}
        storage = engine._require_started()
        assert isinstance(storage, MongoRecordsStore)
        assert len(storage.outbox_store().jobs()) >= 1
    finally:
        await engine.stop()

    reopened = _engine(mongo_database, data_dir)
    await reopened.start()
    try:
        gateway = gateway_of(reopened)
        assert (await gateway.status(receipt.intent_id)).readiness.facts == "ready"
        retry = await reopened.ingest_messages(TURNS, namespace=NS, session_id="s1")
        assert {row.record_id for row in retry} == first_ids
        assert len(await reopened._require_started().list_records(NS, "episodic")) == len(TURNS)
    finally:
        await reopened.stop()


@pytest.mark.skipif(not NATIVE, reason="owned MongoDB public native gate")
async def test_public_failed_window_ledger_survives_engine_reopen(
    mongo_database: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class InvalidWindow:
        provider_id = "stub:invalid-window"

        async def chat(self, _messages: list[dict[str, str]], **_options: Any) -> str:
            return "true"

    async def router(_config: Any, _hooks: object = None, _wiring: object = None) -> LLMRouter:
        return LLMRouter({"window_extract": InvalidWindow()})

    monkeypatch.setattr("memspine.runtime.container.build_llm_router", router)
    data_dir = tmp_path / "failed-window-projections"
    engine = _engine(mongo_database, data_dir)
    await engine.start()
    try:
        records = await engine.ingest_messages(TURNS, namespace=NS, session_id="s1")
        assert len(records) == 2
        stats = await engine.flush_windows(NS, final=True)
        assert stats["parse_failures"] == 1
        assert engine._windows is not None
        first = engine._windows.failure_ledger.list(NS)
        assert len(first) == 1 and first[0].kind == "window"
        assert first[0].code == "parse_failures" and first[0].content is None
        first_id = first[0].id
    finally:
        await engine.stop()

    reopened = _engine(mongo_database, data_dir)
    await reopened.start()
    try:
        assert reopened._windows is not None
        again = reopened._windows.failure_ledger.list(NS)
        assert len(again) == 1 and again[0].id == first_id
        assert again[0].code == "parse_failures" and again[0].content is None
        assert await reopened._require_started().list_records(NS, "episodic")
    finally:
        await reopened.stop()
