"""A committed pin WRITE must return its exact public episodic result after response loss.

This is a same-process, local SQLite regression. The only fault wrapper calls the
real storage append first, then loses its response once. It does not forge a
canonical event, receipt, or intake ledger row.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import orjson
import pytest

import memspine
from memspine import Engine
from memspine.exceptions import StorageError
from memspine.ingest.gateway import _WRITE_RESULTS, SimulatedCrash, gateway_of
from memspine.runtime import container
from memspine.services.llm.base import LLMRouter
from memspine.services.storage.entity_index_tables import entity_index_store_of
from memspine.services.storage.intake_port import intake_ledger_of
from memspine.store.entity_pin import PinPreconditionError, PinProjectionLag, PinProof
from memspine.store.events import EventKind, MemoryEvent, fingerprint_payload
from memspine.store.replay import catch_up


async def _engine(path: Path, monkeypatch: pytest.MonkeyPatch, *, mode: str = "full") -> Engine:
    async def empty_router(
        _config: Any, _hooks: object = None, _wiring: object = None
    ) -> LLMRouter:
        return LLMRouter({})

    monkeypatch.setattr(container, "build_llm_router", empty_router)
    engine = Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": f"rm145-gateway-{path.stem}", "data_dir": str(path.parent)},
        storage={
            "records": {"provider": "sqlite", "settings": {"path": str(path)}},
            "graph": {"provider": "sql_adjacency", "settings": {}},
        },
        model={"embedding": {"provider": "hash", "settings": {}}, "rerank": {"chain": []}},
        memories={
            "semantic": {"enabled": True},
            "associative": {"enabled": True, "policies": {"entity_nodes": True}},
        },
        read={"hybrid": False, "record_access": False},
        isolation={"viewer_required": True},
        event_log={"mode": mode, **({"retention_days": 30} if mode == "rolling" else {})},
        write={"window_extract": "off", "window_async": False},
        workers={"outbox": True, "transport": "inline"},
    )
    await engine.start()
    return engine


def _intake_rows(path: Path) -> list[sqlite3.Row]:
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        return list(conn.execute("SELECT * FROM intake_intent ORDER BY created_at, intent_id"))


def _counts(path: Path) -> dict[str, int]:
    with sqlite3.connect(path) as conn:
        return {
            name: int(conn.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0])
            for name in (
                "memory_events",
                "memory_records",
                "intake_intent",
                "intake_write",
                "intake_derivation_discovery",
                "outbox_item",
            )
        }


@pytest.mark.parametrize("verb", ["write", "write_ex"])
@pytest.mark.parametrize("pin_kind", ["existing", "new"])
@pytest.mark.parametrize("mode", ["full", "rolling", "ephemeral"])
async def test_episodic_pin_without_response_loss_returns_applied_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verb: str, pin_kind: str, mode: str
) -> None:
    repo = Path(__file__).resolve().parents[3]
    assert Path(memspine.__file__).resolve() == repo / "src" / "memspine" / "__init__.py"
    path = tmp_path / "gateway-baseline.sqlite"
    engine = await _engine(path, monkeypatch, mode=mode)
    try:
        if pin_kind == "existing":
            witness = await engine.write("Mel paints", namespace="a", entity="Mel")
            links = await entity_index_store_of(engine._require_started()).select(
                "a", "link", key=witness.record_id
            )
            assert len(links) == 1
            expected_entity = str(links[0].entity_id)
            tags = [f"entity_ref:{expected_entity}"]
        else:
            expected_entity = None
            tags = ["entity_ref:new"]
        result = await getattr(engine, verb)(
            "Mel: I sing", namespace="a", memory_type="episodic", entity="Mel", tags=tags
        )
        record = result.record if verb == "write_ex" else result
        assert record.record_id
        if verb == "write_ex":
            assert result.action == engine._last_write_action
            assert result.action == "added"
        rows = _intake_rows(path)
        assert len(rows) == 1 and rows[0]["status"] == "applied"
        assert json.loads(rows[0]["receipt"])["record_ids"] == [record.record_id]
        assert json.loads(rows[0]["required_derivation"])["source_record_ids"] == [record.record_id]
        storage = engine._require_started()
        assert await storage.get_record(record.record_id) is not None
        links = await entity_index_store_of(storage).select("a", "link", key=record.record_id)
        assert len(links) == 1
        assert links[0].data["basis"] == "explicit"
        if expected_entity is not None:
            assert links[0].entity_id == expected_entity
        events = await storage.read_events(0, 1000)
        if mode == "ephemeral":
            assert events == []
        else:
            matching = [
                event
                for event in events
                if event.kind is EventKind.WRITE
                and event.payload.get("record", {}).get("record_id") == record.record_id
            ]
            assert len(matching) == 1
            proof = PinProof.from_event(matching[0], accepted=True)
            assert proof is not None and proof.entity_id == links[0].entity_id
            proof.check_event(matching[0])
    finally:
        await engine.stop()


@pytest.mark.parametrize("verb", ["write", "write_ex"])
@pytest.mark.parametrize("pin_kind", ["existing", "new"])
@pytest.mark.parametrize("mode", ["full", "rolling"])
async def test_episodic_pin_response_loss_returns_committed_record_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verb: str, pin_kind: str, mode: str
) -> None:
    repo = Path(__file__).resolve().parents[3]
    assert Path(memspine.__file__).resolve() == repo / "src" / "memspine" / "__init__.py"
    path = tmp_path / "gateway-response-loss.sqlite"
    engine = await _engine(path, monkeypatch, mode=mode)
    try:
        expected_entity: str | None = None
        if pin_kind == "existing":
            witness = await engine.write("Mel paints", namespace="a", entity="Mel")
            source_events = await engine._require_started().read_events(0, 100)
            witnessed = [
                link
                for event in source_events
                if event.kind is EventKind.WRITE
                and event.payload.get("record", {}).get("record_id") == witness.record_id
                for link in event.payload.get("entity_links", [])
            ]
            assert len(witnessed) == 1
            expected_entity = str(witnessed[0]["entity_id"])
            tags = [f"entity_ref:{expected_entity}"]
        else:
            tags = ["entity_ref:new"]

        storage = engine._require_started()
        original_append = storage.append_event
        committed: list[MemoryEvent] = []
        accepted_intent: list[dict[str, Any]] = []

        async def lost_response_after_native_commit(event: MemoryEvent) -> MemoryEvent:
            if (
                not committed
                and event.kind is EventKind.WRITE
                and event.payload.get("entity_pin_precondition") is not None
            ):
                before_append = _intake_rows(path)
                assert len(before_append) == 1 and before_append[0]["status"] == "accepted"
                accepted_intent.append(json.loads(before_append[0]["apply"]))
            accepted = await original_append(event)
            if (
                not committed
                and event.kind is EventKind.WRITE
                and event.payload.get("entity_pin_precondition") is not None
            ):
                committed.append(accepted)
                engine._last_write_action = "merged"
                raise PinPreconditionError("controlled post-commit append response loss")
            return accepted

        monkeypatch.setattr(storage, "append_event", lost_response_after_native_commit)
        public_result: Any = None
        public_error: BaseException | None = None
        try:
            public_result = await getattr(engine, verb)(
                "Mel: I sing",
                namespace="a",
                memory_type="episodic",
                entity="Mel",
                tags=tags,
            )
        except BaseException as exc:
            public_error = exc
        finally:
            monkeypatch.setattr(storage, "append_event", original_append)

        # Read the real durable state even when the public call raises. This
        # records the committed-canonical RED rather than mistaking it for a
        # pre-commit refusal or a fabricated response.
        assert len(committed) == 1
        accepted = committed[0]
        assert accepted.seq is not None
        proof = PinProof.from_event(accepted, accepted=True)
        assert proof is not None
        proof.check_event(accepted)
        rows = _intake_rows(path)
        assert len(rows) == 1
        intent = rows[0]
        assert len(accepted_intent) == 1
        apply = accepted_intent[0]
        fixed_record_id = str(apply["args"]["record_id"])
        assert proof.record_id == fixed_record_id
        if pin_kind == "new":
            assert proof.entity_id == apply["args"]["_pin_new_id"]
        else:
            assert proof.entity_id == expected_entity
            assert proof.witness_id == witness.record_id
        assert intent["status"] == "applied", repr(public_error)
        receipt = json.loads(intent["receipt"])
        required = json.loads(intent["required_derivation"])
        assert receipt["record_ids"] == [fixed_record_id]
        assert required["source_record_ids"] == [fixed_record_id]
        native_events = await storage.read_events(0, 1000)
        same_record = [
            event
            for event in native_events
            if event.kind is EventKind.WRITE
            and event.payload.get("record", {}).get("record_id") == fixed_record_id
        ]
        assert len(same_record) == 1
        assert same_record[0].event_id == accepted.event_id
        assert same_record[0].fingerprint == accepted.fingerprint
        landed = await storage.get_record(fixed_record_id)
        assert landed is not None and landed.record_id == fixed_record_id
        counts = _counts(path)
        assert counts["intake_intent"] == 1
        assert counts["intake_write"] == 1
        assert counts["intake_derivation_discovery"] <= 1
        assert counts["outbox_item"] <= 1

        # Current source reaches this assertion with KeyError after the real
        # commit. The desired public contract returns the landed record.
        assert public_error is None, (
            f"post-commit public {verb} raised {type(public_error).__name__} "
            f"after canonical event {accepted.event_id} and applied intent {intent['intent_id']}"
        )
        returned = public_result.record if verb == "write_ex" else public_result
        assert returned.record_id == fixed_record_id
        assert returned == landed
        if verb == "write_ex":
            assert public_result.action == "added"
    finally:
        await engine.stop()


@pytest.mark.parametrize("verb", ["write", "write_ex"])
@pytest.mark.parametrize("pin_kind", ["existing", "new"])
async def test_ephemeral_pin_response_loss_reconciles_current_native_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verb: str, pin_kind: str
) -> None:
    repo = Path(__file__).resolve().parents[3]
    assert Path(memspine.__file__).resolve() == repo / "src" / "memspine" / "__init__.py"
    path = tmp_path / "gateway-ephemeral-response-loss.sqlite"
    engine = await _engine(path, monkeypatch, mode="ephemeral")
    try:
        expected_entity: str | None = None
        if pin_kind == "existing":
            witness = await engine.write("Mel paints", namespace="a", entity="Mel")
            witness_links = await entity_index_store_of(engine._require_started()).select(
                "a", "link", key=witness.record_id
            )
            assert len(witness_links) == 1
            expected_entity = str(witness_links[0].entity_id)
            tags = [f"entity_ref:{expected_entity}"]
        else:
            tags = ["entity_ref:new"]

        storage = engine._require_started()
        original_append = storage.append_ephemeral_records
        committed: list[MemoryEvent] = []
        accepted_intent: list[dict[str, Any]] = []
        projector = engine._entity_index
        assert projector is not None
        original_advance = projector.advance_to
        recovery_certificates: list[int] = []

        async def lost_response_after_atomic_commit(
            event: MemoryEvent, *args: Any, **kwargs: Any
        ) -> MemoryEvent:
            if not committed and event.payload.get("entity_pin_precondition") is not None:
                before_append = _intake_rows(path)
                assert len(before_append) == 1 and before_append[0]["status"] == "accepted"
                accepted_intent.append(json.loads(before_append[0]["apply"]))
            accepted = await original_append(event, *args, **kwargs)
            if not committed and event.payload.get("entity_pin_precondition") is not None:
                committed.append(accepted)

                async def observe_certificate(namespace: str, seq: int) -> Any:
                    receipt = await original_advance(namespace, seq)
                    recovery_certificates.append(receipt.namespace_cursor)
                    return receipt

                monkeypatch.setattr(projector, "advance_to", observe_certificate)
                engine._last_write_action = "merged"
                raise PinPreconditionError("controlled post-commit ephemeral response loss")
            return accepted

        monkeypatch.setattr(storage, "append_ephemeral_records", lost_response_after_atomic_commit)
        public_result: Any = None
        public_error: BaseException | None = None
        try:
            public_result = await getattr(engine, verb)(
                "Mel: I sing",
                namespace="a",
                memory_type="episodic",
                entity="Mel",
                tags=tags,
            )
        except BaseException as exc:
            public_error = exc
        finally:
            monkeypatch.setattr(storage, "append_ephemeral_records", original_append)

        assert len(committed) == 1 and len(accepted_intent) == 1
        accepted = committed[0]
        assert accepted.seq is not None
        assert recovery_certificates and recovery_certificates[-1] >= accepted.seq
        assert await storage.get_offset("records") == 0
        assert await storage.event_head_seq() == 0
        proof = PinProof.from_event(accepted, accepted=True)
        assert proof is not None
        proof.check_event(accepted)
        fixed_record_id = str(accepted_intent[0]["args"]["record_id"])
        assert proof.record_id == fixed_record_id
        if pin_kind == "new":
            assert proof.entity_id == accepted_intent[0]["args"]["_pin_new_id"]
        else:
            assert proof.entity_id == expected_entity
            assert proof.witness_id == witness.record_id
        landed = await storage.get_record(fixed_record_id)
        assert landed is not None and landed.record_id == fixed_record_id
        links = await entity_index_store_of(storage).select("a", "link", key=fixed_record_id)
        assert len(links) == 1 and links[0].entity_id == proof.entity_id
        assert await storage.read_events(0, 100) == []
        rows = _intake_rows(path)
        assert len(rows) == 1
        intent = rows[0]
        counts = _counts(path)
        assert counts["memory_events"] == 0
        assert counts["intake_intent"] == 1

        assert intent["status"] == "applied", (
            f"ephemeral native record {fixed_record_id} committed at seq {accepted.seq}, "
            f"but intent became {intent['status']} and public {verb} raised "
            f"{type(public_error).__name__}"
        )
        receipt = json.loads(intent["receipt"])
        required = json.loads(intent["required_derivation"])
        assert receipt["record_ids"] == [fixed_record_id]
        assert required["source_record_ids"] == [fixed_record_id]
        assert public_error is None, f"public {verb} raised {type(public_error).__name__}"
        returned = public_result.record if verb == "write_ex" else public_result
        assert returned.record_id == fixed_record_id
        assert returned == landed
        if verb == "write_ex":
            assert public_result.action == "added"
    finally:
        await engine.stop()


async def test_response_loss_after_committed_pin_and_old_witness_erasure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Path(__file__).resolve().parents[3]
    assert Path(memspine.__file__).resolve() == repo / "src" / "memspine" / "__init__.py"
    path = tmp_path / "gateway-witness-after-commit.sqlite"
    engine = await _engine(path, monkeypatch)
    peer: Engine | None = None
    try:
        witness = await engine.write("Mel paints", namespace="a", entity="Mel")
        links = await entity_index_store_of(engine._require_started()).select(
            "a", "link", key=witness.record_id
        )
        assert len(links) == 1
        entity_id = str(links[0].entity_id)
        peer = await _engine(path, monkeypatch)
        storage = engine._require_started()
        original_append = storage.append_event
        committed: list[MemoryEvent] = []

        async def lose_after_peer_erases_old_witness(event: MemoryEvent) -> MemoryEvent:
            accepted = await original_append(event)
            if event.payload.get("entity_pin_precondition") is not None and not committed:
                committed.append(accepted)
                assert peer is not None
                await asyncio.wait_for(
                    peer.forget(witness.record_id, namespace="a", hard=True), 10.0
                )
                raise PinPreconditionError("controlled response loss after witness erasure")
            return accepted

        monkeypatch.setattr(storage, "append_event", lose_after_peer_erases_old_witness)
        public_result: Any = None
        public_error: BaseException | None = None
        try:
            public_result = await engine.write(
                "Mel: I sing",
                namespace="a",
                memory_type="episodic",
                entity="Mel",
                tags=[f"entity_ref:{entity_id}"],
            )
        except BaseException as exc:
            public_error = exc
        finally:
            monkeypatch.setattr(storage, "append_event", original_append)

        assert len(committed) == 1
        proof = PinProof.from_event(committed[0], accepted=True)
        assert proof is not None and proof.entity_id == entity_id
        assert proof.witness_id == witness.record_id
        assert await storage.get_record(witness.record_id) is None
        landed = await storage.get_record(proof.record_id)
        assert landed is not None and landed.record_id == proof.record_id
        assert engine._associative is not None
        assert await (await engine._associative.entity_lookup("a")).get("mel") == [entity_id]
        rows = _intake_rows(path)
        assert len(rows) == 1 and rows[0]["status"] == "applied"
        assert json.loads(rows[0]["receipt"])["record_ids"] == [proof.record_id]
        native_events = await storage.read_events(0, 1000)
        pinned = [
            event
            for event in native_events
            if event.kind is EventKind.WRITE
            and event.payload.get("record", {}).get("record_id") == proof.record_id
        ]
        assert len(pinned) == 1 and pinned[0].event_id == committed[0].event_id
        assert public_error is None, (
            f"accepted pin {proof.record_id} survived old witness erase but public write "
            f"raised {type(public_error).__name__}"
        )
        assert public_result.record_id == proof.record_id
    finally:
        if peer is not None:
            await peer.stop()
        await engine.stop()


@pytest.mark.parametrize("mode", ["full", "rolling", "ephemeral"])
async def test_pre_mark_restart_settles_fixed_pin_once_without_response_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    path = tmp_path / "gateway-restart.sqlite"
    engine = await _engine(path, monkeypatch, mode=mode)
    try:
        gateway = gateway_of(engine)

        def crash_at_mark(point: str) -> None:
            if point == "pre_mark":
                raise SimulatedCrash(point)

        gateway.fault = crash_at_mark
        with pytest.raises(SimulatedCrash):
            await engine.write(
                "Mel: I sing",
                namespace="a",
                memory_type="episodic",
                entity="Mel",
                tags=["entity_ref:new"],
            )
        assert _intake_rows(path)[0]["status"] == "accepted"
        accepted = json.loads(_intake_rows(path)[0]["apply"])
        fixed_id = accepted["args"]["record_id"]
        before = _counts(path)
    finally:
        await engine.stop()
    reopened = await _engine(path, monkeypatch, mode=mode)
    try:
        rows = _intake_rows(path)
        assert len(rows) == 1 and rows[0]["status"] == "applied"
        assert json.loads(rows[0]["receipt"])["record_ids"] == [fixed_id]
        record = await reopened._require_started().get_record(fixed_id)
        assert record is not None and record.content == "Mel: I sing"
        after = _counts(path)
        assert after["intake_write"] == before["intake_write"] == 1
        assert after["memory_records"] == before["memory_records"]
        assert after["memory_events"] == before["memory_events"]
    finally:
        await reopened.stop()


@pytest.mark.parametrize("mode", ["full", "rolling", "ephemeral"])
async def test_foreground_resume_publishes_verified_pin_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    path = tmp_path / "gateway-foreground-resume.sqlite"
    engine = await _engine(path, monkeypatch, mode=mode)
    try:
        gateway = gateway_of(engine)

        def crash_at_mark(point: str) -> None:
            if point == "pre_mark":
                raise SimulatedCrash(point)

        gateway.fault = crash_at_mark
        with pytest.raises(SimulatedCrash):
            await engine.write(
                "Mel: I sing",
                namespace="a",
                memory_type="episodic",
                entity="Mel",
                tags=["entity_ref:new"],
            )
        row = _intake_rows(path)[0]
        payload = json.loads(row["apply"])
        wid = payload["fresh"][0]["wid"]
        fixed_id = payload["args"]["record_id"]
        gateway.fault = None
        results: dict[str, tuple[Any, str]] = {}
        token = _WRITE_RESULTS.set(results)
        before = _counts(path)
        try:
            ledger = intake_ledger_of(engine._require_started())
            assert ledger is not None
            await gateway._finish(ledger, row["intent_id"], payload, resume=True)
        finally:
            _WRITE_RESULTS.reset(token)
        assert results[wid][0] == await engine._require_started().get_record(fixed_id)
        assert results[wid][1] == "added"
        assert _intake_rows(path)[0]["status"] == "applied"
        after = _counts(path)
        assert after["intake_write"] == before["intake_write"] == 1
        assert after["memory_events"] == before["memory_events"]
    finally:
        await engine.stop()


async def test_resumed_pin_refuses_record_only_after_stale_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing canonical seal and one stale read cannot trigger the generic resume fast path."""
    path = tmp_path / "gateway-resume-record-only.sqlite"
    engine = await _engine(path, monkeypatch)
    try:
        gateway = gateway_of(engine)

        def crash_at_mark(point: str) -> None:
            if point == "pre_mark":
                raise SimulatedCrash(point)

        gateway.fault = crash_at_mark
        with pytest.raises(SimulatedCrash):
            await engine.write(
                "Mel: I sing",
                namespace="a",
                memory_type="episodic",
                entity="Mel",
                tags=["entity_ref:new"],
            )
        row = _intake_rows(path)[0]
        payload = json.loads(row["apply"])
        record_id = payload["args"]["record_id"]
        wid = payload["fresh"][0]["wid"]
        storage = engine._require_started()
        actual_get = storage.get_record
        with sqlite3.connect(path) as conn:
            conn.execute(
                "DELETE FROM memory_events WHERE json_extract(payload, '$.record.record_id') = ?",
                (record_id,),
            )
        reads = 0

        async def stale_once(query_id: str) -> Any:
            nonlocal reads
            if query_id == record_id:
                reads += 1
                if reads == 1:
                    return None
            return await actual_get(query_id)

        monkeypatch.setattr(storage, "get_record", stale_once)
        gateway.fault = None
        results: dict[str, tuple[Any, str]] = {}
        token = _WRITE_RESULTS.set(results)
        try:
            ledger = intake_ledger_of(storage)
            assert ledger is not None
            with pytest.raises(PinProjectionLag):
                await gateway._finish(ledger, row["intent_id"], payload, resume=True)
        finally:
            _WRITE_RESULTS.reset(token)
        assert reads >= 2
        assert wid not in results
        assert _intake_rows(path)[0]["status"] == "accepted"
        assert await actual_get(record_id) is not None
        assert await storage.read_events(0, 100) == []
        assert _counts(path)["intake_write"] == 1
    finally:
        await engine.stop()


