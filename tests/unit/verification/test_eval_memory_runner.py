"""Invented Engine and result-stream controls for the DEV memory launcher."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import eval_memory_runner as memory_runner
import pytest

TOOLS = Path(__file__).resolve().parents[3] / "scripts/verification"
sys.path.insert(0, str(TOOLS))
from eval_memory_preflight import (
    ARM,
    MemoryProfile,
    PreflightError,
    resolve_audited_config,
    sha256_file,
)
from eval_memory_runner import (
    RUN_ID,
    _validate_dev_projection,
    checked_system_class,
    failed_run_accounting,
    validate_arm_outputs,
    validate_dev_projection,
)


class _Engine:
    def __init__(self, events: list[str], state: str = "ready", *, missing: bool = False) -> None:
        self.events = events
        self.state = state
        self.missing = missing

    async def wait_for_derivation(
        self,
        message_ids: list[str],
        namespace: str,
        *,
        capabilities: tuple[str, ...],
        timeout_s: float,
    ) -> dict[str, Any]:
        self.events.append("wait:" + ",".join(message_ids))
        return {
            mid: SimpleNamespace(
                requested=list(capabilities),
                timed_out=False,
                waited_ms=0,
                readiness=SimpleNamespace(
                    get=lambda cap: "ready" if cap == "raw_search" else self.state
                ),
            )
            for mid in message_ids
            if not (self.missing and mid == message_ids[-1])
        }

    async def ingestion_status(self, message_ids: list[str], namespace: str) -> dict[str, Any]:
        self.events.append("status:" + ",".join(message_ids))
        return {
            mid: SimpleNamespace(
                intent_id="invented-intent",
                failure_class=None,
                layers={"L0": "done", "L1": "underived"},
                failures={},
                counts={},
                covers_seq=None,
            )
            for mid in message_ids
        }


@dataclass
class _DepositResult:
    n_records: int = 0
    record_ids: tuple[str, ...] = ()
    model_calls: int = 0
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class _RetrievedContext:
    text: str
    meta: dict[str, Any] = field(default_factory=lambda: {"model_calls": 0})


class _Base:
    def __init__(
        self, *, state: str = "ready", missing: bool = False, deposit_mode: str = "valid"
    ) -> None:
        self.events: list[str] = []
        self.namespace = "eval"
        self._engine = _Engine(self.events, state, missing=missing)
        self._origin: dict[str, str] = {}
        self.deposit_mode = deposit_mode
        self.config = json.loads(
            (
                Path(__file__).resolve().parents[2]
                / "fixtures/eval_pilot/memory_no_generation.json"
            ).read_text(encoding="utf-8")
        )["overlay"]

    async def reset(self, item_id: str) -> None:
        self.events.append("reset:" + item_id)

    async def insert(self, turn: Any) -> _DepositResult:
        self.events.append("insert:" + turn.turn_id)
        if self.deposit_mode == "dropped":
            return _DepositResult()
        record_id = "record-" + turn.turn_id
        if self.deposit_mode == "duplicate":
            record_id = "record-duplicate"
        self._origin[record_id] = "wrong" if self.deposit_mode == "wrong-origin" else turn.turn_id
        return _DepositResult(
            n_records=1,
            record_ids=(record_id,),
            meta={"n_quarantined": 1} if self.deposit_mode == "quarantined" else {},
        )

    async def build(self) -> _DepositResult:
        self.events.append("build")
        return _DepositResult()

    async def query(self, text: str, budget_tokens: int, top_k: int) -> _RetrievedContext:
        self.events.append("query")
        return _RetrievedContext("invented context")


def test_wrapper_waits_for_exact_turn_ids_before_query_and_resets() -> None:
    checked = checked_system_class(_Base, _DepositResult, _RetrievedContext)()

    async def exercise() -> None:
        await checked.reset("invented-item")
        with pytest.raises(PreflightError, match="before exact-message"):
            await checked.query("question", 4096, 10)
        await checked.insert(SimpleNamespace(turn_id="turn-A"))
        await checked.insert(SimpleNamespace(turn_id="turn-B"))
        await checked.build()
        assert (await checked.query("question", 4096, 10)).text == "invented context"
        await checked.reset("another-item")
        with pytest.raises(PreflightError, match="before exact-message"):
            await checked.query("question", 4096, 10)

    asyncio.run(exercise())
    assert checked.events[:6] == [
        "reset:invented-item",
        "insert:turn-A",
        "insert:turn-B",
        "build",
        "wait:turn-A,turn-B",
        "status:turn-A,turn-B",
    ]
    assert checked.events[6:] == ["query", "reset:another-item"]


def test_qwen_wrapper_shares_one_build_and_public_wait_deadline() -> None:
    class DeadlineEngine(_Engine):
        remaining: float | None = None

        async def wait_for_derivation(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            self.remaining = kwargs["timeout_s"]
            return await super().wait_for_derivation(*args, **kwargs)

    class DeadlineBase(_Base):
        async def build(self, *, completion_deadline: float | None = None) -> _DepositResult:
            assert completion_deadline is not None
            assert completion_deadline > asyncio.get_running_loop().time()
            await asyncio.sleep(0.02)
            return _DepositResult(meta={"window_extract": {"windows_processed": 1}})

    checked = checked_system_class(
        DeadlineBase,
        _DepositResult,
        _RetrievedContext,
        profile=MemoryProfile.LOCAL_QWEN_CPU_F32,
    )(state="ready", derivation_timeout_s=0.2)
    checked._engine = DeadlineEngine(checked.events)

    async def exercise() -> None:
        await checked.reset("invented-item")
        await checked.insert(SimpleNamespace(turn_id="turn-A"))
        await checked.build()
        assert (await checked.query("question", 4096, 10)).text == "invented context"

    asyncio.run(exercise())
    assert checked._engine.remaining is not None
    assert 0 < checked._engine.remaining < 0.2


@pytest.mark.parametrize("late_phase", ["wait", "status", "snapshot"])
def test_qwen_late_ready_never_grants_query(tmp_path: Path, late_phase: str) -> None:
    clock = [0.0]

    class LateEngine(_Engine):
        async def wait_for_derivation(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            result = await super().wait_for_derivation(*args, **kwargs)
            if late_phase == "wait":
                clock[0] = 0.21
            return result

        async def ingestion_status(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            result = await super().ingestion_status(*args, **kwargs)
            if late_phase == "status":
                clock[0] = 0.21
            return result

    class DeadlineBase(_Base):
        async def build(self, *, completion_deadline: float | None = None) -> _DepositResult:
            assert completion_deadline == 0.2
            return _DepositResult(meta={"window_extract": {"windows_processed": 1}})

    snapshot = tmp_path / "snapshot.json"
    diagnostic = tmp_path / "diagnostic.json"
    checked = checked_system_class(
        DeadlineBase,
        _DepositResult,
        _RetrievedContext,
        profile=MemoryProfile.LOCAL_QWEN_CPU_F32,
    )(
        state="ready",
        derivation_timeout_s=0.2,
        snapshot_output=snapshot,
        diagnostic_output=diagnostic,
    )
    checked._engine = LateEngine(checked.events)
    snapshots = [0]

    async def take_snapshot(engine: Any) -> dict[str, Any]:
        snapshots[0] += 1
        if late_phase == "snapshot" and snapshots[0] == 2:
            clock[0] = 0.21
        return {"kind": "invented-safe-snapshot"}

    checked._take_snapshot = take_snapshot

    async def exercise() -> None:
        await checked.reset("invented-item")
        await checked.insert(SimpleNamespace(turn_id="turn-A"))
        with patch.object(asyncio.get_running_loop(), "time", lambda: clock[0]):
            with pytest.raises(PreflightError, match="deadline|derivation wait|status"):
                await checked.build()
            with pytest.raises(PreflightError, match="before exact-message"):
                await checked.query("question", 4096, 10)

    asyncio.run(exercise())
    assert "query" not in checked.events
    assert diagnostic.is_file()
    assert snapshot.is_file()
    assert checked._derivation_complete is False
    if late_phase == "wait":
        assert not any(event.startswith("status:") for event in checked.events)
    if late_phase == "snapshot":
        assert json.loads(snapshot.read_text(encoding="utf-8"))["public_wait_failure_class"] == (
            "TimeoutError"
        )


@pytest.mark.parametrize("failure", ["pending-frontier", "expired", "build-error"])
def test_qwen_wrapper_failure_blocks_query_and_keeps_snapshot(tmp_path: Path, failure: str) -> None:
    class DeadlineBase(_Base):
        async def build(self, *, completion_deadline: float | None = None) -> _DepositResult:
            assert completion_deadline is not None
            if failure == "expired":
                await asyncio.sleep(0.03)
            if failure == "build-error":
                raise RuntimeError("INVENTED-SECRET-DIALOGUE")
            meta = (
                {"window_extract": {"frontier_pending": "window"}}
                if failure == "pending-frontier"
                else {}
            )
            return _DepositResult(meta=meta)

    snapshot = tmp_path / "snapshot.json"
    checked = checked_system_class(
        DeadlineBase,
        _DepositResult,
        _RetrievedContext,
        profile=MemoryProfile.LOCAL_QWEN_CPU_F32,
    )(
        state="ready",
        derivation_timeout_s=0.01 if failure == "expired" else 0.2,
        snapshot_output=snapshot,
    )

    async def exercise() -> None:
        await checked.reset("invented-item")
        await checked.insert(SimpleNamespace(turn_id="turn-A"))
        with pytest.raises((PreflightError, RuntimeError)):
            await checked.build()
        with pytest.raises(PreflightError, match="before exact-message"):
            await checked.query("question", 4096, 10)

    asyncio.run(exercise())
    row = json.loads(snapshot.read_text(encoding="utf-8"))
    assert row["phase"] in {"adapter_build", "final_flush_frontier", "completion_deadline"}
    assert "INVENTED-SECRET-DIALOGUE" not in snapshot.read_text(encoding="utf-8")
    assert "wait:turn-A" not in checked.events
    assert "query" not in checked.events


def test_wrapper_persists_diagnostic_before_failed_build_and_refuses_overwrite(
    tmp_path: Path,
) -> None:
    target = tmp_path / "derivation.json"
    checked = checked_system_class(_Base, _DepositResult, _RetrievedContext)(
        state="pending",
        diagnostic_output=target,
        diagnostic_pins={"cache_file_sha256": {"invented": "abc"}},
    )

    async def exercise() -> None:
        await checked.reset("invented-item")
        await checked.insert(SimpleNamespace(turn_id="turn-A"))
        with pytest.raises(PreflightError, match="readiness invalid"):
            await checked.build()
        with pytest.raises(PreflightError, match="before exact-message"):
            await checked.query("question", 4096, 10)

    asyncio.run(exercise())
    diagnostic = json.loads(target.read_text(encoding="utf-8"))
    assert diagnostic["accepted_message_ids"] == ["turn-A"]
    assert diagnostic["pins"]["cache_file_sha256"]["invented"] == "abc"
    assert diagnostic["wait"]["turn-A"]["readiness"]["facts"] == "pending"

    checked = checked_system_class(_Base, _DepositResult, _RetrievedContext)(
        state="ready", diagnostic_output=target
    )

    async def overwrite() -> None:
        await checked.reset("invented-item")
        await checked.insert(SimpleNamespace(turn_id="turn-A"))
        with pytest.raises(PreflightError, match="fresh and contained"):
            await checked.build()

    asyncio.run(overwrite())


def test_frontier_snapshot_keeps_final_flush_metadata_before_failed_build_cleanup(
    tmp_path: Path,
) -> None:
    secret = "DIALOGUE-AND-KEY-SENTINEL"
    snapshot = tmp_path / "frontier.json"
    public = tmp_path / "derivation.json"

    class FlushBase(_Base):
        async def build(self) -> _DepositResult:
            self.events.append("super-build")
            return _DepositResult(
                meta={
                    "window_extract": {
                        "frontier_pending": "window",
                        "windows_processed": 4,
                        "raw_payload": secret,
                    }
                }
            )

        async def close(self) -> None:
            assert public.is_file() and snapshot.is_file()
            self.events.append("close")

    checked = checked_system_class(FlushBase, _DepositResult, _RetrievedContext)(
        state="pending", diagnostic_output=public, snapshot_output=snapshot
    )

    async def exercise() -> None:
        await checked.reset("invented-item")
        await checked.insert(SimpleNamespace(turn_id="turn-A"))
        with pytest.raises(PreflightError, match="readiness invalid"):
            await checked.build()
        await checked.close()
        with pytest.raises(PreflightError, match="before exact-message"):
            await checked.query("invented question", 4096, 10)

    asyncio.run(exercise())
    row = json.loads(snapshot.read_text(encoding="utf-8"))
    assert row["before_public_wait"]["final_flush"] == {
        "frontier_pending": "window",
        "windows_processed": 4,
    }
    assert row["after_public_wait"]["outbox"] == {"state": "unavailable"}
    assert row["public_wait_failure_class"] == "PreflightError"
    assert secret not in snapshot.read_text(encoding="utf-8")
    assert checked.events[-1] == "close"


def test_snapshot_sink_failure_remains_explicit_and_queries_blocked(tmp_path: Path) -> None:
    checked = checked_system_class(_Base, _DepositResult, _RetrievedContext)(
        state="pending",
        diagnostic_output=tmp_path / "public.json",
        snapshot_output=tmp_path / "missing-parent/frontier.json",
    )

    async def exercise() -> None:
        await checked.reset("invented-item")
        await checked.insert(SimpleNamespace(turn_id="turn-A"))
        with pytest.raises(FileNotFoundError):
            await checked.build()
        with pytest.raises(PreflightError, match="before exact-message"):
            await checked.query("invented question", 4096, 10)

    asyncio.run(exercise())
    assert (tmp_path / "public.json").is_file()


def test_failed_run_accounting_keeps_selected_denominator(tmp_path: Path) -> None:
    selected = ["conv-26/0-0", "conv-26/0-1", "conv-26/0-2"]
    baseline = tmp_path / f"{RUN_ID}--verbatim-bm25"
    baseline.mkdir()
    rows = [
        {"kind": "result", "item_id": "conv-26", "query_id": "0-0", "status": "completed"},
        {"kind": "result", "item_id": "conv-26", "query_id": "0-1", "status": "error"},
    ]
    (baseline / "results.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
    )
    memory = tmp_path / f"{RUN_ID}--{ARM}"
    memory.mkdir()
    (memory / "summary.json").write_text(
        json.dumps(
            {
                "aborted": True,
                "abort_reason": "PreflightError",
                "abort_message": "DIALOGUE-AND-KEY-SENTINEL",
                "summary": {"n_scheduled": 0},
            }
        ),
        encoding="utf-8",
    )
    result = failed_run_accounting(tmp_path, selected)
    assert result["verbatim-bm25"]["attempted"] == 2
    assert result["verbatim-bm25"]["query_errors"] == 1
    assert result["verbatim-bm25"]["unattempted"] == 1
    assert result[ARM]["selected"] == 3
    assert result[ARM]["attempted"] == 0
    assert result[ARM]["unattempted"] == 3
    assert result[ARM]["runner_scheduled"] == 0
    assert result[ARM]["runner_aborted"] is True
    assert result[ARM]["build_error"] == 1
    assert "DIALOGUE-AND-KEY-SENTINEL" not in json.dumps(result)


def test_outer_receipt_redacts_build_exception_and_keeps_unattempted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = tmp_path / "stage"
    source = stage / "src/memspine/__init__.py"
    source.parent.mkdir(parents=True)
    source.write_text("", encoding="utf-8")
    (stage / "evals/memspine_evals").mkdir(parents=True)
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    query_ids = tmp_path / "ids.json"
    query_ids.write_text("[]", encoding="utf-8")
    snapshot = tmp_path / "cache/models/rev/snapshot"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text("invented", encoding="utf-8")
    monkeypatch.setattr(memory_runner.os, "environ", dict(os.environ))
    monkeypatch.setattr(memory_runner.sys, "path", sys.path.copy())
    monkeypatch.setattr(memory_runner.sys, "dont_write_bytecode", sys.dont_write_bytecode)
    monkeypatch.setattr(memory_runner.tempfile, "tempdir", memory_runner.tempfile.tempdir)
    monkeypatch.setattr(memory_runner, "EVIDENCE", tmp_path)
    monkeypatch.setattr(memory_runner, "check_interpreter", lambda: {"path": "invented"})
    fixture_checks = 0

    def checked_fixture(_: Path) -> dict[str, Any]:
        nonlocal fixture_checks
        fixture_checks += 1
        if fixture_checks > 1:
            raise PreflightError("invented fixture drift after failed build")
        return {"overlay": {}}

    monkeypatch.setattr(memory_runner, "check_fixture", checked_fixture)
    monkeypatch.setattr(memory_runner, "check_stage", lambda _: source)
    monkeypatch.setattr(
        memory_runner,
        "validate_dev_projection",
        lambda *args: [f"conv-26/{i}" for i in range(152)],
    )
    monkeypatch.setattr(memory_runner, "inventory", lambda _: {"invented": "hash"})
    monkeypatch.setattr(
        memory_runner, "inventory_digest", lambda _: memory_runner.STAGE_INVENTORY_SHA256
    )
    monkeypatch.setattr(memory_runner.subprocess, "check_output", lambda *args, **kwargs: "")

    def invented_preflight(*args: Any) -> dict[str, Any]:
        result = {
            "config_environment_sha256": "invented-env",
            "config": {"effective_config_sha256": "invented-config"},
            "cache": {"files": {}},
        }
        (tmp_path / "run/preflight.json").write_text(json.dumps(result), encoding="utf-8")
        return result

    async def failed_run(*args: Any) -> dict[str, Any]:
        (tmp_path / "run/diagnostics/conv-26-frontier-snapshot.json").write_text(
            '{"non_atomic":true}\n', encoding="utf-8"
        )
        raise RuntimeError("DIALOGUE-AND-KEY-SENTINEL")

    monkeypatch.setattr(memory_runner, "preflight", invented_preflight)
    monkeypatch.setattr(memory_runner, "_execute", failed_run)
    receipt = memory_runner.execute(
        stage,
        tmp_path / "fixture.json",
        snapshot,
        tmp_path / "dev.json",
        manifest,
        query_ids,
        tmp_path / "run",
    )
    assert receipt["errors"][0] == "run_failed:RuntimeError"
    assert "input_postcheck_failed:PreflightError" in receipt["errors"]
    assert receipt["query_accounting"][ARM]["selected"] == 152
    assert receipt["query_accounting"][ARM]["attempted"] == 0
    assert receipt["query_accounting"][ARM]["unattempted"] == 152
    assert receipt["derivation_snapshot_path"] == "diagnostics/conv-26-frontier-snapshot.json"
    assert receipt["derivation_snapshot_sha256"] is not None
    assert receipt["complete"] is False
    assert "DIALOGUE-AND-KEY-SENTINEL" not in (tmp_path / "run/receipt.json").read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("state", "missing"), [("pending", False), ("failed", False), ("ready", True)]
)
def test_wrapper_refuses_unsettled_or_missing_ids(state: str, missing: bool) -> None:
    checked = checked_system_class(_Base, _DepositResult, _RetrievedContext)(
        state=state, missing=missing
    )

    async def exercise() -> None:
        await checked.reset("invented-item")
        await checked.insert(SimpleNamespace(turn_id="turn-A"))
        await checked.insert(SimpleNamespace(turn_id="turn-B"))
        with pytest.raises(PreflightError):
            await checked.build()
        with pytest.raises(PreflightError, match="before exact-message"):
            await checked.query("question", 4096, 10)

    asyncio.run(exercise())
    assert "query" not in checked.events


def test_wrapper_refuses_engine_store_outside_scratch(tmp_path: Path) -> None:
    sys.path.insert(
        0, "C:/Users/hembad/.codex/worktrees/approved-runtime-integration/memspine-restructure/src"
    )

    class StoreBase(_Base):
        def __init__(self, path: Path) -> None:
            super().__init__()
            self.path = path

        async def _build_engine(self) -> Any:
            return SimpleNamespace(
                config=SimpleNamespace(
                    storage=SimpleNamespace(
                        records=SimpleNamespace(settings={"path": str(self.path)})
                    ),
                    model_dump=lambda mode: {},
                )
            )

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    checked = checked_system_class(StoreBase, _DepositResult, _RetrievedContext)(
        tmp_path / "foreign/memspine.db",
        scratch_root=scratch,  # type: ignore[call-arg]
    )
    with pytest.raises(PreflightError, match="escaped the run-owned scratch"):
        asyncio.run(checked._build_engine())


@pytest.mark.parametrize("deposit_mode", ["dropped", "quarantined", "wrong-origin", "duplicate"])
def test_wrapper_refuses_unapplied_or_inexact_deposit(deposit_mode: str) -> None:
    checked = checked_system_class(_Base, _DepositResult, _RetrievedContext)(
        deposit_mode=deposit_mode
    )

    async def exercise() -> None:
        await checked.reset("invented-item")
        if deposit_mode == "duplicate":
            await checked.insert(SimpleNamespace(turn_id="turn-A"))
        with pytest.raises(PreflightError, match="deposit did not prove"):
            await checked.insert(SimpleNamespace(turn_id="turn-B"))
        with pytest.raises(PreflightError, match="before exact-message"):
            await checked.query("question", 4096, 10)

    asyncio.run(exercise())
    assert "query" not in checked.events


def test_env_injected_role_refused_before_engine_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sys.path.insert(
        0, "C:/Users/hembad/.codex/worktrees/approved-runtime-integration/memspine-restructure/src"
    )
    calls: list[str] = []

    class StartupTripwire(_Base):
        async def _build_engine(self) -> Any:
            calls.append("started")
            raise AssertionError("Engine startup must not happen")

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv(
        "MEMSPINE_MODEL__LLM__JUDGE",
        '{"provider":"openai_compat","timeout_s":1,"settings":{"model":"hidden"}}',
    )
    checked = checked_system_class(StartupTripwire, _DepositResult, _RetrievedContext)(
        scratch_root=scratch  # type: ignore[call-arg]
    )
    from memspine.exceptions import ConfigError

    with pytest.raises((PreflightError, ConfigError)) as exc:
        asyncio.run(checked._build_engine())
    assert "Engine startup must not happen" not in str(exc.value)
    assert calls == []


def test_engine_config_change_after_prestart_audit_refused(tmp_path: Path) -> None:
    sys.path.insert(
        0, "C:/Users/hembad/.codex/worktrees/approved-runtime-integration/memspine-restructure/src"
    )
    scratch = tmp_path / "scratch"
    actual_path = scratch / "memspine-eval-invented" / "memspine.db"
    actual_path.parent.mkdir(parents=True)
    stopped: list[str] = []

    async def stop() -> None:
        stopped.append("stop")

    class DriftBase(_Base):
        async def _build_engine(self) -> Any:
            config = resolve_audited_config(self.config, actual_path, os.environ)
            config["read"]["compose_replay"] = True
            return SimpleNamespace(
                config=SimpleNamespace(
                    storage=SimpleNamespace(
                        records=SimpleNamespace(settings={"path": str(actual_path)})
                    ),
                    model_dump=lambda mode: deepcopy(config),
                ),
                stop=stop,
            )

    checked = checked_system_class(DriftBase, _DepositResult, _RetrievedContext)(
        scratch_root=scratch  # type: ignore[call-arg]
    )
    with pytest.raises(PreflightError, match="differs from prestart audit"):
        asyncio.run(checked._build_engine())
    assert stopped == ["stop"]


def _results(out: Path, expected: list[str]) -> None:
    for arm in ("verbatim-bm25", ARM):
        directory = out / f"{RUN_ID}--{arm}"
        directory.mkdir(parents=True)
        run_id = f"{RUN_ID}--{arm}"
        stage = {"calls": 0, "cost_usd": 0.0}
        summary = {
            "run_id": run_id,
            "n_queries": len(expected),
            "n_scheduled": len(expected),
            "n_errors": 0,
            "n_unattempted": 0,
            "n_truncated": 0,
            "model_calls": 0,
            "cost_usd": 0.0,
            "cost_accounting_complete": True,
            "stages": {
                "R": stage,
                "C": stage,
                "G": stage,
                "D": stage,
                "K": stage,
                "complete": True,
            },
        }
        cost = {"kind": "cost", "embedding_calls": None, "rerank_calls": None}
        manifest: dict[str, Any] = {
            "kind": "manifest",
            "run_id": run_id,
            "identity": {"cost": {}},
            "system": {"system_id": arm},
            "protocol": {
                "protocol_id": "c0-1-retrieval-only",
                "budget_tokens": 4096,
                "top_k": 10,
                "seed": 11,
            },
            "dataset": {
                "content_sha256": "a9963ed5f9b6197c9795101a9a8201a1b24b8f2a0ca1d41f2155db9a548231d0",
                "revision_id": "invented-revision",
            },
            "limits": {"max_model_calls": 0},
            "reader": {"makes_model_calls": False},
            "judge": {"makes_model_calls": False},
            "labels": {"dataset_role": "dev"},
        }
        disk_manifest: dict[str, Any] = deepcopy(manifest)
        del disk_manifest["kind"]
        disk_manifest["identity"]["cost"] = {k: v for k, v in cost.items() if k != "kind"}
        disk = {
            "aborted": False,
            "summary": summary,
            "judge_model_calls": 0,
            "loop_model_calls": 0,
            "manifest": disk_manifest,
            "engine_llm_usage": {},
            "engine_prompt_usage": {},
            "rerank": {"calls": 0, "failures": 0, "configured": False, "mode": None},
            "spend": {"calls": 0, "engine_calls": 0, "usd": 0, "services_usd": 0},
        }
        (directory / "summary.json").write_text(json.dumps(disk), encoding="utf-8")
        rows: list[dict[str, Any]] = [manifest]
        rows += [
            {
                "kind": "result",
                "run_id": run_id,
                "item_id": "invented",
                "query_id": q,
                "system_id": arm,
                "protocol_id": "c0-1-retrieval-only",
                "dataset_revision": "invented-revision",
                "seed": 11,
                "status": "completed",
                "error": None,
                "model_calls": 0,
                "meta": {},
            }
            for q in expected
        ]
        rows += [{"kind": "summary", **summary}, cost]
        (directory / "results.jsonl").write_text(
            "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
        )


def test_result_validator_reconciles_rows_and_refuses_conflicting_summary(tmp_path: Path) -> None:
    _results(tmp_path, ["0", "1"])
    # The actual query identities are item/query, not just the query suffix.
    expected = ["invented/0", "invented/1"]
    assert set(validate_arm_outputs(tmp_path, expected)) == {"verbatim-bm25", ARM}
    directory = tmp_path / f"{RUN_ID}--{ARM}"
    disk = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
    disk["summary"]["n_errors"] = 1
    (directory / "summary.json").write_text(json.dumps(disk), encoding="utf-8")
    with pytest.raises(PreflightError, match="conflicting stream and disk summary"):
        validate_arm_outputs(tmp_path, expected)


def test_result_validator_refuses_duplicate_and_unattempted_rows(tmp_path: Path) -> None:
    _results(tmp_path, ["0", "1"])
    directory = tmp_path / f"{RUN_ID}--{ARM}"
    rows = [
        json.loads(line)
        for line in (directory / "results.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    rows[2]["query_id"] = rows[1]["query_id"]
    (directory / "results.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows), encoding="utf-8"
    )
    with pytest.raises(PreflightError, match="identities incomplete"):
        validate_arm_outputs(tmp_path, ["invented/0", "invented/1"])
    rows[2]["query_id"] = "1"
    rows[2]["status"] = "unattempted"
    (directory / "results.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows), encoding="utf-8"
    )
    with pytest.raises(PreflightError, match="failed, unattempted"):
        validate_arm_outputs(tmp_path, ["invented/0", "invented/1"])


def test_result_validator_refuses_malformed_or_positive_inference_counts(tmp_path: Path) -> None:
    _results(tmp_path, ["0", "1"])
    directory = tmp_path / f"{RUN_ID}--{ARM}"
    path = directory / "results.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    rows[1]["model_calls"] = False
    path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    with pytest.raises(PreflightError, match="malformed inference count"):
        validate_arm_outputs(tmp_path, ["invented/0", "invented/1"])
    rows[1]["model_calls"] = 0
    rows[-1]["rerank_calls"] = 1
    path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    disk = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
    disk["manifest"]["identity"]["cost"]["rerank_calls"] = 1
    (directory / "summary.json").write_text(json.dumps(disk), encoding="utf-8")
    with pytest.raises(PreflightError, match="rerank_calls"):
        validate_arm_outputs(tmp_path, ["invented/0", "invented/1"])


def test_result_validator_refuses_unknown_cost_and_missing_stage_counters(tmp_path: Path) -> None:
    _results(tmp_path, ["0", "1"])
    directory = tmp_path / f"{RUN_ID}--{ARM}"
    stream_path = directory / "results.jsonl"
    disk_path = directory / "summary.json"
    rows = [json.loads(line) for line in stream_path.read_text(encoding="utf-8").splitlines()]
    disk = json.loads(disk_path.read_text(encoding="utf-8"))
    rows[-2]["cost_accounting_complete"] = False
    disk["summary"]["cost_accounting_complete"] = False
    stream_path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    disk_path.write_text(json.dumps(disk), encoding="utf-8")
    with pytest.raises(PreflightError, match="terminal summary incomplete"):
        validate_arm_outputs(tmp_path, ["invented/0", "invented/1"])
    rows[-2]["cost_accounting_complete"] = True
    disk["summary"]["cost_accounting_complete"] = True
    del rows[-2]["stages"]["R"]["calls"]
    del disk["summary"]["stages"]["R"]["calls"]
    stream_path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    disk_path.write_text(json.dumps(disk), encoding="utf-8")
    with pytest.raises(PreflightError, match="stage.R.calls"):
        validate_arm_outputs(tmp_path, ["invented/0", "invented/1"])


def test_local_embedding_count_unknown_is_preserved_not_zero(tmp_path: Path) -> None:
    _results(tmp_path, ["0", "1"])
    results = validate_arm_outputs(tmp_path, ["invented/0", "invented/1"])
    assert results[ARM]["local_embedding_calls"] is None
    assert results[ARM]["local_embedding_calls_observed"] is False


def test_result_validator_refuses_hidden_row_llm_usage(tmp_path: Path) -> None:
    _results(tmp_path, ["0", "1"])
    path = tmp_path / f"{RUN_ID}--{ARM}" / "results.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    rows[1]["meta"]["engine_llm"] = {"judge": {"calls": 1}}
    path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    with pytest.raises(PreflightError, match="row provenance or cost observability"):
        validate_arm_outputs(tmp_path, ["invented/0", "invented/1"])


def test_projection_gate_refuses_wrong_role_or_changed_bytes(tmp_path: Path) -> None:
    dev = tmp_path / "invented-dev.json"
    dev.write_text("[]", encoding="utf-8")
    query_ids = tmp_path / "query-ids-cat1-4.json"
    selected = [f"conv-26/0-{i}" for i in range(584)]
    query_ids.write_text(json.dumps({"query_ids": selected}), encoding="utf-8")
    manifest_path = tmp_path / "projection-manifest.json"
    manifest = {
        "kind": "E2_LOCOMO_DEV_RAW_PROJECTION",
        "role": "dev",
        "dev_ids": ["conv-26", "conv-30", "conv-41", "conv-42"],
        "stage_head": "9853459fe267213cbf19e9799cab9a1a5720082a",
        "projection_sha256": sha256_file(dev)[1],
        "source_sha256_before_after": "79fa87e90f04081343b8c8debecb80a9a6842b76a7aa537dc9fdf651ea698ff4",
        "split_file_sha256": "44b53bf0d4b58ac08ff2e3046b94171fc8da1962f5630196541e3b4959f760ae",
        "selected_raw_spans": [
            {"sample_id": sid} for sid in ("conv-26", "conv-30", "conv-41", "conv-42")
        ],
        "category_counts": {"cat1": 111, "cat2": 130, "cat3": 32, "cat4": 311, "cat5": 173},
        "query_id_file_sha256": {query_ids.name: sha256_file(query_ids)[1]},
    }
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    receipt = tmp_path / "approved-receipt.json"
    receipt.write_text(
        json.dumps(
            {
                "actual_terminal_exit": 0,
                "source_unchanged": True,
                "interpreter_unchanged": True,
                "projection_manifest_sha256": sha256_file(manifest_path)[1],
            }
        ),
        encoding="utf-8",
    )

    def invented_validator() -> list[str]:
        return _validate_dev_projection(
            dev,
            manifest_path,
            query_ids,
            approved_manifest_sha256=sha256_file(manifest_path)[1],
            approved_dev_sha256=sha256_file(dev)[1],
            approved_query_ids_sha256=sha256_file(query_ids)[1],
            approved_receipt_path=receipt,
            approved_receipt_sha256=sha256_file(receipt)[1],
        )

    assert invented_validator() == selected
    with pytest.raises(PreflightError, match="independently approved bytes"):
        validate_dev_projection(dev, manifest_path, query_ids)
    manifest["role"] = "heldout"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(PreflightError, match="DEV projection"):
        invented_validator()
    manifest["role"] = "dev"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    dev.write_text("[{}]", encoding="utf-8")
    with pytest.raises(PreflightError, match="DEV projection"):
        invented_validator()
