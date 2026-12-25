"""Invented public Engine receipt completion under a held final-flush drain lock."""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

ROOT = Path(__file__).resolve().parents[3]
SOURCE = ROOT / "src"
SPEC = importlib.util.find_spec("memspine")
assert SPEC is not None and SPEC.origin is not None
assert Path(SPEC.origin).resolve().is_relative_to(SOURCE)

from memspine import Engine
from memspine.derive.information.extract.online_extractor import OnlineExtractor
from memspine.ingest import windows as ingest_windows
from memspine.ingest.gateway import gateway_of
from memspine.workers.windows import DISCOVERY_STAGE, WINDOW_STAGE

EVIDENCE = ROOT / "tests/verification-results/locomo-final-flush-contention-author-20261117-01"


def _assert_origin() -> None:
    assert Path(inspect.getfile(Engine)).resolve().is_relative_to(SOURCE)
    for name, module in sys.modules.items():
        if name == "memspine" or name.startswith("memspine."):
            path = getattr(module, "__file__", None)
            if path is not None:
                assert Path(path).resolve().is_relative_to(SOURCE)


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


async def test_short_budget_flush_reports_pending_under_owned_drain_contention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_origin()
    eng = _engine(tmp_path / "invented.db")
    await eng.start()
    try:
        windows = eng._windows
        assert windows is not None and windows._outbox is not None
        windows = cast(Any, windows)  # runtime protocol exposes receipt coverage dynamically
        outbox = windows._outbox
        control_id, target_id = "invented-control", "invented-target"
        await eng.ingest_messages(
            [{"message_id": control_id, "role": "user", "content": "A neutral note."}],
            namespace="control",
            session_id="control-session",
        )
        control_receipt = gateway_of(eng).last_receipt
        assert control_receipt is not None
        await eng.flush_windows("control", final=True)
        control_manifest = await gateway_of(eng).required_derivation(control_receipt.intent_id)
        assert control_manifest is not None
        ledger = cast(Any, await gateway_of(eng)._ledger())
        control_offset = await ledger.discovery_offset(control_receipt.intent_id, DISCOVERY_STAGE)
        assert type(control_offset) is int
        control_coverage = await windows.receipt_coverage(
            "control",
            control_receipt.record_ids,
            control_offset,
            ["facts"],
            control_manifest.policy_revision,
        )
        assert control_coverage is not None
        assert any(
            effect["layer"] == "facts" and effect["state"] == "complete" and effect["count"] == 0
            for effect in outbox.effect_status(windows._scope("control"))
        )

        original_observe = windows.observe
        deferred = True

        async def defer_once(record: Any, session: str | None) -> None:
            nonlocal deferred
            if deferred:
                deferred = False
                raise RuntimeError("invented initial observation defers to durable discovery")
            await original_observe(record, session)

        monkeypatch.setattr(windows, "observe", defer_once)
        await eng.ingest_messages(
            [{"message_id": target_id, "role": "user", "content": "Mira has a blue notebook."}],
            namespace="target",
            session_id="target-session",
        )
        receipt = gateway_of(eng).last_receipt
        assert receipt is not None and len(receipt.record_ids) == 1
        manifest = await gateway_of(eng).required_derivation(receipt.intent_id)
        assert manifest is not None
        offset = await ledger.discovery_offset(receipt.intent_id, DISCOVERY_STAGE)
        assert type(offset) is int and offset >= 0
        scope = windows._scope("target")
        assert outbox.store.last_offset(scope, DISCOVERY_STAGE) >= offset

        entered, release = asyncio.Event(), asyncio.Event()

        async def own_drain_lock() -> None:
            async with outbox._drain_lock:
                entered.set()
                await release.wait()

        actor = asyncio.create_task(own_drain_lock())
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            # without a budget a flush waits for the running drain instead
            flush = await eng.flush_windows("target", final=True, timeout_s=0.2)
        finally:
            release.set()
            await actor

        waited = await eng.wait_for_derivation(
            [target_id], "target", capabilities=("facts",), timeout_s=0.2
        )
        coverage = await windows.receipt_coverage(
            "target", receipt.record_ids, offset, ["facts"], manifest.policy_revision
        )
        membership_count = len(outbox.source_snapshots(scope, WINDOW_STAGE, receipt.record_ids))
        discovery_pending_offsets = [
            item_offset
            for item_offset, payload in outbox.pending_items(scope, DISCOVERY_STAGE)
            if isinstance(payload.get("manifest"), dict)
            and set(receipt.record_ids).intersection(
                payload["manifest"].get("source_record_ids", ())
            )
        ]
        result = {
            "flush": flush,
            "accepted_record_count": len(receipt.record_ids),
            "target_discovery_offset": offset,
            "discovery_watermark": outbox.book.progress(scope, DISCOVERY_STAGE).watermark,
            "window_watermark": outbox.book.progress(scope, WINDOW_STAGE).watermark,
            "window_last_offset": outbox.store.last_offset(scope, WINDOW_STAGE),
            "trailing_open_turns": len(windows._store("target").segmenter.open_turns),
            "window_source_membership_count": membership_count,
            "discovery_pending_offsets_for_receipt": discovery_pending_offsets,
            "first_failing_coverage_predicate": (
                "window_source_membership_missing"
                if membership_count != len(receipt.record_ids)
                else "later_receipt_coverage_predicate"
            ),
            "exact_receipt_coverage": coverage is not None,
            "public_wait_timed_out": waited[target_id].timed_out,
            "unrelated_zero_fact_coverage": control_coverage is not None,
        }
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        (EVIDENCE / "short-budget-control.json").write_text(
            json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf8"
        )
        assert flush.get("frontier_pending") == "discovery"
        assert coverage is None and waited[target_id].timed_out
        assert result["first_failing_coverage_predicate"] == "window_source_membership_missing"
    finally:
        await eng.stop()


