"""Source-specific readiness controls on invented, model-free Engine input."""

from __future__ import annotations

import inspect
import sys
from pathlib import Path
from typing import Any

import pytest

from memspine import Engine
from memspine.ingest.gateway import gateway_of
from memspine.workers.windows import DISCOVERY_STAGE, WINDOW_STAGE


def _assert_source() -> None:
    source = Path(__file__).resolve().parents[3] / "src"
    assert Path(inspect.getfile(Engine)).resolve().is_relative_to(source)
    for name, module in sys.modules.items():
        if name == "memspine" or name.startswith("memspine."):
            path = getattr(module, "__file__", None)
            if path is not None:
                assert Path(path).resolve().is_relative_to(source)


async def _settled(db: Path) -> tuple[Engine, Any, str, int, str]:
    _assert_source()
    eng = Engine(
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
    await eng.start()
    await eng.ingest_messages(
        [{"message_id": "invented", "role": "user", "content": "Mira has a blue notebook."}],
        namespace="receipt",
        session_id="receipt-session",
    )
    await eng.flush_windows("receipt", final=True)
    gw = gateway_of(eng)
    receipt = gw.last_receipt
    assert receipt is not None and len(receipt.record_ids) == 1
    manifest = await gw.required_derivation(receipt.intent_id)
    assert manifest is not None
    ledger = await gw._ledger()
    offset = await ledger.discovery_offset(receipt.intent_id, DISCOVERY_STAGE)
    assert type(offset) is int and offset >= 0
    return eng, gw, receipt.record_ids[0], offset, manifest.policy_revision


async def test_zero_fact_complete_receipt_survives_pruning_and_restart(tmp_path: Path) -> None:
    eng, gw, rid, offset, policy = await _settled(tmp_path / "history.db")
    try:
        windows = eng._windows
        assert windows is not None and windows._outbox is not None
        receipt = gw.last_receipt
        assert receipt is not None
        scope = windows._scope("receipt")
        effects = windows._outbox.effect_status(scope)
        assert any(
            e["layer"] == "facts"
            and e["state"] == "complete"
            and e["count"] == 0
            and any(s["record_id"] == rid for s in e["identity"]["sources"])
            for e in effects
        )
        before = await windows.receipt_coverage("receipt", [rid], offset, ["facts"], policy)
        assert before is not None
        assert (
            await windows.receipt_coverage(
                "receipt", [rid], offset, ["facts"], policy, prior=before
            )
            is not None
        )
        for stage in (DISCOVERY_STAGE, WINDOW_STAGE):
            progress = windows._outbox.book.progress(scope, stage)
            windows._outbox.store.prune_items(scope, stage, progress.watermark)
        assert (
            await windows.receipt_coverage(
                "receipt", [rid], offset, ["facts"], policy, prior=before
            )
            is not None
        )
        intent_id = receipt.intent_id
    finally:
        await eng.stop()
    reopened = Engine(
        template="base",
        dotenv_path=None,
        storage={
            "records": {"provider": "sqlite", "settings": {"path": str(tmp_path / "history.db")}}
        },
        model={
            "embedding": {"provider": "hash", "settings": {}},
            "llm": {},
            "rerank": {"chain": []},
            "extraction": {"semantic": None, "prepass": None, "topic": None, "sensitivity": None},
        },
        write={"window_extract": "facts", "window_async": False, "window_max_turns": 64},
        workers={"outbox": True, "transport": "inline"},
    )
    await reopened.start()
    try:
        status = await gateway_of(reopened).status(intent_id, 0.01)
        assert status.readiness.facts == "ready"
    finally:
        await reopened.stop()


async def test_missing_erased_and_changed_membership_refuse_ready(tmp_path: Path) -> None:
    eng, _, rid, offset, policy = await _settled(tmp_path / "fence.db")
    try:
        windows = eng._windows
        assert windows is not None and windows._outbox is not None
        scope = windows._scope("receipt")
        store = windows._outbox.store
        before = await windows.receipt_coverage("receipt", [rid], offset, ["facts"], policy)
        assert before is not None
        source = store.source_snapshots(scope, WINDOW_STAGE, [rid])[0]
        from datetime import UTC, datetime

        changed = {**source, "content_hash": "invented-changed-hash"}
        assert store.mark_sources(scope, WINDOW_STAGE, [changed], datetime.now(UTC)) == []
        assert (
            await windows.receipt_coverage(
                "receipt", [rid], offset, ["facts"], policy, prior=before
            )
            is None
        )
        assert store.erase_source(scope, WINDOW_STAGE, rid)
        assert store.source_snapshots(scope, WINDOW_STAGE, [rid]) == []
        assert await windows.receipt_coverage("receipt", [rid], offset, ["facts"], policy) is None
    finally:
        await eng.stop()


async def test_later_unrelated_work_does_not_move_receipt_target(tmp_path: Path) -> None:
    eng, _, rid, offset, policy = await _settled(tmp_path / "later.db")
    try:
        windows = eng._windows
        assert windows is not None and windows._outbox is not None
        outbox = windows._outbox
        scope = windows._scope("receipt")
        before = await windows.receipt_coverage("receipt", [rid], offset, ["facts"], policy)
        assert before is not None
        await outbox.enqueue(scope, WINDOW_STAGE, {"kind": "empty", "record_ids": []})
        later = outbox.store.last_offset(scope, WINDOW_STAGE)
        assert later > before["targets"][WINDOW_STAGE]
        await outbox.drain_through(scope, WINDOW_STAGE, later)
        assert (
            await windows.receipt_coverage(
                "receipt", [rid], offset, ["facts"], policy, prior=before
            )
            is not None
        )
        await outbox.enqueue(scope, WINDOW_STAGE, {"record_ids": [rid]})
        assert (
            await windows.receipt_coverage(
                "receipt", [rid], offset, ["facts"], policy, prior=before
            )
            is None
        )
        assert (
            await windows.receipt_coverage(
                "receipt", [rid], offset, ["facts"], "different-accepted-policy", prior=before
            )
            is None
        )
    finally:
        await eng.stop()


async def test_reopened_source_during_wait_stays_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng, gw, rid, _, _ = await _settled(tmp_path / "race.db")
    try:
        windows = eng._windows
        assert windows is not None
        original = windows.readiness
        observed = False

        async def reopen(
            namespace: str,
            capabilities: Any,
            timeout: float,  # noqa: ASYNC109
            *,
            targets: Any = None,
        ) -> Any:
            nonlocal observed
            outcome = await original(namespace, capabilities, timeout, targets=targets)
            record = await windows._get(rid)
            assert record is not None
            await windows.observe(record, "later-session")
            observed = True
            return outcome

        monkeypatch.setattr(windows, "readiness", reopen)
        receipt = gw.last_receipt
        assert receipt is not None
        status = await gw.status(receipt.intent_id, 0.01)
        assert observed
        assert status.readiness.facts == "pending"
        assert windows._store("receipt").segmenter.open_turns
    finally:
        await eng.stop()