@pytest.mark.parametrize("withdraw_after_call", [1, 2])
async def test_ephemeral_resume_rechecks_link_at_settlement_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, withdraw_after_call: int
) -> None:
    """Withdraw after either verification, including immediately before the handoff check."""
    path = tmp_path / "gateway-link-handoff.sqlite"
    engine = await _engine(path, monkeypatch, mode="ephemeral")
    try:
        gateway = gateway_of(engine)

        def crash_at_mark(point: str) -> None:
            if point == "pre_mark":
                raise SimulatedCrash(point)

        gateway.fault = crash_at_mark
        with pytest.raises(SimulatedCrash):
            await engine.write(
                "Mel: I sing",
                namespace="a",
                memory_type="episodic",
                entity="Mel",
                tags=["entity_ref:new"],
            )
        row = _intake_rows(path)[0]
        payload = json.loads(row["apply"])
        record_id = payload["args"]["record_id"]
        wid = payload["fresh"][0]["wid"]
        storage = engine._require_started()
        index = entity_index_store_of(storage)
        actual_verify = gateway._landed_pin_outcome
        calls = 0

        async def verify_then_withdraw(p: dict[str, Any]) -> Any:
            nonlocal calls
            outcome = await actual_verify(p)
            calls += 1
            if outcome is not None and calls == withdraw_after_call:
                await index.delete("a", "link", key=record_id)
            return outcome

        monkeypatch.setattr(gateway, "_landed_pin_outcome", verify_then_withdraw)
        gateway.fault = None
        results: dict[str, tuple[Any, str]] = {}
        token = _WRITE_RESULTS.set(results)
        try:
            ledger = intake_ledger_of(storage)
            assert ledger is not None
            with pytest.raises(PinProjectionLag):
                await gateway._finish(ledger, row["intent_id"], payload, resume=True)
        finally:
            _WRITE_RESULTS.reset(token)
        assert calls == withdraw_after_call
        assert wid not in results
        assert _intake_rows(path)[0]["status"] == "accepted"
        assert await index.select("a", "link", key=record_id) == []
        assert await storage.get_record(record_id) is not None
        assert await storage.read_events(0, 100) == []
    finally:
        await engine.stop()


