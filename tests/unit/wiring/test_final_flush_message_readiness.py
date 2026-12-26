"""Invented public-path regression for final-window derivation discovery."""

from __future__ import annotations

import asyncio
import inspect
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from memspine import Engine
from memspine.ingest import gateway as intake_gateway


def _source_is_this_worktree() -> None:
    assert (
        Path(inspect.getfile(Engine))
        .resolve()
        .is_relative_to(Path(__file__).resolve().parents[3] / "src")
    )
    source = Path(__file__).resolve().parents[3] / "src"
    for name, module in sys.modules.items():
        if name == "memspine" or name.startswith("memspine."):
            path = getattr(module, "__file__", None)
            if path is not None:
                assert Path(path).resolve().is_relative_to(source)


def _engine(db: Path) -> Engine:
    return Engine(
        template="base",
        dotenv_path=None,
        storage={"records": {"provider": "sqlite", "settings": {"path": str(db)}}},
        model={
            "embedding": {"provider": "hash", "settings": {}},
            "llm": {},
            "rerank": {"chain": []},
            "extraction": {"semantic": None, "prepass": None, "topic": None, "sensitivity": None},
        },
        write={"window_extract": "facts", "window_async": False, "window_max_turns": 64},
        workers={"outbox": True, "transport": "inline"},
    )


async def test_one_final_flush_closes_discovered_trailing_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _source_is_this_worktree()
    db = tmp_path / "memory.db"
    eng = _engine(db)
    await eng.start()
    try:
        assert eng._windows is not None
        original_observe = eng._windows.observe
        calls = 0

        async def delayed_observe(record: Any, session: str | None) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("invented first observation deferred to durable discovery")
            await original_observe(record, session)

        monkeypatch.setattr(eng._windows, "observe", delayed_observe)
        messages: list[dict[str, Any]] = [
            {
                "message_id": "invented-1",
                "role": "user",
                "content": "Mira keeps two blue notebooks.",
            }
        ]
        await eng.ingest_messages(messages, namespace="invented", session_id="session-1")
        assert not eng._windows._store("invented").segmenter.open_turns
        await eng.flush_windows("invented", final=True)
        waited = await eng.wait_for_derivation(
            ["invented-1"],
            "invented",
            capabilities=("raw_search", "facts", "graph", "summaries"),
            timeout_s=10,
        )
        status = await eng.ingestion_status(["invented-1"], "invented")
        assert "invented-1" in waited and "invented-1" in status
        assert calls >= 2
        assert not waited["invented-1"].timed_out
        assert status["invented-1"].layers["L1"] == "done"
        assert not eng._windows._store("invented").segmenter.open_turns
        processed = eng._windows.stats()["windows_processed"]
        await eng.flush_windows("invented", final=True)
        assert eng._windows.stats()["windows_processed"] == processed
    finally:
        await eng.stop()

    reopened = _engine(db)
    await reopened.start()
    try:
        assert reopened._windows is not None
        await reopened.flush_windows("invented", final=True)
        status = await reopened.ingestion_status(["invented-1"], "invented")
        assert status["invented-1"].layers["L1"] == "done"
        assert not reopened._windows._store("invented").segmenter.open_turns
    finally:
        await reopened.stop()


async def test_scoped_final_flush_keeps_other_namespace_open(tmp_path: Path) -> None:
    _source_is_this_worktree()
    eng = _engine(tmp_path / "two.db")
    await eng.start()
    try:
        assert eng._windows is not None
        for ns in ("a", "b"):
            await eng.ingest_messages(
                [{"message_id": f"{ns}-1", "role": "user", "content": f"{ns} keeps a notebook."}],
                namespace=ns,
                session_id=f"session-{ns}",
            )
        assert eng._windows._store("b").segmenter.open_turns
        await eng.flush_windows("a", final=True)
        assert eng._windows._store("b").segmenter.open_turns
        b = await eng.wait_for_derivation(["b-1"], "b", capabilities=("facts",), timeout_s=0.01)
        assert b["b-1"].timed_out
        await eng.flush_windows(final=True)
        b = await eng.wait_for_derivation(["b-1"], "b", capabilities=("facts",), timeout_s=10)
        assert not b["b-1"].timed_out
        assert not eng._windows._store("b").segmenter.open_turns
    finally:
        await eng.stop()


