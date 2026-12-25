"""Detached work receives fresh admission without losing caller observability scope."""

from __future__ import annotations

import asyncio
import importlib
import sqlite3
import threading
from contextvars import ContextVar
from types import SimpleNamespace
from typing import Any

import pytest

from memspine import Engine
from memspine.api.engine.support import _EngineTeardownError
from memspine.ingest import windows as ingest_windows
from memspine.runtime.runner import BarrierOutcome
from memspine.services.concurrency import Priority, current_priority, priority_scope
from memspine.services.storage.background_admission import background_admission_context
from memspine.services.storage.graph_admission import (
    _CURRENT as GRAPH_CURRENT,
)
from memspine.services.storage.graph_admission import (
    _OWNER as GRAPH_OWNER,
)
from memspine.services.storage.graph_admission import current_graph_token
from memspine.services.storage.graph_rebuild_port import GraphAdmissionToken
from memspine.services.storage.maintenance_admission import (
    _CURRENT as MAINTENANCE_CURRENT,
)
from memspine.services.storage.maintenance_admission import (
    _GRAPH_SQL_DELEGATION,
    current_maintenance_token,
)
from memspine.services.storage.maintenance_admission import (
    _OWNER as MAINTENANCE_OWNER,
)
from memspine.services.storage.maintenance_port import MaintenanceAdmissionToken
from memspine.trust.privacy import _PRINCIPAL, _PURPOSE
from memspine.workers.windows import WindowPipeline


async def test_detached_context_clears_only_admission_and_keeps_caller_scope() -> None:
    task = asyncio.current_task()
    assert task is not None
    maintenance = MaintenanceAdmissionToken("d", "m", "n", 1, "mutation")
    graph = GraphAdmissionToken("d", "g", 1, "h", "mutation", "n")
    trace: ContextVar[str | None] = ContextVar("background_admission_trace", default=None)
    resets = (
        (MAINTENANCE_CURRENT, MAINTENANCE_CURRENT.set(maintenance)),
        (MAINTENANCE_OWNER, MAINTENANCE_OWNER.set(task)),
        (GRAPH_CURRENT, GRAPH_CURRENT.set(graph)),
        (GRAPH_OWNER, GRAPH_OWNER.set(task)),
        (
            _GRAPH_SQL_DELEGATION,
            _GRAPH_SQL_DELEGATION.set((task, maintenance, "child", "nonce")),
        ),
        (trace, trace.set("request-7")),
        (_PRINCIPAL, _PRINCIPAL.set("reader")),
        (_PURPOSE, _PURPOSE.set("query")),
    )
    try:
        with priority_scope(Priority.DERIVE):
            context = background_admission_context()
            assert current_maintenance_token() is maintenance
            assert current_graph_token() is graph
            assert _GRAPH_SQL_DELEGATION.get() is not None
            maintenance.released = True
            graph.released = True

            async def inspect() -> tuple[Any, ...]:
                return (
                    current_maintenance_token(),
                    current_graph_token(),
                    _GRAPH_SQL_DELEGATION.get(),
                    trace.get(),
                    _PRINCIPAL.get(),
                    _PURPOSE.get(),
                    current_priority(),
                )

            detached = asyncio.create_task(inspect(), context=context)
            assert await detached == (
                None,
                None,
                None,
                "request-7",
                "reader",
                "query",
                Priority.DERIVE,
            )
            late_inherited = asyncio.create_task(inspect())
            try:
                await late_inherited
            except RuntimeError as exc:
                assert "holder was released" in str(exc)
            else:
                raise AssertionError("late child inherited a released admission holder")
            assert MAINTENANCE_CURRENT.get() is maintenance
            assert GRAPH_CURRENT.get() is graph
    finally:
        for var, reset in reversed(resets):
            var.reset(reset)


