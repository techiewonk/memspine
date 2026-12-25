"""Opt-in semantic retention acts on persisted, registry-typed claims only."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from dataclasses import asdict
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from scenario_harness import ScriptedExtractor, boot, candidate, claims, msg, send, settle, support
from sqlalchemy import update

from memspine import Engine
from memspine.exceptions import ConfigError, StorageError
from memspine.runtime.runner import DrainReport
from memspine.runtime.runner import InlineRunner as OutboxRunner
from memspine.schemas.durable.lineage import LineageEdge
from memspine.semantics.registry import SemanticRegistry, load_builtin_registry
from memspine.services.storage.graph_rebuild_port import GraphRebuildOperation
from memspine.services.storage.provider_tables import _graph_rebuilds
from memspine.services.storage.sqlite.schema import lineage
from memspine.store import lineage as lineage_store
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.rule_source_snapshot import rule_input_snapshot
from memspine.store.semantic_cap import (
    SemanticCapAttempt,
    SemanticCapCompletion,
    SemanticCapPrecondition,
    SemanticCapRecordPin,
    SemanticCapSourcePin,
    namespace_records_digest,
    semantic_cap_precondition_current,
    validate_semantic_cap_marker,
)
from memspine.trust.pipeline import erasure_state as erasure_state_module
from memspine.trust.pipeline.erasure_state import _prepare_conditional_cap
from memspine.trust.pipeline.retention import current_cap_policy_decision
from memspine.trust.semantic_retention import semantic_cap_days
from memspine.workers.inline import InlineRunner
from memspine.workers.schedule import maintenance_stage_order, sleep_stage_order
from memspine.workers.windows import WindowPipeline


async def test_contextual_property_uses_its_persisted_context_for_cap_compatibility(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    text = "Ana has 3 books."
    extractor = ScriptedExtractor()
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="has_quantity",
                subject="Ana",
                obj="3",
                object_kind="number",
                evidence=support(record, text),
                attribute_key="item_count",
                amount=Decimal("3"),
                context={"count_scope": "books"},
                cardinality_scope={
                    "attribute_key": "item_count",
                    "valid_time": "now",
                    "context": "source",
                },
            )
        ],
    )
    eng = await boot(monkeypatch, tmp_path / "rm52-context.db", extractor=extractor)
    try:
        await send(eng, [msg("m1", "Ana", text, "2026-10-01T09:00:00+00:00")])
        await settle(eng)
        [claim] = await claims(eng)
        by_id = {r.record_id: r for r in await eng._require_started().list_records("a")}
        stored = by_id[claim.record_id]
        raw = stored.fingerprint.envelope
        assert isinstance(raw, dict)
        assert raw["registry"]["property_context"] == {"count_scope": "books"}

        # None of today's contextual properties has a sensitivity label. Grant a
        # synthetic one at this lookup only to exercise the compatibility door.
        original_sensitivity = SemanticRegistry.sensitivity_for

        def labelled_quantity(
            registry: SemanticRegistry, predicate: str, attribute_key: str | None = None
        ) -> frozenset[str]:
            if predicate == "has_quantity" and attribute_key == "item_count":
                return frozenset({"location"})
            return original_sensitivity(registry, predicate, attribute_key)

        monkeypatch.setattr(SemanticRegistry, "sensitivity_for", labelled_quantity)
        assert semantic_cap_days(stored, by_id, {"location": 2}) == 2

        legacy = deepcopy(raw)
        del legacy["registry"]["property_context"]
        legacy["registry"]["cardinality_scope"]["count_scope"] = "books"
        missing_context = stored.model_copy(
            update={"fingerprint": stored.fingerprint.model_copy(update={"envelope": legacy})}
        )
        assert semantic_cap_days(missing_context, by_id, {"location": 2}) is None
    finally:
        await eng.stop()


async def test_async_window_forget_wake_waits_for_startup_cleanup_barrier(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def make_engine(**kwargs: object) -> Engine:
        write = dict(kwargs.pop("write"))
        write["window_async"] = True
        return Engine(**kwargs, write=write)

    monkeypatch.setattr("scenario_harness.Engine", make_engine)
    eng = await boot(monkeypatch, tmp_path / "rm52-window-wake.db")
    try:
        windows = eng._windows
        assert windows is not None and windows._async and windows._outbox is not None
        wakes: list[str] = []

        async def observe_drain(scope: object) -> dict[str, int]:
            wakes.append(str(scope))
            return {}

        monkeypatch.setattr(windows._outbox, "drain", observe_drain)
        windows.begin_startup_forget_cleanup()
        await windows.on_forget("a", "forgotten-source")
        await asyncio.sleep(0)
        assert wakes == []
        windows.end_startup_forget_cleanup(completed=False)
        assert wakes == []

        windows.begin_startup_forget_cleanup()
        await windows.on_forget("a", "forgotten-source")
        assert wakes == []
        windows.end_startup_forget_cleanup(completed=True)
        await asyncio.gather(*tuple(windows._wake_tasks))
        assert len(wakes) == 1
    finally:
        await eng.stop()


async def test_cap_startup_wakes_durable_window_work_only_after_readiness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    text = "Ana lives in Porto."
    extractor = ScriptedExtractor()
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="resides_in",
                subject="Ana",
                obj="Porto",
                object_entity_type="place",
                evidence=support(record, text),
            )
        ],
    )
    created: list[Engine] = []

    def make_engine(**kwargs: object) -> Engine:
        write = dict(kwargs.pop("write"))
        write["window_async"] = True
        engine = Engine(
            **kwargs,
            write=write,
            retention={"semantic_caps": {"location": 2}},
            event_log={"mode": "rolling", "retention_days": 3650},
        )
        created.append(engine)
        return engine

    monkeypatch.setattr("scenario_harness.Engine", make_engine)
    path = tmp_path / "rm52-durable-wake.db"
    eng = await boot(monkeypatch, path, extractor=extractor)
    restarted: Engine | None = None
    try:
        [source] = await send(eng, [msg("m1", "Ana", text, "2026-10-01T09:00:00+00:00")])
        await settle(eng)
        [claim] = await claims(eng)
        stored = await eng._require_started().get_record(claim.record_id)
        assert stored is not None
        assert eng._windows is not None and eng._windows._outbox is not None
        outbox = eng._windows._outbox

        async def leave_durable_work(*_args: object, **_kwargs: object) -> DrainReport:
            return DrainReport()

        monkeypatch.setattr(outbox, "drain", leave_durable_work)
        monkeypatch.setattr(outbox, "drain_through", leave_durable_work)
        await eng.ingest_messages(
            [msg("m2", "Nora", "Nora lives in Lisbon.", "2026-10-01T09:01:00+00:00")],
            namespace="a",
            session_id="s2",
            conversation_id="s2",
        )
        await eng._windows.flush("a")
        scope = eng._windows._scope("a")
        assert outbox.pending_items(scope, "window")

        async def interrupt_cleanup(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("committed cap awaiting startup cleanup")

        with monkeypatch.context() as local_patch:
            local_patch.setattr(eng, "_forget_many", interrupt_cleanup)
            with pytest.raises(RuntimeError, match="awaiting startup cleanup"):
                await eng.expire_retention(stored.recorded_at + timedelta(days=3))
        assert await eng._require_started().get_record(claim.record_id) is None
        assert await eng._require_started().get_record(source.record_id) is not None
        await eng.stop()

        observed: list[tuple[bool, int]] = []
        original_drain = OutboxRunner.drain
        original_run = InlineRunner.run

        async def observe_drain(runner: OutboxRunner, wake_scope: object = None) -> DrainReport:
            current = created[-1]
            windows = current._windows
            assert windows is not None
            if asyncio.current_task() in windows._wake_tasks:
                queued = len(runner.pending_items(windows._scope("a"), "window"))
                observed.append((current._started, queued))
                if not current._started:
                    return DrainReport()
            return await original_drain(runner, wake_scope)

        async def yield_before_prune(runner: InlineRunner, name: str, ctx: object) -> dict:
            if name == "event_log_prune":
                await asyncio.sleep(0)
            return await original_run(runner, name, ctx)

        with monkeypatch.context() as local_patch:
            local_patch.setattr(OutboxRunner, "drain", observe_drain)
            local_patch.setattr(InlineRunner, "run", yield_before_prune)
            restarted = await boot(monkeypatch, path, extractor=extractor)
            assert restarted._windows is not None
            await asyncio.gather(*tuple(restarted._windows._wake_tasks))
            assert observed and all(started and queued for started, queued in observed)
            assert restarted._windows._outbox is not None
            assert restarted._windows._outbox.pending_items(scope, "window") == []
    finally:
        if restarted is not None:
            await restarted.stop()
        else:
            await eng.stop()


async def test_empty_cap_startup_keeps_runner_before_inline_resolver(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    created: list[Engine] = []

    def make_engine(**kwargs: object) -> Engine:
        engine = Engine(**kwargs)
        created.append(engine)
        return engine

    monkeypatch.setattr("scenario_harness.Engine", make_engine)
    calls: list[str] = []
    original_start = InlineRunner.start
    original_recover = WindowPipeline.recover_inline_resolver

    async def observe_start(runner: InlineRunner) -> None:
        assert created[-1].__dict__.get("_erasure_purges", {}) == {}
        assert created[-1]._started is False
        calls.append("runner")
        await original_start(runner)

    async def observe_recover(window: WindowPipeline) -> None:
        assert created[-1]._started is False
        calls.append("resolver")
        await original_recover(window)

    with monkeypatch.context() as local_patch:
        local_patch.setattr(InlineRunner, "start", observe_start)
        local_patch.setattr(WindowPipeline, "recover_inline_resolver", observe_recover)
        eng = await boot(monkeypatch, tmp_path / "rm52-empty-startup.db")
    try:
        assert calls == ["runner", "resolver"]
        assert eng._started is True
    finally:
        await eng.stop()


async def test_public_canonical_location_claim_expires_without_erasing_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    text = "Ana lives in Porto."
    extractor = ScriptedExtractor()
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="resides_in",
                subject="Ana",
                obj="Porto",
                object_entity_type="place",
                evidence=support(record, text),
            )
        ],
    )
    monkeypatch.setattr(
        "scenario_harness.Engine",
        lambda **kwargs: Engine(
            **kwargs,
            retention={
                "classes": [{"namespace": "a", "memory_type": "semantic", "ttl_days": 30}],
                "semantic_caps": {"location": 2},
            },
            audit={"actions": True},
        ),
    )
    eng = await boot(monkeypatch, tmp_path / "rm52-public.db", extractor=extractor)
    try:
        [source] = await send(eng, [msg("m1", "Ana", text, "2026-10-01T09:00:00+00:00")])
        await settle(eng)
        [claim] = await claims(eng)
        stored = await eng._require_started().get_record(claim.record_id)
        assert stored is not None
        raw = stored.fingerprint.envelope
        assert isinstance(raw, dict)
        assert raw["record_id"] in (None, stored.record_id)
        assert raw["registry"]["predicate"] == "resides_in"
        assert raw["registry"]["registry_digest"] == load_builtin_registry().digest
        assert load_builtin_registry().sensitivity_for("resides_in") == {"location"}
        ctx = eng._pipeline_ctx()
        assert "retention_expire" in sleep_stage_order(ctx)
        assert "retention_expire" in maintenance_stage_order(ctx)
        assert (await eng.sleep())["retention_expire"]["status"] == "ok"

        storage = eng._require_started()
        by_id = {r.record_id: r for r in await storage.list_records("a")}
        assert semantic_cap_days(stored, by_id, {"location": 2}) == 2
        assert semantic_cap_days(stored, by_id, {}) is None
        event_head = await storage.event_head_seq()
        records_cursor = await storage.get_offset("records")
        assert records_cursor >= event_head
        policy_decision = current_cap_policy_decision(
            eng, stored, by_id, stored.recorded_at + timedelta(days=3)
        )
        precondition = SemanticCapPrecondition.prepare(
            target=stored,
            sources=(SemanticCapSourcePin.of(source, rule_input_snapshot(source)),),
            affected_ids=(stored.record_id,),
            affected=(SemanticCapRecordPin.of(stored),),
            namespace_records_digest=namespace_records_digest(by_id),
            lineage_seed_ids=(),
            lineage_digest=None,
            event_head_seq=event_head,
            records_cursor=records_cursor,
            planned_at=stored.recorded_at + timedelta(days=3),
            cap_days=2,
            config_caps=(("location", 2),),
            policy_holds=(("semantic", ()),),
            policy_decision=policy_decision,
        )
        assert semantic_cap_precondition_current(
            precondition,
            by_id,
            event_head_seq=event_head,
            records_cursor=records_cursor,
            config_caps={"location": 2},
            policy_holds=(("semantic", ()),),
            policy_decision=policy_decision,
            current_namespace_digest=namespace_records_digest(by_id),
            current_lineage_digest=None,
        )
        changed_source = source.model_copy(update={"consent_tags": ["different"]})
        assert not semantic_cap_precondition_current(
            precondition,
            {**by_id, source.record_id: changed_source},
            event_head_seq=event_head,
            records_cursor=records_cursor,
            config_caps={"location": 2},
            policy_holds=(("semantic", ()),),
            policy_decision=policy_decision,
            current_namespace_digest=namespace_records_digest(
                {**by_id, source.record_id: changed_source}
            ),
            current_lineage_digest=None,
        )
        assert not semantic_cap_precondition_current(
            precondition,
            by_id,
            event_head_seq=event_head + 1,
            records_cursor=records_cursor,
            config_caps={"location": 2},
            policy_holds=(("semantic", ()),),
            policy_decision=policy_decision,
            current_namespace_digest=namespace_records_digest(by_id),
            current_lineage_digest=None,
        )
        completion = SemanticCapCompletion(intake_record_ids=(stored.record_id,))
        marker = MemoryEvent(
            event_id=precondition.operation_id,
            kind=EventKind.MARKER,
            namespace="a",
            payload={
                "marker": "erasure_manifest",
                "manifest": {
                    "manifest_id": precondition.manifest_id,
                    "scope": {"tenant": "a", "owner": "a"},
                    "erasure_generation": 1,
                    "erased_at": (stored.recorded_at + timedelta(days=3)).isoformat(),
                    "reason_code": "retention",
                    "ids": {"record_ids": [stored.record_id]},
                },
                "hidden": [],
                "queue": [],
                "conditional_semantic_cap": {
                    "operation_id": precondition.operation_id,
                    "input_digest": precondition.input_digest,
                    "event_head_seq": event_head,
                    "intake_record_ids": [stored.record_id],
                    "unmapped_messages": [],
                    "unlinked_record_ids": [],
                },
            },
        )
        validate_semantic_cap_marker(precondition, marker, completion)
        forged_marker = marker.model_copy(
            update={
                "payload": {
                    **marker.payload,
                    "manifest": {
                        **marker.payload["manifest"],
                        "ids": {"record_ids": [stored.record_id, source.record_id]},
                    },
                }
            }
        )
        with pytest.raises(ValueError):
            validate_semantic_cap_marker(precondition, forged_marker, completion)
        prepared = await _prepare_conditional_cap(
            eng,
            storage,
            "a",
            stored.record_id,
            SemanticCapAttempt(
                target=SemanticCapRecordPin.of(stored),
                event_head_seq=event_head,
                records_cursor=records_cursor,
                planned_at=stored.recorded_at + timedelta(days=3),
            ),
        )
        assert prepared is not None
        assert prepared.audit is not None
        validate_semantic_cap_marker(
            prepared.precondition, prepared.event, prepared.completion, prepared.audit
        )
        assert await storage.event_head_seq() == event_head
        forged_tags = source.model_copy(
            update={
                "tags": [*source.tags, "sensitivity:location", "predicate:resides_in"],
                "attribute": "resides_in",
            }
        )
        assert semantic_cap_days(forged_tags, by_id, {"location": 2}) is None
        for path, value in (
            (("registry", "registry_digest"), "f" * 64),
            (("registry", "predicate_version"), 99),
            (("registry", "predicate"), "visited"),
            (("registry", "attribute_key"), "contact_channel"),
            (("assertion_key", "rel"), "visited"),
            (("scope", "owner"), "other"),
            (("record_id",), "foreign-record"),
            (("source_binding_hash",), "0" * 16),
            (("producer", "kind"), "model"),
            (("evidence", 0, "turn", "source_version"), 99),
        ):
            invalid = deepcopy(raw)
            node = invalid
            for key in path[:-1]:
                node = node[key]
            node[path[-1]] = value
            changed = stored.model_copy(
                update={"fingerprint": stored.fingerprint.model_copy(update={"envelope": invalid})}
            )
            assert semantic_cap_days(changed, by_id, {"location": 2}) is None, path
        malformed = stored.model_copy(
            update={"fingerprint": stored.fingerprint.model_copy(update={"envelope": {}})}
        )
        assert semantic_cap_days(malformed, by_id, {"location": 2}) is None
        foreign_source = source.model_copy(update={"namespace": "other"})
        assert (
            semantic_cap_days(stored, {**by_id, source.record_id: foreign_source}, {"location": 2})
            is None
        )

        original_get = storage.get_record
        stale_raw = deepcopy(raw)
        stale_raw["registry"]["registry_digest"] = "f" * 64
        stale = stored.model_copy(
            update={"fingerprint": stored.fingerprint.model_copy(update={"envelope": stale_raw})}
        )

        async def stale_at_recheck(record_id: str):
            return stale if record_id == stored.record_id else await original_get(record_id)

        with monkeypatch.context() as local_patch:
            local_patch.setattr(storage, "get_record", stale_at_recheck)
            skipped = await eng.expire_retention(stored.recorded_at + timedelta(days=3))
            assert skipped["expired"] == 0
        assert await storage.get_record(claim.record_id) is not None

        result = await eng.expire_retention(stored.recorded_at + timedelta(days=3))
        assert result["expired"] == 1
        assert await eng._require_started().get_record(claim.record_id) is None
        assert await eng._require_started().get_record(source.record_id) is not None
        assert await claims(eng) == []
        assert claim.record_id not in {
            record.record_id for record, _score in await eng.search("Ana Porto", namespace="a")
        }
        await eng.rebuild()
        assert await claims(eng) == []
    finally:
        await eng.stop()


async def test_source_correction_between_cap_recheck_and_forget_does_not_erase_stale_claim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    text = "Ana lives in Porto."
    extractor = ScriptedExtractor()
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="resides_in",
                subject="Ana",
                obj="Porto",
                object_entity_type="place",
                evidence=support(record, text),
            )
        ],
    )
    monkeypatch.setattr(
        "scenario_harness.Engine",
        lambda **kwargs: Engine(**kwargs, retention={"semantic_caps": {"location": 2}}),
    )
    eng = await boot(monkeypatch, tmp_path / "rm52-race.db", extractor=extractor)
    try:
        [source] = await send(eng, [msg("m1", "Ana", text, "2026-10-01T09:00:00+00:00")])
        await settle(eng)
        [claim] = await claims(eng)
        storage = eng._require_started()
        original_forget = eng.forget

        async def late_correct(record_id: str, **kwargs: object) -> object:
            await eng.correct(source.record_id, "Ana lives in Lisbon.", namespace="a")
            current = await storage.get_record(claim.record_id)
            assert current is not None
            by_id = {r.record_id: r for r in await storage.list_records("a")}
            assert semantic_cap_days(current, by_id, {"location": 2}) is None
            return await original_forget(record_id, **kwargs)

        with monkeypatch.context() as local_patch:
            local_patch.setattr(eng, "forget", late_correct)
            result = await eng.expire_retention(
                (await storage.get_record(claim.record_id)).recorded_at + timedelta(days=3)
            )
        assert result["expired"] == 0
        assert await storage.get_record(claim.record_id) is not None
    finally:
        await eng.stop()


async def test_second_engine_correction_after_cap_proposal_is_native_stale(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    text = "Ana lives in Porto."
    extractor = ScriptedExtractor()
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="resides_in",
                subject="Ana",
                obj="Porto",
                object_entity_type="place",
                evidence=support(record, text),
            )
        ],
    )
    monkeypatch.setattr(
        "scenario_harness.Engine",
        lambda **kwargs: Engine(**kwargs, retention={"semantic_caps": {"location": 2}}),
    )
    path = tmp_path / "rm52-two-client.db"
    eng = await boot(monkeypatch, path, extractor=extractor)
    other: Engine | None = None
    try:
        [source] = await send(eng, [msg("m1", "Ana", text, "2026-10-01T09:00:00+00:00")])
        await settle(eng)
        [claim] = await claims(eng)
        other = await boot(monkeypatch, path, extractor=extractor)
        storage = eng._require_started()
        target = await storage.get_record(claim.record_id)
        assert target is not None
        head = await storage.event_head_seq()
        prepared = await _prepare_conditional_cap(
            eng,
            storage,
            "a",
            target.record_id,
            SemanticCapAttempt(
                SemanticCapRecordPin.of(target),
                head,
                await storage.get_offset("records"),
                target.recorded_at + timedelta(days=3),
            ),
        )
        assert prepared is not None
        await other.correct(source.record_id, "Ana lives in Lisbon.", namespace="a")
        changed_head = await storage.event_head_seq()
        assert changed_head > head
        receipt = await storage.accept_semantic_cap_erasure(
            prepared.precondition,
            prepared.event,
            prepared.completion,
            prepared.audit,
            current_caps=eng.config.retention.semantic_caps,
            current_policy_holds=prepared.precondition.policy_holds,
            current_policy_decision=prepared.precondition.policy_decision,
        )
        assert receipt.status == "stale"
        assert await storage.event_head_seq() == changed_head
        assert await storage.get_record(claim.record_id) is not None
        assert all(
            event.event_id != prepared.event.event_id
            for event in await storage.read_events(after_seq=head)
        )
    finally:
        if other is not None:
            await other.stop()
        await eng.stop()


async def test_committed_unfolded_correction_head_blocks_native_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    text = "Ana lives in Porto."
    extractor = ScriptedExtractor()
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="resides_in",
                subject="Ana",
                obj="Porto",
                object_entity_type="place",
                evidence=support(record, text),
            )
        ],
    )
    monkeypatch.setattr(
        "scenario_harness.Engine",
        lambda **kwargs: Engine(**kwargs, retention={"semantic_caps": {"location": 2}}),
    )
    path = tmp_path / "rm52-unfolded-head.db"
    eng = await boot(monkeypatch, path, extractor=extractor)
    other: Engine | None = None
    try:
        [source] = await send(eng, [msg("m1", "Ana", text, "2026-10-01T09:00:00+00:00")])
        await settle(eng)
        [claim] = await claims(eng)
        other = await boot(monkeypatch, path, extractor=extractor)
        storage = eng._require_started()
        target = await storage.get_record(claim.record_id)
        assert target is not None
        head = await storage.event_head_seq()
        cursor = await storage.get_offset("records")
        prepared = await _prepare_conditional_cap(
            eng,
            storage,
            "a",
            target.record_id,
            SemanticCapAttempt(
                SemanticCapRecordPin.of(target),
                head,
                cursor,
                target.recorded_at + timedelta(days=3),
            ),
        )
        assert prepared is not None
        records_projector = next(p for p in other._projectors if p.name == "records")

        async def stop_after_commit(_event: MemoryEvent) -> None:
            raise RuntimeError("injected failure after canonical append")

        with monkeypatch.context() as local_patch:
            local_patch.setattr(records_projector, "apply", stop_after_commit)
            with pytest.raises(RuntimeError, match="injected failure"):
                await other.correct(source.record_id, "Ana lives in Lisbon.", namespace="a")
        assert await storage.event_head_seq() > head
        assert await storage.get_offset("records") == cursor
        assert await storage.get_record(source.record_id) is not None
        receipt = await storage.accept_semantic_cap_erasure(
            prepared.precondition,
            prepared.event,
            prepared.completion,
            prepared.audit,
            current_caps=eng.config.retention.semantic_caps,
            current_policy_holds=prepared.precondition.policy_holds,
            current_policy_decision=prepared.precondition.policy_decision,
        )
        assert receipt.status == "stale"
        assert await storage.get_record(claim.record_id) is not None
    finally:
        if other is not None:
            await other.stop()
        await eng.stop()


@pytest.mark.parametrize("change", ["source_consent", "claim_envelope", "config_cap"])
async def test_current_row_or_policy_change_blocks_native_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: str
) -> None:
    text = "Ana lives in Porto."
    extractor = ScriptedExtractor()
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="resides_in",
                subject="Ana",
                obj="Porto",
                object_entity_type="place",
                evidence=support(record, text),
            )
        ],
    )
    monkeypatch.setattr(
        "scenario_harness.Engine",
        lambda **kwargs: Engine(**kwargs, retention={"semantic_caps": {"location": 2}}),
    )
    path = tmp_path / f"rm52-current-row-{change}.db"
    eng = await boot(monkeypatch, path, extractor=extractor)
    other: Engine | None = None
    try:
        [source] = await send(eng, [msg("m1", "Ana", text, "2026-10-01T09:00:00+00:00")])
        await settle(eng)
        [claim] = await claims(eng)
        if change == "config_cap":
            with monkeypatch.context() as local_patch:
                local_patch.setattr(
                    "scenario_harness.Engine",
                    lambda **kwargs: Engine(**kwargs, retention={"semantic_caps": {"location": 3}}),
                )
                other = await boot(local_patch, path, extractor=extractor)
        else:
            other = await boot(monkeypatch, path, extractor=extractor)
        storage = eng._require_started()
        target = await storage.get_record(claim.record_id)
        assert target is not None
        head = await storage.event_head_seq()
        prepared = await _prepare_conditional_cap(
            eng,
            storage,
            "a",
            claim.record_id,
            SemanticCapAttempt(
                SemanticCapRecordPin.of(target),
                head,
                await storage.get_offset("records"),
                target.recorded_at + timedelta(days=3),
            ),
        )
        assert prepared is not None
        if change == "source_consent":
            changed = source.model_copy(update={"consent_tags": ["changed"]})
        elif change == "claim_envelope":
            envelope = deepcopy(target.fingerprint.envelope)
            assert isinstance(envelope, dict)
            envelope["registry"]["registry_digest"] = "0" * 64
            changed = target.model_copy(
                update={"fingerprint": target.fingerprint.model_copy(update={"envelope": envelope})}
            )
        else:
            changed = None
        if changed is not None:
            assert changed.version == (
                source.version if change == "source_consent" else target.version
            )
            await other._require_started().upsert_record(changed)
        assert await storage.event_head_seq() == head
        current_rows = {row.record_id: row for row in await storage.list_records("a")}
        current_engine = other if change == "config_cap" else eng
        native = other._require_started() if change == "config_cap" else storage
        receipt = await native.accept_semantic_cap_erasure(
            prepared.precondition,
            prepared.event,
            prepared.completion,
            prepared.audit,
            current_caps=current_engine.config.retention.semantic_caps,
            current_policy_holds=prepared.precondition.policy_holds,
            current_policy_decision=current_cap_policy_decision(
                current_engine,
                current_rows[claim.record_id],
                current_rows,
                target.recorded_at + timedelta(days=3),
            ),
        )
        assert receipt.status == "stale"
        assert await storage.get_record(claim.record_id) is not None
        assert await storage.get_record(source.record_id) is not None
    finally:
        if other is not None:
            await other.stop()
        await eng.stop()


@pytest.mark.parametrize("change", ["add", "delete", "metadata"])
async def test_second_engine_lineage_change_blocks_native_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: str
) -> None:
    text = "Ana lives in Porto."
    extractor = ScriptedExtractor()
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="resides_in",
                subject="Ana",
                obj="Porto",
                object_entity_type="place",
                evidence=support(record, text),
            )
        ],
    )
    monkeypatch.setattr(
        "scenario_harness.Engine",
        lambda **kwargs: Engine(**kwargs, retention={"semantic_caps": {"location": 2}}),
    )
    path = tmp_path / f"rm52-lineage-{change}.db"
    eng = await boot(monkeypatch, path, extractor=extractor, lineage_table=True)
    other: Engine | None = None
    try:
        [source] = await send(eng, [msg("m1", "Ana", text, "2026-10-01T09:00:00+00:00")])
        await settle(eng)
        [claim] = await claims(eng)
        other = await boot(monkeypatch, path, extractor=extractor, lineage_table=True)
        storage = eng._require_started()
        target = await storage.get_record(claim.record_id)
        assert target is not None
        head = await storage.event_head_seq()
        prepared = await _prepare_conditional_cap(
            eng,
            storage,
            "a",
            target.record_id,
            SemanticCapAttempt(
                SemanticCapRecordPin.of(target),
                head,
                await storage.get_offset("records"),
                target.recorded_at + timedelta(days=3),
            ),
        )
        assert prepared is not None and prepared.precondition.lineage_digest is not None
        other_storage = other._require_started()
        if change == "add":
            [control] = await send(
                eng, [msg("m2", "Ana", "Ana visited Oslo.", "2026-10-01T10:00:00+00:00")]
            )
            # Replan after the control WRITE, then mutate only the lineage table.
            head = await storage.event_head_seq()
            target = await storage.get_record(claim.record_id)
            assert target is not None
            prepared = await _prepare_conditional_cap(
                eng,
                storage,
                "a",
                target.record_id,
                SemanticCapAttempt(
                    SemanticCapRecordPin.of(target),
                    head,
                    await storage.get_offset("records"),
                    target.recorded_at + timedelta(days=3),
                ),
            )
            assert prepared is not None
            changed = await other_storage.add_lineage(
                [LineageEdge(child=control.record_id, parent=claim.record_id, role="support")],
                namespace="a",
            )
        elif change == "delete":
            existing = await storage.lineage_parents([claim.record_id])
            assert existing[claim.record_id]
            changed = await other_storage.delete_lineage(existing[claim.record_id][:1])
        else:
            existing = await storage.lineage_parents([claim.record_id])
            assert existing[claim.record_id]
            edge = existing[claim.record_id][0]
            async with other_storage._client.engine.begin() as connection:
                changed = int(
                    (
                        await connection.execute(
                            update(lineage)
                            .where(
                                lineage.c.child_id == edge.child,
                                lineage.c.parent_id == edge.parent,
                                lineage.c.role == edge.role,
                            )
                            .values(namespace="changed-metadata")
                        )
                    ).rowcount
                    or 0
                )
        assert changed == 1
        assert await storage.event_head_seq() == head
        receipt = await storage.accept_semantic_cap_erasure(
            prepared.precondition,
            prepared.event,
            prepared.completion,
            prepared.audit,
            current_caps=eng.config.retention.semantic_caps,
            current_policy_holds=prepared.precondition.policy_holds,
            current_policy_decision=prepared.precondition.policy_decision,
        )
        assert receipt.status == "stale"
        assert await storage.get_record(claim.record_id) is not None
        assert await storage.get_record(source.record_id) is not None
    finally:
        if other is not None:
            await other.stop()
        await eng.stop()


async def test_lineage_snapshot_ignores_unrelated_rows_and_refuses_wide_closure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    text = "Ana lives in Porto."
    extractor = ScriptedExtractor()
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="resides_in",
                subject="Ana",
                obj="Porto",
                object_entity_type="place",
                evidence=support(record, text),
            )
        ],
    )
    monkeypatch.setattr(
        "scenario_harness.Engine",
        lambda **kwargs: Engine(**kwargs, retention={"semantic_caps": {"location": 2}}),
    )
    eng = await boot(
        monkeypatch,
        tmp_path / "rm52-lineage-bound.db",
        extractor=extractor,
        lineage_table=True,
    )
    try:
        [source] = await send(eng, [msg("m1", "Ana", text, "2026-10-01T09:00:00+00:00")])
        await settle(eng)
        [claim] = await claims(eng)
        storage = eng._require_started()
        original_limit = lineage_store.SEMANTIC_CAP_LINEAGE_MAX_EDGES
        monkeypatch.setattr(lineage_store, "SEMANTIC_CAP_LINEAGE_MAX_EDGES", 2)
        await storage.add_lineage(
            [
                LineageEdge(child=f"unrelated-{i}", parent=f"other-{i}", role="support")
                for i in range(20)
            ],
            namespace="b",
        )
        snapshot = await storage.lineage_snapshot((claim.record_id,), "a")
        assert len(snapshot.edges) == 1
        assert snapshot.edges[0].parent == source.record_id
        head = await storage.event_head_seq()
        await storage.add_lineage(
            [
                LineageEdge(child=f"reachable-{i}", parent=claim.record_id, role="support")
                for i in range(3)
            ],
            namespace="a",
        )
        with pytest.raises(ValueError, match="complete-read budget"):
            await storage.lineage_snapshot((claim.record_id,), "a")
        target = await storage.get_record(claim.record_id)
        assert target is not None
        prepared = await _prepare_conditional_cap(
            eng,
            storage,
            "a",
            claim.record_id,
            SemanticCapAttempt(
                SemanticCapRecordPin.of(target),
                head,
                await storage.get_offset("records"),
                target.recorded_at + timedelta(days=3),
            ),
        )
        assert prepared is None
        assert await storage.event_head_seq() == head
        assert await storage.get_record(claim.record_id) is not None
        monkeypatch.setattr(lineage_store, "SEMANTIC_CAP_LINEAGE_MAX_EDGES", original_limit)
        await storage.add_lineage(
            [
                LineageEdge(
                    child=claim.record_id if i == 0 else f"deep-{i}",
                    parent=f"deep-{i + 1}",
                    role="support",
                )
                for i in range(33)
            ],
            namespace="a",
        )
        with pytest.raises(ValueError, match="certified depth"):
            await storage.lineage_snapshot((claim.record_id,), "a")
        assert await storage.event_head_seq() == head
    finally:
        await eng.stop()


@pytest.mark.parametrize("startup_failure", ["none", "cleanup", "incomplete", "cancel"])
async def test_committed_cap_cleanup_replays_from_id_only_manifest_after_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, startup_failure: str
) -> None:
    text = "Ana lives in Porto."
    extractor = ScriptedExtractor()
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="resides_in",
                subject="Ana",
                obj="Porto",
                object_entity_type="place",
                evidence=support(record, text),
            )
        ],
    )
    created: list[Engine] = []

    def make_engine(**kwargs: object) -> Engine:
        engine = Engine(**kwargs, retention={"semantic_caps": {"location": 2}})
        created.append(engine)
        return engine

    monkeypatch.setattr("scenario_harness.Engine", make_engine)
    path = tmp_path / "rm52-commit-cleanup-restart.db"
    eng = await boot(monkeypatch, path, extractor=extractor)
    restarted: Engine | None = None
    try:
        [source] = await send(eng, [msg("m1", "Ana", text, "2026-10-01T09:00:00+00:00")])
        await settle(eng)
        [claim] = await claims(eng)
        stored = await eng._require_started().get_record(claim.record_id)
        assert stored is not None

        async def fail_after_native_acceptance(*_args, **_kwargs) -> None:
            raise RuntimeError("injected committed cleanup interruption")

        with monkeypatch.context() as local_patch:
            local_patch.setattr(eng, "_forget_many", fail_after_native_acceptance)
            with pytest.raises(RuntimeError, match="committed cleanup interruption"):
                await eng.expire_retention(stored.recorded_at + timedelta(days=3))
        storage = eng._require_started()
        assert await storage.get_record(claim.record_id) is None
        manifests = [
            event
            for event in await storage.read_events(after_seq=0)
            if event.kind is EventKind.MARKER
            and event.payload.get("marker") == "erasure_manifest"
            and "conditional_semantic_cap" in event.payload
        ]
        assert len(manifests) == 1
        manifest_id = manifests[0].payload["manifest"]["manifest_id"]
        assert eng.erasure_status()["purges"][manifest_id]["state"] == "pending"
        await eng.stop()

        if startup_failure != "none":
            started: list[bool] = []
            recovered: list[bool] = []
            original_start = InlineRunner.start
            original_recover = WindowPipeline.recover_inline_resolver

            async def observe_start(runner: InlineRunner) -> None:
                started.append(True)
                await original_start(runner)

            async def observe_recover(window: WindowPipeline) -> None:
                recovered.append(True)
                await original_recover(window)

            async def fail_cleanup(*_args: object) -> None:
                if startup_failure == "cancel":
                    raise asyncio.CancelledError("injected startup cleanup cancellation")
                raise RuntimeError("injected startup cleanup failure")

            async def incomplete_purge(*_args: object) -> None:
                return None

            with monkeypatch.context() as local_patch:
                local_patch.setattr(InlineRunner, "start", observe_start)
                local_patch.setattr(WindowPipeline, "recover_inline_resolver", observe_recover)
                if startup_failure == "incomplete":
                    local_patch.setattr(erasure_state_module, "_run_purge", incomplete_purge)
                else:
                    local_patch.setattr(
                        erasure_state_module, "_replay_conditional_cleanup", fail_cleanup
                    )
                error = asyncio.CancelledError if startup_failure == "cancel" else RuntimeError
                with pytest.raises(error):
                    await boot(monkeypatch, path, extractor=extractor)
            assert not started and not recovered
            assert created[-1]._started is False

        restarted = await boot(monkeypatch, path, extractor=extractor)
        assert restarted.erasure_status()["purges"][manifest_id]["state"] == "done"
        assert await restarted.erasure_resume_purges() == []
        assert restarted.erasure_status()["purges"][manifest_id]["state"] == "done"
        assert await restarted._require_started().get_record(claim.record_id) is None
        assert await restarted._require_started().get_record(source.record_id) is not None
        assert await claims(restarted) == []
        after = await restarted._require_started().read_events(after_seq=0)
        assert (
            sum(
                event.kind is EventKind.MARKER
                and event.payload.get("marker") == "erasure_manifest"
                and event.payload["manifest"]["manifest_id"] == manifest_id
                for event in after
            )
            == 1
        )
    finally:
        if restarted is not None:
            await restarted.stop()
        else:
            await eng.stop()


async def test_new_durable_graph_rebuild_without_event_append_blocks_native_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    text = "Ana lives in Porto."
    extractor = ScriptedExtractor()
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="resides_in",
                subject="Ana",
                obj="Porto",
                object_entity_type="place",
                evidence=support(record, text),
            )
        ],
    )
    monkeypatch.setattr(
        "scenario_harness.Engine",
        lambda **kwargs: Engine(**kwargs, retention={"semantic_caps": {"location": 2}}),
    )
    eng = await boot(monkeypatch, tmp_path / "rm52-graph-journal-race.db", extractor=extractor)
    try:
        [source] = await send(eng, [msg("m1", "Ana", text, "2026-10-01T09:00:00+00:00")])
        await settle(eng)
        [claim] = await claims(eng)
        storage = eng._require_started()
        target = await storage.get_record(claim.record_id)
        assert target is not None
        head = await storage.event_head_seq()
        prepared = await _prepare_conditional_cap(
            eng,
            storage,
            "a",
            claim.record_id,
            SemanticCapAttempt(
                SemanticCapRecordPin.of(target),
                head,
                await storage.get_offset("records"),
                target.recorded_at + timedelta(days=3),
            ),
        )
        assert prepared is not None and prepared.precondition.graph_fence is not None
        route = eng._graph_route
        port = eng._graph_routes
        assert route is not None and port is not None
        first = GraphRebuildOperation(
            operation_id="rm52-new-graph-copy",
            deployment_id=route.deployment_id,
            source=route,
            target_generation_id="rm52-private-target",
            state="preparing",
            revision=1,
        )
        await port.save_rebuild(first, expected_revision=None)
        assert await storage.event_head_seq() == head
        receipt = await storage.accept_semantic_cap_erasure(
            prepared.precondition,
            prepared.event,
            prepared.completion,
            prepared.audit,
            current_caps=eng.config.retention.semantic_caps,
            current_policy_holds=prepared.precondition.policy_holds,
            current_policy_decision=prepared.precondition.policy_decision,
        )
        assert receipt.status == "stale"
        assert await storage.get_record(claim.record_id) is not None
        assert await storage.get_record(source.record_id) is not None
        second = GraphRebuildOperation(
            operation_id="rm52-second-graph-copy",
            deployment_id=route.deployment_id,
            source=route,
            target_generation_id="rm52-second-private",
            state="preparing",
            revision=1,
        )
        with pytest.raises(ConfigError, match="prior generation cleanup"):
            await port.save_rebuild(second, expected_revision=None)
        # Corrupt inventory injection: the ordinary route API refuses this
        # state, and cap preparation must fail before any erasure side effect.
        async with storage._client.engine.begin() as connection:
            await connection.execute(
                _graph_rebuilds.insert().values(
                    operation_id=second.operation_id,
                    deployment_id=second.deployment_id,
                    schema_version=1,
                    revision=second.revision,
                    state=second.state,
                    payload=asdict(second),
                )
            )
        with pytest.raises(ConfigError, match="multiple retained copies"):
            await _prepare_conditional_cap(
                eng,
                storage,
                "a",
                claim.record_id,
                SemanticCapAttempt(
                    SemanticCapRecordPin.of(target),
                    head,
                    await storage.get_offset("records"),
                    target.recorded_at + timedelta(days=3),
                ),
            )
        assert await storage.event_head_seq() == head
        assert await storage.get_record(claim.record_id) is not None
    finally:
        await eng.stop()


async def test_audit_sidecar_failure_rolls_back_manifest_fences_and_fold(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    text = "Ana lives in Porto."
    extractor = ScriptedExtractor()
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="resides_in",
                subject="Ana",
                obj="Porto",
                object_entity_type="place",
                evidence=support(record, text),
            )
        ],
    )
    monkeypatch.setattr(
        "scenario_harness.Engine",
        lambda **kwargs: Engine(
            **kwargs,
            retention={"semantic_caps": {"location": 2}},
            audit={"actions": True},
        ),
    )
    eng = await boot(monkeypatch, tmp_path / "rm52-audit-rollback.db", extractor=extractor)
    try:
        [source] = await send(eng, [msg("m1", "Ana", text, "2026-10-01T09:00:00+00:00")])
        await settle(eng)
        [claim] = await claims(eng)
        storage = eng._require_started()
        target = await storage.get_record(claim.record_id)
        assert target is not None
        head = await storage.event_head_seq()
        cursor = await storage.get_offset("records")
        original_insert = storage._event_insert

        def reject_sidecar(event: MemoryEvent):
            if event.event_id.endswith(":audit"):
                raise RuntimeError("injected audit insert failure")
            return original_insert(event)

        with monkeypatch.context() as local_patch:
            local_patch.setattr(storage, "_event_insert", reject_sidecar)
            with pytest.raises(RuntimeError, match="audit insert failure"):
                await eng.expire_retention(target.recorded_at + timedelta(days=3))
        assert await storage.event_head_seq() == head
        assert await storage.get_offset("records") == cursor
        assert await storage.get_record(claim.record_id) is not None
        assert await storage.get_record(source.record_id) is not None
        assert not [
            event
            for event in await storage.read_events(after_seq=head)
            if event.payload.get("marker") == "erasure_manifest"
        ]
        assert (await eng.expire_retention(target.recorded_at + timedelta(days=3)))["expired"] == 1
        assert await storage.get_record(claim.record_id) is None
    finally:
        await eng.stop()


async def test_lost_native_commit_response_reconciles_one_manifest_and_audit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    text = "Ana lives in Porto."
    extractor = ScriptedExtractor()
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="resides_in",
                subject="Ana",
                obj="Porto",
                object_entity_type="place",
                evidence=support(record, text),
            )
        ],
    )
    monkeypatch.setattr(
        "scenario_harness.Engine",
        lambda **kwargs: Engine(
            **kwargs,
            retention={"semantic_caps": {"location": 2}},
            audit={"actions": True},
        ),
    )
    eng = await boot(monkeypatch, tmp_path / "rm52-unknown-commit.db", extractor=extractor)
    try:
        [source] = await send(eng, [msg("m1", "Ana", text, "2026-10-01T09:00:00+00:00")])
        await settle(eng)
        [claim] = await claims(eng)
        storage = eng._require_started()
        target = await storage.get_record(claim.record_id)
        assert target is not None
        original_committed = storage._records_committed
        failed = False

        def lose_response(view):
            nonlocal failed
            if not failed:
                failed = True
                raise RuntimeError("injected lost commit response")
            return original_committed(view)

        with monkeypatch.context() as local_patch:
            local_patch.setattr(storage, "_records_committed", lose_response)
            result = await eng.expire_retention(target.recorded_at + timedelta(days=3))
        assert failed and result["expired"] == 0
        assert await storage.get_record(claim.record_id) is None
        assert await storage.get_record(source.record_id) is not None
        events = await storage.read_events(after_seq=0)
        manifests = [
            event
            for event in events
            if event.kind is EventKind.MARKER
            and event.payload.get("marker") == "erasure_manifest"
            and "conditional_semantic_cap" in event.payload
        ]
        assert len(manifests) == 1
        assert (
            sum(
                event.kind is EventKind.MARKER and event.payload.get("marker") == "audit_chain"
                for event in events
            )
            == 1
        )
        assert (await eng.expire_retention(target.recorded_at + timedelta(days=3)))["expired"] == 0
    finally:
        await eng.stop()


async def test_committed_cap_projector_failure_replays_cleanup_after_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    text = "Ana lives in Porto."
    extractor = ScriptedExtractor()
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="resides_in",
                subject="Ana",
                obj="Porto",
                object_entity_type="place",
                evidence=support(record, text),
            )
        ],
    )
    created: list[Engine] = []

    def make_engine(**kwargs: object) -> Engine:
        engine = Engine(
            **kwargs,
            retention={"semantic_caps": {"location": 2}},
            offline={"session_close": True, "profile_card": True},
        )
        created.append(engine)
        return engine

    monkeypatch.setattr("scenario_harness.Engine", make_engine)
    path = tmp_path / "rm52-projector-restart.db"
    eng = await boot(monkeypatch, path, extractor=extractor)
    restarted: Engine | None = None
    try:
        [source] = await send(eng, [msg("m1", "Ana", text, "2026-10-01T09:00:00+00:00")])
        await settle(eng)
        [claim] = await claims(eng)
        storage = eng._require_started()
        target = await storage.get_record(claim.record_id)
        assert target is not None
        projector = next(p for p in eng._projectors if p.name != "records")
        original_apply = projector.apply

        async def reject_committed_manifest(event: MemoryEvent) -> None:
            if "conditional_semantic_cap" in event.payload:
                raise RuntimeError("injected postcommit projector failure")
            await original_apply(event)

        with monkeypatch.context() as local_patch:
            local_patch.setattr(projector, "apply", reject_committed_manifest)
            with pytest.raises(RuntimeError, match="postcommit projector failure"):
                await eng.expire_retention(target.recorded_at + timedelta(days=3))
        assert await storage.get_record(claim.record_id) is None
        assert await storage.get_record(source.record_id) is not None
        await eng.stop()

        resolver_entry: list[tuple[bool, tuple[str, ...]]] = []
        runner_entry: list[tuple[bool, tuple[str, ...]]] = []
        original_recover = WindowPipeline.recover_inline_resolver
        original_runner_start = InlineRunner.start

        async def observe_runner_start(runner: InlineRunner) -> None:
            pending = created[-1].__dict__.get("_erasure_purges", {})
            runner_entry.append(
                (created[-1]._started, tuple(entry["state"] for entry in pending.values()))
            )
            await original_runner_start(runner)

        async def observe_resolver(window: WindowPipeline) -> None:
            pending = created[-1].__dict__.get("_erasure_purges", {})
            resolver_entry.append(
                (created[-1]._started, tuple(entry["state"] for entry in pending.values()))
            )
            storage_at_entry = created[-1]._storage
            assert storage_at_entry is not None
            assert await storage_at_entry.get_record(claim.record_id) is None
            assert await storage_at_entry.get_record(source.record_id) is not None
            assert not any(
                claim.text in json.dumps(event.payload)
                for event in await storage_at_entry.read_events(after_seq=0)
            )
            await original_recover(window)

        with monkeypatch.context() as local_patch:
            local_patch.setattr(WindowPipeline, "recover_inline_resolver", observe_resolver)
            local_patch.setattr(InlineRunner, "start", observe_runner_start)
            restarted = await boot(monkeypatch, path, extractor=extractor)
        assert runner_entry == [(False, ("done",))]
        assert resolver_entry == [(False, ("done",))]
        assert await restarted._require_started().get_record(claim.record_id) is None
        assert (
            len(
                [
                    manifest_id
                    for manifest_id, entry in restarted.erasure_status()["purges"].items()
                    if entry["state"] == "done"
                ]
            )
            == 1
        )
        assert await restarted.erasure_resume_purges() == []
        assert await claims(restarted) == []
        assert await restarted._require_started().get_record(source.record_id) is not None
        first_cleanup_events = [
            (event.event_id, event.kind, event.payload)
            for event in await restarted._require_started().read_events(after_seq=0)
            if event.kind is EventKind.FORGET
            or (
                event.kind is EventKind.MARKER
                and event.payload.get("marker") in {"erasure_manifest", "erasure_purge"}
            )
        ]
        await restarted.stop()
        restarted = await boot(monkeypatch, path, extractor=extractor)
        assert await claims(restarted) == []
        assert all(
            entry["state"] == "done" for entry in restarted.erasure_status()["purges"].values()
        )
        assert first_cleanup_events == [
            (event.event_id, event.kind, event.payload)
            for event in await restarted._require_started().read_events(after_seq=0)
            if event.kind is EventKind.FORGET
            or (
                event.kind is EventKind.MARKER
                and event.payload.get("marker") in {"erasure_manifest", "erasure_purge"}
            )
        ]
    finally:
        if restarted is not None:
            await restarted.stop()
        else:
            await eng.stop()


async def test_exact_native_retry_accepts_once_and_conflicting_duplicate_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    text = "Ana lives in Porto."
    extractor = ScriptedExtractor()
    extractor.on(
        text,
        lambda record, scope: [
            candidate(
                record,
                scope,
                predicate="resides_in",
                subject="Ana",
                obj="Porto",
                object_entity_type="place",
                evidence=support(record, text),
            )
        ],
    )
    monkeypatch.setattr(
        "scenario_harness.Engine",
        lambda **kwargs: Engine(**kwargs, retention={"semantic_caps": {"location": 2}}),
    )
    path = tmp_path / "rm52-exact-duplicate.db"
    eng = await boot(monkeypatch, path, extractor=extractor)
    restarted: Engine | None = None
    try:
        await send(eng, [msg("m1", "Ana", text, "2026-10-01T09:00:00+00:00")])
        await settle(eng)
        [claim] = await claims(eng)
        storage = eng._require_started()
        target = await storage.get_record(claim.record_id)
        assert target is not None
        prepared = await _prepare_conditional_cap(
            eng,
            storage,
            "a",
            claim.record_id,
            SemanticCapAttempt(
                SemanticCapRecordPin.of(target),
                await storage.event_head_seq(),
                await storage.get_offset("records"),
                target.recorded_at + timedelta(days=3),
            ),
        )
        assert prepared is not None
        kwargs = {
            "current_caps": eng.config.retention.semantic_caps,
            "current_policy_holds": prepared.precondition.policy_holds,
            "current_policy_decision": prepared.precondition.policy_decision,
        }
        first = await storage.accept_semantic_cap_erasure(
            prepared.precondition, prepared.event, prepared.completion, prepared.audit, **kwargs
        )
        assert first.status == "accepted"
        head = await storage.event_head_seq()
        retry = await storage.accept_semantic_cap_erasure(
            prepared.precondition, prepared.event, prepared.completion, prepared.audit, **kwargs
        )
        assert retry.status == "already_accepted"
        assert retry.event == first.event
        assert await storage.event_head_seq() == head
        invalid_manifest = {
            **prepared.event.payload["manifest"],
            "erased_at": (target.recorded_at + timedelta(days=4)).isoformat(),
        }
        conflicting = prepared.event.model_copy(
            update={"payload": {**prepared.event.payload, "manifest": invalid_manifest}}
        )
        validate_semantic_cap_marker(
            prepared.precondition, conflicting, prepared.completion, prepared.audit
        )
        with pytest.raises(StorageError, match="conflicting manifest"):
            await storage.accept_semantic_cap_erasure(
                prepared.precondition, conflicting, prepared.completion, prepared.audit, **kwargs
            )
        assert await storage.event_head_seq() == head
        await eng.stop()
        restarted = await boot(monkeypatch, path, extractor=extractor)
        assert await restarted.erasure_resume_purges() == []
        assert await claims(restarted) == []
    finally:
        if restarted is not None:
            await restarted.stop()
        else:
            await eng.stop()
