# ruff: noqa: ASYNC109
"""W2-06c: ``derive.OnlineExtractor`` over the outbox window stage, stage notes in the window stats,
``read.PendingBarrier`` and the no-model template. Model-free: stub LLMs, hash embedder."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "evals"))
from test_w2_06a_envelope import ItemLLM, _engine
from test_w2_08_grounding import _w2_turns
from test_window_write import FakeWindowLLM, _facts, _send, _turns

from memspine import Engine
from memspine.config.schema import MemspineConfig
from memspine.config.schema.write import WriteConfig
from memspine.derive.information.extract.online_extractor import OnlineExtractor
from memspine.ingest import windows as ingest_windows
from memspine.read.pending_barrier import PendingBarrier
from memspine.schemas.durable import AnnotationBatch, SemanticEnvelope
from memspine.services.llm.base import LLMRouter

# --- config ---------------------------------------------------------------------------------------


def test_flags_default_off() -> None:
    cfg = MemspineConfig(
        runtime={
            "provider_services": {
                "health_timeout_s": 1.0,
                "close_timeout_s": 1.0,
                "startup_timeout_s": None,
            }
        }
    )
    assert cfg.write.online_extractor is False
    assert cfg.read.wait_for_pending_s == 0.0


# --- stage notes reach the window stats -----------------------------------------------------------


async def test_stage_notes_appear_in_the_window_stats(monkeypatch: pytest.MonkeyPatch) -> None:
    llm = ItemLLM()
    llm.mutations[1] = lambda item: {**item, "text": "Mira said she repotted 99 orchids"}
    eng = await _engine(monkeypatch, llm, grounding=True, online_extractor=True)
    try:
        await _send(eng, "a", "s1", _w2_turns())
        stats = await eng.flush_windows()
        assert stats["online_extractor"]["stages"] == ["grounding"]
        notes = stats["envelope_stages"]
        assert notes["ground.dropped"] == 1 and notes["ground.grounded"] >= 1
        assert eng.window_stats()["envelope_stages"] == notes
        named = ingest_windows.online_extractor(eng)
        assert named.active and named.stage_names == ("grounding",)
    finally:
        await eng.stop()


async def test_flag_off_stats_have_no_new_keys_and_deposit_is_identical(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run(**write: Any) -> tuple[dict[str, Any], list[str]]:
        eng = await _engine(monkeypatch, ItemLLM(), grounding=True, **write)
        try:
            await _send(eng, "a", "s1", _w2_turns())
            stats = await eng.flush_windows()
            return stats, sorted(f.content for f in await _facts(eng))
        finally:
            await eng.stop()

    off, facts_off = await run()
    on, facts_on = await run(online_extractor=True)
    assert "envelope_stages" not in off and "online_extractor" not in off
    assert facts_off == facts_on
    assert {k: v for k, v in on.items() if k not in ("envelope_stages", "online_extractor")} == off


# --- the no-model template -------------------------------------------------------------------------


async def test_no_model_template_makes_zero_calls_with_every_write_flag_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def router(
        config: MemspineConfig, hooks: object = None, wiring: object = None
    ) -> LLMRouter:
        r = LLMRouter({})
        orig = r.for_role

        def spy(role: str) -> Any:
            calls.append(role)
            return orig(role)

        r.for_role = spy  # type: ignore[method-assign]
        return r

    monkeypatch.setattr("memspine.runtime.container.build_llm_router", router)
    flags = {
        n: True
        for n, f in WriteConfig.model_fields.items()
        if f.annotation is bool and f.default is False
    }
    eng = Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": "test-deployment"},  # RM-155: shared LLM
        storage={
            "records": {
                "provider": "sqlite",
                "settings": {"path": ":memory:", "busy_timeout_s": 5.0},
            }
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        write={**flags, "window_extract": "facts", "window_async": False, "window_idle_s": 0.0},
    )
    await eng.start()
    try:
        await _send(eng, "a", "s1", _turns("trip", 8))
        stats = await eng.flush_windows()
        assert ingest_windows.online_extractor(eng).active
        assert stats.get("rule_facts_returned", 0) == 0
        assert stats["calls"] == 0
        assert await eng.search("tea", namespace="a")
        assert calls == []
        assert await _facts(eng) == []
    finally:
        await eng.stop()


async def test_no_model_online_extractor_deposits_grounded_rule_fact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def router(
        config: MemspineConfig, hooks: object = None, wiring: object = None
    ) -> LLMRouter:
        return LLMRouter({})

    monkeypatch.setattr("memspine.runtime.container.build_llm_router", router)
    eng = Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": "test-deployment"},  # RM-155: shared LLM
        storage={
            "records": {
                "provider": "sqlite",
                "settings": {"path": ":memory:", "busy_timeout_s": 5.0},
            }
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"episodic": {"enabled": True}, "semantic": {"enabled": True}},
        write={
            "online_extractor": True,
            "window_extract": "facts",
            "window_async": False,
            "window_max_turns": 1,
            "window_idle_s": 0.0,
        },
        workers={"outbox": True},
    )
    await eng.start()
    try:
        await eng.ingest_messages(
            [
                {
                    "message_id": "rule-1",
                    "role": "user",
                    "sender": {"id": "Mira"},
                    "content": "I work for Acme.",
                    "created_at": "2026-10-24T10:00:00+00:00",
                }
            ],
            namespace="a",
            session_id="s1",
            conversation_id="s1",
        )
        stats = await eng.flush_windows("a")
        facts = await _facts(eng, "a")
        assert stats["calls"] == 0 and stats["rule_facts_returned"] == 1
        assert len(facts) == 1
        assert facts[0].content == "Mira employed_by Acme"
        assert facts[0].source.parents
        assert "non_generative" in facts[0].tags
        envelope = SemanticEnvelope.model_validate(facts[0].fingerprint.envelope)
        assert envelope.registry is not None
        assert envelope.registry.predicate == "employed_by"
        assert envelope.registry.object_entity_type == "organisation"
        assert envelope.producer is not None and envelope.producer.kind == "rules"
        assert (envelope.assessment.modality, envelope.status, envelope.outcome) == (
            "asserted",
            "active",
            "none",
        )
        status = (await eng.ingestion_status(["rule-1"], namespace="a"))["rule-1"]
        assert status.counts == {"L1": 1, "L2": 0}
        assert not status.failures
        assert eng._windows is not None
        annotation_effect = next(
            row
            for row in eng._windows.derivation_effect_status("a")
            if row["layer"] == "annotations"
        )
        [batch_payload] = annotation_effect["artifact"]["annotation_batches"]
        batch = AnnotationBatch.model_validate(batch_payload)
        assert batch.source.namespace == "a"
        assert annotation_effect["count"] == len(batch.mentions)
    finally:
        await eng.stop()


async def test_base_profile_defaults_to_durable_rules_only_ingestion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def router(
        config: MemspineConfig, hooks: object = None, wiring: object = None
    ) -> LLMRouter:
        calls.extend(config.model.llm)
        return LLMRouter({})

    monkeypatch.setattr("memspine.runtime.container.build_llm_router", router)
    eng = Engine(
        template="base",
        dotenv_path=None,
        deployment={"id": "test-deployment"},  # RM-155: shared LLM
        storage={
            "records": {
                "provider": "sqlite",
                "settings": {"path": ":memory:", "busy_timeout_s": 5.0},
            }
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        write={
            "window_async": False,
            "window_idle_s": 0.0,
            "window_max_turns": 1,
        },
    )
    await eng.start()
    try:
        assert eng.config.write.window_extract == "facts"
        assert eng.config.write.online_extractor is True
        assert eng.config.workers.outbox is True
        await eng.ingest_messages(
            [
                {
                    "message_id": "base-rule-1",
                    "role": "user",
                    "sender": {"id": "Mira"},
                    "content": "I work for Acme.",
                    "created_at": "2026-10-24T10:00:00+00:00",
                },
                {
                    "message_id": "base-rule-2",
                    "role": "user",
                    "sender": {"id": "Nora"},
                    "content": "I live in Lisbon.",
                    "created_at": "2026-10-24T10:01:00+00:00",
                },
            ],
            namespace="a",
            session_id="s1",
            conversation_id="s1",
        )
        stats = await eng.flush_windows("a")
        facts = await _facts(eng, "a")
        assert stats["calls"] == 0 and stats["rule_facts_returned"] == 2
        assert sorted(fact.content for fact in facts) == [
            "Mira employed_by Acme",
            "Nora resides_in Lisbon",
        ]
        assert calls == []
    finally:
        await eng.stop()


async def test_no_model_start_still_fails_with_the_flag_off() -> None:
    from memspine.exceptions import ConfigError

    eng = Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": "test-deployment"},  # RM-155: shared LLM
        storage={
            "records": {
                "provider": "sqlite",
                "settings": {"path": ":memory:", "busy_timeout_s": 5.0},
            }
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        write={"window_extract": "facts"},
    )
    with pytest.raises(ConfigError):
        await eng.start()


# --- the pending barrier ---------------------------------------------------------------------------


async def test_barrier_is_off_by_default_and_waits_nothing() -> None:
    async def never(*_: Any) -> Any:
        raise AssertionError("must not be called")

    out = await PendingBarrier(never).wait("a", 0.0)
    assert out.status == "off"


async def test_barrier_waits_then_returns_ready() -> None:
    async def ready(ns: str, caps: Any, timeout: float) -> Any:
        await asyncio.sleep(0.05)
        return SimpleNamespace(status="ready", missing=())

    out = await PendingBarrier(ready).wait("a", 2.0)
    assert out.status == "ready" and out.waited_ms >= 40


async def test_barrier_times_out_to_partial_and_never_blocks_forever() -> None:
    async def hang(ns: str, caps: Any, timeout: float) -> Any:
        await asyncio.sleep(60)

    out = await asyncio.wait_for(PendingBarrier(hang).wait("a", 0.1), 5)
    assert out.status == "partial" and out.missing == ("window",)

    async def partial(ns: str, caps: Any, timeout: float) -> Any:
        return SimpleNamespace(status="partial", missing=("window",))

    assert (await PendingBarrier(partial).wait("a", 0.1)).status == "partial"

    async def boom(ns: str, caps: Any, timeout: float) -> Any:
        raise RuntimeError("x")

    assert (await PendingBarrier(boom).wait("a", 0.1)).status == "partial"


async def test_barrier_without_an_outbox_is_ready() -> None:
    async def none(*_: Any) -> Any:
        return None

    assert (await PendingBarrier(none).wait("a", 1.0)).status == "ready"


async def _outbox_engine(monkeypatch: pytest.MonkeyPatch, path: Path, **read: Any) -> Engine:
    async def router(
        config: MemspineConfig, hooks: object = None, wiring: object = None
    ) -> LLMRouter:
        return LLMRouter({"window_extract": FakeWindowLLM()})  # type: ignore[dict-item]

    monkeypatch.setattr("memspine.runtime.container.build_llm_router", router)
    eng = Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": "test-deployment"},  # RM-155: shared LLM
        storage={
            "records": {
                "provider": "sqlite",
                "settings": {"path": str(path), "busy_timeout_s": 5.0},
            }
        },
        model={
            "embedding": {"provider": "hash", "settings": {}},
            "llm": {
                "window_extract": {
                    "provider": "openai_compatible",
                    "timeout_s": 60.0,
                    "settings": {"api_base": "http://test.invalid/v1", "model": "fake/window"},
                }
            },
        },
        memories={"episodic": {"enabled": True}, "semantic": {"enabled": True}},
        write={
            "window_extract": "facts",
            "window_async": False,
            "window_idle_s": 0.0,
            "segment_max_turns": 6,
            "segment_gap_s": 0,
            "batch_max_windows": 1,
        },
        workers={"outbox": True},
        read=read,
    )
    await eng.start()
    return eng


async def test_search_waits_for_pending_extraction_when_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await _outbox_engine(monkeypatch, tmp_path / "on.db", wait_for_pending_s=30.0)
    try:
        await _send(eng, "a", "s1", _turns("trip", 8))  # batch mode: windows queue in the outbox
        assert await _facts(eng) == []
        await eng.search("trip", namespace="a")  # the barrier drains inline, then reads
        assert len(await _facts(eng)) >= 6
        res = await ingest_windows.wait_for_pending(eng, "a", 5.0)
        assert res.status == "ready"
    finally:
        await eng.stop()


async def test_search_does_not_wait_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await _outbox_engine(monkeypatch, tmp_path / "off.db")
    try:
        await _send(eng, "a", "s1", _turns("trip", 8))
        await eng.search("trip", namespace="a")
        assert await _facts(eng) == []
        assert (await ingest_windows.wait_for_pending(eng, "a", 0.0)).status == "off"
    finally:
        await eng.stop()


async def test_online_extractor_is_inert_without_a_pipeline() -> None:
    ex = OnlineExtractor(None)
    assert not ex.active and ex.stage_names == () and ex.stats() == {}
    assert await ex.flush() == {}
    assert await ex.readiness("a") is None