async def test_wait_refuses_missing_source_membership_before_namespace_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _source_is_this_worktree()
    eng = _engine(tmp_path / "wait.db")
    await eng.start()
    try:
        assert eng._windows is not None
        original_observe = eng._windows.observe
        calls = 0

        async def deferred_once(record: Any, session: str | None) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("invented observer deferred")
            await original_observe(record, session)

        monkeypatch.setattr(eng._windows, "observe", deferred_once)
        await eng.ingest_messages(
            [{"message_id": "wait-1", "role": "user", "content": "Mira has a blue notebook."}],
            namespace="wait-ns",
            session_id="wait-session",
        )
        assert not eng._windows._store("wait-ns").segmenter.open_turns
        result = await eng.wait_for_derivation(
            ["wait-1"], "wait-ns", capabilities=("facts",), timeout_s=0.2
        )
        assert calls == 1
        assert not eng._windows._store("wait-ns").segmenter.open_turns
        assert result["wait-1"].timed_out
    finally:
        await eng.stop()


async def test_all_namespace_final_flush_includes_newly_discovered_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _source_is_this_worktree()
    eng = _engine(tmp_path / "all.db")
    await eng.start()
    try:
        assert eng._windows is not None
        original = eng._windows.observe
        first = True

        async def deferred_once(record: Any, session: str | None) -> None:
            nonlocal first
            if first:
                first = False
                raise RuntimeError("invented transient observer failure")
            await original(record, session)

        monkeypatch.setattr(eng._windows, "observe", deferred_once)
        await eng.ingest_messages(
            [{"message_id": "new-1", "role": "user", "content": "Nora stores a red map."}],
            namespace="new-ns",
            session_id="new-session",
        )
        assert "new-ns" not in eng._windows._stores
        await eng.flush_windows(final=True)
        result = await eng.wait_for_derivation(
            ["new-1"], "new-ns", capabilities=("facts",), timeout_s=10
        )
        assert not result["new-1"].timed_out
        assert not eng._windows._store("new-ns").segmenter.open_turns
    finally:
        await eng.stop()


@pytest.mark.parametrize("timeout_s", [0.0, 2.0])
async def test_failed_discovery_never_claims_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timeout_s: float
) -> None:
    _source_is_this_worktree()
    eng = _engine(tmp_path / "blocked.db")
    await eng.start()
    try:
        assert eng._windows is not None

        async def unavailable_observer(record: Any, session: str | None) -> None:
            raise RuntimeError("invented durable discovery blocked")

        monkeypatch.setattr(eng._windows, "observe", unavailable_observer)
        await eng.ingest_messages(
            [{"message_id": "blocked-1", "role": "user", "content": "Nora has a red map."}],
            namespace="blocked-ns",
            session_id="blocked-session",
        )
        flush = await eng.flush_windows("blocked-ns", final=True, timeout_s=timeout_s)
        assert flush.get("frontier_pending") == "discovery"
        outcome = await eng._windows.readiness("blocked-ns", ("window.discovery", "window"), 0.01)
        assert outcome.holes["window.discovery"]
        result = await eng.wait_for_derivation(
            ["blocked-1"], "blocked-ns", capabilities=("facts",), timeout_s=0.01
        )
        status = await eng.ingestion_status(["blocked-1"], "blocked-ns")
        assert result["blocked-1"].timed_out
        assert status["blocked-1"].layers["L1"] != "done"
    finally:
        await eng.stop()


@pytest.mark.parametrize("timeout_s", [0.0, 3.0])
async def test_final_flush_two_cuts_leave_later_discovery_and_window_suffixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timeout_s: float
) -> None:
    _source_is_this_worktree()
    eng = _engine(tmp_path / "two-cuts.db")
    await eng.start()
    try:
        assert eng._windows is not None and eng._windows._outbox is not None
        windows = eng._windows
        outbox = cast(Any, windows._outbox)
        original_observe = windows.observe
        deferred = True

        async def defer_first(record: Any, session: str | None) -> None:
            nonlocal deferred
            if deferred:
                deferred = False
                raise RuntimeError("invented initial durable observation")
            await original_observe(record, session)

        monkeypatch.setattr(windows, "observe", defer_first)
        await eng.ingest_messages(
            [{"message_id": "cut-1", "role": "user", "content": "A blue notebook."}],
            namespace="cut-ns",
            session_id="cut-session",
        )
        scope = windows._scope("cut-ns")
        assert outbox.store.last_offset(scope, "window.discovery") == 0
        original_drain = outbox.drain_through
        cuts: dict[str, int] = {}

        async def inject_after_cut(scope_arg: Any, stage: str, through: int, **options: Any) -> Any:
            cuts[stage] = through
            if stage == "window.discovery":
                queued = outbox.pending_items(scope_arg, stage)
                assert queued and queued[0][0] == 0
                await outbox.enqueue(scope_arg, stage, dict(queued[0][1]))
            elif stage == "window":
                await outbox.enqueue(scope_arg, stage, {"kind": "empty", "record_ids": []})
            return await original_drain(scope_arg, stage, through, **options)

        monkeypatch.setattr(outbox, "drain_through", inject_after_cut)
        result = await eng.flush_windows("cut-ns", final=True, timeout_s=timeout_s)
        assert "frontier_pending" not in result
        assert cuts["window.discovery"] == 0
        assert outbox.book.progress(scope, "window.discovery").watermark == 0
        assert outbox.store.last_offset(scope, "window.discovery") == 1
        assert cuts["window"] >= 0  # discovery's trailing window joined the second cut
        assert outbox.book.progress(scope, "window").watermark == cuts["window"]
        assert outbox.store.last_offset(scope, "window") == cuts["window"] + 1
        assert outbox.pending_items(scope, "window.discovery")[-1][0] == 1
        assert outbox.pending_items(scope, "window")[-1][0] == cuts["window"] + 1
    finally:
        await eng.stop()