@pytest.mark.parametrize(
    "corruption",
    [
        "record_only",
        "wrong_target",
        "wrong_name",
        "foreign_target",
        "duplicate_link",
        "zero_seq",
        "incomplete_certificate",
        "short_certificate",
        "changed_revision",
        "changed_epoch",
        "changed_record",
        "changed_digest",
    ],
)
async def test_ephemeral_ambiguous_response_refuses_unverified_current_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corruption: str
) -> None:
    """Adversarial local-store mutation is confined to this negative test."""
    path = tmp_path / "gateway-ephemeral-negative.sqlite"
    engine = await _engine(path, monkeypatch, mode="ephemeral")
    try:
        storage = engine._require_started()
        index = entity_index_store_of(storage)
        projector = engine._entity_index
        assert projector is not None
        original_append = storage.append_ephemeral_records
        original_advance = projector.advance_to
        original_get = storage.get_record
        committed: list[MemoryEvent] = []

        async def lose_after_corruption(
            event: MemoryEvent, *args: Any, **kwargs: Any
        ) -> MemoryEvent:
            accepted = await original_append(event, *args, **kwargs)
            if event.payload.get("entity_pin_precondition") is not None and not committed:
                committed.append(accepted)
                record_id = accepted.payload["record"]["record_id"]
                links = await index.select("a", "link", key=record_id)
                assert len(links) == 1
                link = links[0]
                if corruption in {
                    "record_only",
                    "wrong_target",
                    "wrong_name",
                    "foreign_target",
                    "zero_seq",
                }:
                    await index.delete("a", "link", key=record_id)
                if corruption == "wrong_target":
                    await index.put([replace(link, entity_id="ent:a:wrong")])
                elif corruption == "wrong_name":
                    await index.put([replace(link, ref="wrong-name-fingerprint")])
                elif corruption == "foreign_target":
                    await index.put([replace(link, entity_id="ent:b:foreign")])
                elif corruption == "duplicate_link":
                    await index.put([replace(link, ref="duplicate")])
                elif corruption == "zero_seq":
                    await index.put([replace(link, seq=0)])
                elif corruption in {
                    "incomplete_certificate",
                    "short_certificate",
                    "changed_revision",
                    "changed_epoch",
                }:

                    async def changed_advance(namespace: str, seq: int) -> Any:
                        receipt = await original_advance(namespace, seq)
                        if corruption == "incomplete_certificate":
                            return replace(receipt, complete=False)
                        if corruption == "short_certificate":
                            return replace(receipt, namespace_cursor=seq - 1)
                        if corruption == "changed_epoch":
                            return replace(receipt, epoch=receipt.epoch + 1)
                        return replace(
                            receipt,
                            namespace_mutation_revision=receipt.namespace_mutation_revision + 1,
                        )

                    monkeypatch.setattr(projector, "advance_to", changed_advance)
                elif corruption in {"changed_record", "changed_digest"}:
                    reads = 0

                    async def changing_record(query_id: str) -> Any:
                        nonlocal reads
                        record = await original_get(query_id)
                        if query_id == record_id:
                            reads += 1
                            if reads >= 2 and record is not None:
                                if corruption == "changed_record":
                                    return record.model_copy(
                                        update={"version": record.version + reads}
                                    )
                                return record.model_copy(
                                    update={"content": f"changed content {reads}"}
                                )
                        return record

                    monkeypatch.setattr(storage, "get_record", changing_record)
                raise PinPreconditionError("controlled ambiguous ephemeral response")
            return accepted

        monkeypatch.setattr(storage, "append_ephemeral_records", lose_after_corruption)
        with pytest.raises(PinProjectionLag):
            await engine.write(
                "Mel: I sing",
                namespace="a",
                memory_type="episodic",
                entity="Mel",
                tags=["entity_ref:new"],
            )
        assert len(committed) == 1
        assert _intake_rows(path)[0]["status"] == "accepted"
        assert _counts(path)["intake_write"] == 1
        assert await storage.read_events(0, 100) == []
    finally:
        await engine.stop()


