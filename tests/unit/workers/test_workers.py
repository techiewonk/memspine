"""Workers seam (D-16/D-17): inline runner, dead-letter, sleep cycle, prune."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime

from memspine.clients.sqlite import SQLiteClient, SQLiteSpec
from memspine.config.loader import load_config
from memspine.derive.pipeline.stages.context import PipelineContext
from memspine.derive.pipeline.stages.table import PIPELINES
from memspine.services.storage.projector import fold_records
from memspine.services.storage.sqlite.engine import SQLiteStorage
from memspine.store.events import EventKind, EventLogMode, MemoryEvent
from memspine.store.records import MemoryRecord
from memspine.workers.inline import InlineRunner
from memspine.workers.schedule import SLEEP_CYCLE_ORDER, run_sleep_cycle


async def make_ctx(
    mode: str = "rolling", retention_days: int = 1
) -> tuple[PipelineContext, SQLiteStorage]:
    config = load_config(
        template="core", overrides={"event_log": {"mode": mode, "retention_days": retention_days}}
    ).config
    client = SQLiteClient(SQLiteSpec(":memory:"))
    await client.open()
    storage = SQLiteStorage(client, mode=EventLogMode(mode))
    await storage.start()
    return PipelineContext(storage=storage, config=config), storage


def make_runner() -> InlineRunner:
    runner = InlineRunner()
    for name, pipeline in PIPELINES.items():
        runner.register(name, pipeline)
    return runner


async def test_pipelines_contain_no_runner_imports() -> None:
    """D-17 anti-lock-in: the derive stages must not import any runner module."""
    import inspect
    import pkgutil

    import memspine.derive.pipeline.stages as stages

    for info in pkgutil.iter_modules(stages.__path__, f"{stages.__name__}."):
        source = inspect.getsource(importlib.import_module(info.name))
        for forbidden in (
            "inline",
            "dbos",
            "temporal",
            "temporal_runner",
            "temporal_workflow",
            "resonate",
            "taskiq",
            "runner",
        ):
            assert f"workers.{forbidden}" not in source, info.name


async def test_sleep_cycle_runs_all_steps_idempotently() -> None:
    ctx, _storage = await make_ctx()
    runner = make_runner()
    results = await run_sleep_cycle(runner, ctx)
    assert set(results) == {"erasure_rederive", *SLEEP_CYCLE_ORDER}
    assert all(stats["status"] in {"ok", "noop", "skipped"} for stats in results.values())
    # Idempotent: a second cycle is equally safe.
    assert await run_sleep_cycle(runner, ctx) is not None


async def test_prune_pipeline_respects_mode_and_offsets() -> None:
    ctx, storage = await make_ctx(mode="rolling", retention_days=1)
    record = MemoryRecord(namespace="n", memory_type="semantic", content="old fact")
    event = MemoryEvent(
        kind=EventKind.WRITE, namespace="n", payload={"record": record.model_dump(mode="json")}
    )
    appended = await storage.append_event(event)
    assert appended.seq == 1

    # Age the event far past the retention window up front.
    old = datetime(2020, 1, 1, tzinfo=UTC).isoformat()
    async with storage._client.engine.begin() as conn:
        from sqlalchemy import text

        await conn.execute(text("UPDATE memory_events SET ts = :ts"), {"ts": old})

    runner = make_runner()
    # No projector has applied the event yet -> prune must keep it regardless of age.
    stats = await runner.run("event_log_prune", ctx)
    assert stats == {"status": "ok", "pruned": 0, "rebuild": "limited"}

    advanced = await storage.advance_records(appended.seq, 1, fold_records)
    assert (advanced.cursor, advanced.applied_count, advanced.complete) == (1, 1, True)
    assert await storage.get_offset("records") == 1
    assert await storage.get_record(record.record_id) is not None
    stats = await runner.run("event_log_prune", ctx)
    assert stats == {"status": "ok", "pruned": 1, "rebuild": "limited"}

    full_ctx, _full_storage = await make_ctx(mode="full")
    assert (await runner.run("event_log_prune", full_ctx))["status"] == "skipped"


async def test_dead_letter_logs_and_returns_error_without_raising() -> None:
    runner = InlineRunner()

    async def explode(_ctx: PipelineContext) -> dict[str, object]:
        raise RuntimeError("kaboom")

    runner.register("explode", explode)
    ctx, _storage = await make_ctx()
    stats = await runner.run("explode", ctx)
    assert stats["status"] == "error" and "kaboom" in str(stats["error"])
    assert (await runner.run("unknown", ctx))["status"] == "error"
