"""Invented public-path regression for final-window derivation discovery."""

from __future__ import annotations

import inspect
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from memspine import Engine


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
            timeout_s=0.01,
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
        b = await eng.wait_for_derivation(["b-1"], "b", capabilities=("facts",), timeout_s=0.01)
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
            ["new-1"], "new-ns", capabilities=("facts",), timeout_s=0.01
        )
        assert not result["new-1"].timed_out
        assert not eng._windows._store("new-ns").segmenter.open_turns
    finally:
        await eng.stop()


@pytest.mark.parametrize("timeout_s", [0.0, 0.2])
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

        async def inject_after_cut(scope_arg: Any, stage: str, through: int) -> Any:
            cuts[stage] = through
            if stage == "window.discovery":
                queued = outbox.pending_items(scope_arg, stage)
                assert queued and queued[0][0] == 0
                await outbox.enqueue(scope_arg, stage, dict(queued[0][1]))
            elif stage == "window":
                await outbox.enqueue(scope_arg, stage, {"kind": "empty", "record_ids": []})
            return await original_drain(scope_arg, stage, through)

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