async def test_precommit_pin_refusal_fails_without_canonical_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "gateway-precommit-refusal.sqlite"
    engine = await _engine(path, monkeypatch)
    try:
        storage = engine._require_started()
        original_append = storage.append_event

        async def reject_before_append(event: MemoryEvent) -> MemoryEvent:
            if event.payload.get("entity_pin_precondition") is not None:
                raise PinPreconditionError("controlled precommit refusal")
            return await original_append(event)

        monkeypatch.setattr(storage, "append_event", reject_before_append)
        with pytest.raises(PinPreconditionError):
            await engine.write(
                "Mel: I sing",
                namespace="a",
                memory_type="episodic",
                entity="Mel",
                tags=["entity_ref:new"],
            )
        assert _intake_rows(path)[0]["status"] == "failed"
        counts = _counts(path)
        assert counts["memory_events"] == counts["memory_records"] == 0
        assert counts["intake_write"] == 1
        assert await entity_index_store_of(storage).select("a", "link") == []
    finally:
        await engine.stop()


@pytest.mark.parametrize("error_type", [StorageError, asyncio.CancelledError])
async def test_unknown_postcommit_error_remains_accepted_for_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_type: type[BaseException]
) -> None:
    path = tmp_path / "gateway-unknown-response.sqlite"
    engine = await _engine(path, monkeypatch)
    try:
        storage = engine._require_started()
        original_append = storage.append_event
        committed: list[MemoryEvent] = []

        async def unknown_after_append(event: MemoryEvent) -> MemoryEvent:
            accepted = await original_append(event)
            if event.payload.get("entity_pin_precondition") is not None and not committed:
                committed.append(accepted)
                raise error_type("controlled unknown response")
            return accepted

        monkeypatch.setattr(storage, "append_event", unknown_after_append)
        with pytest.raises(error_type):
            await engine.write(
                "Mel: I sing",
                namespace="a",
                memory_type="episodic",
                entity="Mel",
                tags=["entity_ref:new"],
            )
        assert len(committed) == 1
        assert _intake_rows(path)[0]["status"] == "accepted"
        assert _counts(path)["intake_write"] == 1
    finally:
        await engine.stop()


