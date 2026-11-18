"""Invented metadata-only frontier observations with hostile payload controls."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
from eval_derivation_snapshot import SnapshotError, capture_namespace_snapshot, safe_flush_metadata

SECRET = "DIALOGUE-KEY-SENTINEL"


def _engine(*, missing: bool = False, bad_offset: bool = False) -> tuple[Any, list[str]]:
    calls: list[str] = []

    class Store:
        def last_offset(self, scope: Any, stage: str) -> Any:
            calls.append("last:" + stage)
            return "bad" if bad_offset else 4

    class Book:
        def progress(self, scope: Any, stage: str) -> Any:
            calls.append("progress:" + stage)
            return SimpleNamespace(watermark=3, holes=(SimpleNamespace(waived=False),))

    class Outbox:
        store = Store()
        book = Book()

        def pending_items(self, scope: Any, stage: str) -> list[Any]:
            calls.append("pending:" + stage)
            return [(4, {"content": SECRET, "record_ids": ["record-A"]})]

        def staged_items(self, scope: Any, stage: str) -> list[Any]:
            calls.append("staged:" + stage)
            return [(5, {"content": SECRET})]

        def source_snapshots(self, scope: Any, stage: str, record_ids: list[str]) -> list[Any]:
            calls.append("snapshots")
            return [] if missing else [{"record_id": "record-A", "content": SECRET}]

    windows = SimpleNamespace(
        _stores={
            "invented": SimpleNamespace(
                segmenter=SimpleNamespace(open_turns=[SimpleNamespace(record_id="record-A")]),
                open_sessions={"session": None},
            )
        },
        _staged=[("invented", {"content": SECRET})],
        _observing={"record-A"},
        _unmarked=set(),
        _marking=set(),
        _recover_task=None,
        _outbox=Outbox(),
        _scope=lambda namespace: namespace,
    )
    config = SimpleNamespace(
        write=SimpleNamespace(window_extract="facts", window_async=False, window_max_turns=64),
        workers=SimpleNamespace(outbox=True, transport="inline"),
    )
    return SimpleNamespace(_windows=windows, config=config), calls


@pytest.mark.parametrize("missing", [False, True])
def test_snapshot_counts_public_frontiers_without_copying_payloads(missing: bool) -> None:
    engine, calls = _engine(missing=missing)
    result = asyncio.run(
        capture_namespace_snapshot(
            engine,
            "invented",
            {"turn-A": "record-A"},
            {"frontier_pending": "window", "windows_processed": 7, "payload": SECRET},
        )
    )
    assert result["non_atomic"] is True
    assert result["final_flush"] == {"frontier_pending": "window", "windows_processed": 7}
    assert result["window_state"]["selected_open_turn_count"] == 1
    assert result["window_state"]["in_memory_staged_count"] == 1
    assert result["outbox"]["stages"]["window"]["watermark"] == 3
    assert result["outbox"]["stages"]["window"]["pending_item_count"] == 1
    assert result["outbox"]["selected_active_source_count"] == (0 if missing else 1)
    assert SECRET not in json.dumps(result)
    assert all(not call.startswith(("drain", "wait", "status", "flush")) for call in calls)


def test_missing_outbox_is_unavailable_not_empty_success() -> None:
    result = asyncio.run(
        capture_namespace_snapshot(
            SimpleNamespace(_windows=None), "invented", {"turn-A": "record-A"}, None
        )
    )
    assert result["outbox"] == {"state": "unavailable"}
    assert result["final_flush"] == {"state": "unavailable"}


def test_malformed_metadata_fails_closed_without_secret_text() -> None:
    engine, _ = _engine(bad_offset=True)
    with pytest.raises(SnapshotError, match="invalid durable frontier") as exc:
        asyncio.run(
            capture_namespace_snapshot(
                engine, "invented", {"turn-A": "record-A"}, {"windows_processed": 1}
            )
        )
    assert SECRET not in str(exc.value)
    with pytest.raises(SnapshotError, match="invalid final flush"):
        safe_flush_metadata({"frontier_pending": SECRET})
    with pytest.raises(SnapshotError, match="incomplete"):
        asyncio.run(
            capture_namespace_snapshot(
                engine, "invented", {"turn-A": "record-A", "turn-B": "record-A"}, None
            )
        )