async def test_idle_timer_after_parent_release_keeps_namespace_and_privacy() -> None:
    owner = asyncio.current_task()
    assert owner is not None
    maintenance = MaintenanceAdmissionToken("d", "m", "n", 1, "mutation")
    graph = GraphAdmissionToken("d", "g", 1, "h", "mutation", "n")
    resets = (
        (MAINTENANCE_CURRENT, MAINTENANCE_CURRENT.set(maintenance)),
        (MAINTENANCE_OWNER, MAINTENANCE_OWNER.set(owner)),
        (GRAPH_CURRENT, GRAPH_CURRENT.set(graph)),
        (GRAPH_OWNER, GRAPH_OWNER.set(owner)),
        (_PRINCIPAL, _PRINCIPAL.set("private-reader")),
    )
    seen: asyncio.Future[tuple[Any, ...]] = asyncio.get_running_loop().create_future()

    async def idle(namespace: str, store: Any, window: Any, token: int) -> None:
        seen.set_result(
            (namespace, token, _PRINCIPAL.get(), current_maintenance_token(), current_graph_token())
        )

    pipeline = SimpleNamespace(
        _async=True,
        settings=SimpleNamespace(idle_s=0.01),
        _idle_cut=idle,
    )
    window = SimpleNamespace(touch=0, idle=None)
    try:
        WindowPipeline._arm_idle(pipeline, "a", object(), window)
        maintenance.released = True
        graph.released = True
        assert await asyncio.wait_for(seen, 1) == ("a", 1, "private-reader", None, None)
    finally:
        if window.idle is not None:
            window.idle.cancel()
        for var, reset in reversed(resets):
            var.reset(reset)


async def test_readiness_reports_pending_recovery_within_budget_then_ready() -> None:
    release = asyncio.Event()
    recovery = asyncio.create_task(release.wait())
    calls: list[str] = []

    class _Outbox:
        async def wait(
            self,
            scope: Any,
            capabilities: list[str],
            timeout: float,  # noqa: ASYNC109
        ) -> BarrierOutcome:
            calls.append(f"wait:{timeout:.2f}")
            return BarrierOutcome("ready", {"window": 1}, ready=("window",))

        def staged_items(self, scope: Any, stage: str) -> list[Any]:
            return []

    async def persist(*, namespace: str) -> None:
        calls.append(f"persist:{namespace}")

    pipeline = SimpleNamespace(
        _outbox=_Outbox(),
        _recover_task=recovery,
        _recovered=False,
        _scope=lambda namespace: namespace,
        _persist_staged=persist,
    )
    try:
        outcome = await asyncio.wait_for(
            WindowPipeline.readiness(pipeline, "a", ("window",), timeout=0.03), timeout=0.5
        )
        assert outcome.status == "partial" and outcome.missing == ("window",)
        assert not recovery.done()
        assert not any(call.startswith("persist:") for call in calls)
        release.set()
        await recovery
        outcome = await WindowPipeline.readiness(pipeline, "a", ("window",), timeout=0.1)
        assert outcome.status == "ready" and calls[-2] == "persist:a"
    finally:
        release.set()
        await recovery


async def test_failed_background_recovery_cannot_report_ready() -> None:
    async def fail() -> None:
        raise RuntimeError("recovery failed")

    recovery = asyncio.create_task(fail())
    await asyncio.sleep(0)

    class _Outbox:
        async def wait(
            self,
            scope: Any,
            capabilities: list[str],
            timeout: float,  # noqa: ASYNC109
        ) -> BarrierOutcome:
            return BarrierOutcome("ready", {"window": 1}, ready=("window",))

    pipeline = SimpleNamespace(
        _outbox=_Outbox(),
        _recover_task=recovery,
        _recovered=False,
        _scope=lambda namespace: namespace,
    )
    outcome = await WindowPipeline.readiness(pipeline, "a", ("window",), timeout=0.05)
    assert outcome.status == "partial" and outcome.missing == ("window",)
    with pytest.raises(RuntimeError, match="recovery failed"):
        await WindowPipeline._await_recovery(pipeline)