@pytest.mark.parametrize("corruption", ["redacted", "missing_seal", "wrong_target", "fingerprint"])
async def test_retained_ambiguous_response_refuses_corrupted_canonical_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corruption: str
) -> None:
    """Adversarial canonical-row mutation is restricted to this local negative test."""
    path = tmp_path / "gateway-retained-negative.sqlite"
    engine = await _engine(path, monkeypatch)
    try:
        storage = engine._require_started()
        original_append = storage.append_event
        committed: list[MemoryEvent] = []

        async def corrupt_after_append(event: MemoryEvent) -> MemoryEvent:
            accepted = await original_append(event)
            if event.payload.get("entity_pin_precondition") is not None and not committed:
                committed.append(accepted)
                payload = dict(accepted.payload)
                if corruption == "redacted":
                    payload["redacted"] = True
                elif corruption == "missing_seal":
                    payload.pop("entity_pin_precondition")
                elif corruption == "wrong_target":
                    proof = dict(payload["entity_pin_precondition"])
                    proof["entity_id"] = "ent:a:other"
                    payload["entity_pin_precondition"] = proof
                fp = (
                    "invalid-fingerprint"
                    if corruption == "fingerprint"
                    else fingerprint_payload(payload)
                )
                with sqlite3.connect(path) as conn:
                    conn.execute(
                        "UPDATE memory_events SET payload = ?, fingerprint = ? WHERE event_id = ?",
                        (orjson.dumps(payload), fp, accepted.event_id),
                    )
                raise PinPreconditionError("controlled corrupted canonical response")
            return accepted

        monkeypatch.setattr(storage, "append_event", corrupt_after_append)
        with pytest.raises(PinPreconditionError):
            await engine.write(
                "Mel: I sing",
                namespace="a",
                memory_type="episodic",
                entity="Mel",
                tags=["entity_ref:new"],
            )
        assert len(committed) == 1
        assert _intake_rows(path)[0]["status"] == "accepted"
        assert _counts(path)["intake_write"] == 1
    finally:
        await engine.stop()