async def test_budgeted_one_flush_completes_owned_discovery_then_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_origin()
    eng = _engine(tmp_path / "budgeted.db")
    await eng.start()
    try:
        windows = cast(Any, eng._windows)
        assert windows is not None and windows._outbox is not None
        outbox = windows._outbox
        await eng.ingest_messages(
            [{"message_id": "other-1", "role": "user", "content": "Nora keeps a red map."}],
            namespace="other",
            session_id="other-session",
        )
        assert windows._store("other").segmenter.open_turns

        original_observe = windows.observe
        deferred = True

        async def defer_once(record: Any, session: str | None) -> None:
            nonlocal deferred
            if deferred:
                deferred = False
                raise RuntimeError("invented first observation deferred")
            await original_observe(record, session)

        monkeypatch.setattr(windows, "observe", defer_once)
        await eng.ingest_messages(
            [{"message_id": "target-1", "role": "user", "content": "Mira has a blue notebook."}],
            namespace="target",
            session_id="target-session",
        )
        receipt = gateway_of(eng).last_receipt
        assert receipt is not None and len(receipt.record_ids) == 1
        manifest = await gateway_of(eng).required_derivation(receipt.intent_id)
        assert manifest is not None
        ledger = cast(Any, await gateway_of(eng)._ledger())
        offset = await ledger.discovery_offset(receipt.intent_id, DISCOVERY_STAGE)
        assert type(offset) is int and offset >= 0
        scope = windows._scope("target")

        entered, release, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def own_drain_lock() -> None:
            async with outbox._drain_lock:
                entered.set()
                await release.wait()

        actor = asyncio.create_task(own_drain_lock())
        original_wait = outbox.wait_targets

        async def observe_wait(scope_arg: Any, targets: Any, budget_s: float) -> Any:
            if DISCOVERY_STAGE in targets:
                waiting.set()
            return await original_wait(scope_arg, targets, budget_s)

        monkeypatch.setattr(outbox, "wait_targets", observe_wait)

        async def release_independently() -> None:
            await waiting.wait()
            release.set()

        releaser = asyncio.create_task(release_independently())
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            flush = await eng.flush_windows("target", final=True, timeout_s=3.0)
        finally:
            release.set()
            await actor
            releaser.cancel()
            await asyncio.gather(releaser, return_exceptions=True)

        assert "frontier_pending" not in flush
        assert outbox.book.progress(scope, DISCOVERY_STAGE).watermark >= offset
        waited = await eng.wait_for_derivation(
            ["target-1"], "target", capabilities=("facts",), timeout_s=0.2
        )
        coverage = await windows.receipt_coverage(
            "target", receipt.record_ids, offset, ["facts"], manifest.policy_revision
        )
        assert coverage is not None and not waited["target-1"].timed_out
        assert not windows._store("target").segmenter.open_turns
        assert windows._store("other").segmenter.open_turns
    finally:
        await eng.stop()


