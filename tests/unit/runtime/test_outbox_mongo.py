"""RM-152 owned replica-set checks for the durable Mongo job book and effect fence."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import threading
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from memspine.clients.mongodb import MongoConnector, MongoSpec
from memspine.runtime import outbox_mongo as mongo_module
from memspine.runtime.jobs import DrainPlan, Job, JobBook, ManualClock, RetryBudget
from memspine.runtime.outbox_mongo import MongoOutboxStore
from memspine.runtime.outbox_port import EffectFence, OutboxStore
from memspine.runtime.runner import InlineRunner, StageHandler
from memspine.schemas.durable.common import OwnerScope
from memspine.services.storage.mongodb import MongoRecordsStore

MONGO_URL = os.environ.get("MEMSPINE_TEST_MONGO_URL")
NATIVE = bool(MONGO_URL and os.environ.get("MEMSPINE_TEST_MONGO_OWNED") == "1")


def _owned_identity() -> tuple[str, str, int]:
    """Reuse the intake suite's exact Docker label, state, URL, and loopback checks."""
    path = Path(__file__).resolve().parents[1] / "services" / "storage" / "test_intake_mongo.py"
    spec = importlib.util.spec_from_file_location("rm152_intake_owned_check", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    value = module._verify_owned()
    return str(value[0]), str(value[1]), int(value[2])


@pytest.fixture
async def native_book() -> AsyncIterator[tuple[MongoRecordsStore, MongoOutboxStore]]:
    if not NATIVE:
        pytest.skip("RM-152 outbox native gate requires explicit owned MongoDB env")
    from pymongo import AsyncMongoClient

    owned = _owned_identity()
    assert MONGO_URL is not None
    name = f"rm152_outbox_{uuid.uuid4().hex[:12]}"
    connector = MongoConnector(MongoSpec(MONGO_URL, database=name))
    await connector.open()
    store = MongoRecordsStore(connector)
    await store.start()
    try:
        book = MongoOutboxStore(connector.sync_database())
        assert isinstance(book, OutboxStore)
        yield store, book
    finally:
        await store.stop()
        await connector.close()
        assert _owned_identity() == owned
        admin: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(MONGO_URL)
        try:
            await admin.drop_database(name)
        finally:
            await admin.close()
        assert _owned_identity() == owned


def _scope() -> OwnerScope:
    return OwnerScope(tenant="rm152", owner="ns", owner_kind="user")


def _source(record_id: str) -> dict[str, Any]:
    return {
        "record_id": record_id,
        "source_id": record_id,
        "source_version": 1,
        "content_hash": "hash-" + record_id,
    }


def _effect(effect_id: str, sources: list[dict[str, Any]]) -> dict[str, Any]:
    return {"effect_id": effect_id, "layer": "facts", "identity": {"sources": sources}, "count": 1}


@pytest.mark.skipif(not NATIVE, reason="owned MongoDB native gate")
async def test_job_effect_erasure_and_reopen(
    native_book: tuple[MongoRecordsStore, MongoOutboxStore],
) -> None:
    store, book = native_book
    scope, now = _scope(), datetime.now(UTC)
    offset = await asyncio.to_thread(
        book.put_item,
        scope,
        "window",
        {
            "kind": "window",
            "record_ids": ["a", "b"],
            "window_key": "w",
            "reason": "flush",
            "session": None,
            "conversation_id": None,
        },
        now,
    )
    assert offset == 0
    job = Job("rm152-job", book.next_seq(), scope, "window", offset, "queued", now)
    book.put_job(job)
    claimed = await asyncio.to_thread(book.claim_job, "worker", now, now + timedelta(minutes=1))
    assert claimed is not None and claimed.job_id == job.job_id and claimed.epoch == 1
    progress = book.get_progress(((scope.tenant, scope.owner, scope.owner_kind), "window"))
    assert progress is not None and progress.watermark == -1 and progress.target_offset == 0
    assert book.mark_sources(scope, "window", [_source("a"), _source("b")], now) == []
    snapshots = book.source_snapshots(scope, "window", ["a", "b"])
    assert [source["record_id"] for source in snapshots] == ["a", "b"]
    effect = _effect("rm152-effect", snapshots)
    assert (
        book.authorize_effects(
            job_id=job.job_id,
            epoch=1,
            scope=scope,
            stage="window",
            offset=offset,
            effects=[effect],
            sources=snapshots,
            at=now,
        )
        is EffectFence.AUTHORIZED
    )
    assert (
        book.finalize_effects(job_id=job.job_id, epoch=1, effects=[effect], failure=None, at=now)
        is EffectFence.OK
    )
    assert book.effect_status(scope)[0]["state"] == "complete"
    assert book.erase_source(scope, "window", "a")
    assert book.source_snapshots(scope, "window", ["a"]) == []
    assert book.erased_sources(scope, "window", ["a", "b"]) == ["a"]
    original = book.get_item(scope, "window", 0)
    assert original is not None and original["record_ids"] == ["b"]
    survivor = book.get_item(scope, "window", 1)
    assert survivor is not None and survivor["record_ids"] == ["b"]
    assert book.effect_status(scope) == []
    assert (
        book.authorize_effects(
            job_id=job.job_id,
            epoch=1,
            scope=scope,
            stage="window",
            offset=0,
            effects=[effect],
            sources=snapshots,
            at=now,
        )
        is EffectFence.STALE_SOURCE
    )
    reopened = MongoOutboxStore(store._connector.sync_database())
    assert reopened.last_offset(scope, "window") == 1
    assert reopened.erased_sources(scope, "window", ["a"]) == ["a"]


@pytest.mark.skipif(not NATIVE, reason="owned MongoDB native gate")
async def test_two_client_claim_one_running_key(
    native_book: tuple[MongoRecordsStore, MongoOutboxStore],
) -> None:
    store, first = native_book
    second = MongoOutboxStore(store._connector.sync_database())
    scope, now = _scope(), datetime.now(UTC)
    first.put_job(Job("first", first.next_seq(), scope, "derive", 0, "queued", now))
    first.put_job(Job("second", first.next_seq(), scope, "derive", 1, "queued", now))
    claimed = await asyncio.gather(
        asyncio.to_thread(first.claim_job, "one", now, now + timedelta(minutes=1)),
        asyncio.to_thread(second.claim_job, "two", now, now + timedelta(minutes=1)),
    )
    assert [job.job_id for job in claimed if job is not None] == ["first"]
    assert len(first.live_jobs()) == 2
    running = next(job for job in first.jobs() if job.state == "running")
    from dataclasses import replace

    assert first.put_job_if(replace(running, state="succeeded"), state="running", epoch=1)
    next_job = second.claim_job("two", now, now + timedelta(minutes=1))
    assert next_job is not None and next_job.job_id == "second"


@pytest.mark.skipif(not NATIVE, reason="owned MongoDB native gate")
async def test_stale_progress_and_terminal_mutations_are_fenced(
    native_book: tuple[MongoRecordsStore, MongoOutboxStore],
) -> None:
    records, first = native_book
    second = MongoOutboxStore(records._connector.sync_database())
    clock = ManualClock(datetime.now(UTC))
    scope = _scope()
    old, current = JobBook(first, clock), JobBook(second, clock)
    ttl = timedelta(seconds=60)
    for operation in ("checkpoint", "commit", "fail"):
        stage = f"race-{operation}"
        handle = old.enqueue(scope, stage, 0)
        claim1 = old.claim("old", ttl, scope=scope, stage=stage)
        assert claim1 is not None
        ready, proceed = threading.Event(), threading.Event()
        original = first.advance_if

        def paused(
            *args: Any,
            _ready: threading.Event = ready,
            _proceed: threading.Event = proceed,
            _original: Any = original,
            **kwargs: Any,
        ) -> Any:
            _ready.set()
            assert _proceed.wait(10)
            return _original(*args, **kwargs)

        first.advance_if = paused  # type: ignore[method-assign]
        try:

            def stale(
                _operation: str = operation,
                _job_id: str = handle.job_id,
                _epoch: int = claim1.lease.epoch,
            ) -> Any:
                if _operation == "checkpoint":
                    return old.checkpoint(_job_id, _epoch, 0)
                if _operation == "commit":
                    return old.commit(_job_id, _epoch)
                return old.fail(_job_id, _epoch, "error", retryable=False)

            pending = asyncio.create_task(asyncio.to_thread(stale))
            assert await asyncio.to_thread(ready.wait, 10)
            clock.advance(61)
            claim2 = await asyncio.to_thread(current.claim, "new", ttl, scope=scope, stage=stage)
            assert claim2 is not None and claim2.lease.epoch == claim1.lease.epoch + 1
        finally:
            proceed.set()
            first.advance_if = original  # type: ignore[method-assign]
        rejected = await pending
        assert not rejected.ok
        assert current.progress(scope, stage).watermark == -1
        assert current.get(handle.job_id).state == "running"
        assert current.checkpoint(handle.job_id, claim2.lease.epoch, 0).ok
        assert current.commit(handle.job_id, claim2.lease.epoch).ok
    stage = "race-rollback"
    handle = old.enqueue(scope, stage, 0)
    claim = old.claim("owner", ttl, scope=scope, stage=stage)
    assert claim is not None
    with pytest.raises(ValueError, match="unknown failure class"):
        old.commit(handle.job_id, claim.lease.epoch, {0: ("invalid", "bad")})
    assert current.get(handle.job_id).state == "running"
    assert current.progress(scope, stage).watermark == -1

    stage = "race-expiry-without-steal"
    handle = old.enqueue(scope, stage, 0)
    claim = old.claim("owner", ttl, scope=scope, stage=stage)
    assert claim is not None
    original = first.advance_if

    def expire_first(*args: Any, **kwargs: Any) -> Any:
        clock.advance(61)
        return original(*args, **kwargs)

    first.advance_if = expire_first  # type: ignore[method-assign]
    try:
        assert not old.checkpoint(handle.job_id, claim.lease.epoch, 0).ok
    finally:
        first.advance_if = original  # type: ignore[method-assign]
    assert current.progress(scope, stage).watermark == -1

    stage = "race-heartbeat"
    handle = old.enqueue(scope, stage, 0)
    claim = old.claim("owner", ttl, scope=scope, stage=stage)
    assert claim is not None
    original_renew = first.renew_if

    def delay_renew(*args: Any, **kwargs: Any) -> Any:
        clock.advance(30)
        return original_renew(*args, **kwargs)

    first.renew_if = delay_renew  # type: ignore[method-assign]
    try:
        renewed = old.heartbeat(handle.job_id, claim.lease.epoch, ttl)
    finally:
        first.renew_if = original_renew  # type: ignore[method-assign]
    assert renewed.ok and renewed.job is not None
    assert renewed.job.lease_until == clock() + ttl
    slower_clock = ManualClock(clock() - timedelta(seconds=10))
    slower = JobBook(second, slower_clock)
    later_write = slower.heartbeat(handle.job_id, claim.lease.epoch, ttl)
    assert later_write.ok and later_write.job is not None
    assert later_write.job.lease_until == renewed.job.lease_until
    assert current.get(handle.job_id).lease_until == renewed.job.lease_until

    stage = "race-heartbeat-expired"
    handle = old.enqueue(scope, stage, 0)
    claim = old.claim("owner", ttl, scope=scope, stage=stage)
    assert claim is not None
    original_renew = first.renew_if

    def expire_renew(*args: Any, **kwargs: Any) -> Any:
        clock.advance(61)
        return original_renew(*args, **kwargs)

    first.renew_if = expire_renew  # type: ignore[method-assign]
    try:
        assert not old.heartbeat(handle.job_id, claim.lease.epoch, ttl).ok
    finally:
        first.renew_if = original_renew  # type: ignore[method-assign]
    assert current.get(handle.job_id).lease_until == claim.lease.lease_until

    stage = "race-target-preservation"
    handle = old.enqueue(scope, stage, 0)
    claim = old.claim("owner", ttl, scope=scope, stage=stage)
    assert claim is not None
    second.raise_target(scope, stage, 2)
    assert old.checkpoint(handle.job_id, claim.lease.epoch, 0).ok
    assert current.progress(scope, stage).target_offset == 2
    assert old.commit(handle.job_id, claim.lease.epoch).ok
    assert current.progress(scope, stage).target_offset == 2

    stage = "race-expired-terminal"
    terminal_old = JobBook(first, clock, RetryBudget(max_attempts=1))
    terminal_other = JobBook(second, clock, RetryBudget(max_attempts=1))
    handle = terminal_old.enqueue(scope, stage, 1)
    claim = terminal_old.claim("owner", ttl, scope=scope, stage=stage)
    assert claim is not None
    clock.advance(61)
    assert handle.job_id in terminal_other.expire_leases()
    progress = terminal_old.progress(scope, stage)
    assert progress.watermark == 1 and [h.offset for h in progress.holes] == [0, 1]
    await asyncio.gather(
        asyncio.to_thread(terminal_old.record_hole_result, scope, stage, 0, False, "again"),
        asyncio.to_thread(terminal_other.waive_hole, scope, stage, 1),
    )
    holes = {h.offset: h for h in terminal_other.progress(scope, stage).holes}
    assert holes[0].attempts == 2 and holes[1].waived


@pytest.mark.skipif(not NATIVE, reason="owned MongoDB native gate")
async def test_atomic_trigger_admission_and_drain_races(
    native_book: tuple[MongoRecordsStore, MongoOutboxStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records, first = native_book
    second = MongoOutboxStore(records._connector.sync_database())
    clock = ManualClock(datetime.now(UTC))
    a, b = JobBook(first, clock), JobBook(second, clock)
    scope, ttl = _scope(), timedelta(minutes=5)

    for target in (1, 2):
        stage = f"admission-claim-{target}"
        initial = a.enqueue(scope, stage, 1)
        ready, proceed = threading.Event(), threading.Event()
        original = first.enqueue_trigger

        def paused(
            *args: Any,
            _ready: threading.Event = ready,
            _proceed: threading.Event = proceed,
            _original: Any = original,
            **kwargs: Any,
        ) -> Any:
            _ready.set()
            assert _proceed.wait(10)
            return _original(*args, **kwargs)

        first.enqueue_trigger = paused  # type: ignore[method-assign]
        try:
            pending = asyncio.create_task(asyncio.to_thread(a.enqueue, scope, stage, target))
            assert await asyncio.to_thread(ready.wait, 10)
            claimed = await asyncio.to_thread(b.claim, "worker", ttl, scope=scope, stage=stage)
            assert claimed is not None and claimed.job.job_id == initial.job_id
        finally:
            proceed.set()
            first.enqueue_trigger = original  # type: ignore[method-assign]
        triggered = await pending
        assert b.get(initial.job_id).state == "running"
        assert b.get(initial.job_id).epoch == 1
        if target == 1:
            assert triggered.state == "coalesced" and triggered.coalesced_into == initial.job_id
        else:
            assert triggered.state == "queued" and triggered.target_offset == 2
        assert b.commit(initial.job_id, claimed.lease.epoch).ok

    stage = "admission-extend-first"
    initial = a.enqueue(scope, stage, 1)
    extra = b.enqueue(scope, stage, 2)
    assert extra.state == "coalesced" and extra.coalesced_into == initial.job_id
    claimed = a.claim("worker", ttl, scope=scope, stage=stage)
    assert claimed is not None and claimed.job.target_offset == 2
    assert a.commit(initial.job_id, claimed.lease.epoch).ok

    stage = "admission-rollback"
    initial = a.enqueue(scope, stage, 1)
    original_doc = mongo_module._job_doc

    def fail_record(job: Job) -> Any:
        if job.state == "coalesced":
            raise RuntimeError("injected coalesced insert failure")
        return original_doc(job)

    with monkeypatch.context() as patch:
        patch.setattr(mongo_module, "_job_doc", fail_record)
        with pytest.raises(RuntimeError, match="injected coalesced insert failure"):
            b.enqueue(scope, stage, 2)
    assert a.get(initial.job_id).target_offset == 1
    assert len(a.live_jobs(scope, stage)) == 1

    for targets in ((1, 1), (1, 2)):
        stage = f"admission-concurrent-{targets[1]}"
        barrier = threading.Barrier(2)

        def enqueue(
            book: JobBook,
            target: int,
            _barrier: threading.Barrier = barrier,
            _stage: str = stage,
        ) -> Any:
            _barrier.wait(10)
            return book.enqueue(scope, _stage, target)

        handles = await asyncio.gather(
            asyncio.to_thread(enqueue, a, targets[0]),
            asyncio.to_thread(enqueue, b, targets[1]),
        )
        assert sorted(h.state for h in handles) == ["coalesced", "queued"]
        live = a.live_jobs(scope, stage)
        assert len(live) == 1 and live[0].target_offset == max(targets)
        assert next(h for h in handles if h.state == "coalesced").coalesced_into == live[0].job_id

    stage = "admission-running-followup"
    initial = a.enqueue(scope, stage, 0)
    claimed = a.claim("worker", ttl, scope=scope, stage=stage)
    assert claimed is not None and claimed.job.job_id == initial.job_id
    barrier = threading.Barrier(2)

    def enqueue_follow(
        book: JobBook,
        target: int,
        _barrier: threading.Barrier = barrier,
    ) -> Any:
        _barrier.wait(10)
        return book.enqueue(scope, stage, target)

    handles = await asyncio.gather(
        asyncio.to_thread(enqueue_follow, a, 1),
        asyncio.to_thread(enqueue_follow, b, 2),
    )
    assert sorted(h.state for h in handles) == ["coalesced", "queued"]
    follow = next(j for j in a.live_jobs(scope, stage) if j.state == "queued")
    assert follow.target_offset == 2
    assert next(h for h in handles if h.state == "coalesced").coalesced_into == follow.job_id
    assert a.commit(initial.job_id, claimed.lease.epoch).ok

    stage = "admission-cancel-before-trigger"
    initial = a.enqueue(scope, stage, 1)
    claimed = a.claim("worker", ttl, scope=scope, stage=stage)
    assert claimed is not None
    ready, proceed = threading.Event(), threading.Event()
    original = first.enqueue_trigger

    def paused_cancel(*args: Any, **kwargs: Any) -> Any:
        ready.set()
        assert proceed.wait(10)
        return original(*args, **kwargs)

    first.enqueue_trigger = paused_cancel  # type: ignore[method-assign]
    try:
        pending = asyncio.create_task(asyncio.to_thread(a.enqueue, scope, stage, 1))
        assert await asyncio.to_thread(ready.wait, 10)
        assert b.cancel(initial.job_id).state == "cancelled"
    finally:
        proceed.set()
        first.enqueue_trigger = original  # type: ignore[method-assign]
    replacement = await pending
    assert replacement.state == "queued" and replacement.job_id != initial.job_id

    stage = "admission-queued-cancel-extension"
    initial = a.enqueue(scope, stage, 1)
    ready, proceed = threading.Event(), threading.Event()
    original_put = first.put_job_if

    def paused_cancel_write(*args: Any, **kwargs: Any) -> Any:
        ready.set()
        assert proceed.wait(10)
        return original_put(*args, **kwargs)

    first.put_job_if = paused_cancel_write  # type: ignore[method-assign]
    try:
        pending_cancel = asyncio.create_task(asyncio.to_thread(a.cancel, initial.job_id))
        assert await asyncio.to_thread(ready.wait, 10)
        extension = b.enqueue(scope, stage, 2)
        assert extension.state == "coalesced" and extension.coalesced_into == initial.job_id
    finally:
        proceed.set()
        first.put_job_if = original_put  # type: ignore[method-assign]
    cancelled = await pending_cancel
    assert cancelled.state == "cancelled" and cancelled.target_offset == 2
    assert b.get(initial.job_id).target_offset == 2

    for winner in ("commit", "cancel"):
        stage = f"drain-{winner}"
        handle = a.enqueue(scope, stage, 0)
        claimed = a.claim("worker", ttl, scope=scope, stage=stage)
        assert claimed is not None
        plan = a.drain_plan(clock() + timedelta(seconds=1), lambda _: None)
        ready, proceed = threading.Event(), threading.Event()
        original = first.put_job_if

        def paused(
            *args: Any,
            _ready: threading.Event = ready,
            _proceed: threading.Event = proceed,
            _original: Any = original,
            **kwargs: Any,
        ) -> Any:
            _ready.set()
            assert _proceed.wait(10)
            return _original(*args, **kwargs)

        first.put_job_if = paused  # type: ignore[method-assign]
        try:
            pending = asyncio.create_task(asyncio.to_thread(a.apply_drain_plan, plan))
            assert await asyncio.to_thread(ready.wait, 10)
            if winner == "commit":
                assert b.commit(handle.job_id, claimed.lease.epoch).ok
            else:
                assert b.cancel(handle.job_id).state == "cancelled"
        finally:
            proceed.set()
            first.put_job_if = original  # type: ignore[method-assign]
        assert await pending == []
        assert b.get(handle.job_id).state == ("succeeded" if winner == "commit" else "cancelled")

    stage = "drain-release-first"
    handle = a.enqueue(scope, stage, 0)
    claimed = a.claim("worker", ttl, scope=scope, stage=stage)
    assert claimed is not None
    plan = a.drain_plan(clock() + timedelta(seconds=1), lambda _: None)
    assert a.apply_drain_plan(plan) == [handle.job_id]
    assert not b.commit(handle.job_id, claimed.lease.epoch).ok

    stage = "drain-reclaimed-epoch"
    handle = a.enqueue(scope, stage, 0)
    claimed = a.claim("old", ttl, scope=scope, stage=stage)
    assert claimed is not None
    plan = a.drain_plan(clock() + timedelta(seconds=1), lambda _: None)
    ready, proceed = threading.Event(), threading.Event()
    original_put = first.put_job_if

    def paused_reclaim(*args: Any, **kwargs: Any) -> Any:
        ready.set()
        assert proceed.wait(10)
        return original_put(*args, **kwargs)

    first.put_job_if = paused_reclaim  # type: ignore[method-assign]
    try:
        pending_release = asyncio.create_task(asyncio.to_thread(a.apply_drain_plan, plan))
        assert await asyncio.to_thread(ready.wait, 10)
        clock.advance(301)
        new_claim = await asyncio.to_thread(b.claim, "new", ttl, scope=scope, stage=stage)
        assert new_claim is not None and new_claim.lease.epoch == claimed.lease.epoch + 1
    finally:
        proceed.set()
        first.put_job_if = original_put  # type: ignore[method-assign]
    assert await pending_release == []
    assert b.get(handle.job_id).state == "running"
    assert b.get(handle.job_id).epoch == new_claim.lease.epoch


@pytest.mark.skipif(not NATIVE, reason="owned MongoDB native gate")
async def test_drain_plan_is_bound_to_original_worker(
    native_book: tuple[MongoRecordsStore, MongoOutboxStore],
) -> None:
    records, first = native_book
    second = MongoOutboxStore(records._connector.sync_database())
    clock = ManualClock(datetime.now(UTC))
    a, b = JobBook(first, clock), JobBook(second, clock)
    scope, ttl = _scope(), timedelta(minutes=5)

    for bucket in ("release", "finish"):
        stage = f"plan-reclaim-before-{bucket}"
        handle = a.enqueue(scope, stage, 0)
        old = a.claim("old", ttl, scope=scope, stage=stage)
        assert old is not None
        estimate = (lambda _: None) if bucket == "release" else (lambda _: 0.0)
        plan = a.drain_plan(clock() + timedelta(seconds=1), estimate)
        binding = next(item for item in plan.bindings if item.job_id == handle.job_id)
        assert binding.state == "running" and binding.epoch == old.lease.epoch
        assert binding.lease_owner == "old"
        clock.advance(301)
        current = b.claim("new", ttl, scope=scope, stage=stage)
        assert current is not None and current.lease.epoch == old.lease.epoch + 1
        assert a.apply_drain_plan(plan) == []
        assert b.get(handle.job_id).lease_owner == "new"
        assert b.commit(handle.job_id, current.lease.epoch).ok

    stage = "plan-queued-later-claim"
    handle = a.enqueue(scope, stage, 0)
    queued_plan = a.drain_plan(clock() + timedelta(seconds=1), lambda _: None)
    assert handle.job_id in queued_plan.keep_queued and not any(
        item.job_id == handle.job_id for item in queued_plan.bindings
    )
    current = b.claim("worker", ttl, scope=scope, stage=stage)
    assert current is not None
    legacy = DrainPlan(clock(), (), (handle.job_id,), ())
    assert a.apply_drain_plan(queued_plan) == []
    assert a.apply_drain_plan(legacy) == []
    assert b.get(handle.job_id).state == "running"
    assert b.commit(handle.job_id, current.lease.epoch).ok

    for winner in ("commit", "cancel"):
        stage = f"plan-terminal-before-{winner}"
        handle = a.enqueue(scope, stage, 0)
        current = a.claim("worker", ttl, scope=scope, stage=stage)
        assert current is not None
        plan = a.drain_plan(clock() + timedelta(seconds=1), lambda _: None)
        if winner == "commit":
            assert b.commit(handle.job_id, current.lease.epoch).ok
        else:
            assert b.cancel(handle.job_id).state == "cancelled"
        assert a.apply_drain_plan(plan) == []
        assert b.get(handle.job_id).state == ("succeeded" if winner == "commit" else "cancelled")

    stage = "plan-positive-release"
    handle = a.enqueue(scope, stage, 0)
    current = a.claim("worker", ttl, scope=scope, stage=stage)
    assert current is not None
    plan = a.drain_plan(clock() + timedelta(seconds=1), lambda _: None)
    assert a.apply_drain_plan(plan) == [handle.job_id]
    assert a.apply_drain_plan(plan) == []
    assert b.get(handle.job_id).state == "queued"
    assert not b.commit(handle.job_id, current.lease.epoch).ok


@pytest.mark.skipif(not NATIVE, reason="owned MongoDB native gate")
async def test_failure_ledger_survives_writer_close(
    native_book: tuple[MongoRecordsStore, MongoOutboxStore],
) -> None:
    store, _ = native_book
    writer = store.failure_ledger()
    writer.record("ns", "w", 0, "invalid", detail="field:path")
    writer.close()
    reader = store.failure_ledger()
    try:
        rows = reader.list("ns")
        assert len(rows) == 1 and rows[0].code == "invalid"
        assert reader.count("ns") == 1
    finally:
        reader.close()


@pytest.mark.skipif(not NATIVE, reason="owned MongoDB native gate")
async def test_inline_runner_recovers_queued_items_after_reopen(
    native_book: tuple[MongoRecordsStore, MongoOutboxStore],
) -> None:
    store, book = native_book
    scope, now = _scope(), datetime.now(UTC)
    initial = InlineRunner(book, clock=lambda: now)
    for i in range(3):
        await initial.enqueue(scope, "derive", {"n": i})
    assert initial.depth(scope) == 1
    assert len(initial.pending_items(scope, "derive")) == 3
    initial.close()

    committed: list[int] = []

    async def prepare(_scope: OwnerScope, _offset: int, payload: dict[str, Any]) -> Any:
        return payload

    async def commit(_scope: OwnerScope, _offset: int, payload: dict[str, Any]) -> None:
        committed.append(int(payload["n"]))

    reopened = InlineRunner(MongoOutboxStore(store._connector.sync_database()), clock=lambda: now)
    reopened.register("derive", StageHandler(prepare, commit))
    report = await reopened.start()
    assert report.jobs == 1 and report.items == 3
    assert committed == [0, 1, 2]
    assert reopened.depth(scope) == 0
    await reopened.stop()
    reopened.close()


@pytest.mark.skipif(not NATIVE, reason="owned MongoDB native gate")
async def test_expired_lease_reclaim_fences_old_effect_writer_and_retains_hole(
    native_book: tuple[MongoRecordsStore, MongoOutboxStore],
) -> None:
    store, first = native_book
    second = MongoOutboxStore(store._connector.sync_database())
    scope, now = _scope(), datetime.now(UTC)
    clock = ManualClock(now)
    book = JobBook(first, clock)
    first.put_item(scope, "window", {"kind": "window", "record_ids": ["a"]}, now)
    first.mark_sources(scope, "window", [_source("a")], now)
    snapshot = first.source_snapshots(scope, "window", ["a"])
    effect = _effect("lease-effect", snapshot)
    handle = book.enqueue(scope, "window", 0)
    old = book.claim("old-worker", timedelta(seconds=1))
    assert old is not None and old.job.job_id == handle.job_id and old.job.epoch == 1
    assert (
        first.authorize_effects(
            job_id=handle.job_id,
            epoch=1,
            scope=scope,
            stage="window",
            offset=0,
            effects=[effect],
            sources=snapshot,
            at=now,
        )
        is EffectFence.AUTHORIZED
    )
    clock.advance(seconds=2)
    assert JobBook(second, clock).expire_leases() == [handle.job_id]
    fresh = JobBook(second, clock).claim("new-worker", timedelta(minutes=1))
    assert fresh is not None and fresh.job.job_id == handle.job_id and fresh.job.epoch == 2
    with pytest.raises(ValueError, match="current lease"):
        first.put_job(replace(old.job, state="succeeded"))
    assert second.get_job(handle.job_id) == fresh.job
    assert (
        first.finalize_effects(
            job_id=handle.job_id, epoch=1, effects=[effect], failure=None, at=clock()
        )
        is EffectFence.STALE_LEASE
    )
    assert (
        second.authorize_effects(
            job_id=handle.job_id,
            epoch=2,
            scope=scope,
            stage="window",
            offset=0,
            effects=[effect],
            sources=snapshot,
            at=clock(),
        )
        is EffectFence.AUTHORIZED
    )
    assert (
        second.finalize_effects(
            job_id=handle.job_id, epoch=2, effects=[effect], failure=None, at=clock()
        )
        is EffectFence.OK
    )
    assert first.effect_status(scope)[0]["epoch"] == 2
    assert JobBook(second, clock).commit(handle.job_id, 1).ok is False
    assert JobBook(second, clock).commit(handle.job_id, 2, {0: ("raised", "failed item")}).ok
    progress = JobBook(MongoOutboxStore(store._connector.sync_database()), clock).progress(
        scope, "window"
    )
    assert progress.watermark == 0 and [hole.offset for hole in progress.open_holes] == [0]


@pytest.mark.skipif(not NATIVE, reason="owned MongoDB native gate")
async def test_commit_response_loss_retries_exact_stage_and_erasure_scrubs_it(
    native_book: tuple[MongoRecordsStore, MongoOutboxStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, first = native_book
    scope, now = _scope(), datetime.now(UTC)
    first.mark_sources(scope, "window", [_source("a")], now)
    payload = {
        "_staging_id": "stable-intent",
        "kind": "window",
        "record_ids": ["a"],
        "window_key": "w",
    }
    original = first._transaction
    lost = False

    def commit_then_lose(body: Any) -> Any:
        nonlocal lost
        value = original(body)
        if not lost:
            lost = True
            raise RuntimeError("commit response lost")
        return value

    monkeypatch.setattr(first, "_transaction", commit_then_lose)
    with pytest.raises(RuntimeError, match="commit response lost"):
        first.stage_items(scope, "window", [payload], now)
    second = MongoOutboxStore(store._connector.sync_database())
    second.stage_items(scope, "window", [payload], now)
    assert len(second.items_after(scope, "window.staged", -1)) == 1
    assert second.erase_source(scope, "window", "a")
    assert second.promote_staged(scope, "window", 0, now) == -1
    assert second.promote_staged(scope, "window", 0, now) == -1
    assert second.last_offset(scope, "window") == -1
    assert not second.draft_has_record(scope, "window", "a")


@pytest.mark.skipif(not NATIVE, reason="owned MongoDB native gate")
async def test_effect_commit_response_loss_reconciles_exact_identity(
    native_book: tuple[MongoRecordsStore, MongoOutboxStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, first = native_book
    scope, now = _scope(), datetime.now(UTC)
    first.put_item(scope, "window", {"kind": "window", "record_ids": ["a"]}, now)
    first.mark_sources(scope, "window", [_source("a")], now)
    source = first.source_snapshots(scope, "window", ["a"])
    effect = _effect("exact-effect", source)
    first.put_job(Job("effect-job", first.next_seq(), scope, "window", 0, "queued", now))
    claimed = first.claim_job("worker", now, now + timedelta(minutes=1))
    assert claimed is not None and claimed.epoch == 1
    original = first._transaction

    def lost(body: Any) -> Any:
        value = original(body)
        raise RuntimeError("committed but response lost")

    monkeypatch.setattr(first, "_transaction", lost)
    with pytest.raises(RuntimeError, match="response lost"):
        first.authorize_effects(
            job_id="effect-job",
            epoch=1,
            scope=scope,
            stage="window",
            offset=0,
            effects=[effect],
            sources=source,
            at=now,
        )
    reopened = MongoOutboxStore(store._connector.sync_database())
    assert (
        reopened.authorize_effects(
            job_id="effect-job",
            epoch=1,
            scope=scope,
            stage="window",
            offset=0,
            effects=[effect],
            sources=source,
            at=now,
        )
        is EffectFence.BUSY
    )
    with pytest.raises(RuntimeError, match="response lost"):
        first.finalize_effects(job_id="effect-job", epoch=1, effects=[effect], failure=None, at=now)
    assert (
        reopened.finalize_effects(
            job_id="effect-job", epoch=1, effects=[effect], failure=None, at=now
        )
        is EffectFence.OK
    )
    assert reopened.effect_status(scope)[0]["state"] == "complete"
    divergent = {**effect, "count": 2}
    assert (
        reopened.finalize_effects(
            job_id="effect-job", epoch=1, effects=[divergent], failure=None, at=now
        )
        is EffectFence.REPLAY_DIVERGED
    )


@pytest.mark.skipif(not NATIVE, reason="owned MongoDB native gate")
async def test_effect_authorization_serializes_with_lease_revocation(
    native_book: tuple[MongoRecordsStore, MongoOutboxStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, first = native_book
    second = MongoOutboxStore(store._connector.sync_database())
    scope, now = _scope(), datetime.now(UTC)
    first.put_item(scope, "window", {"kind": "window", "record_ids": ["a"]}, now)
    first.mark_sources(scope, "window", [_source("a")], now)
    source = first.source_snapshots(scope, "window", ["a"])
    effect = _effect("contended-effect", source)
    first.put_job(Job("contended-job", first.next_seq(), scope, "window", 0, "queued", now))
    claimed = first.claim_job("worker", now, now + timedelta(minutes=1))
    assert claimed is not None and claimed.epoch == 1
    lease_written, release, revoker_started = (threading.Event() for _ in range(3))
    original = first._lease_live

    def hold_after_lease_write(*args: Any, **kwargs: Any) -> bool:
        result = original(*args, **kwargs)
        assert result
        lease_written.set()
        assert release.wait(10)
        return result

    monkeypatch.setattr(first, "_lease_live", hold_after_lease_write)

    def revoke() -> bool:
        revoker_started.set()
        return second.put_job_if(
            replace(claimed, state="cancelled", epoch=2, lease_owner=None, lease_until=None),
            state="running",
            epoch=1,
        )

    authorize = asyncio.create_task(
        asyncio.to_thread(
            first.authorize_effects,
            job_id="contended-job",
            epoch=1,
            scope=scope,
            stage="window",
            offset=0,
            effects=[effect],
            sources=source,
            at=now,
        )
    )
    try:
        assert await asyncio.to_thread(lease_written.wait, 10)
        revocation = asyncio.create_task(asyncio.to_thread(revoke))
        assert await asyncio.to_thread(revoker_started.wait, 10)
        await asyncio.sleep(0.1)
        assert not revocation.done(), "lease revocation passed an uncommitted authorization"
    finally:
        release.set()
    assert await authorize is EffectFence.AUTHORIZED
    assert await revocation
    assert second.get_job("contended-job").epoch == 2  # type: ignore[union-attr]
    monkeypatch.setattr(first, "_lease_live", original)
    assert (
        first.finalize_effects(
            job_id="contended-job", epoch=1, effects=[effect], failure=None, at=now
        )
        is EffectFence.STALE_LEASE
    )