@pytest.mark.parametrize("mode", ["full", "ephemeral"])
@pytest.mark.parametrize("mutation", ["quarantine", "identity_change", "identity_move", "private"])
async def test_postcommit_response_refuses_changed_own_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, mutation: str
) -> None:
    """Only this adversarial control changes a local projection row after native commit."""
    path = tmp_path / "gateway-own-source-changed.sqlite"
    engine = await _engine(path, monkeypatch, mode=mode)
    try:
        storage = engine._require_started()
        append_name = "append_ephemeral_records" if mode == "ephemeral" else "append_event"
        original_append = getattr(storage, append_name)
        committed: list[MemoryEvent] = []

        async def changed_after_commit(
            event: MemoryEvent, *args: Any, **kwargs: Any
        ) -> MemoryEvent:
            accepted = await original_append(event, *args, **kwargs)
            assert isinstance(accepted, MemoryEvent)
            if event.payload.get("entity_pin_precondition") is not None and not committed:
                committed.append(accepted)
                if mode != "ephemeral":
                    await catch_up(storage, list(engine._projectors))
                record_id = accepted.payload["record"]["record_id"]
                record = await storage.get_record(record_id)
                assert record is not None
                if mutation == "identity_move":
                    with sqlite3.connect(path) as conn:
                        conn.execute(
                            "UPDATE memory_records SET namespace = ? WHERE record_id = ?",
                            ("b", record_id),
                        )
                else:
                    if mutation == "quarantine":
                        changed = record.model_copy(update={"quarantined": True})
                    elif mutation == "private":
                        changed = record.model_copy(
                            update={"tags": [*record.tags, "visibility:private"]}
                        )
                    else:
                        changed = record.model_copy(update={"content": "a different source"})
                    await storage.upsert_record(changed)
                raise PinPreconditionError("controlled response loss after own-source change")
            return accepted

        monkeypatch.setattr(storage, append_name, changed_after_commit)
        with pytest.raises((PinPreconditionError, PinProjectionLag)):
            await engine.write(
                "Mel: I sing",
                namespace="a",
                memory_type="episodic",
                entity="Mel",
                tags=["entity_ref:new"],
            )
        assert len(committed) == 1
        assert _intake_rows(path)[0]["status"] == "accepted"
        assert _counts(path)["intake_write"] == 1
    finally:
        await engine.stop()


