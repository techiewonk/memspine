"""The fence and progress write must share one persistence boundary."""

from __future__ import annotations

import threading
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from memspine.clients.sqlite.sync import sqlite_sync_engine
from memspine.runtime.jobs import InMemoryJobStore, JobBook, ManualClock, RetryBudget, scope_key
from memspine.runtime.outbox import SqlJobStore
from memspine.schemas.durable.common import OwnerScope

SCOPE = OwnerScope(tenant="race", owner="one")
TTL = timedelta(seconds=60)


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
@pytest.mark.parametrize("operation", ["checkpoint", "commit", "fail"])
def test_stolen_epoch_cannot_change_progress_or_terminal_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    operation: str,
) -> None:
    clock = ManualClock()
    if backend == "sqlite":
        path = str(tmp_path / "jobs.db")
        first: Any = SqlJobStore(sqlite_sync_engine(path, busy_timeout_s=10))
        second: Any = SqlJobStore(sqlite_sync_engine(path, busy_timeout_s=10))
    else:
        first = second = InMemoryJobStore()
    old, new = JobBook(first, clock), JobBook(second, clock)
    handle = old.enqueue(SCOPE, "derive", 0)
    claim1 = old.claim("old", TTL)
    assert claim1 is not None
    ready = threading.Event()
    proceed = threading.Event()
    original = first.advance_if

    def paused(*args: Any, **kwargs: Any) -> Any:
        ready.set()
        assert proceed.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(first, "advance_if", paused)
    result: list[Any] = []

    def stale() -> None:
        if operation == "checkpoint":
            result.append(old.checkpoint(handle.job_id, claim1.lease.epoch, 0))
        elif operation == "commit":
            result.append(old.commit(handle.job_id, claim1.lease.epoch))
        else:
            result.append(old.fail(handle.job_id, claim1.lease.epoch, "failed", retryable=False))

    thread = threading.Thread(target=stale)
    thread.start()
    try:
        assert ready.wait(10)
        clock.advance(61)
        claim2 = new.claim("new", TTL)
        assert claim2 is not None and claim2.lease.epoch == claim1.lease.epoch + 1
    finally:
        proceed.set()
        thread.join(10)
    assert not thread.is_alive()
    assert len(result) == 1 and not result[0].ok
    assert new.progress(SCOPE, "derive").watermark == -1
    assert new.get(handle.job_id).state == "running"
    assert new.get(handle.job_id).epoch == claim2.lease.epoch
    assert new.checkpoint(handle.job_id, claim2.lease.epoch, 0).ok
    assert new.commit(handle.job_id, claim2.lease.epoch).ok
    assert new.progress(SCOPE, "derive").watermark == 0


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_invalid_commit_rolls_back_job_and_progress(tmp_path: Path, backend: str) -> None:
    clock = ManualClock()
    store: Any = (
        SqlJobStore(sqlite_sync_engine(str(tmp_path / "rollback.db"), busy_timeout_s=10))
        if backend == "sqlite"
        else InMemoryJobStore()
    )
    book = JobBook(store, clock)
    handle = book.enqueue(SCOPE, "derive", 0)
    claim = book.claim("owner", TTL)
    assert claim is not None
    with pytest.raises(ValueError, match="unknown failure class"):
        book.commit(handle.job_id, claim.lease.epoch, {0: ("invalid", "bad")})
    assert book.get(handle.job_id).state == "running"
    assert book.progress(SCOPE, "derive").watermark == -1
    assert book.commit(handle.job_id, claim.lease.epoch).ok


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
@pytest.mark.parametrize("operation", ["checkpoint", "commit", "fail", "heartbeat", "release"])
def test_lease_expiring_before_mutation_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    operation: str,
) -> None:
    clock = ManualClock()
    store: Any = (
        SqlJobStore(sqlite_sync_engine(str(tmp_path / "expiry.db"), busy_timeout_s=10))
        if backend == "sqlite"
        else InMemoryJobStore()
    )
    book = JobBook(store, clock)
    handle = book.enqueue(SCOPE, "derive", 0)
    claim = book.claim("owner", TTL)
    assert claim is not None
    method = (
        "renew_if"
        if operation == "heartbeat"
        else "put_job_if"
        if operation == "release"
        else "advance_if"
    )
    original = getattr(store, method)

    def expire_first(*args: Any, **kwargs: Any) -> Any:
        clock.advance(61)
        return original(*args, **kwargs)

    monkeypatch.setattr(store, method, expire_first)
    if operation == "checkpoint":
        result = book.checkpoint(handle.job_id, claim.lease.epoch, 0)
    elif operation == "commit":
        result = book.commit(handle.job_id, claim.lease.epoch)
    elif operation == "fail":
        result = book.fail(handle.job_id, claim.lease.epoch, "error", retryable=False)
    elif operation == "heartbeat":
        result = book.heartbeat(handle.job_id, claim.lease.epoch, TTL)
    else:
        result = book.release(handle.job_id, claim.lease.epoch)
    assert not result.ok
    assert book.get(handle.job_id).state == "running"
    assert book.progress(SCOPE, "derive").watermark == -1


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_heartbeat_extends_from_store_write_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    clock = ManualClock()
    store: Any = (
        SqlJobStore(sqlite_sync_engine(str(tmp_path / "heartbeat.db"), busy_timeout_s=10))
        if backend == "sqlite"
        else InMemoryJobStore()
    )
    book = JobBook(store, clock)
    handle = book.enqueue(SCOPE, "derive", 0)
    claim = book.claim("owner", TTL)
    assert claim is not None
    original = store.renew_if

    def delay_first(*args: Any, **kwargs: Any) -> Any:
        clock.advance(30)
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "renew_if", delay_first)
    result = book.heartbeat(handle.job_id, claim.lease.epoch, TTL)
    assert result.ok and result.job is not None
    assert result.job.lease_until == clock() + TTL


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_same_epoch_late_heartbeat_cannot_shorten_lease(tmp_path: Path, backend: str) -> None:
    first_clock = ManualClock()
    second_clock = ManualClock(first_clock())
    if backend == "sqlite":
        path = str(tmp_path / "heartbeat_order.db")
        first: Any = SqlJobStore(sqlite_sync_engine(path, busy_timeout_s=10))
        second: Any = SqlJobStore(sqlite_sync_engine(path, busy_timeout_s=10))
    else:
        first = second = InMemoryJobStore()
    a, b = JobBook(first, first_clock), JobBook(second, second_clock)
    handle = a.enqueue(SCOPE, "derive", 0)
    claim = a.claim("owner", TTL)
    assert claim is not None
    first_clock.advance(30)
    second_clock.advance(20)
    newer = a.heartbeat(handle.job_id, claim.lease.epoch, TTL)
    later_write = b.heartbeat(handle.job_id, claim.lease.epoch, TTL)
    assert newer.ok and later_write.ok
    assert later_write.job is not None and newer.job is not None
    assert later_write.job.lease_until == newer.job.lease_until
    assert b.get(handle.job_id).lease_until == newer.job.lease_until


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_expired_terminal_failure_and_hole_updates_are_atomic(tmp_path: Path, backend: str) -> None:
    clock = ManualClock()
    if backend == "sqlite":
        path = str(tmp_path / "holes.db")
        first: Any = SqlJobStore(sqlite_sync_engine(path, busy_timeout_s=10))
        second: Any = SqlJobStore(sqlite_sync_engine(path, busy_timeout_s=10))
    else:
        first = second = InMemoryJobStore()
    budget = RetryBudget(max_attempts=1)
    old, other = JobBook(first, clock, budget), JobBook(second, clock, budget)
    handle = old.enqueue(SCOPE, "derive", 1)
    claim = old.claim("owner", TTL)
    assert claim is not None
    clock.advance(61)
    assert other.expire_leases() == [handle.job_id]
    assert old.get(handle.job_id).state == "failed"
    progress = old.progress(SCOPE, "derive")
    assert progress.watermark == 1
    assert [h.offset for h in progress.holes] == [0, 1]
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def update(fn: Any) -> None:
        try:
            barrier.wait(10)
            fn()
        except BaseException as exc:
            errors.append(exc)

    a = threading.Thread(
        target=update, args=(lambda: old.record_hole_result(SCOPE, "derive", 0, False, "again"),)
    )
    b = threading.Thread(target=update, args=(lambda: other.waive_hole(SCOPE, "derive", 1),))
    a.start()
    b.start()
    a.join(10)
    b.join(10)
    assert not errors and not a.is_alive() and not b.is_alive()
    holes = {h.offset: h for h in old.progress(SCOPE, "derive").holes}
    assert holes[0].attempts == 2 and holes[0].last_error == "again"
    assert holes[1].waived
    assert first.get_progress((scope_key(SCOPE), "derive")) == old.progress(SCOPE, "derive")


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_checkpoint_merges_target_added_after_initial_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    clock = ManualClock()
    if backend == "sqlite":
        path = str(tmp_path / "target.db")
        first: Any = SqlJobStore(sqlite_sync_engine(path, busy_timeout_s=10))
        second: Any = SqlJobStore(sqlite_sync_engine(path, busy_timeout_s=10))
    else:
        first = second = InMemoryJobStore()
    old, other = JobBook(first, clock), JobBook(second, clock)
    handle = old.enqueue(SCOPE, "derive", 0)
    claim = old.claim("owner", TTL)
    assert claim is not None
    original = first.advance_if

    def extend_first(*args: Any, **kwargs: Any) -> Any:
        second.raise_target(SCOPE, "derive", 2)
        return original(*args, **kwargs)

    monkeypatch.setattr(first, "advance_if", extend_first)
    assert old.checkpoint(handle.job_id, claim.lease.epoch, 0).ok
    progress = other.progress(SCOPE, "derive")
    assert progress.watermark == 0 and progress.target_offset == 2
    assert old.commit(handle.job_id, claim.lease.epoch).ok
    assert other.progress(SCOPE, "derive").target_offset == 2