async def test_budget_expiry_reports_pending_and_retains_borrowed_actor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_origin()
    eng = _engine(tmp_path / "expiry.db")
    await eng.start()
    try:
        windows = cast(Any, eng._windows)
        assert windows is not None and windows._outbox is not None
        outbox = windows._outbox
        original_observe = windows.observe
        deferred = True

        async def defer_once(record: Any, session: str | None) -> None:
            nonlocal deferred
            if deferred:
                deferred = False
                raise RuntimeError("invented discovery remains durable")
            await original_observe(record, session)

        monkeypatch.setattr(windows, "observe", defer_once)
        await eng.ingest_messages(
            [{"message_id": "expiry-1", "role": "user", "content": "Mira keeps a blue notebook."}],
            namespace="expiry",
            session_id="expiry-session",
        )
        entered, release = asyncio.Event(), asyncio.Event()

        async def own_drain_lock() -> None:
            async with outbox._drain_lock:
                entered.set()
                await release.wait()

        actor = asyncio.create_task(own_drain_lock())
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            started = asyncio.get_running_loop().time()
            flush = await eng.flush_windows("expiry", final=True, timeout_s=0.2)
            elapsed = asyncio.get_running_loop().time() - started
            assert flush.get("frontier_pending") == "discovery"
            assert elapsed < 1.0 and not actor.done()
        finally:
            release.set()
            await actor
        waited = await eng.wait_for_derivation(
            ["expiry-1"], "expiry", capabilities=("facts",), timeout_s=0.05
        )
        assert waited["expiry-1"].timed_out
    finally:
        await eng.stop()


async def test_cancelled_budgeted_flush_does_not_cancel_borrowed_actor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_origin()
    eng = _engine(tmp_path / "cancel.db")
    await eng.start()
    try:
        windows = cast(Any, eng._windows)
        assert windows is not None and windows._outbox is not None
        outbox = windows._outbox
        original_observe = windows.observe
        deferred = True

        async def defer_once(record: Any, session: str | None) -> None:
            nonlocal deferred
            if deferred:
                deferred = False
                raise RuntimeError("invented discovery remains durable")
            await original_observe(record, session)

        monkeypatch.setattr(windows, "observe", defer_once)
        await eng.ingest_messages(
            [{"message_id": "cancel-1", "role": "user", "content": "Mira keeps a blue notebook."}],
            namespace="cancel",
            session_id="cancel-session",
        )
        entered, release, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def own_drain_lock() -> None:
            async with outbox._drain_lock:
                entered.set()
                await release.wait()

        actor = asyncio.create_task(own_drain_lock())
        original_wait = outbox.wait_targets

        async def observe_wait(scope_arg: Any, targets: Any, budget_s: float) -> Any:
            if DISCOVERY_STAGE in targets:
                waiting.set()
            return await original_wait(scope_arg, targets, budget_s)

        monkeypatch.setattr(outbox, "wait_targets", observe_wait)
        flush_task: asyncio.Task[Any] | None = None
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            flush_task = asyncio.create_task(eng.flush_windows("cancel", final=True, timeout_s=3.0))
            await asyncio.wait_for(waiting.wait(), timeout=2)
            flush_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await flush_task
            assert not actor.done() and outbox._drain_lock.locked()
        finally:
            release.set()
            await actor
            if flush_task is not None and not flush_task.done():
                flush_task.cancel()
                await asyncio.gather(flush_task, return_exceptions=True)
    finally:
        await eng.stop()