@pytest.mark.parametrize("mode", ["full", "ephemeral"])
@pytest.mark.parametrize("state", ["hidden", "erased"])
async def test_postcommit_response_refuses_hidden_or_erased_own_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, state: str
) -> None:
    """Adversarial visibility membership is inserted only in this isolated SQLite test."""
    path = tmp_path / "gateway-own-source-hidden.sqlite"
    engine = await _engine(path, monkeypatch, mode=mode)
    try:
        storage = engine._require_started()
        append_name = "append_ephemeral_records" if mode == "ephemeral" else "append_event"
        original_append = getattr(storage, append_name)
        committed: list[MemoryEvent] = []

        async def hidden_after_commit(event: MemoryEvent, *args: Any, **kwargs: Any) -> MemoryEvent:
            accepted = await original_append(event, *args, **kwargs)
            assert isinstance(accepted, MemoryEvent)
            if event.payload.get("entity_pin_precondition") is not None and not committed:
                committed.append(accepted)
                record_id = accepted.payload["record"]["record_id"]
                with sqlite3.connect(path) as conn:
                    conn.execute(
                        "INSERT INTO record_projection_visibility "
                        "(namespace, record_id, erased, hidden) VALUES (?, ?, ?, ?)",
                        ("a", record_id, int(state == "erased"), int(state == "hidden")),
                    )
                raise PinPreconditionError("controlled response loss after source visibility")
            return accepted

        monkeypatch.setattr(storage, append_name, hidden_after_commit)
        with pytest.raises((PinPreconditionError, PinProjectionLag)):
            await engine.write(
                "Mel: I sing",
                namespace="a",
                memory_type="episodic",
                entity="Mel",
                tags=["entity_ref:new"],
            )
        assert len(committed) == 1
        assert _intake_rows(path)[0]["status"] == "accepted"
    finally:
        await engine.stop()


