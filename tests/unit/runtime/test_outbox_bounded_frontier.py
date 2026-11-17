"""Immutable outbox frontier controls using real JobBook and SQLite storage."""

from __future__ import annotations

import asyncio
import inspect
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from memspine.clients.sqlite.sync import sqlite_sync_engine
from memspine.runtime.outbox import SqlJobStore
from memspine.runtime.runner import InlineRunner
from memspine.schemas.durable.common import OwnerScope

SCOPE = OwnerScope(tenant="invented", owner="a")
OTHER = OwnerScope(tenant="invented", owner="b")


def _assert_worktree_source() -> None:
    source = Path(__file__).resolve().parents[3] / "src"
    assert Path(inspect.getfile(InlineRunner)).resolve().is_relative_to(source)
    for name, module in sys.modules.items():
        if name == "memspine" or name.startswith("memspine."):
            path = getattr(module, "__file__", None)
            if path is not None:
                assert Path(path).resolve().is_relative_to(source)


async def test_fixed_wait_does_not_chase_discovery_appended_by_handler(tmp_path: Path) -> None:
    _assert_worktree_source()
    runner = InlineRunner(
        SqlJobStore(sqlite_sync_engine(str(tmp_path / "frontier.db"), busy_timeout_s=5.0))
    )
    seen: list[int] = []

    async def prepare(scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        return payload

    async def commit(scope: OwnerScope, offset: int, prepared: Any) -> None:
        seen.append(offset)
        if offset == 0:
            for later in range(1, 5):
                await runner.enqueue(SCOPE, "discovery", {"n": later})

    runner.register("discovery", prepare=prepare, commit=commit)
    await runner.enqueue(SCOPE, "discovery", {"n": 0})
    await runner.enqueue(OTHER, "discovery", {"n": 100})
    outcome = await runner.wait(SCOPE, ["discovery"], timeout=1.0)
    assert outcome.targets == {"discovery": 0}
    assert outcome.status == "ready"
    assert seen == [0]
    assert runner.book.progress(SCOPE, "discovery").watermark == 0
    assert runner.store.last_offset(SCOPE, "discovery") == 4
    assert runner.book.progress(OTHER, "discovery").watermark == -1
    await runner.drain_through(SCOPE, "discovery", 4)
    assert seen == [0, 1, 2, 3, 4]


async def test_coalesced_job_releases_suffix_at_absolute_cut(tmp_path: Path) -> None:
    _assert_worktree_source()
    runner = InlineRunner(
        SqlJobStore(sqlite_sync_engine(str(tmp_path / "coalesced.db"), busy_timeout_s=5.0))
    )
    seen: list[int] = []

    async def prepare(scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        seen.append(offset)
        return payload

    async def commit(scope: OwnerScope, offset: int, prepared: Any) -> None:
        return None

    runner.register("discovery", prepare=prepare, commit=commit)
    for i in range(5):
        await runner.enqueue(SCOPE, "discovery", {"n": i})
    original = runner.store.live_jobs()[0]
    assert original.target_offset == 4
    report = await runner.drain_through(SCOPE, "discovery", 0)
    assert report.released == 1
    assert seen == [0]
    assert runner.book.progress(SCOPE, "discovery").watermark == 0
    remaining = runner.store.live_jobs()[0]
    assert remaining.target_offset == 4 and remaining.attempts == 0
    await runner.drain_through(SCOPE, "discovery", 4)
    assert seen == [0, 1, 2, 3, 4]
    assert runner.book.progress(SCOPE, "discovery").watermark == 4


async def test_hole_above_cut_is_not_retried(tmp_path: Path) -> None:
    _assert_worktree_source()
    runner = InlineRunner(
        SqlJobStore(sqlite_sync_engine(str(tmp_path / "holes.db"), busy_timeout_s=5.0))
    )
    seen: list[int] = []
    fail_once = True

    async def prepare(scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        nonlocal fail_once
        seen.append(offset)
        if offset == 1 and fail_once:
            fail_once = False
            raise RuntimeError("invented transient derivation failure")
        return payload

    async def commit(scope: OwnerScope, offset: int, prepared: Any) -> None:
        return None

    runner.register("discovery", prepare=prepare, commit=commit)
    for i in range(3):
        await runner.enqueue(SCOPE, "discovery", {"n": i})
    first = await runner.drain_through(SCOPE, "discovery", 1)
    assert first.holes == 1 and seen == [0, 1]
    assert runner.book.progress(SCOPE, "discovery").watermark == 1
    earlier = await runner.drain_through(SCOPE, "discovery", 0)
    assert earlier.hole_retries == 0 and seen == [0, 1]
    retry = await runner.drain_through(SCOPE, "discovery", 1)
    assert retry.hole_filled == 1 and seen == [0, 1, 1]
    assert runner.book.progress(SCOPE, "discovery").watermark == 1


async def test_competing_claim_keeps_bounded_prefix_pending(tmp_path: Path) -> None:
    _assert_worktree_source()
    runner = InlineRunner(
        SqlJobStore(sqlite_sync_engine(str(tmp_path / "claim.db"), busy_timeout_s=5.0))
    )
    seen: list[int] = []

    async def prepare(scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        seen.append(offset)
        return payload

    async def commit(scope: OwnerScope, offset: int, prepared: Any) -> None:
        return None

    runner.register("discovery", prepare=prepare, commit=commit)
    await runner.enqueue(SCOPE, "discovery", {"n": 0})
    other = runner.book.claim("other-worker", timedelta(minutes=1), scope=SCOPE, stage="discovery")
    assert other is not None
    result = await runner.drain_through(SCOPE, "discovery", 0)
    assert result.items == 0 and seen == []
    assert runner.book.progress(SCOPE, "discovery").watermark == -1
    assert runner.book.release(other.job.job_id, other.lease.epoch).ok
    await runner.drain_through(SCOPE, "discovery", 0)
    assert seen == [0]


async def test_cancelled_bounded_claim_releases_without_consuming_suffix(tmp_path: Path) -> None:
    _assert_worktree_source()
    runner = InlineRunner(
        SqlJobStore(sqlite_sync_engine(str(tmp_path / "cancel.db"), busy_timeout_s=5.0))
    )
    entered = asyncio.Event()
    release = asyncio.Event()
    seen: list[int] = []

    async def prepare(scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        entered.set()
        await release.wait()
        seen.append(offset)
        return payload

    async def commit(scope: OwnerScope, offset: int, prepared: Any) -> None:
        return None

    runner.register("discovery", prepare=prepare, commit=commit)
    await runner.enqueue(SCOPE, "discovery", {"n": 0})
    await runner.enqueue(SCOPE, "discovery", {"n": 1})
    task = asyncio.create_task(runner.drain_through(SCOPE, "discovery", 0))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert runner.book.progress(SCOPE, "discovery").watermark == -1
    assert runner.store.live_jobs()[0].attempts == 0
    release.set()
    await runner.drain_through(SCOPE, "discovery", 0)
    assert seen == [0]
    assert runner.store.last_offset(SCOPE, "discovery") == 1