async def test_recovery_observation_is_bounded_without_cancelling_existing_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_origin()
    eng = _engine(tmp_path / "recovery.db")
    await eng.start()
    try:
        windows = cast(Any, eng._windows)
        assert windows is not None and windows._outbox is not None
        outbox = windows._outbox
        original_observe = windows.observe
        deferred = True

        async def defer_once(record: Any, session: str | None) -> None:
            nonlocal deferred
            if deferred:
                deferred = False
                raise RuntimeError("invented recovery discovery")
            await original_observe(record, session)

        monkeypatch.setattr(windows, "observe", defer_once)
        await eng.ingest_messages(
            [{"message_id": "recovery-1", "role": "user", "content": "Mira keeps a notebook."}],
            namespace="recovery",
            session_id="recovery-session",
        )
        entered, release = asyncio.Event(), asyncio.Event()

        async def existing_recovery() -> Any:
            entered.set()
            await release.wait()
            return await outbox.start()

        worker = asyncio.create_task(existing_recovery())
        windows._recover_task = worker
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            flush = await eng.flush_windows("recovery", final=True, timeout_s=0.2)
            assert flush.get("frontier_pending") == "recovery"
            assert not worker.done() and not worker.cancelled()
        finally:
            release.set()
            await worker
        assert worker.done() and not worker.cancelled()
        waited = await eng.wait_for_derivation(
            ["recovery-1"], "recovery", capabilities=("facts",), timeout_s=0.05
        )
        assert waited["recovery-1"].timed_out  # no second final close was requested
    finally:
        await eng.stop()


async def test_all_namespace_budget_excludes_producer_arriving_during_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_origin()
    eng = _engine(tmp_path / "late-namespace.db")
    await eng.start()
    try:
        windows = cast(Any, eng._windows)
        assert windows is not None and windows._outbox is not None
        original_observe = windows.observe
        deferred = True

        async def defer_first(record: Any, session: str | None) -> None:
            nonlocal deferred
            if deferred:
                deferred = False
                raise RuntimeError("invented early source handed to durable discovery")
            await original_observe(record, session)

        monkeypatch.setattr(windows, "observe", defer_first)
        await eng.ingest_messages(
            [{"message_id": "early-1", "role": "user", "content": "An invented early note."}],
            namespace="early",
            session_id="early-session",
        )
        early_scope = windows._scope("early")
        early_d = windows._outbox.store.last_offset(early_scope, DISCOVERY_STAGE)
        assert early_d == 0 and "early" not in windows._stores
        original_recover = windows.recover_inline_resolver
        entered, release = asyncio.Event(), asyncio.Event()
        observed_scopes: list[str | None] = []

        async def held_recovery(namespace: str | None = None) -> int:
            observed_scopes.append(namespace)
            entered.set()
            await release.wait()
            return int(await original_recover(namespace))

        monkeypatch.setattr(windows, "recover_inline_resolver", held_recovery)
        flush_task = asyncio.create_task(eng.flush_windows(final=True, timeout_s=3.0))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            await eng.ingest_messages(
                [{"message_id": "late-1", "role": "user", "content": "An invented late note."}],
                namespace="late",
                session_id="late-session",
            )
            late_before = len(windows._store("late").segmenter.open_turns)
            assert late_before == 1
            late_scope = windows._scope("late")
            await windows._outbox.stage_items(
                late_scope,
                WINDOW_STAGE,
                [{"_staging_id": "invented-late-stage", "kind": "empty", "record_ids": []}],
            )
            assert len(windows._outbox.staged_items(late_scope, WINDOW_STAGE)) == 1
            release.set()
            flush = await flush_task
        finally:
            release.set()
            if not flush_task.done():
                await flush_task
        assert "frontier_pending" not in flush
        assert observed_scopes == ["early"]
        assert windows._outbox.book.progress(early_scope, DISCOVERY_STAGE).watermark == early_d
        assert not windows._store("early").segmenter.open_turns
        assert len(windows._store("late").segmenter.open_turns) == late_before
        assert windows._outbox.store.last_offset(windows._scope("late"), WINDOW_STAGE) == -1
        assert len(windows._outbox.staged_items(late_scope, WINDOW_STAGE)) == 1
        early_wait = await eng.wait_for_derivation(
            ["early-1"], "early", capabilities=("facts",), timeout_s=0.2
        )
        assert not early_wait["early-1"].timed_out
    finally:
        await eng.stop()


