"""W1: the harness runs the window write (call 1) before reads and at build; logs its counters."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from memspine_evals.contracts import DepositResult, RetrievedContext, Turn
from memspine_evals.systems.memspine_system import MemspineSystem


class _FakeEngine:
    def __init__(self) -> None:
        self.calls = 0
        self.flushed: list[tuple[str | None, bool]] = []

    def model_calls(self) -> dict[str, int]:
        return {"window_extract": self.calls}

    async def flush_windows(self, namespace: str | None = None, *, final: bool = True) -> dict:
        self.flushed.append((namespace, final))
        self.calls += 4 if final else 1
        return {"windows": 4, "calls": self.calls, "parse_failures": 0, "facts_ungrounded": 2}


def _system(window: bool) -> MemspineSystem:
    system = MemspineSystem(config={"write": {"window_extract": "facts"}} if window else {})
    system._engine = _FakeEngine()
    return system


def test_build_flushes_the_windows_and_bills_their_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMSPINE_FORENSICS_DIR", str(tmp_path))
    system = _system(window=True)
    system._run_id = "r1"
    result = asyncio.run(system.build())
    assert system._engine.flushed == [(system.namespace, True)]  # type: ignore[union-attr]
    assert result.model_calls == 4
    assert result.meta["window_extract"]["facts_ungrounded"] == 2
    rows = [
        json.loads(line)
        for line in (tmp_path / "ingest.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    [row] = [r for r in rows if r.get("kind") == "window_stats"]
    assert row["windows"] == 4 and row["final"] is True and row["run_id"] == "r1"


def test_no_window_arm_does_not_touch_the_engine() -> None:
    system = _system(window=False)
    assert asyncio.run(system._flush_windows(final=True)) is None
    assert system._engine.flushed == []  # type: ignore[union-attr]
    assert asyncio.run(system.build()).model_calls == 0


def test_mid_stream_flush_leaves_the_open_window() -> None:
    system = _system(window=True)
    result: Any = asyncio.run(system._flush_windows(final=False))
    assert system._engine.flushed == [(system.namespace, False)]  # type: ignore[union-attr]
    assert result.model_calls == 1


def test_build_forwards_only_remaining_completion_time_to_final_flush() -> None:
    class TimedEngine(_FakeEngine):
        remaining: float | None = None

        async def flush_windows(
            self, namespace: str | None = None, *, final: bool = True, timeout_s: float = 0.0
        ) -> dict[str, Any]:
            self.remaining = timeout_s
            return await super().flush_windows(namespace, final=final)

    class SlowBufferedFlush(MemspineSystem):
        async def flush(self) -> Any:
            await asyncio.sleep(0.02)
            return await super().flush()

    async def exercise() -> None:
        system = SlowBufferedFlush(config={"write": {"window_extract": "facts"}})
        engine = TimedEngine()
        system._engine = engine
        result = await system.build(completion_deadline=asyncio.get_running_loop().time() + 0.2)
        assert result.model_calls == 4
        assert result.meta["window_extract"]["facts_ungrounded"] == 2
        assert engine.remaining is not None and 0 < engine.remaining < 0.2

    asyncio.run(exercise())


def test_expired_completion_deadline_refuses_before_window_dispatch() -> None:
    async def exercise() -> None:
        system = _system(window=True)
        with pytest.raises(ValueError, match="expired"):
            await system.build(completion_deadline=asyncio.get_running_loop().time() - 1)
        assert system._engine.flushed == []  # type: ignore[union-attr]

    asyncio.run(exercise())


def test_checked_qwen_adapter_flushes_after_419_invented_deposits(tmp_path: Path) -> None:
    """Trace the actual adapter write and build path with an Engine double."""
    from eval_local_qwen_profile import CANONICAL_FIXTURE, build_memory_overlay, load_proposal
    from eval_memory_preflight import MemoryProfile
    from eval_memory_runner import checked_system_class

    events: list[tuple[str, Any]] = []

    class FakeEngine:
        def model_calls(self) -> dict[str, int]:
            return {}

        def model_usage(self) -> dict[str, Any]:
            return {}

        def usage(self) -> dict[str, Any]:
            return {}

        async def ingest_messages(self, messages: list[dict[str, Any]], **kwargs: Any) -> Any:
            message = messages[0]
            events.append(("deposit", message["message_id"]))
            return [
                SimpleNamespace(
                    record_id="record-" + message["message_id"], content=message["content"]
                )
            ]

        async def flush_windows(
            self, namespace: str, *, final: bool, timeout_s: float
        ) -> dict[str, int]:
            events.append(("final_flush", (final, timeout_s)))
            assert len([event for event in events if event[0] == "deposit"]) == 419
            return {"windows_processed": 1, "calls": 0}

        async def wait_for_derivation(
            self,
            ids: list[str],
            namespace: str,
            *,
            capabilities: tuple[str, ...],
            timeout_s: float,
        ) -> dict[str, Any]:
            events.append(("public_wait", (len(ids), timeout_s)))
            return {
                mid: SimpleNamespace(
                    requested=capabilities,
                    timed_out=False,
                    waited_ms=0,
                    readiness={cap: "ready" for cap in capabilities},
                )
                for mid in ids
            }

        async def ingestion_status(self, ids: list[str], namespace: str) -> dict[str, Any]:
            events.append(("public_status", len(ids)))
            return {
                mid: SimpleNamespace(
                    intent_id="invented-intent",
                    failure_class=None,
                    layers={"L0": "done"},
                    counts={"L0": 1},
                    failures={},
                    covers_seq=1,
                )
                for mid in ids
            }

    class QueryStub(MemspineSystem):
        async def query(self, text: str, budget_tokens: int, top_k: int) -> RetrievedContext:
            events.append(("query", text))
            return RetrievedContext(text="invented context", tokens=2, meta={"model_calls": 0})

    async def exercise() -> None:
        scratch = tmp_path / "scratch"
        store_parent = scratch / "memspine-eval-qwen"
        store_parent.mkdir(parents=True)
        overlay = build_memory_overlay(
            load_proposal(CANONICAL_FIXTURE),
            store_parent / "memspine.db",
            scratch_root=scratch,
        )
        checked = checked_system_class(
            QueryStub, DepositResult, RetrievedContext, MemoryProfile.LOCAL_QWEN_CPU_F32
        )(
            config=overlay,
            batch_turns=1,
            build_sleep=False,
            derivation_timeout_s=5.0,
            diagnostic_output=tmp_path / "derivation.json",
        )
        checked._engine = FakeEngine()
        for index in range(419):
            await checked.insert(
                Turn(
                    turn_id=f"D1:{index + 1}",
                    session_id="D1",
                    speaker="A",
                    text=f"invented-{index}",
                )
            )
        result = await checked.build()
        assert result.model_calls == 0
        assert checked.final_flush_metadata == {"windows_processed": 1, "calls": 0}
        assert checked.derivation_receipt is not None
        assert len(checked.derivation_receipt["message_ids"]) == 419
        await checked.query("invented question", 4096, 10)

    asyncio.run(exercise())
    assert [name for name, _ in events].count("final_flush") == 1
    assert [name for name, _ in events].count("public_wait") == 1
    assert events[-1] == ("query", "invented question")
    flush_budget = next(value[1] for name, value in events if name == "final_flush")
    wait_count, wait_budget = next(value for name, value in events if name == "public_wait")
    assert flush_budget > wait_budget > 0
    assert wait_count == 419
