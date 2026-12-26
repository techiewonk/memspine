"""The Engine-facing transport dispatches real durable scopes to its bound Activity."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

import memspine.runtime.temporal_outbox as temporal_outbox
from memspine.clients.sqlite.sync import sqlite_sync_engine
from memspine.runtime.jobs import RetryBudget
from memspine.runtime.outbox import SqlJobStore
from memspine.runtime.temporal_outbox import (
    OUTBOX_DRAIN_ACTIVITY,
    InvalidDrainRequest,
    TemporalOutboxRunner,
    drain_request,
)
from memspine.runtime.transport import TransportRunner
from memspine.schemas.durable.common import OwnerScope

requires_temporal_sdk = pytest.mark.skipif(
    importlib.util.find_spec("temporalio") is None,
    reason="workflow dispatch requires memspine[temporal]",
)


class _Handle:
    def __init__(self, run: Callable[[], Any]) -> None:
        self._run = run

    async def result(self) -> dict[str, Any]:
        return cast(dict[str, Any], await self._run())


class _Client:
    def __init__(self, worker: _Worker) -> None:
        self.worker = worker
        self.calls: list[tuple[str, str]] = []
        self.after_last_step: Callable[[dict[str, Any]], Any] | None = None

    async def start_workflow(self, name: str, request: dict[str, Any], **kw: Any) -> _Handle:
        assert name == "memspine.outbox.drain"
        assert kw["id"].startswith("memspine-outbox-")
        self.calls.append((request["owner"], request["stage"]))

        async def run() -> dict[str, Any]:
            activity = self.worker.activities[OUTBOX_DRAIN_ACTIVITY].__self__
            totals: dict[str, Any] = {"steps": 0, "items": 0, "holes": 0}
            for _ in range(100):
                step = await activity.drain(request)
                totals["steps"] += 1
                totals["items"] += step["items"]
                totals["holes"] += step["holes"]
                if not step["more"]:
                    if self.after_last_step is not None:
                        callback, self.after_last_step = self.after_last_step, None
                        await callback(request)
                    return totals
            raise AssertionError("fake workflow did not converge")

        return _Handle(run)


class _Worker:
    task_queue = "test-queue"

    def __init__(self) -> None:
        self.activities: dict[str, Any] = {}
        self.client = _Client(self)

    def register_activity(self, name: str, fn: Any) -> None:
        assert name not in self.activities
        self.activities[name] = fn


def _runner(db: Path, *, deployment_id: str = "test-deployment") -> TemporalOutboxRunner:
    return TemporalOutboxRunner(
        SqlJobStore(sqlite_sync_engine(str(db), busy_timeout_s=10.0)),
        deployment_id=deployment_id,
        config_fingerprint=hashlib.sha256(str(db.resolve()).encode()).hexdigest(),
        activity_timeout_s=30,
        retry_max_attempts=2,
    )


async def test_temporal_runner_fixed_prefix_uses_worker_step_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _runner(tmp_path / "bounded.sqlite")
    scope = OwnerScope(tenant="default", owner="bounded")
    committed: list[int] = []

    async def prepare(scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        return payload

    async def commit(scope: OwnerScope, offset: int, payload: Any) -> None:
        committed.append(offset)

    runner.register("window", prepare=prepare, commit=commit)
    worker = _Worker()
    runner.bind(worker)
    for n in range(5):
        await runner.enqueue(scope, "window", {"n": n})
    requests: list[dict[str, Any]] = []

    async def fake_kick(client: Any, **kwargs: Any) -> _Handle:
        request = runner.request(kwargs["scope"], kwargs["stage"], through=kwargs["through"])
        requests.append(request)

        async def run() -> dict[str, Any]:
            activity = worker.activities[OUTBOX_DRAIN_ACTIVITY].__self__
            step = await activity.drain(request)
            return {"steps": 1, "items": step["items"], "holes": step["holes"]}

        return _Handle(run)

    monkeypatch.setattr(temporal_outbox, "kick_outbox_drain", fake_kick)
    try:
        report = await runner.drain_through(scope, "window", 0)
        assert report.items == 1 and committed == [0] and requests[0]["through"] == 0
        assert runner.book.progress(scope, "window").watermark == 0
        report = await runner.drain_through(scope, "window", 4)
        assert report.items == 4 and committed == [0, 1, 2, 3, 4]
    finally:
        runner.close()


class _RecordingTask:
    def __init__(self) -> None:
        self.messages: list[tuple[Any, ...]] = []

    async def kiq(self, *args: Any) -> None:
        self.messages.append(args)


class _RecordingBroker:
    def __init__(self) -> None:
        self.task = _RecordingTask()

    def register_task(self, fn: Any, *, task_name: str) -> _RecordingTask:
        self.fn = fn
        return self.task

    async def startup(self) -> None:
        pass


async def test_producer_only_transport_never_runs_bounded_work_inline(tmp_path: Path) -> None:
    broker = _RecordingBroker()
    runner = TransportRunner(
        SqlJobStore(sqlite_sync_engine(str(tmp_path / "producer.sqlite"), busy_timeout_s=10.0)),
        broker=broker,
        local_drain=False,
    )
    scope = OwnerScope(tenant="default", owner="producer")
    committed: list[int] = []

    async def prepare(scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        return payload

    async def commit(scope: OwnerScope, offset: int, payload: Any) -> None:
        committed.append(offset)

    runner.register("window", prepare=prepare, commit=commit)
    try:
        await runner.enqueue(scope, "window", {"n": 0})
        await runner.enqueue(scope, "window", {"n": 1})
        report = await runner.drain_through(scope, "window", 0)
        assert report.items == 0 and committed == []
        assert runner.book.progress(scope, "window").watermark == -1
        assert any(len(message) == 2 and message[1] == 0 for message in broker.task.messages)
        outcome = await runner.wait_targets(scope, {"window": 0}, 0.01)
        assert outcome.status == "partial" and committed == []
        [job] = runner.book.live_jobs(scope, "window")
        handled = await runner.handle(job.job_id, through=0)
        assert handled["items"] == 1 and committed == [0]
        assert runner.book.progress(scope, "window").watermark == 0
    finally:
        runner.close()


async def test_temporal_runner_kicks_bounded_hole_after_watermark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _runner(tmp_path / "hole.sqlite")
    scope = OwnerScope(tenant="default", owner="hole")
    attempts: list[int] = []

    async def prepare(scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        attempts.append(offset)
        if len(attempts) == 1:
            raise RuntimeError("transient")
        return payload

    async def commit(scope: OwnerScope, offset: int, prepared: Any) -> None:
        pass

    runner.register("window", prepare=prepare, commit=commit)
    worker = _Worker()
    runner.bind(worker)
    await runner.enqueue(scope, "window", {"n": 0})
    cuts: list[int] = []

    async def fake_kick(client: Any, **kwargs: Any) -> _Handle:
        cuts.append(kwargs["through"])
        request = runner.request(kwargs["scope"], kwargs["stage"], through=kwargs["through"])

        async def run() -> dict[str, Any]:
            activity = worker.activities[OUTBOX_DRAIN_ACTIVITY].__self__
            step = await activity.drain(request)
            return {"steps": 1, "items": step["items"], "holes": step["holes"]}

        return _Handle(run)

    monkeypatch.setattr(temporal_outbox, "kick_outbox_drain", fake_kick)
    try:
        first = await runner.drain_through(scope, "window", 0)
        assert first.holes == 1 and attempts == [0]
        assert runner.book.progress(scope, "window").watermark == 0
        second = await runner.drain_through(scope, "window", 0)
        assert second.items == 0 and attempts == [0, 0]
        assert not runner.book.progress(scope, "window").holes
        assert cuts == [0, 0]
    finally:
        runner.close()


async def test_temporal_runner_does_not_report_exhausted_prefix_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _runner(tmp_path / "pending.sqlite")
    scope = OwnerScope(tenant="default", owner="pending")

    async def prepare(scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        return payload

    async def commit(scope: OwnerScope, offset: int, prepared: Any) -> None:
        pass

    runner.register("window", prepare=prepare, commit=commit)
    worker = _Worker()
    runner.bind(worker)
    await runner.enqueue(scope, "window", {"n": 0})

    async def fake_kick(client: Any, **kwargs: Any) -> _Handle:
        assert kwargs["through"] == 0

        async def run() -> dict[str, Any]:
            return {"steps": 1, "items": 0, "holes": 1, "pending": True}

        return _Handle(run)

    monkeypatch.setattr(temporal_outbox, "kick_outbox_drain", fake_kick)
    try:
        with pytest.raises(RuntimeError, match="pending an unwaived hole"):
            await runner.drain_through(scope, "window", 0)
    finally:
        runner.close()


@pytest.mark.parametrize("future_queued", [False, True])
async def test_producer_only_transport_kicks_retained_hole_job(
    tmp_path: Path, future_queued: bool
) -> None:
    broker = _RecordingBroker()
    runner = TransportRunner(
        SqlJobStore(sqlite_sync_engine(str(tmp_path / "hole.sqlite"), busy_timeout_s=10.0)),
        broker=broker,
        local_drain=False,
    )
    scope = OwnerScope(tenant="default", owner="hole")
    attempts: list[int] = []
    committed: list[int] = []

    async def prepare(scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        attempts.append(offset)
        if offset == 0 and attempts.count(0) == 1:
            raise RuntimeError("transient")
        return payload

    async def commit(scope: OwnerScope, offset: int, prepared: Any) -> None:
        committed.append(offset)

    runner.register("window", prepare=prepare, commit=commit)
    try:
        handle = await runner.enqueue(scope, "window", {"n": 0})
        await runner.handle(handle.job_id, through=0)
        assert runner.book.progress(scope, "window").watermark == 0
        wakeup = await runner.enqueue(scope, "window", {"n": 1}) if future_queued else handle
        before = len(broker.task.messages)
        await runner.drain_through(scope, "window", 0)
        assert committed == [] and broker.task.messages[before:] == [(wakeup.job_id, 0)]
        await runner.handle(wakeup.job_id, through=0)
        assert attempts == [0, 0] and committed == [0]
        assert not runner.book.progress(scope, "window").holes
        before = len(broker.task.messages)
        await runner.drain_through(scope, "window", 0)
        assert len(broker.task.messages) == before
    finally:
        runner.close()


async def test_producer_only_transport_does_not_rekick_exhausted_hole(tmp_path: Path) -> None:
    broker = _RecordingBroker()
    runner = TransportRunner(
        SqlJobStore(sqlite_sync_engine(str(tmp_path / "exhausted.sqlite"), busy_timeout_s=10.0)),
        broker=broker,
        local_drain=False,
        budget=RetryBudget(max_hole_attempts=1),
    )
    scope = OwnerScope(tenant="default", owner="exhausted")

    async def prepare(scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        raise RuntimeError("persistent controlled failure")

    async def commit(scope: OwnerScope, offset: int, prepared: Any) -> None:
        raise AssertionError("failed item must not commit")

    runner.register("window", prepare=prepare, commit=commit)
    try:
        handle = await runner.enqueue(scope, "window", {"n": 0})
        await runner.handle(handle.job_id, through=0)
        progress = runner.book.progress(scope, "window")
        assert progress.watermark == 0 and len(progress.open_holes) == 1
        assert not runner.book.holes_to_retry(scope, "window")
        before = len(broker.task.messages)
        await runner.drain_through(scope, "window", 0)
        assert len(broker.task.messages) == before
        assert not progress.open_holes[0].waived
    finally:
        runner.close()


@requires_temporal_sdk
async def test_dispatches_discovery_before_new_window_and_reopened_scopes(
    tmp_path: Path,
) -> None:
    db = tmp_path / "outbox.sqlite"
    old = OwnerScope(tenant="default", owner="unseen")
    new = OwnerScope(tenant="default", owner="current")
    produced: list[str] = []
    runner = _runner(db)

    async def prepare(scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        return payload

    async def discovery_commit(scope: OwnerScope, offset: int, payload: Any) -> None:
        produced.append(f"discovery:{scope.owner}")
        await runner.enqueue(scope, "window", {"value": payload["value"]})

    async def window_commit(scope: OwnerScope, offset: int, payload: Any) -> None:
        produced.append(f"window:{scope.owner}")

    runner.register("window.discovery", prepare=prepare, commit=discovery_commit)
    runner.register("window", prepare=prepare, commit=window_commit)
    worker = _Worker()
    runner.bind(worker)
    await runner.enqueue(old, "window.discovery", {"value": 1})
    await runner.enqueue(new, "window", {"value": 2})
    report = await runner.start()
    assert report.items == 3
    assert produced == ["discovery:unseen", "window:current", "window:unseen"]
    assert worker.client.calls == [
        ("unseen", "window.discovery"),
        ("current", "window"),
        ("unseen", "window"),
    ]
    assert (await runner.drain()).items == 0
    runner.close()


@requires_temporal_sdk
async def test_rekicks_new_work_arriving_as_workflow_completes(tmp_path: Path) -> None:
    runner = _runner(tmp_path / "outbox.sqlite")
    scope = OwnerScope(tenant="default", owner="same")
    committed: list[int] = []

    async def prepare(scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        return payload

    async def commit(scope: OwnerScope, offset: int, payload: Any) -> None:
        committed.append(offset)

    runner.register("window", prepare=prepare, commit=commit)
    worker = _Worker()
    runner.bind(worker)
    await runner.enqueue(scope, "window", {"n": 1})

    async def late_item(request: dict[str, Any]) -> None:
        await runner.enqueue(scope, "window", {"n": 2})

    worker.client.after_last_step = late_item
    report = await runner.drain(scope)
    assert report.items == 2
    assert committed == [0, 1]
    assert worker.client.calls == [("same", "window"), ("same", "window")]
    runner.close()


async def test_unbound_transport_never_drains_inline(tmp_path: Path) -> None:
    runner = _runner(tmp_path / "outbox.sqlite")
    with pytest.raises(RuntimeError, match="started worker"):
        await runner.drain()
    runner.close()


async def test_stop_waits_for_inflight_activity_before_store_close(tmp_path: Path) -> None:
    runner = _runner(tmp_path / "outbox.sqlite")
    scope = OwnerScope(tenant="default", owner="active")
    entered = asyncio.Event()
    release = asyncio.Event()

    async def prepare(scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        entered.set()
        await release.wait()
        return payload

    async def commit(scope: OwnerScope, offset: int, payload: Any) -> None:
        pass

    runner.register("window", prepare=prepare, commit=commit)
    worker = _Worker()
    runner.bind(worker)
    await runner.enqueue(scope, "window", {"n": 1})
    activity = worker.activities[OUTBOX_DRAIN_ACTIVITY].__self__
    active = asyncio.create_task(activity.drain(runner.request(scope, "window")))
    stopped: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        stopped = asyncio.create_task(runner.stop(30))  # the write may be slow on a busy machine
        await asyncio.sleep(0.05)
        assert not stopped.done(), "stop returned while the Activity still uses the outbox store"
    finally:
        release.set()
        await active
        if stopped is not None:
            await stopped
        runner.close()


async def test_stop_waits_for_sql_thread_after_caller_cancel(tmp_path: Path) -> None:
    runner = _runner(tmp_path / "outbox.sqlite")
    entered = threading.Event()
    release = threading.Event()

    def blocked_io() -> None:
        entered.set()
        release.wait()

    caller = asyncio.create_task(runner._io(blocked_io))
    stopped: asyncio.Task[Any] | None = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        stopped = asyncio.create_task(runner.stop(0))
        await asyncio.sleep(0.05)
        assert not stopped.done(), "stop returned while cancelled SQL work still ran"
    finally:
        release.set()
        if stopped is not None:
            await stopped
        runner.close()


async def test_outbox_activity_rejects_work_for_a_different_backend(tmp_path: Path) -> None:
    """Workers sharing a task queue must not apply another backend's drain request."""
    intended = _runner(tmp_path / "intended.sqlite")
    wrong = _runner(tmp_path / "wrong.sqlite")
    scope = OwnerScope(tenant="default", owner="shared")
    wrong_commits: list[int] = []

    async def prepare(scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        return payload

    async def commit_wrong(scope: OwnerScope, offset: int, payload: Any) -> None:
        wrong_commits.append(offset)

    intended.register("window", prepare=prepare, commit=commit_wrong)
    wrong.register("window", prepare=prepare, commit=commit_wrong)
    await intended.enqueue(scope, "window", {"backend": "intended"})
    await wrong.enqueue(scope, "window", {"backend": "wrong"})
    worker = _Worker()
    wrong.bind(worker)
    try:
        activity = worker.activities[OUTBOX_DRAIN_ACTIVITY].__self__
        for request in (
            intended.request(scope, "window"),
            drain_request(scope, "window"),
            {**wrong.request(scope, "window"), "deployment_id": "different-deployment"},
            {**wrong.request(scope, "window"), "config_fingerprint": "0" * 64},
        ):
            with pytest.raises(InvalidDrainRequest, match="identity mismatch"):
                await activity.drain(request)
        assert wrong_commits == [], "another backend's Activity accepted the intended drain"
        assert (await activity.drain(wrong.request(scope, "window")))["items"] == 1
        assert wrong_commits == [0]
    finally:
        intended.close()
        wrong.close()


@requires_temporal_sdk
async def test_attached_identity_failure_is_nonretryable_temporal_error(tmp_path: Path) -> None:
    from temporalio import testing
    from temporalio.exceptions import ApplicationError

    runner = _runner(tmp_path / "outbox.sqlite")
    worker = _Worker()
    runner.bind(worker)
    activity = worker.activities[OUTBOX_DRAIN_ACTIVITY].__self__
    scope = OwnerScope(tenant="default", owner="shared")
    bad = {**runner.request(scope, "window"), "deployment_id": "other"}
    try:
        with pytest.raises(ApplicationError) as error:
            await testing.ActivityEnvironment().run(activity.temporal_activity, bad)
        assert error.value.type == "InvalidOutboxDrain"
        assert error.value.non_retryable
    finally:
        runner.close()