@pytest.mark.parametrize("cancel_reader", [False, True])
async def test_staging_deadline_or_reader_cancel_keeps_owned_work_for_retry(
    cancel_reader: bool,
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    calls: list[str] = []

    class _Outbox:
        async def wait(
            self,
            scope: Any,
            capabilities: list[str],
            timeout: float,  # noqa: ASYNC109
        ) -> BarrierOutcome:
            return BarrierOutcome("ready", {"window": 1}, ready=("window",))

        def staged_items(self, scope: Any, stage: str) -> list[Any]:
            return []

    async def persist(*, namespace: str) -> None:
        entered.set()
        await release.wait()
        calls.append(namespace)

    pipeline = SimpleNamespace(
        _outbox=_Outbox(),
        _recover_task=None,
        _recovered=True,
        _scope=lambda namespace: namespace,
        _persist_staged=persist,
    )
    started = asyncio.get_running_loop().time()
    reader = asyncio.create_task(WindowPipeline.readiness(pipeline, "a", ("window",), 0.03))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        if cancel_reader:
            reader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reader
        else:
            outcome = await asyncio.wait_for(reader, 0.25)
            assert outcome.status == "partial" and outcome.missing == ("window",)
            assert asyncio.get_running_loop().time() - started < 0.07
        staged = pipeline._readiness_stages["a"]
        assert not staged.done()
        release.set()
        await asyncio.wait_for(staged, 1)
        assert calls == ["a"]
        outcome = await WindowPipeline.readiness(pipeline, "a", ("window",), 0.1)
        assert outcome.status == "ready"
    finally:
        release.set()
        await asyncio.gather(reader, return_exceptions=True)
        await asyncio.gather(*pipeline._readiness_stages.values(), return_exceptions=True)


@pytest.mark.parametrize("budget", [0.0, -1.0])
async def test_zero_budget_readiness_never_starts_blocking_snapshot_or_staging(
    budget: float,
) -> None:
    calls: list[str] = []

    class _Outbox:
        stages = ("window",)

        async def wait(self, scope: Any, capabilities: list[str], timeout: float) -> Any:  # noqa: ASYNC109
            calls.append("wait")
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        def staged_items(self, scope: Any, stage: str) -> list[Any]:
            calls.append("staged_items")
            raise AssertionError("zero-budget readiness must not read native staging")

    async def persist(*, namespace: str) -> None:
        calls.append("persist")
        await asyncio.Event().wait()

    pipeline = SimpleNamespace(
        _outbox=_Outbox(),
        _recover_task=None,
        _recovered=True,
        _scope=lambda namespace: namespace,
        _persist_staged=persist,
    )
    before = asyncio.all_tasks()
    start = asyncio.get_running_loop().time()
    outcome = await asyncio.wait_for(
        WindowPipeline.readiness(pipeline, "a", ("window", "graph"), budget), 0.1
    )
    assert asyncio.get_running_loop().time() - start < 0.05
    assert outcome.status == "partial"
    assert outcome.pending == ("window",) and outcome.unavailable == ("graph",)
    assert calls == [] and asyncio.all_tasks() == before
    assert not hasattr(pipeline, "_readiness_stages")
    empty = await WindowPipeline.readiness(pipeline, "a", (), budget)
    assert empty.status == "ready" and calls == []


async def test_failed_staging_remains_partial_then_retries() -> None:
    attempts = 0

    class _Outbox:
        async def wait(
            self,
            scope: Any,
            capabilities: list[str],
            timeout: float,  # noqa: ASYNC109
        ) -> BarrierOutcome:
            return BarrierOutcome("ready", {"window": 1}, ready=("window",))

        def staged_items(self, scope: Any, stage: str) -> list[Any]:
            return []

    async def persist(*, namespace: str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("native staging rejected")

    pipeline = SimpleNamespace(
        _outbox=_Outbox(),
        _recover_task=None,
        _recovered=True,
        _scope=lambda namespace: namespace,
        _persist_staged=persist,
    )
    first = await WindowPipeline.readiness(pipeline, "a", ("window",), 0.1)
    second = await WindowPipeline.readiness(pipeline, "a", ("window",), 0.1)
    assert first.status == "partial" and first.missing == ("window",)
    assert second.status == "ready" and attempts == 2


async def test_concurrent_readiness_uses_one_owned_staging_task() -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    attempts = 0

    class _Outbox:
        async def wait(
            self,
            scope: Any,
            capabilities: list[str],
            timeout: float,  # noqa: ASYNC109
        ) -> BarrierOutcome:
            return BarrierOutcome("ready", {"window": 1}, ready=("window",))

        def staged_items(self, scope: Any, stage: str) -> list[Any]:
            return []

    async def persist(*, namespace: str) -> None:
        nonlocal attempts
        attempts += 1
        entered.set()
        await release.wait()

    pipeline = SimpleNamespace(
        _outbox=_Outbox(),
        _recover_task=None,
        _recovered=True,
        _scope=lambda namespace: namespace,
        _persist_staged=persist,
    )
    readers = [
        asyncio.create_task(WindowPipeline.readiness(pipeline, "a", ("window",), 0.03))
        for _ in range(2)
    ]
    try:
        await asyncio.wait_for(entered.wait(), 1)
        first, second = await asyncio.gather(*readers)
        assert first.status == second.status == "partial"
        assert attempts == 1
        assert not pipeline._readiness_stages["a"].done()
    finally:
        release.set()
        await asyncio.gather(*readers, return_exceptions=True)
        await asyncio.gather(*pipeline._readiness_stages.values(), return_exceptions=True)


async def test_engine_shutdown_joins_timed_out_native_staging(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": "background-staging-shutdown"},
        storage={
            "records": {"provider": "sqlite", "settings": {"path": str(tmp_path / "stop.db")}}
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"episodic": {"enabled": True}, "semantic": {"enabled": True}},
        write={"online_extractor": True, "window_extract": "facts"},
        workers={"outbox": True},
    )
    await eng.start()
    assert eng._windows is not None
    original = eng._windows._persist_staged
    entered, release = asyncio.Event(), asyncio.Event()
    stopped: asyncio.Task[Any] | None = None

    async def delayed(*, namespace: str | None = None, **kwargs: Any) -> None:
        entered.set()
        await release.wait()
        await original(namespace=namespace, **kwargs)

    monkeypatch.setattr(eng._windows, "_persist_staged", delayed)
    try:
        outcome = await eng._windows.readiness("a", ("window",), timeout=0.03)
        assert outcome.status == "partial" and outcome.missing == ("window",)
        await asyncio.wait_for(entered.wait(), 1)
        assert not eng._windows._readiness_stages["a"].done()
        stopped = asyncio.create_task(eng.stop())
        await asyncio.sleep(0.03)
        assert not stopped.done()
        release.set()
        await asyncio.wait_for(stopped, 5)
    finally:
        release.set()
        if stopped is not None and not stopped.done():
            await asyncio.wait_for(stopped, 5)
        if eng._started:
            await eng.stop()


async def test_repeated_stop_cancellation_joins_native_staging_before_close(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": "background-staging-cancel"},
        storage={
            "records": {"provider": "sqlite", "settings": {"path": str(tmp_path / "stop.db")}}
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"episodic": {"enabled": True}, "semantic": {"enabled": True}},
        write={"online_extractor": True, "window_extract": "facts"},
        workers={"outbox": True},
    )
    await eng.start()
    pipeline = eng._windows
    assert pipeline is not None and pipeline._outbox is not None
    native_entered, native_release = threading.Event(), threading.Event()
    stage_completed = asyncio.Event()
    original_persist = pipeline._persist_staged
    original_close = pipeline._outbox.close
    native_db = tmp_path / "native.db"
    closed: list[str] = []
    stopper: asyncio.Task[Any] | None = None

    def native_write() -> None:
        native_entered.set()
        assert native_release.wait(5)
        with sqlite3.connect(native_db) as con:
            con.execute("create table if not exists receipts (value text)")
            con.execute("insert into receipts values ('committed')")

    async def staged(*, namespace: str | None = None, **kwargs: Any) -> None:
        if namespace == "a":
            await asyncio.to_thread(native_write)
        await original_persist(namespace=namespace, **kwargs)
        if namespace == "a":
            stage_completed.set()

    def close() -> None:
        assert stage_completed.is_set()
        with sqlite3.connect(native_db) as con:
            assert con.execute("select value from receipts").fetchall() == [("committed",)]
        closed.append("outbox")
        original_close()

    monkeypatch.setattr(pipeline, "_persist_staged", staged)
    monkeypatch.setattr(pipeline._outbox, "close", close)
    try:
        outcome = await pipeline.readiness("a", ("window",), 0.03)
        assert outcome.status == "partial"
        assert await asyncio.to_thread(native_entered.wait, 1)
        owned = pipeline._readiness_stages["a"]
        stopper = asyncio.create_task(pipeline.stop())
        await asyncio.sleep(0)
        stopper.cancel()
        await asyncio.sleep(0)
        stopper.cancel()
        await asyncio.sleep(0.03)
        assert not stopper.done() and not owned.cancelled()
        assert closed == [] and not stage_completed.is_set()
        during_stop = await pipeline.readiness("a", ("window",), 0.03)
        assert during_stop.status == "partial"
        assert pipeline._readiness_stages["a"] is owned
        native_release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(stopper, 5)
        assert stage_completed.is_set() and owned.done() and not owned.cancelled()
        assert closed == ["outbox"]
    finally:
        native_release.set()
        if stopper is not None and not stopper.done():
            await asyncio.gather(stopper, return_exceptions=True)
        await eng.stop()


async def test_stop_joins_other_stage_before_reporting_native_failure() -> None:
    native_entered, native_release = threading.Event(), threading.Event()
    completed: list[str] = []

    async def failed_stage() -> None:
        raise RuntimeError("first native stage failed")

    def blocked_native() -> None:
        native_entered.set()
        assert native_release.wait(5)
        completed.append("native")

    async def blocked_stage() -> None:
        await asyncio.to_thread(blocked_native)
        completed.append("bookkeeping")

    async def failed_retry(*, namespace: str | None = None, **kwargs: Any) -> None:
        raise RuntimeError("native retry failed")

    async def outbox_stop(_deadline: float) -> None:
        return None

    pipeline = WindowPipeline.__new__(WindowPipeline)
    pipeline._stopped = False
    pipeline._stop_task = None
    pipeline._outbox = SimpleNamespace(request_stop=lambda: None, stop=outbox_stop)
    pipeline._recover_task = None
    pipeline._readiness_stages = {
        "failed": asyncio.create_task(failed_stage()),
        "blocked": asyncio.create_task(blocked_stage()),
    }
    failed_task = pipeline._readiness_stages["failed"]
    blocked_task = pipeline._readiness_stages["blocked"]
    pipeline._persist_staged = failed_retry  # type: ignore[method-assign]
    stopper: asyncio.Task[Any] | None = None
    try:
        assert await asyncio.to_thread(native_entered.wait, 1)
        stopper = asyncio.create_task(pipeline.stop())
        await asyncio.sleep(0)
        stopper.cancel()
        await asyncio.sleep(0)
        stopper.cancel()
        await asyncio.sleep(0.03)
        assert not stopper.done() and completed == []
        assert not blocked_task.cancelled()
        native_release.set()
        with pytest.raises(RuntimeError, match="native retry failed"):
            await asyncio.wait_for(stopper, 5)
        assert completed == ["native", "bookkeeping"]
        assert failed_task.done() and blocked_task.done() and not blocked_task.cancelled()
        assert pipeline._readiness_stages == {}
        assert pipeline._stop_task is not None and pipeline._stop_task.done()
    finally:
        native_release.set()
        if stopper is not None:
            await asyncio.gather(stopper, return_exceptions=True)


async def test_public_engine_stop_shares_teardown_through_repeated_cancellation(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": "background-engine-stop-cancel"},
        storage={
            "records": {"provider": "sqlite", "settings": {"path": str(tmp_path / "stop.db")}}
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"episodic": {"enabled": True}, "semantic": {"enabled": True}},
        write={"online_extractor": True, "window_extract": "facts"},
        workers={"outbox": True},
    )
    await eng.start()
    pipeline = eng._windows
    assert pipeline is not None
    entered, release = threading.Event(), threading.Event()
    stage_settled = asyncio.Event()
    original_persist = pipeline._persist_staged
    original_inner = eng._teardown_inner
    inner_calls = 0
    first: asyncio.Task[Any] | None = None
    second: asyncio.Task[Any] | None = None

    def native_hold() -> None:
        entered.set()
        assert release.wait(5)

    async def delayed(*, namespace: str | None = None, **kwargs: Any) -> None:
        if namespace == "a":
            await asyncio.to_thread(native_hold)
        await original_persist(namespace=namespace, **kwargs)
        if namespace == "a":
            stage_settled.set()

    async def counted_inner() -> None:
        nonlocal inner_calls
        inner_calls += 1
        await original_inner()

    monkeypatch.setattr(pipeline, "_persist_staged", delayed)
    monkeypatch.setattr(eng, "_teardown_inner", counted_inner)
    try:
        assert (await pipeline.readiness("a", ("window",), 0.03)).status == "partial"
        assert await asyncio.to_thread(entered.wait, 1)
        stage = pipeline._readiness_stages["a"]
        first = asyncio.create_task(eng.stop())
        await asyncio.sleep(0)
        shared = eng._teardown_task
        assert shared is not None
        second = asyncio.create_task(eng.stop())
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.sleep(0.03)
        assert not first.done() and not second.done()
        assert not shared.done() and not stage.done() and not stage.cancelled()
        assert eng._teardown_task is shared and inner_calls == 1
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first, 5)
        await asyncio.wait_for(second, 5)
        assert stage_settled.is_set() and stage.done() and not stage.cancelled()
        assert shared.done() and eng._teardown_task is shared and inner_calls == 1
        await eng.stop()
        assert inner_calls == 1
    finally:
        release.set()
        await asyncio.gather(
            *(task for task in (first, second) if task is not None), return_exceptions=True
        )
        await eng.stop()


@pytest.mark.parametrize("with_item", [True, False])
async def test_recovery_claim_settles_and_releases_before_outbox_close(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, with_item: bool
) -> None:
    eng = Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": "background-recovery-claim"},
        storage={
            "records": {"provider": "sqlite", "settings": {"path": str(tmp_path / "stop.db")}}
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"episodic": {"enabled": True}, "semantic": {"enabled": True}},
        write={"online_extractor": True, "window_extract": "facts", "window_async": True},
        workers={"outbox": True},
    )
    await eng.start()
    pipeline = eng._windows
    assert pipeline is not None and pipeline._outbox is not None
    outbox = pipeline._outbox
    handle = (
        await outbox.enqueue(pipeline._scope("a"), "window", {"synthetic": True})
        if with_item
        else None
    )
    entered, release, native_done = threading.Event(), threading.Event(), threading.Event()
    original_claim = outbox.book.claim
    original_close = outbox.close
    closed: list[str] = []
    claims = 0
    stopper: asyncio.Task[Any] | None = None

    def held_claim(*args: Any, **kwargs: Any) -> Any:
        nonlocal claims
        if kwargs.get("stage") != "window":
            return original_claim(*args, **kwargs)
        claims += 1
        entered.set()
        assert release.wait(5)
        result = original_claim(*args, **kwargs)
        native_done.set()
        return result

    def close() -> None:
        assert native_done.is_set()
        if handle is not None:
            job = outbox.job(handle.job_id)
            assert job is not None and job.state == "queued" and job.attempts == 0
        closed.append("outbox")
        original_close()

    monkeypatch.setattr(outbox.book, "claim", held_claim)
    monkeypatch.setattr(outbox, "close", close)
    try:
        pipeline._recover_in_background()
        assert await asyncio.to_thread(entered.wait, 1)
        stopper = asyncio.create_task(pipeline.stop())
        await asyncio.sleep(0)
        stopper.cancel()
        await asyncio.sleep(0)
        stopper.cancel()
        await asyncio.sleep(0.03)
        assert not stopper.done() and closed == [] and not native_done.is_set()
        assert pipeline._recover_task is not None and not pipeline._recover_task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(stopper, 5)
        assert pipeline._recover_task.done() and not pipeline._recover_task.cancelled()
        assert closed == ["outbox"] and claims == 1
    finally:
        release.set()
        if stopper is not None:
            await asyncio.gather(stopper, return_exceptions=True)
        await eng.stop()