async def test_rolling_pruned_pin_seal_cannot_be_replaced_by_record_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "gateway-rolling-pruned.sqlite"
    engine = await _engine(path, monkeypatch, mode="rolling")
    try:
        storage = engine._require_started()
        original_append = storage.append_event
        committed: list[MemoryEvent] = []

        async def prune_after_commit(event: MemoryEvent) -> MemoryEvent:
            accepted = await original_append(event)
            if event.payload.get("entity_pin_precondition") is not None and not committed:
                committed.append(accepted)
                await catch_up(storage, list(engine._projectors))
                count = await storage.prune_events(datetime.now(UTC) + timedelta(days=1))
                assert count >= 1
                raise PinPreconditionError("controlled response loss after rolling prune")
            return accepted

        monkeypatch.setattr(storage, "append_event", prune_after_commit)
        with pytest.raises(PinPreconditionError):
            await engine.write(
                "Mel: I sing",
                namespace="a",
                memory_type="episodic",
                entity="Mel",
                tags=["entity_ref:new"],
            )
        assert len(committed) == 1
        fixed_id = committed[0].payload["record"]["record_id"]
        assert await storage.get_record(fixed_id) is not None
        assert await storage.read_events(0, 100) == []
        assert _intake_rows(path)[0]["status"] == "accepted"
    finally:
        await engine.stop()


async def test_retained_revision_movement_remains_resumable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "gateway-retained-revision.sqlite"
    engine = await _engine(path, monkeypatch)
    try:
        storage = engine._require_started()
        original_append = storage.append_event
        original_revision = storage.entity_index_revision
        committed: list[MemoryEvent] = []
        revision_reads = 0

        async def moving_revision(namespace: str) -> tuple[int, int]:
            nonlocal revision_reads
            revision_reads += 1
            epoch, revision = await original_revision(namespace)
            return epoch, revision + int(revision_reads >= 2)

        async def lose_after_current_projection(event: MemoryEvent) -> MemoryEvent:
            accepted = await original_append(event)
            if event.payload.get("entity_pin_precondition") is not None and not committed:
                committed.append(accepted)
                await catch_up(storage, list(engine._projectors))
                monkeypatch.setattr(storage, "entity_index_revision", moving_revision)
                raise PinPreconditionError("controlled ambiguous response during peer revision")
            return accepted

        monkeypatch.setattr(storage, "append_event", lose_after_current_projection)
        with pytest.raises(PinProjectionLag):
            await engine.write(
                "Mel: I sing",
                namespace="a",
                memory_type="episodic",
                entity="Mel",
                tags=["entity_ref:new"],
            )
        assert len(committed) == 1 and revision_reads >= 2
        assert _intake_rows(path)[0]["status"] == "accepted"
        assert _counts(path)["intake_write"] == 1
    finally:
        await engine.stop()