@pytest.mark.parametrize("arrival", ["turn", "staged_window"])
async def test_same_namespace_work_before_second_cut_is_included(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arrival: str
) -> None:
    """An admission between D and W may join the finite W prefix in selected N."""
    _assert_origin()
    eng = _engine(tmp_path / f"between-cuts-{arrival}.db")
    await eng.start()
    try:
        windows = cast(Any, eng._windows)
        assert windows is not None and windows._outbox is not None
        outbox = windows._outbox
        await eng.ingest_messages(
            [{"message_id": "first", "role": "user", "content": "First invented note."}],
            namespace="same",
            session_id="s1",
        )
        receipt = gateway_of(eng).last_receipt
        assert receipt is not None
        original_recover = windows.recover_inline_resolver
        entered, release = asyncio.Event(), asyncio.Event()

        async def held_recovery(namespace: str | None = None) -> int:
            entered.set()
            await release.wait()
            return int(await original_recover(namespace))

        monkeypatch.setattr(windows, "recover_inline_resolver", held_recovery)
        flush_task = asyncio.create_task(eng.flush_windows("same", final=True, timeout_s=3))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            scope = windows._scope("same")
            w_before = outbox.store.last_offset(scope, WINDOW_STAGE)
            if arrival == "turn":
                await eng.ingest_messages(
                    [{"message_id": "later", "role": "user", "content": "Later invented note."}],
                    namespace="same",
                    session_id="s2",
                )
                assert len(windows._store("same").segmenter.open_turns) == 2
            else:
                await outbox.stage_items(
                    scope,
                    WINDOW_STAGE,
                    [{"_staging_id": "between-cuts", "kind": "empty", "record_ids": []}],
                )
                assert len(outbox.staged_items(scope, WINDOW_STAGE)) == 1
            release.set()
            result = await flush_task
        finally:
            release.set()
            if not flush_task.done():
                await flush_task
        assert "frontier_pending" not in result
        assert outbox.store.last_offset(scope, WINDOW_STAGE) > w_before
        assert outbox.book.progress(scope, WINDOW_STAGE).watermark == outbox.store.last_offset(
            scope, WINDOW_STAGE
        )
        if arrival == "turn":
            assert not windows._store("same").segmenter.open_turns
        else:
            assert not outbox.staged_items(scope, WINDOW_STAGE)
        waited = await eng.wait_for_derivation(
            ["first"], "same", capabilities=("facts",), timeout_s=0.2
        )
        assert not waited["first"].timed_out
        assert receipt.record_ids
    finally:
        await eng.stop()