async def test_recovery_scheduled_before_stop_never_restarts_runner(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": "background-recovery-scheduled"},
        storage={
            "records": {"provider": "sqlite", "settings": {"path": str(tmp_path / "stop.db")}}
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"episodic": {"enabled": True}, "semantic": {"enabled": True}},
        write={"online_extractor": True, "window_extract": "facts", "window_async": True},
        workers={"outbox": True},
    )
    await eng.start()
    pipeline = eng._windows
    assert pipeline is not None and pipeline._outbox is not None
    starts: list[str] = []
    original_start = pipeline._outbox.start

    async def observed_start() -> Any:
        starts.append("start")
        return await original_start()

    monkeypatch.setattr(pipeline._outbox, "start", observed_start)
    try:
        pipeline._recover_in_background()
        await pipeline.stop()  # no yield before its synchronous stop request
        assert starts == []
        assert pipeline._recover_task is not None and pipeline._recover_task.done()
        assert pipeline._outbox._stopping
        pipeline._recover_in_background()
        assert starts == []
    finally:
        await eng.stop()


async def test_recovery_claim_failure_is_joined_and_keeps_outbox_open(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": "background-recovery-error"},
        storage={
            "records": {"provider": "sqlite", "settings": {"path": str(tmp_path / "stop.db")}}
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"episodic": {"enabled": True}, "semantic": {"enabled": True}},
        write={"online_extractor": True, "window_extract": "facts", "window_async": True},
        workers={"outbox": True},
    )
    await eng.start()
    pipeline = eng._windows
    assert pipeline is not None and pipeline._outbox is not None
    outbox = pipeline._outbox
    entered, release = threading.Event(), threading.Event()
    closed: list[str] = []
    original_claim = outbox.book.claim
    original_close = outbox.close

    def failing_claim(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("stage") != "window":
            return original_claim(*args, **kwargs)
        entered.set()
        assert release.wait(5)
        raise RuntimeError("native claim failed")

    def close() -> None:
        closed.append("outbox")
        original_close()

    monkeypatch.setattr(outbox.book, "claim", failing_claim)
    monkeypatch.setattr(outbox, "close", close)
    try:
        pipeline._recover_in_background()
        assert await asyncio.to_thread(entered.wait, 1)
        stopper = asyncio.create_task(pipeline.stop())
        await asyncio.sleep(0.03)
        assert not stopper.done() and closed == []
        release.set()
        with pytest.raises(RuntimeError, match="native claim failed"):
            await asyncio.wait_for(stopper, 5)
        assert pipeline._recover_task is not None and pipeline._recover_task.done()
        assert closed == []
        # The test owner can retry orderly shutdown after recording the error.
        pipeline._recover_task = None
        await pipeline.stop()
        assert closed == ["outbox"]
    finally:
        release.set()
        await eng.stop()


async def test_engine_teardown_terminal_outcomes_and_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = importlib.import_module("memspine.api.engine.lifecycle")
    logs: list[dict[str, Any]] = []
    monkeypatch.setattr(module, "_log", SimpleNamespace(error=lambda _event, **kw: logs.append(kw)))

    eng = Engine.__new__(Engine)
    eng._teardown_task = None
    calls = 0

    async def retryable() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _EngineTeardownError("retryable cleanup", retryable=True)

    monkeypatch.setattr(eng, "_teardown_inner", retryable)
    with pytest.raises(_EngineTeardownError, match="retryable cleanup"):
        await eng.stop()
    old = eng._teardown_task
    assert old is not None and old.done() and calls == 1
    await eng.stop()
    assert eng._teardown_task is not old and calls == 2
    await eng.stop()
    assert calls == 2 and logs == []

    cancelled_inner = Engine.__new__(Engine)
    cancelled_inner._teardown_task = None

    async def inner_cancel() -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(cancelled_inner, "_teardown_inner", inner_cancel)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(cancelled_inner.stop(), 0.1)
    assert cancelled_inner._teardown_task is not None and cancelled_inner._teardown_task.done()
    assert logs == []

    failing = Engine.__new__(Engine)
    failing._teardown_task = None

    async def plain_failure() -> None:
        raise ValueError("private cleanup detail")

    monkeypatch.setattr(failing, "_teardown_inner", plain_failure)
    with pytest.raises(ValueError, match="private cleanup detail"):
        await failing.stop()
    assert logs == []

    successful = Engine.__new__(Engine)
    successful._teardown_task = None
    success_entered, success_release = asyncio.Event(), asyncio.Event()

    async def delayed_success() -> None:
        success_entered.set()
        await success_release.wait()

    monkeypatch.setattr(successful, "_teardown_inner", delayed_success)
    success_caller = asyncio.create_task(successful.stop())
    try:
        await asyncio.wait_for(success_entered.wait(), 1)
        success_caller.cancel()
        await asyncio.sleep(0)
        success_caller.cancel()
        await asyncio.sleep(0)
        assert not success_caller.done() and logs == []
        success_release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(success_caller, 1)
        assert logs == []
    finally:
        success_release.set()
        await asyncio.gather(success_caller, return_exceptions=True)

    held = Engine.__new__(Engine)
    held._teardown_task = None
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed_failure() -> None:
        entered.set()
        await release.wait()
        raise ValueError("private cleanup detail")

    monkeypatch.setattr(held, "_teardown_inner", delayed_failure)
    caller = asyncio.create_task(held.stop())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        caller.cancel()
        await asyncio.sleep(0)
        caller.cancel()
        await asyncio.sleep(0)
        assert not caller.done() and logs == []
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, 1)
        assert logs == [{"failures": ["ValueError"]}]
    finally:
        release.set()
        await asyncio.gather(caller, return_exceptions=True)


