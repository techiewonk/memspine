"""RM-132 (ADR-091): the Temporal Activity drains the outbox through the inline fenced path.

The Activity body (``OutboxActivity.drain``) is a plain async function, so every directive §8
scenario runs here without ``temporalio``: a crash between run and commit, duplicate delivery of
the same offset, erasure during the Activity, and a runner switch mid-queue. Two runners on one
SQLite file stand in for two processes. The temporalio-backed checks at the bottom skip when the
``[temporal]`` extra is absent; live-server gates stay RM-16."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from memspine.clients.sqlite.sync import sqlite_sync_engine
from memspine.exceptions import MissingServiceError
from memspine.observability import tap
from memspine.runtime.jobs import ManualClock, RetryBudget
from memspine.runtime.outbox import EffectFence, SqlJobStore
from memspine.runtime.runner import InlineRunner, StageHandler
from memspine.runtime.temporal_outbox import (
    OUTBOX_DRAIN_ACTIVITY,
    InvalidDrainRequest,
    OutboxActivity,
    OutboxActivityFenced,
    drain_request,
    kick_outbox_drain,
    outbox_workflow_id,
    temporal_failure,
)
from memspine.schemas.durable.common import OwnerScope

SCOPE = OwnerScope(tenant="t", owner="ns")
STAGE = "derive"
T0 = datetime(2026, 11, 1, tzinfo=UTC)
LEASE = timedelta(minutes=5)


def _has_temporalio() -> bool:
    try:
        import temporalio  # noqa: F401
    except ImportError:
        return False
    return True


@pytest.fixture(autouse=True)
def _tap_off() -> Iterator[None]:
    tap.shutdown()
    yield
    tap.shutdown()


class ProcessDied(BaseException):
    """A hard crash: not an ``Exception``, so no handler turns it into a hole or a release."""


class FactStore:
    """A provider projection shared by every runner: facts keyed by offset, idempotent deposits."""

    def __init__(self) -> None:
        self.facts: dict[int, list[str]] = {}
        self.commits: Counter[int] = Counter()
        self.compensated: list[int] = []
        self.projected = asyncio.Event()
        self.release = asyncio.Event()
        self.hold = False
        self.after_commit: Any = None

    async def prepare(self, scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        return list(payload.get("record_ids", []))

    async def commit(self, scope: OwnerScope, offset: int, prepared: Any) -> None:
        self.commits[offset] += 1
        self.facts[offset] = list(prepared)  # idempotent: a replay overwrites, never duplicates
        self.projected.set()
        if self.hold:
            await self.release.wait()
        if self.after_commit is not None:
            self.after_commit(offset)

    async def compensate(
        self, scope: OwnerScope, offset: int, prepared: Any, effects: Sequence[dict[str, Any]]
    ) -> None:
        self.facts.pop(offset, None)
        self.compensated.append(offset)

    def handler(self) -> StageHandler:
        return StageHandler(
            self.prepare,
            self.commit,
            effect_results=lambda prepared: {"facts": len(prepared)},
            compensate=self.compensate,
        )


def _runner(db: Path, clock: ManualClock, facts: FactStore, owner: str) -> InlineRunner:
    runner = InlineRunner(
        SqlJobStore(sqlite_sync_engine(str(db), busy_timeout_s=10.0)),
        clock=clock,
        owner=owner,
        lease_ttl=LEASE,
        budget=RetryBudget(base_backoff=timedelta(0)),
    )
    runner.register(STAGE, facts.handler())
    return runner


async def _seed(runner: InlineRunner, n: int) -> None:
    sources = [
        {"record_id": f"r{i}", "source_version": 1, "content_hash": f"h{i}"} for i in range(n)
    ]
    runner.store.mark_sources(SCOPE, STAGE, sources, T0)
    for i in range(n):
        await runner.enqueue(SCOPE, STAGE, {"record_ids": [f"r{i}"]})


async def _drain_all(activity: OutboxActivity, max_items: int = 2) -> list[dict[str, Any]]:
    steps = []
    for _ in range(50):
        result = await activity.drain(drain_request(SCOPE, STAGE, max_items=max_items))
        steps.append(result)
        if not result["more"]:
            return steps
    raise AssertionError("drain did not converge")


async def test_activity_fixed_prefix_retries_only_open_holes_inside_cut(db: Path) -> None:
    runner = InlineRunner(SqlJobStore(sqlite_sync_engine(str(db), busy_timeout_s=10.0)))
    attempts: list[int] = []
    committed: list[int] = []

    async def prepare(scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        attempts.append(offset)
        if offset == 0 and attempts.count(0) == 1:
            raise RuntimeError("transient")
        return payload

    async def commit(scope: OwnerScope, offset: int, prepared: Any) -> None:
        committed.append(offset)

    runner.register(STAGE, prepare=prepare, commit=commit)
    try:
        await runner.enqueue(SCOPE, STAGE, {"n": 0})
        await runner.enqueue(SCOPE, STAGE, {"n": 1})
        activity = OutboxActivity(runner)
        request = drain_request(SCOPE, STAGE, through=0)
        first = await activity.drain(request)
        assert first["watermark"] == 0 and first["more"]
        assert [h.offset for h in runner.book.progress(SCOPE, STAGE).holes] == [0]
        second = await activity.drain(request)
        assert second["hole_retries"] == 1 and second["hole_filled"] == 1
        assert second["watermark"] == 0 and not second["more"]
        assert not runner.book.progress(SCOPE, STAGE).holes
        assert attempts == [0, 0] and committed == [0]
        assert (await activity.drain(request))["hole_retries"] == 0
    finally:
        runner.close()


async def test_activity_fixed_prefix_treats_waived_hole_as_terminal(db: Path) -> None:
    runner = InlineRunner(SqlJobStore(sqlite_sync_engine(str(db), busy_timeout_s=10.0)))

    async def prepare(scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        raise RuntimeError("record hole")

    async def commit(scope: OwnerScope, offset: int, prepared: Any) -> None:
        pass

    runner.register(STAGE, prepare=prepare, commit=commit)
    try:
        await runner.enqueue(SCOPE, STAGE, {"n": 0})
        activity = OutboxActivity(runner)
        request = drain_request(SCOPE, STAGE, through=0)
        await activity.drain(request)
        runner.book.waive_hole(SCOPE, STAGE, 0)
        result = await activity.drain(request)
        assert result["status"] == "idle" and result["hole_retries"] == 0
        assert not result["more"]
    finally:
        runner.close()


async def test_activity_fixed_prefix_exhausted_hole_is_pending_without_future_work(
    db: Path,
) -> None:
    runner = InlineRunner(
        SqlJobStore(sqlite_sync_engine(str(db), busy_timeout_s=10.0)),
        budget=RetryBudget(max_hole_attempts=3),
    )
    attempts: list[int] = []

    async def prepare(scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        attempts.append(offset)
        raise RuntimeError("persistent controlled failure")

    async def commit(scope: OwnerScope, offset: int, prepared: Any) -> None:
        raise AssertionError("failed item must not commit")

    runner.register(STAGE, prepare=prepare, commit=commit)
    try:
        await runner.enqueue(SCOPE, STAGE, {"n": 0})
        await runner.enqueue(SCOPE, STAGE, {"n": 1})
        activity = OutboxActivity(runner)
        request = drain_request(SCOPE, STAGE, through=0)
        results = [await activity.drain(request)]
        for _ in range(8):
            if not runner.book.holes_to_retry(SCOPE, STAGE):
                break
            results.append(await activity.drain(request))
        else:
            pytest.fail("fixed prefix did not exhaust the bounded hole retry budget")
        last = results[-1]
        progress = runner.book.progress(SCOPE, STAGE)
        assert last["status"] == "blocked" and last["blocked"] is True
        assert last["more"] is False and progress.watermark == 0
        assert len(progress.open_holes) == 1 and progress.open_holes[0].attempts == 3
        assert not progress.open_holes[0].waived
        assert attempts == [0, 0, 0]
        assert await activity.drain(request) == {
            **last,
            "hole_retries": 0,
        }
    finally:
        runner.close()


async def test_activity_fixed_through_releases_coalesced_suffix(db: Path) -> None:
    clock, facts = ManualClock(T0), FactStore()
    runner = _runner(db, clock, facts, "bounded-temporal")
    await _seed(runner, 5)
    activity = OutboxActivity(runner)
    try:
        first = await activity.drain(drain_request(SCOPE, STAGE, through=0))
        assert first["items"] == 1 and first["watermark"] == 0 and not first["more"]
        assert facts.commits == Counter({0: 1})
        [job] = runner.book.live_jobs(SCOPE, STAGE)
        assert job.state == "queued" and job.target_offset == 4 and job.attempts == 0
        second = await activity.drain(drain_request(SCOPE, STAGE, through=4))
        assert second["items"] == 4 and second["watermark"] == 4 and not second["more"]
        assert facts.commits == Counter({0: 1, 1: 1, 2: 1, 3: 1, 4: 1})
    finally:
        runner.close()


async def test_activity_rejects_invalid_fixed_through_without_work(db: Path) -> None:
    clock, facts = ManualClock(T0), FactStore()
    runner = _runner(db, clock, facts, "bounded-temporal")
    await _seed(runner, 1)
    try:
        for through in (True, -2, 2):
            request = drain_request(SCOPE, STAGE)
            request["through"] = through
            with pytest.raises(InvalidDrainRequest):
                await OutboxActivity(runner).drain(request)
        assert facts.commits == Counter()
        assert runner.book.progress(SCOPE, STAGE).watermark == -1
    finally:
        runner.close()


def _complete_effects(runner: InlineRunner) -> list[dict[str, Any]]:
    return [e for e in runner.effect_status(SCOPE) if e.get("state") == "complete"]


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "outbox.db"


# --------------------------------------------------------------------------- the step itself
async def test_bounded_steps_walk_the_queue_and_hand_the_job_back(db: Path) -> None:
    clock, facts = ManualClock(T0), FactStore()
    runner = _runner(db, clock, facts, "temporal-worker")
    await _seed(runner, 3)
    activity = OutboxActivity(runner)
    beats: list[dict[str, Any]] = []

    first = await activity.drain(drain_request(SCOPE, STAGE, max_items=2), heartbeat=beats.append)
    assert first["status"] == "partial" and first["more"] and first["items"] == 2
    assert first["watermark"] == 1
    assert [b["offset"] for b in beats] == [0, 1]
    [job] = runner.book.live_jobs(SCOPE, STAGE)
    assert job.state == "queued" and job.attempts == 0  # handed back, no attempt spent

    second = await activity.drain(drain_request(SCOPE, STAGE, max_items=2))
    assert second["status"] == "drained" and not second["more"] and second["watermark"] == 2
    assert second["job_id"] == first["job_id"]  # the same frozen job resumed at the watermark

    idle = await activity.drain(drain_request(SCOPE, STAGE))
    assert idle["status"] == "idle" and idle["items"] == 0 and not idle["more"]
    assert facts.commits == Counter({0: 1, 1: 1, 2: 1})
    assert len(_complete_effects(runner)) == 3
    assert runner.book.progress(SCOPE, STAGE).holes == []


async def test_a_handler_error_is_a_hole_exactly_as_inline(db: Path) -> None:
    clock, facts = ManualClock(T0), FactStore()
    runner = _runner(db, clock, facts, "w")

    async def boom(scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        raise RuntimeError("model failed")

    runner.register("broken", StageHandler(boom, facts.commit))
    await runner.enqueue(SCOPE, "broken", {})
    result = await OutboxActivity(runner).drain(drain_request(SCOPE, "broken"))
    assert result["status"] == "drained" and result["holes"] == 1
    [hole] = runner.book.progress(SCOPE, "broken").holes
    assert hole.offset == 0


# --------------------------------------------------------------------------- §8: crash
async def test_crash_between_run_and_commit_retries_and_lands_once(db: Path) -> None:
    clock, facts = ManualClock(T0), FactStore()
    first = _runner(db, clock, facts, "attempt-1")
    await _seed(first, 1)
    real_finalize = first.store.finalize_effects

    def die(**kw: Any) -> EffectFence:
        raise ProcessDied  # the provider deposit landed; the process dies before finalize

    first.store.finalize_effects = die  # type: ignore[method-assign]
    with pytest.raises(ProcessDied):
        await OutboxActivity(first).drain(drain_request(SCOPE, STAGE))
    first.store.finalize_effects = real_finalize  # type: ignore[method-assign]
    assert facts.facts == {0: ["r0"]} and facts.commits[0] == 1
    [job] = first.book.live_jobs(SCOPE, STAGE)
    assert job.state == "running"  # the dead attempt's lease is still held

    # Temporal retries the Activity on another worker process (a new store on the same file).
    retry = OutboxActivity(_runner(db, clock, facts, "attempt-2"))
    with pytest.raises(OutboxActivityFenced) as busy:
        await retry.drain(drain_request(SCOPE, STAGE))
    assert busy.value.reason == "busy" and busy.value.retryable
    assert busy.value.retry_after_s == pytest.approx(LEASE.total_seconds())
    assert temporal_failure(busy.value).next_retry_delay_s == pytest.approx(300.0)

    clock.advance(seconds=LEASE.total_seconds() + 1)  # Temporal's retry delay elapses
    done = await retry.drain(drain_request(SCOPE, STAGE))
    assert done["status"] == "drained" and done["watermark"] == 0 and done["holes"] == 0
    assert facts.facts == {0: ["r0"]}  # replayed into the idempotent deposit: one fact
    assert len(_complete_effects(retry.runner)) == 1
    assert retry.runner.book.progress(SCOPE, STAGE).holes == []


async def test_crash_after_finalize_before_checkpoint_skips_the_projection(db: Path) -> None:
    clock, facts = ManualClock(T0), FactStore()
    first = _runner(db, clock, facts, "attempt-1")
    await _seed(first, 1)
    real_checkpoint = first.book.checkpoint

    def die(*a: Any, **kw: Any) -> Any:
        raise ProcessDied

    first.book.checkpoint = die  # type: ignore[method-assign]
    with pytest.raises(ProcessDied):
        await OutboxActivity(first).drain(drain_request(SCOPE, STAGE))
    first.book.checkpoint = real_checkpoint  # type: ignore[method-assign]

    clock.advance(seconds=LEASE.total_seconds() + 1)
    retry = OutboxActivity(_runner(db, clock, facts, "attempt-2"))
    done = await retry.drain(drain_request(SCOPE, STAGE))
    assert done["status"] == "drained" and done["watermark"] == 0
    assert facts.commits[0] == 1  # the effect door answered COMPLETE: no second projection
    assert len(_complete_effects(retry.runner)) == 1


# --------------------------------------------------------------------------- §8: duplicates
async def test_duplicate_delivery_of_the_same_offset_runs_once(db: Path) -> None:
    clock, facts = ManualClock(T0), FactStore()
    runner = _runner(db, clock, facts, "w")
    await _seed(runner, 1)
    activity = OutboxActivity(runner)
    facts.hold = True

    first = asyncio.create_task(activity.drain(drain_request(SCOPE, STAGE)))
    await asyncio.wait_for(facts.projected.wait(), 5)
    # Temporal delivers the same step again while the first attempt is mid-commit.
    with pytest.raises(OutboxActivityFenced) as dup:
        await activity.drain(drain_request(SCOPE, STAGE))
    assert dup.value.reason == "busy" and not temporal_failure(dup.value).non_retryable
    facts.release.set()
    done = await asyncio.wait_for(first, 5)
    assert done["status"] == "drained"

    again = await activity.drain(drain_request(SCOPE, STAGE))  # a late redelivery
    assert again["status"] == "idle"
    assert facts.commits == Counter({0: 1})
    assert len(_complete_effects(runner)) == 1
    assert runner.book.progress(SCOPE, STAGE).watermark == 0


async def test_duplicate_steps_from_two_workers_never_double_commit(db: Path) -> None:
    clock, facts = ManualClock(T0), FactStore()
    a = OutboxActivity(_runner(db, clock, facts, "worker-a"))
    b = OutboxActivity(_runner(db, clock, facts, "worker-b"))
    await _seed(a.runner, 4)

    async def run(activity: OutboxActivity) -> None:
        for _ in range(20):
            try:
                result = await activity.drain(drain_request(SCOPE, STAGE, max_items=1))
            except OutboxActivityFenced as fence:
                assert fence.reason in ("busy", "lease")
                await asyncio.sleep(0)
                continue
            if not result["more"]:
                return

    await asyncio.wait_for(asyncio.gather(run(a), run(b)), 10)
    assert facts.commits == Counter({0: 1, 1: 1, 2: 1, 3: 1})
    assert a.runner.book.progress(SCOPE, STAGE).watermark == 3


# --------------------------------------------------------------------------- §8: erasure
async def test_erasure_during_the_activity_fences_without_a_hole(db: Path) -> None:
    clock, facts = ManualClock(T0), FactStore()
    runner = _runner(db, clock, facts, "w")
    await _seed(runner, 2)
    activity = OutboxActivity(runner)
    facts.hold = True

    step = asyncio.create_task(activity.drain(drain_request(SCOPE, STAGE)))
    await asyncio.wait_for(facts.projected.wait(), 5)
    assert facts.facts == {0: ["r0"]}
    assert await runner.erase_source(SCOPE, STAGE, "r0")  # forget lands mid-Activity
    facts.release.set()
    with pytest.raises(OutboxActivityFenced) as fenced:
        await asyncio.wait_for(step, 5)

    assert fenced.value.reason == "source" and fenced.value.retryable
    failure = temporal_failure(fenced.value)
    assert failure.type == "OutboxFenced.source" and not failure.non_retryable
    assert facts.facts == {} and facts.compensated == [0]  # no erased fact survives
    progress = runner.book.progress(SCOPE, STAGE)
    assert progress.watermark == -1 and progress.holes == []  # fenced, not a hole
    [job] = runner.book.live_jobs(SCOPE, STAGE)
    assert job.state == "queued"  # handed back for the retry
    assert runner.effect_status(SCOPE) == []

    # Forget rewrites the queued item; Temporal's retry resumes at the fenced offset.
    facts.hold = False
    await runner.rewrite_pending(
        SCOPE, STAGE, lambda p: {**p, "record_ids": [r for r in p["record_ids"] if r != "r0"]}
    )
    done = await activity.drain(drain_request(SCOPE, STAGE))
    assert done["status"] == "drained" and done["watermark"] == 1 and done["holes"] == 0
    assert all("r0" not in recs for recs in facts.facts.values())
    assert facts.facts[1] == ["r1"]


async def test_a_diverged_replay_becomes_a_hole_and_the_step_goes_on(db: Path) -> None:
    """RM-147: a diverged replay is no longer a non-retryable failure that leaves the job queued
    forever: the step records a ``replay_diverged`` hole, projects nothing, and drains on."""
    clock, facts = ManualClock(T0), FactStore()
    runner = _runner(db, clock, facts, "w")
    await _seed(runner, 2)
    door = runner.store.authorize_effects

    def diverge_first(**kw: Any) -> EffectFence:
        return EffectFence.REPLAY_DIVERGED if kw["offset"] == 0 else door(**kw)

    runner.store.authorize_effects = diverge_first  # type: ignore[method-assign]
    result = await OutboxActivity(runner).drain(drain_request(SCOPE, STAGE))
    assert result["status"] == "drained" and result["more"] is False
    assert result["holes"] == 1 and result["hole_fences"] == {"replay_diverged": 1}
    progress = runner.book.progress(SCOPE, STAGE)
    assert progress.watermark == 1
    assert [(h.offset, h.reason) for h in progress.holes] == [(0, "replay_diverged")]
    assert runner.book.live_jobs(SCOPE, STAGE) == []
    assert facts.commits == Counter({1: 1})  # offset 0 never projected
    again = await OutboxActivity(runner).drain(drain_request(SCOPE, STAGE))
    assert again["status"] == "idle" and again["hole_retries"] == 0  # never retried


async def test_an_erased_source_still_named_is_a_source_missing_hole(db: Path) -> None:
    clock, facts = ManualClock(T0), FactStore()
    runner = _runner(db, clock, facts, "w")
    await _seed(runner, 2)
    assert await runner.erase_source(SCOPE, STAGE, "r0")  # erased before the step, not rewritten
    result = await OutboxActivity(runner).drain(drain_request(SCOPE, STAGE))
    assert result["status"] == "drained" and result["hole_fences"] == {"source_missing": 1}
    [hole] = runner.book.progress(SCOPE, STAGE).holes
    assert (hole.offset, hole.reason) == (0, "source_missing")
    assert facts.commits == Counter({1: 1})


async def test_a_lost_lease_is_retryable(db: Path) -> None:
    clock, facts = ManualClock(T0), FactStore()
    runner = _runner(db, clock, facts, "w")
    await _seed(runner, 2)

    def steal(offset: int) -> None:
        [job] = runner.book.live_jobs(SCOPE, STAGE)
        runner.book.cancel(job.job_id)  # bumps the epoch: this attempt is fenced

    facts.after_commit = steal
    with pytest.raises(OutboxActivityFenced) as fenced:
        await OutboxActivity(runner).drain(drain_request(SCOPE, STAGE))
    assert fenced.value.reason == "lease" and fenced.value.retryable
    assert runner.book.progress(SCOPE, STAGE).holes == []


async def test_a_job_in_retry_backoff_is_busy_until_its_not_before(db: Path) -> None:
    clock, facts = ManualClock(T0), FactStore()
    runner = _runner(db, clock, facts, "w")
    runner.book.budget = RetryBudget(base_backoff=timedelta(seconds=30))
    await _seed(runner, 1)
    claim = runner.book.claim("other", LEASE)
    assert claim is not None
    assert runner.book.fail(claim.job.job_id, claim.lease.epoch, "transient").ok
    with pytest.raises(OutboxActivityFenced) as busy:
        await OutboxActivity(runner).drain(drain_request(SCOPE, STAGE))
    assert busy.value.reason == "busy" and busy.value.retry_after_s == pytest.approx(30.0)
    clock.advance(seconds=31)
    done = await OutboxActivity(runner).drain(drain_request(SCOPE, STAGE))
    assert done["status"] == "drained" and facts.commits == Counter({0: 1})


# --------------------------------------------------------------------------- §8: runner switch
async def test_runner_switch_mid_queue_inline_then_activity(db: Path) -> None:
    clock, facts = ManualClock(T0), FactStore()
    inline = _runner(db, clock, facts, "inline")
    await _seed(inline, 6)

    def stop_after_half(offset: int) -> None:
        if offset == 2:
            inline._stopping = True  # the inline host shuts down mid-job (ER-10 bounded drain)

    facts.after_commit = stop_after_half
    report = await inline.drain()
    facts.after_commit = None
    assert report.stopped and report.released == 1 and report.items == 3
    assert inline.book.progress(SCOPE, STAGE).watermark == 2

    # Temporal takes over in another process, on the same outbox.
    activity = OutboxActivity(_runner(db, clock, facts, "temporal"))
    steps = await _drain_all(activity, max_items=2)
    assert [s["status"] for s in steps] == ["partial", "drained"]
    progress = activity.runner.book.progress(SCOPE, STAGE)
    assert progress.watermark == 5 and progress.holes == []
    assert facts.commits == Counter(dict.fromkeys(range(6), 1))  # no duplicates, no gaps
    assert sorted(facts.facts) == list(range(6))
    assert len(_complete_effects(activity.runner)) == 6


async def test_runner_switch_mid_queue_activity_then_inline(db: Path) -> None:
    clock, facts = ManualClock(T0), FactStore()
    activity = OutboxActivity(_runner(db, clock, facts, "temporal"))
    await _seed(activity.runner, 5)
    partial = await activity.drain(drain_request(SCOPE, STAGE, max_items=2))
    assert partial["status"] == "partial" and partial["watermark"] == 1

    inline = _runner(db, clock, facts, "inline")  # Temporal is switched off; inline resumes
    await inline.enqueue(SCOPE, STAGE, {"record_ids": []})  # new work keeps arriving
    report = await inline.drain()
    assert report.holes == 0 and report.fenced == 0
    assert inline.book.progress(SCOPE, STAGE).watermark == 5
    assert facts.commits == Counter(dict.fromkeys(range(6), 1))


# --------------------------------------------------------------------------- input and seams
@pytest.mark.parametrize(
    "request_",
    [
        None,
        {"tenant": "t", "owner": "ns"},
        {"tenant": "t", "owner": "ns", "stage": " "},
        {"tenant": "t", "owner": "ns", "stage": STAGE, "max_items": 0},
        {"tenant": "t", "owner": "ns", "stage": STAGE, "max_items": True},
        {"tenant": "", "owner": "ns", "stage": STAGE},
        {"tenant": "t", "owner": "ns", "stage": "unregistered"},
    ],
)
async def test_invalid_requests_are_refused(db: Path, request_: Any) -> None:
    runner = _runner(db, ManualClock(T0), FactStore(), "w")
    with pytest.raises(InvalidDrainRequest):
        await OutboxActivity(runner).drain(request_)


def test_fence_mapping_table() -> None:
    """Only transient fences reach Temporal, and all of them retry (RM-147): the deterministic
    ones are holes inside the step result, never an ``ApplicationError``."""
    rows = {
        reason: temporal_failure(OutboxActivityFenced(reason))
        for reason in ("lease", "busy", "source")
    }
    assert {r: f.non_retryable for r, f in rows.items()} == {
        "lease": False,
        "busy": False,
        "source": False,
    }
    assert rows["source"].next_retry_delay_s == 1.0
    assert rows["lease"].next_retry_delay_s is None
    assert rows["busy"].type == "OutboxFenced.busy"


def test_workflow_id_is_stable_bounded_and_opaque() -> None:
    fingerprint = "a" * 64
    one = outbox_workflow_id("dep", SCOPE, STAGE, fingerprint)
    assert one == outbox_workflow_id("dep", SCOPE, STAGE, fingerprint)
    assert one != outbox_workflow_id("dep", SCOPE, "other", fingerprint)
    assert one != outbox_workflow_id("dep2", SCOPE, STAGE, fingerprint)
    assert one != outbox_workflow_id("dep", SCOPE, STAGE, "b" * 64)
    assert one == outbox_workflow_id("dep", SCOPE, STAGE, fingerprint, None)
    assert one != outbox_workflow_id("dep", SCOPE, STAGE, fingerprint, 0)
    assert outbox_workflow_id("dep", SCOPE, STAGE, fingerprint, 0) != outbox_workflow_id(
        "dep", SCOPE, STAGE, fingerprint, 1
    )
    digest = one.removeprefix("memspine-outbox-")
    assert len(digest) == 32 and set(digest) <= set("0123456789abcdef")  # no scope text


def test_attach_registers_the_activity_on_the_temporal_runner(tmp_path: Path, db: Path) -> None:
    from memspine.workers.temporal_runner import TemporalRunner

    temporal = TemporalRunner(
        address="localhost:7233",
        namespace="default",
        task_queue="q",
        deployment_id="dep",
        journal_path=tmp_path / "journal.db",
        context_factory=lambda: None,  # type: ignore[arg-type,return-value]
    )
    activity = OutboxActivity(_runner(db, ManualClock(T0), FactStore(), "w"))
    activity.attach(temporal)
    assert list(temporal._activities) == [OUTBOX_DRAIN_ACTIVITY]
    with pytest.raises(Exception, match="unique"):
        activity.attach(temporal)


class _FakeApplicationError(Exception):
    def __init__(self, message: str, *, type: str, non_retryable: bool, **kw: Any) -> None:
        super().__init__(message)
        self.type = type
        self.non_retryable = non_retryable
        self.next_retry_delay = kw.get("next_retry_delay")


def _fake_temporalio(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Stand-in ``temporalio.activity`` / ``temporalio.exceptions`` so the Activity body runs
    without the ``[temporal]`` extra; returns the heartbeat sink."""
    import sys
    import types

    beats: list[Any] = []
    root = types.ModuleType("temporalio")
    activity_mod = types.ModuleType("temporalio.activity")
    exceptions_mod = types.ModuleType("temporalio.exceptions")
    info = types.SimpleNamespace(workflow_run_id="run", activity_id="act", attempt=1)
    activity_mod.info = lambda: info  # type: ignore[attr-defined]
    activity_mod.heartbeat = beats.append  # type: ignore[attr-defined]
    exceptions_mod.ApplicationError = _FakeApplicationError  # type: ignore[attr-defined]
    root.activity = activity_mod  # type: ignore[attr-defined]
    root.exceptions = exceptions_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "temporalio", root)
    monkeypatch.setitem(sys.modules, "temporalio.activity", activity_mod)
    monkeypatch.setitem(sys.modules, "temporalio.exceptions", exceptions_mod)
    return beats


