"""Two-owner SQLite ordering for accepted pinned intake finalization."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from tests.unit.wiring.test_rm145_gateway_response_recovery import _engine, _intake_rows

import memspine
from memspine.exceptions import StorageError
from memspine.ingest import intake_store
from memspine.ingest.gateway import _WRITE_RESULTS, SimulatedCrash, gateway_of
from memspine.schemas.public.receipt import Readiness
from memspine.services.storage.entity_index_tables import (
    EntityIndexRow,
    SqlEntityIndexStore,
    entity_index_store_of,
)
from memspine.services.storage.intake_port import intake_ledger_of
from memspine.services.storage.intake_sql import SqlIntakeLedger
from memspine.services.storage.sqlite.engine import SQLiteStorage
from memspine.store.entity_pin import PinPreconditionError, PinProjectionLag
from memspine.store.events import EventKind, MemoryEvent


async def _accepted_pin(engine: Any, path: Path) -> tuple[Any, dict[str, Any]]:
    assert Path(memspine.__file__).resolve() == (
        Path(__file__).resolve().parents[4] / "src" / "memspine" / "__init__.py"
    )
    gateway = gateway_of(engine)

    def crash(point: str) -> None:
        if point == "pre_mark":
            raise SimulatedCrash(point)

    gateway.fault = crash
    with pytest.raises(SimulatedCrash):
        await engine.write(
            "Mel: I sing",
            namespace="a",
            memory_type="episodic",
            entity="Mel",
            tags=["entity_ref:new"],
        )
    gateway.fault = None
    row = _intake_rows(path)[0]
    assert row["status"] == "accepted"
    return row, json.loads(row["apply"])


@pytest.mark.parametrize(
    "mutation", ["hard", "soft", "link_delete", "link_replace", "clear", "quarantine"]
)
async def test_other_engine_mutation_commits_before_guarded_settlement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    path = tmp_path / f"{mutation}-first.sqlite"
    writer = await _engine(path, monkeypatch)
    peer: Any = None
    try:
        peer = await _engine(path, monkeypatch)
        row, payload = await _accepted_pin(writer, path)
        ready = asyncio.Event()
        release = asyncio.Event()
        actual = intake_store.applied_pinned_intent

        async def paused(*args: Any, **kwargs: Any) -> Any:
            ready.set()
            await release.wait()
            return await actual(*args, **kwargs)

        monkeypatch.setattr(intake_store, "applied_pinned_intent", paused)
        gateway = gateway_of(writer)
        ledger = intake_ledger_of(writer._require_started())
        assert isinstance(ledger, SqlIntakeLedger)
        results: dict[str, Any] = {}
        token = _WRITE_RESULTS.set(results)
        try:
            pending = asyncio.create_task(
                gateway._finish(ledger, row["intent_id"], payload, resume=True)
            )
            await asyncio.wait_for(ready.wait(), 10)
            record_id = payload["args"]["record_id"]
            peer_storage = peer._require_started()
            index = entity_index_store_of(peer_storage)
            assert isinstance(index, SqlEntityIndexStore)
            assert index._owned_put is not None and index._owned_delete is not None
            assert index._owned_clear is not None
            if mutation in {"hard", "soft"}:
                await peer.forget(record_id, namespace="a", hard=mutation == "hard")
            elif mutation == "quarantine":
                current = await peer_storage.get_record(record_id)
                assert current is not None
                await peer_storage.upsert_record(current.model_copy(update={"quarantined": True}))
            elif mutation == "clear":
                await index.clear()
            else:
                links = await index.select("a", "link", key=record_id)
                assert len(links) == 1
                if mutation == "link_delete":
                    await index.delete("a", "link", key=record_id)
                else:
                    await index.put([replace(links[0], match=f"{links[0].match}-changed")])
            release.set()
            with pytest.raises((PinPreconditionError, PinProjectionLag)):
                await pending
        finally:
            _WRITE_RESULTS.reset(token)
            release.set()
        assert results == {}
        assert _intake_rows(path)[0]["status"] == "accepted"
        if mutation == "hard":
            assert await writer._require_started().get_record(record_id) is None
    finally:
        if peer is not None:
            await peer.stop()
        await writer.stop()


async def test_guarded_settlement_commits_before_other_engine_delete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "settle-first.sqlite"
    writer = await _engine(path, monkeypatch)
    peer: Any = None
    try:
        peer = await _engine(path, monkeypatch)
        row, payload = await _accepted_pin(writer, path)
        ledger = intake_ledger_of(writer._require_started())
        assert isinstance(ledger, SqlIntakeLedger)
        ready = asyncio.Event()
        release = asyncio.Event()
        attempted = asyncio.Event()
        native = ledger.apply_pinned_intent_on

        async def paused(*args: Any, **kwargs: Any) -> Any:
            ready.set()
            await release.wait()
            return await native(*args, **kwargs)

        monkeypatch.setattr(ledger, "apply_pinned_intent_on", paused)
        original_forget = peer.forget

        async def observed_forget(*args: Any, **kwargs: Any) -> Any:
            attempted.set()
            return await original_forget(*args, **kwargs)

        monkeypatch.setattr(peer, "forget", observed_forget)
        results: dict[str, Any] = {}
        token = _WRITE_RESULTS.set(results)
        try:
            pending = asyncio.create_task(
                gateway_of(writer)._finish(ledger, row["intent_id"], payload, resume=True)
            )
            await asyncio.wait_for(ready.wait(), 10)
            deleting = asyncio.create_task(
                peer.forget(payload["args"]["record_id"], namespace="a", hard=True)
            )
            await asyncio.wait_for(attempted.wait(), 10)
            assert not deleting.done()
            release.set()
            receipt, landed = await pending
            assert landed == {payload["fresh"][0]["wid"]: payload["args"]["record_id"]}
            assert receipt.record_ids == [payload["args"]["record_id"]]
            assert results[payload["fresh"][0]["wid"]][0].record_id == payload["args"]["record_id"]
            assert results[payload["fresh"][0]["wid"]][1] == "added"
            await deleting
        finally:
            _WRITE_RESULTS.reset(token)
            release.set()
        assert _intake_rows(path)[0]["status"] == "applied"
        assert await writer._require_started().get_record(payload["args"]["record_id"]) is None
    finally:
        if peer is not None:
            await peer.stop()
        await writer.stop()


async def test_native_settlement_failure_rolls_back_mappings_and_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "rollback.sqlite"
    engine = await _engine(path, monkeypatch)
    try:
        row, payload = await _accepted_pin(engine, path)
        ledger = intake_ledger_of(engine._require_started())
        assert isinstance(ledger, SqlIntakeLedger)
        actual = ledger.apply_pinned_intent_on

        async def fail_after_updates(*args: Any, **kwargs: Any) -> Any:
            await actual(*args, **kwargs)
            raise StorageError("controlled failure before native commit")

        monkeypatch.setattr(ledger, "apply_pinned_intent_on", fail_after_updates)
        results: dict[str, Any] = {}
        token = _WRITE_RESULTS.set(results)
        try:
            with pytest.raises(StorageError, match="before native commit"):
                await gateway_of(engine)._finish(ledger, row["intent_id"], payload, resume=True)
        finally:
            _WRITE_RESULTS.reset(token)
        assert results == {}
        current = _intake_rows(path)[0]
        assert current["status"] == "accepted"
        assert current["apply"] is not None
        with sqlite3.connect(path) as conn:
            assert conn.execute("SELECT record_id FROM intake_write").fetchone()[0] is None
            assert (
                conn.execute(
                    "SELECT count(*) FROM memory_events WHERE kind=?", (EventKind.WRITE.value,)
                ).fetchone()[0]
                == 1
            )
    finally:
        await engine.stop()


async def test_applied_retry_after_later_erasure_refuses_current_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "later-erasure.sqlite"
    writer = await _engine(path, monkeypatch)
    peer: Any = None
    try:
        peer = await _engine(path, monkeypatch)
        row, payload = await _accepted_pin(writer, path)
        ledger = intake_ledger_of(writer._require_started())
        assert ledger is not None
        await gateway_of(writer)._finish(ledger, row["intent_id"], payload, resume=True)
        applied = _intake_rows(path)[0]
        assert applied["status"] == "applied"
        await peer.forget(payload["args"]["record_id"], namespace="a", hard=True)
        results: dict[str, Any] = {}
        token = _WRITE_RESULTS.set(results)
        try:
            with pytest.raises((PinPreconditionError, PinProjectionLag)):
                await gateway_of(writer)._finish(ledger, row["intent_id"], payload, resume=True)
        finally:
            _WRITE_RESULTS.reset(token)
        assert results == {}
        current = _intake_rows(path)[0]
        assert current["status"] == "applied"
        assert current["receipt"] == applied["receipt"]
    finally:
        if peer is not None:
            await peer.stop()
        await writer.stop()


async def test_cancel_before_native_commit_preserves_accepted_intent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "cancel-before-commit.sqlite"
    engine = await _engine(path, monkeypatch)
    try:
        row, payload = await _accepted_pin(engine, path)
        ledger = intake_ledger_of(engine._require_started())
        assert ledger is not None
        gateway = gateway_of(engine)
        ready = asyncio.Event()
        gate = asyncio.Event()
        original = intake_store.applied_pinned_intent

        async def paused(*args: Any, **kwargs: Any) -> Any:
            ready.set()
            await gate.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(intake_store, "applied_pinned_intent", paused)
        results: dict[str, Any] = {}
        token = _WRITE_RESULTS.set(results)
        try:
            pending = asyncio.create_task(
                gateway._finish(ledger, row["intent_id"], payload, resume=True)
            )
            await asyncio.wait_for(ready.wait(), 10)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert results == {}
            assert _intake_rows(path)[0]["status"] == "accepted"
            monkeypatch.setattr(intake_store, "applied_pinned_intent", original)
            receipt, landed = await gateway._finish(ledger, row["intent_id"], payload, resume=True)
        finally:
            _WRITE_RESULTS.reset(token)
            gate.set()
        assert receipt.record_ids == [payload["args"]["record_id"]]
        assert landed == {payload["fresh"][0]["wid"]: payload["args"]["record_id"]}
        assert _intake_rows(path)[0]["status"] == "applied"
    finally:
        await engine.stop()


async def test_committed_unprojected_forget_cannot_settle_stale_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "unprojected-forget.sqlite"
    writer = await _engine(path, monkeypatch)
    peer: Any = None
    try:
        peer = await _engine(path, monkeypatch)
        row, payload = await _accepted_pin(writer, path)
        record_id = payload["args"]["record_id"]
        await peer._require_started().append_event(
            MemoryEvent(
                kind=EventKind.FORGET,
                namespace="a",
                payload={"record_id": record_id, "hard": False},
            )
        )
        # The read model still has the old record, but its certified cursor
        # predates the committed erasure event.
        assert await writer._require_started().get_record(record_id) is not None
        ledger = intake_ledger_of(writer._require_started())
        assert isinstance(ledger, SqlIntakeLedger)
        results: dict[str, Any] = {}
        token = _WRITE_RESULTS.set(results)
        try:
            with pytest.raises(PinProjectionLag):
                await gateway_of(writer)._finish(ledger, row["intent_id"], payload, resume=True)
        finally:
            _WRITE_RESULTS.reset(token)
        assert results == {}
        assert _intake_rows(path)[0]["status"] == "accepted"
    finally:
        if peer is not None:
            await peer.stop()
        await writer.stop()


async def test_applied_replay_keeps_monotonic_readiness_and_fixed_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "progressed-replay.sqlite"
    engine = await _engine(path, monkeypatch)
    try:
        row, payload = await _accepted_pin(engine, path)
        ledger = intake_ledger_of(engine._require_started())
        assert isinstance(ledger, SqlIntakeLedger)
        first, _ = await gateway_of(engine)._finish(ledger, row["intent_id"], payload, resume=True)
        progressed = Readiness.model_validate_json(_intake_rows(path)[0]["readiness"]).model_copy(
            update={"facts": "ready"}
        )
        await ledger.set_readiness(row["intent_id"], progressed)
        result: dict[str, Any] = {}
        token = _WRITE_RESULTS.set(result)
        try:
            second, landed = await gateway_of(engine)._finish(
                ledger, row["intent_id"], payload, resume=True
            )
        finally:
            _WRITE_RESULTS.reset(token)
        assert second.record_ids == first.record_ids
        assert second.readiness.facts == "ready"
        assert landed == {payload["fresh"][0]["wid"]: payload["args"]["record_id"]}
        assert result[payload["fresh"][0]["wid"]][0].record_id == payload["args"]["record_id"]
        assert result[payload["fresh"][0]["wid"]][1] == "added"
        assert _intake_rows(path)[0]["status"] == "applied"
    finally:
        await engine.stop()


async def test_bare_sql_entity_adapter_remains_usable_without_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "bare-entity-adapter.sqlite"
    engine = await _engine(path, monkeypatch)
    try:
        storage = engine._require_started()
        assert isinstance(storage, SQLiteStorage)
        bare = SqlEntityIndexStore(storage._client.engine)
        row = EntityIndexRow("bare", "name", "mel", "entity-1", "", "Mel", {}, 1)
        await bare.put((row,))
        assert await bare.select("bare", "name", key="mel") == [row]
        await bare.delete("bare", "name", key="mel")
        assert await bare.select("bare", "name", key="mel") == []
        await bare.put((row,))
        await bare.clear()
        assert await bare.select("bare", "name", key="mel") == []
    finally:
        await engine.stop()


async def test_same_engine_forget_waits_for_short_finalization_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "same-engine-order.sqlite"
    engine = await _engine(path, monkeypatch)
    release = asyncio.Event()
    try:
        row, payload = await _accepted_pin(engine, path)
        gateway = gateway_of(engine)
        ledger = intake_ledger_of(engine._require_started())
        assert isinstance(ledger, SqlIntakeLedger)
        ready, attempted = asyncio.Event(), asyncio.Event()
        native = ledger.apply_pinned_intent_on

        async def paused(*args: Any, **kwargs: Any) -> Any:
            assert engine._write_locks["a"].locked()
            ready.set()
            await release.wait()
            return await native(*args, **kwargs)

        monkeypatch.setattr(ledger, "apply_pinned_intent_on", paused)
        original_forget = engine.forget

        async def observed_forget(*args: Any, **kwargs: Any) -> Any:
            attempted.set()
            return await original_forget(*args, **kwargs)

        monkeypatch.setattr(engine, "forget", observed_forget)
        after_seen = asyncio.Event()
        original_after = gateway._after_pin_applied

        async def observed_after(*args: Any, **kwargs: Any) -> None:
            # The competing forget may acquire immediately after finalization
            # releases. Prove that this task no longer owns the admission.
            assert asyncio.current_task() not in cast(Any, engine._write_locks["a"])._admissions
            after_seen.set()
            await original_after(*args, **kwargs)

        monkeypatch.setattr(gateway, "_after_pin_applied", observed_after)

        def pre_mark(point: str) -> None:
            if point == "pre_mark":
                assert not engine._write_locks["a"].locked()

        gateway.fault = pre_mark
        pending = asyncio.create_task(
            gateway._finish(ledger, row["intent_id"], payload, resume=True)
        )
        await asyncio.wait_for(ready.wait(), 10)
        deleting = asyncio.create_task(
            engine.forget(payload["args"]["record_id"], namespace="a", hard=True)
        )
        await asyncio.wait_for(attempted.wait(), 10)
        assert not deleting.done()
        release.set()
        receipt, _ = await pending
        assert receipt.record_ids == [payload["args"]["record_id"]]
        await asyncio.wait_for(after_seen.wait(), 10)
        await deleting
        assert _intake_rows(path)[0]["status"] == "applied"
    finally:
        release.set()
        gateway_of(engine).fault = None
        await engine.stop()


async def test_postcommit_cancel_replays_terminal_intent_without_new_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "postcommit-cancel.sqlite"
    engine = await _engine(path, monkeypatch)
    try:
        row, payload = await _accepted_pin(engine, path)
        gateway = gateway_of(engine)
        ledger = intake_ledger_of(engine._require_started())
        assert isinstance(ledger, SqlIntakeLedger)

        def cancel_ack(point: str) -> None:
            if point == "post_mark":
                raise asyncio.CancelledError

        gateway.fault = cancel_ack
        with pytest.raises(asyncio.CancelledError):
            await gateway._finish(ledger, row["intent_id"], payload, resume=True)
        assert _intake_rows(path)[0]["status"] == "applied"
        gateway.fault = None
        replay, landed = await gateway._finish(ledger, row["intent_id"], payload, resume=True)
        assert replay.record_ids == [payload["args"]["record_id"]]
        assert landed == {payload["fresh"][0]["wid"]: payload["args"]["record_id"]}
        with sqlite3.connect(path) as conn:
            assert conn.execute("SELECT count(*) FROM intake_intent").fetchone()[0] == 1
            assert (
                conn.execute(
                    "SELECT count(*) FROM memory_events WHERE kind=?", (EventKind.WRITE.value,)
                ).fetchone()[0]
                == 1
            )
    finally:
        gateway_of(engine).fault = None
        await engine.stop()