async def test_discovery_suffix_after_first_cut_is_left_for_later_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_origin()
    eng = _engine(tmp_path / "discovery-suffix.db")
    await eng.start()
    try:
        windows = cast(Any, eng._windows)
        assert windows is not None and windows._outbox is not None
        outbox = windows._outbox
        original_observe = windows.observe
        defer = True

        async def defer_first(record: Any, session: str | None) -> None:
            nonlocal defer
            if defer:
                defer = False
                raise RuntimeError("invented durable discovery")
            await original_observe(record, session)

        monkeypatch.setattr(windows, "observe", defer_first)
        await eng.ingest_messages(
            [{"message_id": "initial", "role": "user", "content": "Invented original note."}],
            namespace="same",
            session_id="s1",
        )
        scope = windows._scope("same")
        first = outbox.pending_items(scope, DISCOVERY_STAGE)
        assert len(first) == 1 and first[0][0] == 0
        seen: list[dict[str, int]] = []
        original_wait = outbox.wait_targets

        async def append_after_d_cut(scope_arg: Any, targets: Any, budget_s: float) -> Any:
            if DISCOVERY_STAGE in targets:
                seen.append(dict(targets))
                await outbox.enqueue(scope, DISCOVERY_STAGE, first[0][1])
            return await original_wait(scope_arg, targets, budget_s)

        monkeypatch.setattr(outbox, "wait_targets", append_after_d_cut)
        result = await eng.flush_windows("same", final=True, timeout_s=3)
        assert "frontier_pending" not in result
        assert seen == [{DISCOVERY_STAGE: 0}]
        assert outbox.store.last_offset(scope, DISCOVERY_STAGE) == 1
        assert outbox.book.progress(scope, DISCOVERY_STAGE).watermark == 0
        assert [offset for offset, _ in outbox.pending_items(scope, DISCOVERY_STAGE)] == [1]
        waited = await eng.wait_for_derivation(
            ["initial"], "same", capabilities=("facts",), timeout_s=0.2
        )
        # The replay suffix names the same source, so exact-source readiness
        # remains pending until that separate discovery obligation settles.
        assert waited["initial"].timed_out
    finally:
        await eng.stop()


async def test_window_suffix_after_second_cut_is_not_retargeted_by_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_origin()
    eng = _engine(tmp_path / "window-suffix.db")
    await eng.start()
    try:
        windows = cast(Any, eng._windows)
        assert windows is not None and windows._outbox is not None
        outbox = windows._outbox
        await eng.ingest_messages(
            [{"message_id": "initial", "role": "user", "content": "Invented original note."}],
            namespace="same",
            session_id="s1",
        )
        scope = windows._scope("same")
        handler = outbox._handlers[WINDOW_STAGE]
        appended_by_handler = False

        async def append_in_prepare(owner: Any, offset: int, payload: dict[str, Any]) -> Any:
            nonlocal appended_by_handler
            if not appended_by_handler:
                appended_by_handler = True
                await outbox.enqueue(
                    scope,
                    WINDOW_STAGE,
                    {"kind": "empty", "record_ids": [], "_staging_id": "handler-suffix"},
                )
            return await handler.prepare(owner, offset, payload)

        outbox._handlers[WINDOW_STAGE] = replace(handler, prepare=append_in_prepare)
        original_wait = outbox.wait_targets
        targets_seen: list[dict[str, int]] = []

        async def append_after_w_cut(scope_arg: Any, targets: Any, budget_s: float) -> Any:
            if WINDOW_STAGE in targets:
                targets_seen.append(dict(targets))
                await outbox.enqueue(
                    scope,
                    WINDOW_STAGE,
                    {"kind": "empty", "record_ids": [], "_staging_id": "post-cut-suffix"},
                )
            return await original_wait(scope_arg, targets, budget_s)

        monkeypatch.setattr(outbox, "wait_targets", append_after_w_cut)
        result = await eng.flush_windows("same", final=True, timeout_s=3)
        assert "frontier_pending" not in result
        assert appended_by_handler and len(targets_seen) == 1
        w_cut = targets_seen[0][WINDOW_STAGE]
        assert w_cut >= 0
        assert outbox.book.progress(scope, WINDOW_STAGE).watermark == w_cut
        assert outbox.store.last_offset(scope, WINDOW_STAGE) == w_cut + 2
        assert [offset for offset, _ in outbox.pending_items(scope, WINDOW_STAGE)] == [
            w_cut + 1,
            w_cut + 2,
        ]
        waited = await eng.wait_for_derivation(
            ["initial"], "same", capabilities=("facts",), timeout_s=0.2
        )
        assert not waited["initial"].timed_out
    finally:
        await eng.stop()


