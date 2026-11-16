"""Two-client controls for atomic enqueue and administrative drain release."""

from __future__ import annotations

import threading
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from memspine.clients.sqlite.sync import sqlite_sync_engine
from memspine.runtime import jobs as jobs_module
from memspine.runtime import outbox as outbox_module
from memspine.runtime.jobs import DrainPlan, InMemoryJobStore, JobBook, ManualClock
from memspine.runtime.outbox import SqlJobStore
from memspine.schemas.durable.common import OwnerScope

SCOPE = OwnerScope(tenant="race", owner="queue")
TTL = timedelta(minutes=5)


def books(tmp_path: Path, backend: str) -> tuple[JobBook, JobBook, Any, Any, ManualClock]:
    clock = ManualClock()
    if backend == "sqlite":
        path = str(tmp_path / "enqueue.db")
        first: Any = SqlJobStore(sqlite_sync_engine(path, busy_timeout_s=10))
        second: Any = SqlJobStore(sqlite_sync_engine(path, busy_timeout_s=10))
    else:
        first = second = InMemoryJobStore()
    return JobBook(first, clock), JobBook(second, clock), first, second, clock


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
@pytest.mark.parametrize("target", [1, 2])
def test_claim_wins_before_trigger_reroutes_without_regression(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    target: int,
) -> None:
    old, other, first, _, _ = books(tmp_path, backend)
    initial = old.enqueue(SCOPE, "derive", 1)
    ready, proceed = threading.Event(), threading.Event()
    original = first.enqueue_trigger

    def paused(*args: Any, **kwargs: Any) -> Any:
        ready.set()
        assert proceed.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(first, "enqueue_trigger", paused)
    result: list[Any] = []
    worker = threading.Thread(target=lambda: result.append(old.enqueue(SCOPE, "derive", target)))
    worker.start()
    try:
        assert ready.wait(10)
        claim = other.claim("worker", TTL, scope=SCOPE, stage="derive")
        assert claim is not None and claim.job.job_id == initial.job_id
    finally:
        proceed.set()
        worker.join(10)
    assert not worker.is_alive() and len(result) == 1
    assert other.get(initial.job_id).state == "running"
    assert other.get(initial.job_id).epoch == 1
    if target == 1:
        assert result[0].state == "coalesced"
        assert result[0].coalesced_into == initial.job_id
        assert len(other.live_jobs(SCOPE, "derive")) == 1
    else:
        assert result[0].state == "queued"
        assert result[0].target_offset == 2
        assert sorted(j.state for j in other.live_jobs(SCOPE, "derive")) == ["queued", "running"]


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_trigger_wins_before_claim_freezes_extended_target(tmp_path: Path, backend: str) -> None:
    first, second, _, _, _ = books(tmp_path, backend)
    original = first.enqueue(SCOPE, "derive", 1)
    extra = second.enqueue(SCOPE, "derive", 2)
    assert extra.state == "coalesced" and extra.coalesced_into == original.job_id
    claim = first.claim("worker", TTL, scope=SCOPE, stage="derive")
    assert claim is not None and claim.job.job_id == original.job_id
    assert claim.job.target_offset == 2 and claim.job.epoch == 1


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
@pytest.mark.parametrize("targets", [(1, 1), (1, 2)])
def test_concurrent_new_triggers_admit_one_follow_up(
    tmp_path: Path,
    backend: str,
    targets: tuple[int, int],
) -> None:
    first, second, _, _, _ = books(tmp_path, backend)
    barrier = threading.Barrier(2)
    results: list[Any] = []
    errors: list[BaseException] = []

    def enqueue(book: JobBook, target: int) -> None:
        try:
            barrier.wait(10)
            results.append(book.enqueue(SCOPE, "derive", target))
        except BaseException as exc:
            errors.append(exc)

    a = threading.Thread(target=enqueue, args=(first, targets[0]))
    b = threading.Thread(target=enqueue, args=(second, targets[1]))
    a.start()
    b.start()
    a.join(10)
    b.join(10)
    assert not errors and not a.is_alive() and not b.is_alive()
    assert sorted(h.state for h in results) == ["coalesced", "queued"]
    queued = next(j for j in first.live_jobs(SCOPE, "derive") if j.state == "queued")
    assert queued.target_offset == max(targets)
    coalesced = next(h for h in results if h.state == "coalesced")
    assert coalesced.coalesced_into == queued.job_id
    assert len(first.live_jobs(SCOPE, "derive")) == 1


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_concurrent_triggers_behind_running_job_admit_one_follow_up(
    tmp_path: Path,
    backend: str,
) -> None:
    first, second, _, _, _ = books(tmp_path, backend)
    initial = first.enqueue(SCOPE, "derive", 0)
    claim = first.claim("worker", TTL)
    assert claim is not None and claim.job.job_id == initial.job_id
    barrier = threading.Barrier(2)
    results: list[Any] = []

    def enqueue(book: JobBook, target: int) -> None:
        barrier.wait(10)
        results.append(book.enqueue(SCOPE, "derive", target))

    a = threading.Thread(target=enqueue, args=(first, 1))
    b = threading.Thread(target=enqueue, args=(second, 2))
    a.start()
    b.start()
    a.join(10)
    b.join(10)
    assert not a.is_alive() and not b.is_alive()
    assert sorted(h.state for h in results) == ["coalesced", "queued"]
    queued = next(j for j in first.live_jobs(SCOPE, "derive") if j.state == "queued")
    assert queued.target_offset == 2
    assert next(h for h in results if h.state == "coalesced").coalesced_into == queued.job_id


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_cancel_before_trigger_creates_new_coverage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    first, second, store, _, _ = books(tmp_path, backend)
    initial = first.enqueue(SCOPE, "derive", 1)
    claim = first.claim("worker", TTL)
    assert claim is not None
    ready, proceed = threading.Event(), threading.Event()
    original = store.enqueue_trigger

    def paused(*args: Any, **kwargs: Any) -> Any:
        ready.set()
        assert proceed.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "enqueue_trigger", paused)
    results: list[Any] = []
    worker = threading.Thread(target=lambda: results.append(first.enqueue(SCOPE, "derive", 1)))
    worker.start()
    try:
        assert ready.wait(10)
        assert second.cancel(initial.job_id).state == "cancelled"
    finally:
        proceed.set()
        worker.join(10)
    assert not worker.is_alive()
    assert len(results) == 1 and results[0].state == "queued"
    assert results[0].job_id != initial.job_id
    assert first.live_jobs(SCOPE, "derive")[0].job_id == results[0].job_id


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_queued_cancel_cannot_regress_extended_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    first, second, store, _, _ = books(tmp_path, backend)
    initial = first.enqueue(SCOPE, "derive", 1)
    ready, proceed = threading.Event(), threading.Event()
    original = store.put_job_if

    def paused(*args: Any, **kwargs: Any) -> Any:
        if threading.current_thread().name == "cancel-old":
            ready.set()
            assert proceed.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "put_job_if", paused)
    cancelled: list[Any] = []
    worker = threading.Thread(
        target=lambda: cancelled.append(first.cancel(initial.job_id)), name="cancel-old"
    )
    worker.start()
    try:
        assert ready.wait(10)
        extended = second.enqueue(SCOPE, "derive", 2)
        assert extended.state == "coalesced" and extended.coalesced_into == initial.job_id
    finally:
        proceed.set()
        worker.join(10)
    assert not worker.is_alive() and len(cancelled) == 1
    assert cancelled[0].state == "cancelled" and cancelled[0].target_offset == 2
    assert second.get(initial.job_id).target_offset == 2


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_failed_coalesced_record_rolls_back_target_extension(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    first, second, _, _, _ = books(tmp_path, backend)
    initial = first.enqueue(SCOPE, "derive", 1)
    if backend == "sqlite":
        original = outbox_module._job_to_row

        def fail_record(job: Any) -> Any:
            if job.state == "coalesced":
                raise RuntimeError("injected coalesced insert failure")
            return original(job)

        monkeypatch.setattr(outbox_module, "_job_to_row", fail_record)
    else:
        original_job = jobs_module.Job

        def fail_record(*args: Any, **kwargs: Any) -> Any:
            if args[5] == "coalesced":
                raise RuntimeError("injected coalesced insert failure")
            return original_job(*args, **kwargs)

        monkeypatch.setattr(jobs_module, "Job", fail_record)
    with pytest.raises(RuntimeError, match="injected coalesced insert failure"):
        second.enqueue(SCOPE, "derive", 2)
    assert first.get(initial.job_id).target_offset == 1
    assert len(first.live_jobs(SCOPE, "derive")) == 1


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
@pytest.mark.parametrize("winner", ["commit", "cancel"])
def test_terminal_transition_wins_over_stale_drain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    winner: str,
) -> None:
    first, second, store, _, clock = books(tmp_path, backend)
    handle = first.enqueue(SCOPE, "derive", 0)
    claim = first.claim("worker", TTL)
    assert claim is not None
    plan = first.drain_plan(clock() + timedelta(seconds=1), lambda _: None)
    ready, proceed = threading.Event(), threading.Event()
    original = store.put_job_if

    def paused(*args: Any, **kwargs: Any) -> Any:
        if threading.current_thread().name == "stale-drain":
            ready.set()
            assert proceed.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "put_job_if", paused)
    released: list[list[str]] = []
    worker = threading.Thread(
        target=lambda: released.append(first.apply_drain_plan(plan)), name="stale-drain"
    )
    worker.start()
    try:
        assert ready.wait(10)
        if winner == "commit":
            assert second.commit(handle.job_id, claim.lease.epoch).ok
        else:
            assert second.cancel(handle.job_id).state == "cancelled"
    finally:
        proceed.set()
        worker.join(10)
    assert not worker.is_alive() and released == [[]]
    assert second.get(handle.job_id).state == ("succeeded" if winner == "commit" else "cancelled")


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_drain_release_wins_and_reports_only_released_id(tmp_path: Path, backend: str) -> None:
    first, second, _, _, clock = books(tmp_path, backend)
    handle = first.enqueue(SCOPE, "derive", 0)
    claim = first.claim("worker", TTL)
    assert claim is not None
    plan = first.drain_plan(clock() + timedelta(seconds=1), lambda _: None)
    assert first.apply_drain_plan(plan) == [handle.job_id]
    assert first.apply_drain_plan(plan) == []
    assert second.get(handle.job_id).state == "queued"
    assert not second.commit(handle.job_id, claim.lease.epoch).ok


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_reclaimed_epoch_wins_over_stale_drain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    first, second, store, _, clock = books(tmp_path, backend)
    handle = first.enqueue(SCOPE, "derive", 0)
    claim = first.claim("old", TTL)
    assert claim is not None
    plan = first.drain_plan(clock() + timedelta(seconds=1), lambda _: None)
    ready, proceed = threading.Event(), threading.Event()
    original = store.put_job_if

    def paused(*args: Any, **kwargs: Any) -> Any:
        if threading.current_thread().name == "stale-drain":
            ready.set()
            assert proceed.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "put_job_if", paused)
    released: list[list[str]] = []
    worker = threading.Thread(
        target=lambda: released.append(first.apply_drain_plan(plan)), name="stale-drain"
    )
    worker.start()
    try:
        assert ready.wait(10)
        clock.advance(301)
        new_claim = second.claim("new", TTL)
        assert new_claim is not None and new_claim.lease.epoch == claim.lease.epoch + 1
    finally:
        proceed.set()
        worker.join(10)
    assert not worker.is_alive() and released == [[]]
    assert second.get(handle.job_id).state == "running"
    assert second.get(handle.job_id).epoch == new_claim.lease.epoch


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
@pytest.mark.parametrize("bucket", ["release", "finish"])
def test_reclaim_before_apply_does_not_release_new_epoch(
    tmp_path: Path,
    backend: str,
    bucket: str,
) -> None:
    first, second, _, _, clock = books(tmp_path, backend)
    handle = first.enqueue(SCOPE, "derive", 0)
    old = first.claim("old", TTL)
    assert old is not None
    estimate = (lambda _: None) if bucket == "release" else (lambda _: 0.0)
    plan = first.drain_plan(clock() + timedelta(seconds=1), estimate)
    assert plan.bindings[0].job_id == handle.job_id
    assert plan.bindings[0].epoch == old.lease.epoch
    assert plan.bindings[0].lease_owner == "old"
    clock.advance(301)
    current = second.claim("new", TTL)
    assert current is not None and current.lease.epoch == old.lease.epoch + 1
    assert first.apply_drain_plan(plan) == []
    assert second.get(handle.job_id).state == "running"
    assert second.get(handle.job_id).lease_owner == "new"
    assert second.commit(handle.job_id, current.lease.epoch).ok


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_unbound_or_queued_plan_never_releases_later_claim(
    tmp_path: Path,
    backend: str,
) -> None:
    first, second, _, _, clock = books(tmp_path, backend)
    handle = first.enqueue(SCOPE, "derive", 0)
    queued_plan = first.drain_plan(clock() + timedelta(seconds=1), lambda _: None)
    assert queued_plan.keep_queued == (handle.job_id,) and not queued_plan.bindings
    current = second.claim("worker", TTL)
    assert current is not None
    legacy = DrainPlan(clock(), (), (handle.job_id,), ())
    assert first.apply_drain_plan(queued_plan) == []
    assert first.apply_drain_plan(legacy) == []
    assert second.get(handle.job_id).state == "running"
    assert second.commit(handle.job_id, current.lease.epoch).ok


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
@pytest.mark.parametrize("winner", ["commit", "cancel"])
def test_terminal_before_apply_keeps_terminal_state(
    tmp_path: Path,
    backend: str,
    winner: str,
) -> None:
    first, second, _, _, clock = books(tmp_path, backend)
    handle = first.enqueue(SCOPE, "derive", 0)
    claim = first.claim("worker", TTL)
    assert claim is not None
    plan = first.drain_plan(clock() + timedelta(seconds=1), lambda _: None)
    if winner == "commit":
        assert second.commit(handle.job_id, claim.lease.epoch).ok
    else:
        assert second.cancel(handle.job_id).state == "cancelled"
    assert first.apply_drain_plan(plan) == []
    assert second.get(handle.job_id).state == ("succeeded" if winner == "commit" else "cancelled")