_EXCLUSION_NAMESPACE = "exclusion-readiness"
_ORDINARY = {"message_id": "ordinary", "role": "user", "content": "Mira lives in Leeds."}
_FLAGGED = {
    "message_id": "flagged",
    "role": "user",
    "content": "I will take the bus from now on.",
}
_REQUESTED = ("raw_search", "facts", "graph", "summaries")


@pytest.mark.parametrize("mixed", [False, True], ids=["flagged-only", "mixed"])
async def test_firewall_exclusion_settles_public_receipt_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mixed: bool
) -> None:
    _source_is_this_worktree()
    db = tmp_path / "exclude.db"
    ns = _EXCLUSION_NAMESPACE
    messages = [_ORDINARY, _FLAGGED] if mixed else [_FLAGGED]
    ids = [message["message_id"] for message in messages]
    eng = _engine(db)
    await eng.start()
    try:
        assert eng._windows is not None
        windows = eng._windows
        original_prepare = windows._prepare_records
        prepared: list[str] = []

        async def capture_input(namespace: str, job: Any, records: list[Any], **kwargs: Any) -> Any:
            prepared.extend(record.content for record in records)
            return await original_prepare(namespace, job, records, **kwargs)

        monkeypatch.setattr(windows, "_prepare_records", capture_input)
        records = await eng.ingest_messages(messages, namespace=ns, session_id="source-session")
        assert len(records) == len(ids)
        assert [record.source.message["message_id"] for record in records] == ids
        assert [record.instruction_flag for record in records] == (
            [False, True] if mixed else [True]
        )
        assert all(not record.quarantined for record in records)
        if mixed:
            waiting = await eng.wait_for_derivation(ids, ns, capabilities=_REQUESTED, timeout_s=1)
            assert set(waiting) == set(ids)
            assert all(row.readiness.raw_search == "ready" for row in waiting.values())
            assert all(row.readiness.facts == "pending" for row in waiting.values())

        flush = await eng.flush_windows(ns, final=True)
        assert "frontier_pending" not in flush
        if mixed:
            assert prepared and set(prepared) == {_ORDINARY["content"]}
        else:
            assert prepared == []
            assert flush["windows_processed"] == 0
        assert not any(eng.model_calls().values())
    finally:
        await eng.stop()

    # First successful public wait should find durable evidence after restart.
    reopened = _engine(db)
    await reopened.start()
    try:
        waited = await reopened.wait_for_derivation(ids, ns, capabilities=_REQUESTED, timeout_s=1)
        statuses = await reopened.ingestion_status(ids, ns)
        assert list(waited) == list(statuses) == ids
        assert len({row.intent_id for row in statuses.values()}) == 1
        for mid in ids:
            assert not waited[mid].timed_out
            assert waited[mid].readiness.raw_search == "ready"
            assert waited[mid].readiness.facts == "ready"
            assert statuses[mid].layers["L1"] == "done"
            assert statuses[mid].failure_class is None

        replay = await reopened.ingest_messages(messages, namespace=ns, session_id="source-session")
        assert [record.record_id for record in replay] == [record.record_id for record in records]

        await reopened.forget(records[-1].record_id, namespace=ns, hard=True)
        with pytest.raises(KeyError, match=_FLAGGED["message_id"]):
            await reopened.ingestion_status([_FLAGGED["message_id"]], ns)
        with pytest.raises(KeyError, match=_FLAGGED["message_id"]):
            await reopened.wait_for_derivation([_FLAGGED["message_id"]], ns)
    finally:
        await reopened.stop()