async def test_turn_admitted_at_close_persist_boundary_is_retained_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_origin()
    eng = _engine(tmp_path / "close-boundary.db")
    await eng.start()
    try:
        windows = cast(Any, eng._windows)
        assert windows is not None and windows._outbox is not None
        await eng.ingest_messages(
            [{"message_id": "first", "role": "user", "content": "Invented first note."}],
            namespace="same",
            session_id="s1",
        )
        original_persist = windows._persist_staged
        admitted = False
        later_receipt: Any = None

        async def admit_at_close(*args: Any, **kwargs: Any) -> None:
            nonlocal admitted, later_receipt
            if (
                not admitted
                and kwargs.get("force") is True
                and kwargs.get("namespace") == "same"
                and not windows._store("same").segmenter.open_turns
            ):
                admitted = True
                await eng.ingest_messages(
                    [{"message_id": "later", "role": "user", "content": "Invented later note."}],
                    namespace="same",
                    session_id="s2",
                )
                later_receipt = gateway_of(eng).last_receipt
            await original_persist(*args, **kwargs)

        monkeypatch.setattr(windows, "_persist_staged", admit_at_close)
        result = await eng.flush_windows("same", final=True, timeout_s=3)
        assert "frontier_pending" not in result and admitted and later_receipt is not None
        assert len(windows._store("same").segmenter.open_turns) == 1
        first_wait = await eng.wait_for_derivation(
            ["first"], "same", capabilities=("facts",), timeout_s=0.2
        )
        later_wait = await eng.wait_for_derivation(
            ["later"], "same", capabilities=("facts",), timeout_s=0.05
        )
        assert not first_wait["first"].timed_out and later_wait["later"].timed_out
        # A later caller closes the retained turn. The source must not disappear
        # or be counted twice across the intervening draft handoff.
        later_flush = await eng.flush_windows("same", final=True, timeout_s=3)
        assert "frontier_pending" not in later_flush
        later_wait = await eng.wait_for_derivation(
            ["later"], "same", capabilities=("facts",), timeout_s=0.2
        )
        assert not later_wait["later"].timed_out
        assert not windows._store("same").segmenter.open_turns
        scope = windows._scope("same")
        snapshots = windows._outbox.source_snapshots(scope, WINDOW_STAGE, later_receipt.record_ids)
        assert len(snapshots) == len(later_receipt.record_ids) == 1
    finally:
        await eng.stop()


@pytest.mark.parametrize("bad", [-1.0, float("nan"), float("inf"), True, "bad"])
async def test_all_flush_entry_points_reject_invalid_budget(tmp_path: Path, bad: Any) -> None:
    _assert_origin()
    eng = _engine(tmp_path / "invalid.db")
    await eng.start()
    try:
        windows = cast(Any, eng._windows)
        assert windows is not None
        for call in (
            lambda: eng.flush_windows("invalid", timeout_s=bad),
            lambda: ingest_windows.flush_windows(eng, "invalid", timeout_s=bad),
            lambda: OnlineExtractor(windows).flush("invalid", timeout_s=bad),
            lambda: windows.flush("invalid", timeout_s=bad),
        ):
            with pytest.raises(ValueError, match="finite nonnegative"):
                await call()
        for call in (
            lambda: eng.flush_windows("invalid", final=False, timeout_s=1.0),
            lambda: ingest_windows.flush_windows(eng, "invalid", final=False, timeout_s=1.0),
            lambda: OnlineExtractor(windows).flush("invalid", final=False, timeout_s=1.0),
            lambda: windows.flush("invalid", final=False, timeout_s=1.0),
        ):
            with pytest.raises(ValueError, match="final=True"):
                await call()
    finally:
        await eng.stop()