async def test_the_activity_body_maps_holes_and_transient_fences(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RM-147 through ``temporal_activity`` itself: deterministic fences come back as holes in
    the result; a transient fence is a retryable ``ApplicationError``."""
    beats = _fake_temporalio(monkeypatch)
    clock, facts = ManualClock(T0), FactStore()
    runner = _runner(db, clock, facts, "w")
    await _seed(runner, 3)
    assert await runner.erase_source(SCOPE, STAGE, "r2")
    door = runner.store.authorize_effects

    def diverge_first(**kw: Any) -> EffectFence:
        return EffectFence.REPLAY_DIVERGED if kw["offset"] == 0 else door(**kw)

    runner.store.authorize_effects = diverge_first  # type: ignore[method-assign]
    activity = OutboxActivity(runner)
    result = await activity.temporal_activity(drain_request(SCOPE, STAGE))
    assert result["status"] == "drained" and result["watermark"] == 2
    assert result["hole_fences"] == {"replay_diverged": 1, "source_missing": 1}
    assert len(beats) == 3

    runner.store.authorize_effects = lambda **kw: EffectFence.BUSY  # type: ignore[method-assign]
    await runner.enqueue(SCOPE, STAGE, {"record_ids": ["r1"]})
    with pytest.raises(_FakeApplicationError) as err:
        await activity.temporal_activity(drain_request(SCOPE, STAGE))
    assert err.value.type == "OutboxFenced.busy" and not err.value.non_retryable
    assert runner.book.progress(SCOPE, STAGE).watermark == 2  # busy: no hole, no advance


@pytest.mark.skipif(_has_temporalio(), reason="checks the missing-extra error")
async def test_without_temporalio_the_adapters_name_the_extra(db: Path) -> None:
    activity = OutboxActivity(_runner(db, ManualClock(T0), FactStore(), "w"))
    with pytest.raises(MissingServiceError, match=r"memspine\[temporal\]"):
        await activity.temporal_activity(drain_request(SCOPE, STAGE))
    with pytest.raises(MissingServiceError, match=r"memspine\[temporal\]"):
        await kick_outbox_drain(
            object(),
            deployment_id="dep",
            config_fingerprint="a" * 64,
            task_queue="q",
            scope=SCOPE,
            stage=STAGE,
        )


# --------------------------------------------------------------------------- temporalio-backed
async def test_temporal_activity_maps_fences_to_application_errors(db: Path) -> None:
    testing = pytest.importorskip("temporalio.testing", reason="requires [temporal]")
    from temporalio.exceptions import ApplicationError

    clock, facts = ManualClock(T0), FactStore()
    runner = _runner(db, clock, facts, "w")
    await _seed(runner, 2)
    activity = OutboxActivity(runner)
    env = testing.ActivityEnvironment()
    heartbeats: list[Any] = []
    env.on_heartbeat = lambda *details: heartbeats.append(details)

    result = await env.run(activity.temporal_activity, drain_request(SCOPE, STAGE))
    assert result["status"] == "drained" and result["watermark"] == 1
    assert len(heartbeats) == 2

    # A diverged replay is a hole in the result, not an ApplicationError (RM-147).
    runner.store.authorize_effects = lambda **kw: EffectFence.REPLAY_DIVERGED  # type: ignore[method-assign]
    await runner.enqueue(SCOPE, STAGE, {"record_ids": ["r0"]})
    diverged = await env.run(activity.temporal_activity, drain_request(SCOPE, STAGE))
    assert diverged["status"] == "drained" and diverged["hole_fences"] == {"replay_diverged": 1}

    # A transient fence still surfaces as a retryable ApplicationError.
    runner.store.authorize_effects = lambda **kw: EffectFence.BUSY  # type: ignore[method-assign]
    await runner.enqueue(SCOPE, STAGE, {"record_ids": ["r1"]})
    with pytest.raises(ApplicationError) as err:
        await env.run(activity.temporal_activity, drain_request(SCOPE, STAGE))
    assert err.value.type == "OutboxFenced.busy" and not err.value.non_retryable

    with pytest.raises(ApplicationError) as bad:
        await env.run(activity.temporal_activity, {"stage": STAGE})
    assert bad.value.type == "InvalidOutboxDrain" and bad.value.non_retryable


async def test_drain_workflow_runs_steps_until_done(db: Path) -> None:
    testing = pytest.importorskip("temporalio.testing", reason="requires [temporal]")
    from temporalio import activity as temporal_activity
    from temporalio.worker import Worker

    from memspine.workers.temporal_workflow import OutboxDrainWorkflow

    clock, facts = ManualClock(T0), FactStore()
    runner = _runner(db, clock, facts, "w")
    await _seed(runner, 5)
    outbox = OutboxActivity(runner)

    async def step(request: dict[str, Any]) -> dict[str, Any]:
        return await outbox.temporal_activity(request)

    try:
        env = await testing.WorkflowEnvironment.start_time_skipping()
    except Exception as exc:  # the test server binary may be unavailable offline
        pytest.skip(f"time-skipping test server unavailable: {type(exc).__name__}")
    async with env:
        async with Worker(
            env.client,
            task_queue="outbox-test",
            workflows=[OutboxDrainWorkflow],
            activities=[temporal_activity.defn(name=OUTBOX_DRAIN_ACTIVITY)(step)],
        ):
            handle = await kick_outbox_drain(
                env.client,
                deployment_id="dep",
                config_fingerprint="a" * 64,
                task_queue="outbox-test",
                scope=SCOPE,
                stage=STAGE,
                max_items=2,
                max_steps=1,  # force two real continue-as-new generations
            )
            totals = await handle.result()
    assert totals["items"] == 5 and totals["steps"] == 3 and totals["watermark"] == 4
    assert facts.commits == Counter(dict.fromkeys(range(5), 1))