@pytest.mark.parametrize("change", ["version", "content", "flag", "policy"])
async def test_flagged_source_change_during_wait_does_not_settle_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    _source_is_this_worktree()
    ns = _EXCLUSION_NAMESPACE
    eng = _engine(tmp_path / "changed.db")
    await eng.start()
    try:
        (accepted,) = await eng.ingest_messages([_FLAGGED], namespace=ns, session_id="changed")
        assert accepted.instruction_flag
        await eng.flush_windows(ns, final=True)
        assert eng._windows is not None
        windows = eng._windows
        original_readiness = windows.readiness
        original_get = windows._get
        original_policy = intake_gateway._policy_revision
        crossed = False

        async def drain_then_change(*args: Any, **kwargs: Any) -> Any:
            nonlocal crossed
            outcome = await original_readiness(*args, **kwargs)
            crossed = True
            return outcome

        async def current_record(record_id: str) -> Any:
            found = await original_get(record_id)
            if (
                found is None
                or record_id != accepted.record_id
                or not crossed
                or change == "policy"
            ):
                return found
            updates = {
                "version": {"version": accepted.version + 1},
                "content": {"content": "I will take the train from now on."},
                "flag": {"instruction_flag": False},
            }
            return found.model_copy(update=updates[change])

        def current_policy(engine: Engine) -> str:
            return "invented-next-policy" if crossed else original_policy(engine)

        with monkeypatch.context() as faults:
            faults.setattr(windows, "readiness", drain_then_change)
            faults.setattr(windows, "_get", current_record)
            if change == "policy":
                faults.setattr(intake_gateway.status, "_policy_revision", current_policy)
            (result,) = (
                await eng.wait_for_derivation(
                    [_FLAGGED["message_id"]], ns, capabilities=_REQUESTED, timeout_s=1
                )
            ).values()
            assert crossed
            assert result.readiness.raw_search == "ready"
            assert result.readiness.facts == "pending" and result.timed_out
        (settled,) = (
            await eng.wait_for_derivation(
                [_FLAGGED["message_id"]], ns, capabilities=_REQUESTED, timeout_s=1
            )
        ).values()
        assert settled.readiness.facts == "ready" and not settled.timed_out
    finally:
        await eng.stop()


@pytest.mark.parametrize("fault", ["missing-membership", "failed-work"])
async def test_flagged_source_cannot_mask_missing_or_failed_eligible_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    _source_is_this_worktree()
    ns = _EXCLUSION_NAMESPACE
    eng = _engine(tmp_path / "failed.db")
    await eng.start()
    try:
        assert eng._windows is not None
        windows = eng._windows
        original_observe = windows.observe

        async def omit_ordinary(record: Any, session: str | None) -> None:
            if record.instruction_flag:
                await original_observe(record, session)

        async def fail_extraction(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("invented eligible window failure")

        if fault == "missing-membership":
            monkeypatch.setattr(windows, "observe", omit_ordinary)
        else:
            monkeypatch.setattr(windows, "_prepare_records", fail_extraction)
        records = await eng.ingest_messages(
            [_ORDINARY, _FLAGGED], namespace=ns, session_id="failed"
        )
        assert [record.instruction_flag for record in records] == [False, True]
        await eng.flush_windows(ns, final=True)
        outbox = windows._outbox
        assert outbox is not None
        scope = windows._scope(ns)
        if fault == "missing-membership":
            assert outbox.book.progress(scope, "window.discovery").watermark == 0
            assert outbox.source_snapshots(scope, "window", [records[0].record_id]) == []
        else:
            progress = outbox.book.progress(scope, "window")
            assert any(not hole.waived for hole in progress.holes)
        ids = [_ORDINARY["message_id"], _FLAGGED["message_id"]]
        waited = await eng.wait_for_derivation(ids, ns, capabilities=_REQUESTED, timeout_s=1)
        assert list(waited) == ids
        for row in waited.values():
            assert row.readiness.raw_search == "ready"
            assert row.readiness.facts == "pending" and row.timed_out
    finally:
        await eng.stop()


async def test_unlimited_flush_waits_for_startup_recovery(tmp_path: Path) -> None:
    eng = _engine(tmp_path / "recovering.db")
    await eng.start()
    try:
        windows: Any = eng._windows
        await eng.ingest_messages(
            [{"message_id": "late-1", "role": "user", "content": "Nora has a red map."}],
            namespace="late-ns",
            session_id="late-session",
        )
        windows._recover_task = asyncio.create_task(asyncio.sleep(0.2))
        flush = await eng.flush_windows("late-ns", final=True)
        assert windows._recover_task.done()
        assert "frontier_pending" not in flush
        assert not windows._store("late-ns").segmenter.open_turns
    finally:
        await eng.stop()