async def test_detached_window_worker_waits_for_inplace_drain_then_writes(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": "background-admission-test"},
        storage={
            "records": {"provider": "sqlite", "settings": {"path": str(tmp_path / "drain.db")}}
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={
            "episodic": {"enabled": True},
            "semantic": {"enabled": True},
            "associative": {"enabled": True},
        },
        write={"online_extractor": True, "window_extract": "facts", "window_async": True},
    )
    await eng.start()
    worker: asyncio.Task[Any] | None = None
    entered = asyncio.Event()
    try:
        assert eng._windows is not None and eng._maintenance_gate is not None

        async def drain(namespace: str, store: Any, *, final: bool = False) -> dict[str, int]:
            entered.set()
            await eng.write("Accepted after in-place drain", namespace=namespace)
            return {"steps": 1, "items": 1, "holes": 0}

        monkeypatch.setattr(eng._windows, "_drain", drain)
        with pytest.raises(RuntimeError, match="abort controlled drain"):
            async with eng._maintenance_gate.inplace():
                store = eng._windows._store("a")
                eng._windows._ensure_worker("a", store)
                worker = store.worker
                assert worker is not None
                await asyncio.wait_for(entered.wait(), 5)
                await asyncio.sleep(0.05)
                assert not worker.done()
                cancelled = asyncio.create_task(
                    eng.write("Cancelled while admission drains", namespace="a"),
                    context=background_admission_context(),
                )
                await asyncio.sleep(0.05)
                assert not cancelled.done()
                cancelled.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await cancelled
                assert await eng._maintenance_gate.port.live_holders(eng._provider_owner_id) == 1
                raise RuntimeError("abort controlled drain")
        await asyncio.wait_for(worker, 5)
        assert len(await eng.list_records(namespace="a")) == 1
        assert await eng._maintenance_gate.port.live_holders(eng._provider_owner_id) == 0
    finally:
        if worker is not None and not worker.done():
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        await eng.stop()


@pytest.mark.parametrize("pending_phase", ["recovery", "staging"])
async def test_pinned_read_pending_work_returns_partial_and_reopens(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, pending_phase: str
) -> None:
    eng = Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": "background-read-cycle"},
        storage={
            "records": {"provider": "sqlite", "settings": {"path": str(tmp_path / "read.db")}}
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={
            "episodic": {"enabled": True},
            "semantic": {"enabled": True},
            "associative": {"enabled": True},
        },
        write={"online_extractor": True, "window_extract": "facts", "window_async": True},
        workers={"outbox": True},
        read={"wait_for_pending_s": 0.05},
    )
    await eng.start()
    reader: asyncio.Task[Any] | None = None
    coordinator: asyncio.Task[Any] | None = None
    recovery: asyncio.Task[Any] | None = None
    staged: asyncio.Task[Any] | None = None
    read_held, start_read = asyncio.Event(), asyncio.Event()
    try:
        await eng.write("Original readable source", namespace="a")
        assert eng._maintenance_gate is not None and eng._windows is not None

        async def pinned_read() -> None:
            async with eng._operation_hold("read"):
                read_held.set()
                await start_read.wait()
                pending = await ingest_windows.wait_for_pending(eng, "a", 0.05)
                assert pending.status == "partial" and "window" in pending.missing
                await eng.search("Original", namespace="a")

        async def drain_then_abort() -> None:
            with pytest.raises(RuntimeError, match="abort controlled read drain"):
                async with eng._maintenance_gate.inplace():
                    raise RuntimeError("abort controlled read drain")

        reader = asyncio.create_task(pinned_read())
        await asyncio.wait_for(read_held.wait(), 5)
        coordinator = asyncio.create_task(drain_then_abort())
        for _ in range(100):
            state = await eng._maintenance_gate.port.snapshot(eng._provider_owner_id)
            if state is not None and state["state"] == "exclusive":
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("in-place drain did not begin")
        if pending_phase == "recovery":
            recovery = asyncio.create_task(
                eng.write("Recovered after pinned read", namespace="a"),
                context=background_admission_context(),
            )
            eng._windows._recover_task = recovery
        else:
            original = eng._windows._persist_staged
            stage_entered = asyncio.Event()

            async def stage_after_drain(*, namespace: str | None = None, **kwargs: Any) -> None:
                stage_entered.set()
                async with eng._maintenance_gate.hold("mutation"):
                    await original(namespace=namespace, **kwargs)

            monkeypatch.setattr(eng._windows, "_persist_staged", stage_after_drain)
        start_read.set()
        if pending_phase == "staging":
            await asyncio.wait_for(stage_entered.wait(), 5)
            staged = eng._windows._readiness_stages["a"]
            assert not staged.done()
        await asyncio.wait_for(reader, 5)
        await asyncio.wait_for(coordinator, 5)
        if pending_phase == "recovery":
            assert recovery is not None
            await asyncio.wait_for(recovery, 5)
        else:
            assert staged is not None
            await asyncio.wait_for(staged, 5)
            monkeypatch.setattr(eng._windows, "_persist_staged", original)
            await eng.write("Recovered after pinned read", namespace="a")
        assert len(await eng.list_records(namespace="a")) >= 2
        assert await eng._maintenance_gate.port.live_holders(eng._provider_owner_id) == 0
    finally:
        start_read.set()
        for task in (reader, coordinator, recovery):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in (reader, coordinator, recovery) if task is not None),
            return_exceptions=True,
        )
        await eng.stop()
