"""Model-free RM60 integration through ordinary SQLite WRITE projection."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from memspine import Engine
from memspine.derive.pipeline.advisory import prospective_report
from memspine.exceptions import ConflictError, RebuildUnavailableError
from memspine.memories.prospective.goals import (
    GoalStateView,
    _proof_valid,
    claim_reference,
    goal_state,
    record_fulfilment,
    source_reference,
)
from memspine.schemas.durable.assessment import Assessment
from memspine.schemas.durable.common import OwnerScope
from memspine.schemas.durable.evidence import Evidence, Span, TurnRef
from memspine.schemas.durable.identity import AssertionKey
from memspine.schemas.durable.semantic import PredicateTyping, RoleBinding, SemanticEnvelope
from memspine.semantics.registry import load_builtin_registry
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.goal_contracts import GoalFulfilmentProof, RelationshipCitation
from memspine.store.records import MemoryRecord, RecordFingerprint, SourceInfo

NS = "rm60/alice"
T0 = datetime(2026, 11, 17, 3, tzinfo=UTC)


def _engine(path: str = ":memory:", mode: str = "full", *, lineage: bool = False) -> Engine:
    return Engine(
        template="core",
        dotenv_path=None,
        storage={"records": {"provider": "sqlite", "settings": {"path": path}}},
        model={"embedding": {"provider": "hash", "settings": {}}},
        event_log={"mode": mode},
        memories={"episodic": {"enabled": True}, "prospective": {"enabled": True}},
        read={"hybrid": False},
        **({"write": {"lineage_table": True}} if lineage else {}),
    )


async def _deposit(engine: Engine, record: MemoryRecord) -> None:
    await engine._append_and_project(
        MemoryEvent(
            kind=EventKind.WRITE,
            namespace=NS,
            actor="host:alice",
            payload={"record": record.model_dump(mode="json")},
        )
    )


@pytest.mark.parametrize("lineage", [False, True])
async def test_governed_derived_write_preserves_conjunctive_parents(lineage: bool) -> None:
    engine = _engine(lineage=lineage)
    await engine.start()
    try:
        engine._clock = lambda: T0
        raw = MemoryRecord(
            record_id="raw-derived-door",
            namespace=NS,
            memory_type="episodic",
            content="The visit fulfilled the stated goal.",
            source=SourceInfo(role="user", principal="alice"),
            trust=0.7,
        )
        goal = _claim("goal-derived-door", raw, "has_goal", "planned")
        event = _claim("event-derived-door", raw, "visited", "asserted")
        for record in (raw, goal, event):
            await _deposit(engine, record)
        relation = await record_fulfilment(
            engine,
            namespace=NS,
            goal=await claim_reference(engine, goal.record_id, namespace=NS),
            event=await claim_reference(engine, event.record_id, namespace=NS),
            relationship_support=[
                RelationshipCitation(
                    source=await source_reference(engine, raw.record_id, namespace=NS),
                    start=0,
                    end=9,
                )
            ],
            actor="host:alice",
        )
        parents = {raw.record_id, goal.record_id, event.record_id}
        assert set(relation.source.parents) == parents
        assert relation.trust <= raw.trust
        assert (await goal_state(engine, goal.record_id, namespace=NS)).achieved
        edges = await engine._require_started().lineage_parents([relation.record_id])
        if lineage:
            assert {
                (edge.parent, edge.role, edge.parent_version) for edge in edges[relation.record_id]
            } == {(parent, "member", 1) for parent in parents}
            assert relation.fingerprint.derivation is not None
        else:
            assert not edges.get(relation.record_id)
        assert relation.layer == "L5"
    finally:
        await engine.stop()


def _claim(rid: str, source: MemoryRecord, predicate: str, modality: str) -> MemoryRecord:
    registry = load_builtin_registry()
    spec = registry.predicates[predicate]
    key = AssertionKey(
        src="alice", rel=predicate, dst="trip", kind="goal" if modality == "planned" else "event"
    )
    env = SemanticEnvelope(
        write_id="write:" + rid,
        assertion_key=key,
        occurrence_id="occ:" + rid,
        record_id=rid,
        scope=OwnerScope(tenant="rm60", owner=NS),
        text=predicate,
        kind="goal" if modality == "planned" else "event",
        attribute=predicate,
        evidence=[
            Evidence(
                role="support",
                turn=TurnRef(source_id=source.record_id, source_version=1, seg_index=0),
                span=Span(start=0, end=5),
                source_family="alice",
            )
        ],
        assessment=Assessment(source_trust=0.8, binding="bound", modality=modality),
        src_class="user_stated",
        parents=[source.record_id],
        registry=PredicateTyping(
            predicate=predicate,
            predicate_version=spec.version,
            registry_digest=registry.digest,
            subject_type="person",
            object_kind="entity",
            object_entity_type="place" if predicate == "visited" else "project",
            cardinality=spec.cardinality,
        ),
        statement_kind=spec.statement_kind,
    )
    return MemoryRecord(
        record_id=rid,
        namespace=NS,
        memory_type="semantic",
        content=predicate,
        source=SourceInfo(role="derived", channel="extract_graph", parents=[source.record_id]),
        fingerprint=RecordFingerprint(envelope=env.model_dump(mode="json")),
        trust=0.8,
    )


async def test_explicit_relation_only_and_idempotent_watch() -> None:
    engine = _engine()
    await engine.start()
    try:
        engine._clock = lambda: T0
        source = MemoryRecord(
            record_id="raw",
            namespace=NS,
            memory_type="episodic",
            content="Alice planned and then visited Lisbon; visiting fulfilled her goal.",
            source=SourceInfo(role="user", principal="alice"),
        )
        goal = _claim("goal", source, "has_goal", "planned")
        event = _claim("event", source, "visited", "asserted")
        for record in (source, goal, event):
            await _deposit(engine, record)
        legacy_plan = MemoryRecord(
            namespace=NS,
            memory_type="episodic",
            content="Alice will visit Lisbon",
            tags=["mod:plan", "spk:alice", "sub:alice"],
            valid_from=T0,
        )
        legacy_fact = MemoryRecord(
            namespace=NS,
            memory_type="episodic",
            content="Alice visited Lisbon",
            tags=["mod:fact", "spk:alice", "sub:alice"],
            valid_from=T0 + timedelta(hours=1),
        )
        assert prospective_report([legacy_plan, legacy_fact], T0 + timedelta(hours=2)).done == 1
        # Canonical claims are not remapped through the lexical advisory path.
        # A similar later sentence cannot close the typed goal without an
        # explicit relationship citation and host assertion.
        canonical_report = prospective_report([goal, event, legacy_fact], T0 + timedelta(hours=2))
        assert canonical_report.planned == 0 and canonical_report.done == 0
        assert prospective_report([legacy_plan, goal, event], T0 + timedelta(hours=2)).done == 0
        mixed = prospective_report([legacy_plan, legacy_fact, goal, event], T0 + timedelta(hours=2))
        assert mixed.planned == 1 and mixed.done == 1
        state = await goal_state(engine, goal.record_id, namespace=NS)
        assert not state.achieved and state.reason == "not_achieved"
        goal_ref = await claim_reference(engine, goal.record_id, namespace=NS)
        event_ref = await claim_reference(engine, event.record_id, namespace=NS)
        raw_ref = await source_reference(engine, source.record_id, namespace=NS)
        citation = RelationshipCitation(source=raw_ref, start=38, end=61)
        with pytest.raises(ConflictError):
            await record_fulfilment(
                engine,
                namespace=NS,
                goal=goal_ref,
                event=event_ref,
                relationship_support=[],
                actor="host:alice",
            )
        watch = await engine.watch("Tell Alice", namespace=NS, goal=goal_ref)
        assert await engine.due(NS, now=T0) == []
        engine._clock = lambda: T0 + timedelta(seconds=1)
        relation = await record_fulfilment(
            engine,
            namespace=NS,
            goal=goal_ref,
            event=event_ref,
            relationship_support=[citation],
            actor="host:alice",
        )
        assert relation.record_id.startswith("gf_")
        assert relation.content == "Explicit goal fulfilment"
        assert source.content not in relation.model_dump_json()
        proof = relation.fingerprint.goal_fulfilment
        assert GoalFulfilmentProof.model_validate_json(proof.model_dump_json()) == proof
        assert {"kind", "format_version"} <= proof.model_dump(exclude_unset=True).keys()
        assert not await _proof_valid(
            engine,
            engine._require_started(),
            relation.model_copy(update={"record_id": "copied"}),
            NS,
        )
        bad_proof = relation.model_copy(
            update={
                "fingerprint": relation.fingerprint.model_copy(
                    update={"goal_fulfilment": proof.model_copy(update={"proof_digest": "0" * 64})}
                )
            }
        )
        assert not await _proof_valid(engine, engine._require_started(), bad_proof, NS)
        bad_envelope = dict(relation.fingerprint.envelope)
        bad_envelope["outcome"] = "failed"
        altered = relation.model_copy(
            update={
                "fingerprint": relation.fingerprint.model_copy(update={"envelope": bad_envelope})
            }
        )
        assert not await _proof_valid(engine, engine._require_started(), altered, NS)
        state = await goal_state(engine, goal.record_id, namespace=NS)
        assert (
            state.achieved
            and state.lifecycle.status == "closed"
            and state.lifecycle.outcome == "done"
        )
        assert GoalStateView.model_validate_json(state.model_dump_json()) == state
        assert state.fulfilment_record_ids == (relation.record_id,)
        before_reads = await engine._require_started().event_head_seq()
        assert (await goal_state(engine, goal.record_id, namespace=NS)).achieved
        await engine.due(NS, now=T0 + timedelta(seconds=2))
        assert await engine._require_started().event_head_seq() == before_reads
        before_retry = await engine._require_started().event_head_seq()
        again = await record_fulfilment(
            engine,
            namespace=NS,
            goal=goal_ref,
            event=event_ref,
            relationship_support=[citation],
            actor="host:alice",
        )
        assert again.record_id == relation.record_id
        assert await engine._require_started().event_head_seq() == before_retry
        assert [r.record_id for r in await engine.due(NS, now=T0 + timedelta(seconds=2))] == [
            watch.record_id
        ]
        assert [r.record_id for r in await engine.due(NS, now=T0 + timedelta(seconds=2))] == [
            watch.record_id
        ]
        engine._clock = lambda: T0 + timedelta(seconds=2)
        later_watch = await engine.watch("Only new claims", namespace=NS, goal=goal_ref)
        assert later_watch.record_id not in {
            r.record_id for r in await engine.due(NS, now=T0 + timedelta(seconds=2))
        }
        event2 = _claim("event-two", source, "visited", "asserted")
        await _deposit(engine, event2)
        engine._clock = lambda: T0 + timedelta(seconds=3)
        citation2 = RelationshipCitation(source=raw_ref, start=0, end=5)
        event2_ref = await claim_reference(engine, event2.record_id, namespace=NS)
        relation2 = await record_fulfilment(
            engine,
            namespace=NS,
            goal=goal_ref,
            event=event2_ref,
            relationship_support=[citation, citation2],
            actor="host:alice",
        )
        before_reordered = await engine._require_started().event_head_seq()
        assert (
            await record_fulfilment(
                engine,
                namespace=NS,
                goal=goal_ref,
                event=event2_ref,
                relationship_support=[citation2, citation],
                actor="host:alice",
            )
        ).record_id == relation2.record_id
        assert await engine._require_started().event_head_seq() == before_reordered
        assert {r.record_id for r in await engine.due(NS, now=T0 + timedelta(seconds=4))} == {
            watch.record_id,
            later_watch.record_id,
        }
        with pytest.raises(ConflictError):
            await engine.acknowledge_watch(relation.record_id, namespace=NS)
        await engine.acknowledge_watch(watch.record_id, namespace=NS)
        await engine.acknowledge_watch(watch.record_id, namespace=NS)
        await engine.acknowledge_watch(later_watch.record_id, namespace=NS)
        assert await engine.due(NS, now=T0 + timedelta(seconds=4)) == []
        await engine.forget(relation.record_id, namespace=NS, hard=True)
        assert (await goal_state(engine, goal.record_id, namespace=NS)).achieved
        await engine.forget(relation2.record_id, namespace=NS, hard=True)
        assert not (await goal_state(engine, goal.record_id, namespace=NS)).achieved
        with pytest.raises(ConflictError):
            await record_fulfilment(
                engine,
                namespace=NS,
                goal=goal_ref,
                event=event_ref,
                relationship_support=[citation],
                actor="host:alice",
            )
    finally:
        await engine.stop()


async def test_non_occurrence_and_stale_or_foreign_refs_are_refused() -> None:
    engine = _engine()
    await engine.start()
    try:
        raw = MemoryRecord(
            record_id="raw-neg",
            namespace=NS,
            memory_type="episodic",
            content="A new visit might happen. The plan was to go someday.",
            source=SourceInfo(role="user", principal="alice"),
        )
        goal = _claim("goal-neg", raw, "has_goal", "planned")
        await _deposit(engine, raw)
        await _deposit(engine, goal)
        goal_ref = await claim_reference(engine, goal.record_id, namespace=NS)
        citation = RelationshipCitation(
            source=await source_reference(engine, raw.record_id, namespace=NS),
            start=0,
            end=10,
        )
        for modality in ("planned", "hypothetical", "reported", "negated"):
            event = _claim(f"event-{modality}", raw, "visited", modality)
            await _deposit(engine, event)
            ref = await claim_reference(engine, event.record_id, namespace=NS)
            with pytest.raises(ConflictError):
                await record_fulfilment(
                    engine,
                    namespace=NS,
                    goal=goal_ref,
                    event=ref,
                    relationship_support=[citation],
                    actor="host:alice",
                )
        merely_typed = _claim("typed-event", raw, "has_goal", "asserted")
        await _deposit(engine, merely_typed)
        with pytest.raises(ConflictError):
            await record_fulfilment(
                engine,
                namespace=NS,
                goal=goal_ref,
                event=await claim_reference(engine, merely_typed.record_id, namespace=NS),
                relationship_support=[citation],
                actor="host:alice",
            )
        actual = _claim("actual-event", raw, "visited", "asserted")
        await _deposit(engine, actual)
        actual_ref = await claim_reference(engine, actual.record_id, namespace=NS)
        with pytest.raises(ConflictError):
            await record_fulfilment(
                engine,
                namespace=NS,
                goal=goal_ref.model_copy(update={"namespace": "elsewhere"}),
                event=actual_ref,
                relationship_support=[citation],
                actor="host:alice",
            )
        with pytest.raises(ConflictError):
            await record_fulfilment(
                engine,
                namespace=NS,
                goal=goal_ref,
                event=actual_ref,
                relationship_support=[citation.model_copy(update={"end": len(raw.content) + 1})],
                actor="host:alice",
            )
        with pytest.raises(ConflictError):
            await record_fulfilment(
                engine,
                namespace=NS,
                goal=goal_ref,
                event=actual_ref,
                relationship_support=[citation],
                actor="assistant",
            )
        assert not (await goal_state(engine, goal.record_id, namespace=NS)).achieved
        # A same-version source rewrite changes its binding hash. Old refs do
        # not silently rebind to this different source snapshot.
        await _deposit(
            engine, raw.model_copy(update={"content": "Edited source without prior relationship"})
        )
        with pytest.raises(ConflictError):
            await record_fulfilment(
                engine,
                namespace=NS,
                goal=goal_ref,
                event=actual_ref,
                relationship_support=[citation],
                actor="host:alice",
            )
    finally:
        await engine.stop()


async def test_committed_unprojected_source_change_fails_closed(tmp_path: Any) -> None:
    path = str(tmp_path / "shared.sqlite")
    engine = _engine(path)
    await engine.start()
    other = _engine(path)
    await other.start()
    try:
        engine._clock = lambda: T0
        raw = MemoryRecord(
            record_id="raw-lag",
            namespace=NS,
            memory_type="episodic",
            content="The visit happened and fulfilled this goal.",
            source=SourceInfo(role="user", principal="alice"),
        )
        goal = _claim("goal-lag", raw, "has_goal", "planned")
        event = _claim("event-lag", raw, "visited", "asserted")
        for record in (raw, goal, event):
            await _deposit(engine, record)
        goal_ref = await claim_reference(engine, goal.record_id, namespace=NS)
        watch = await engine.watch("Report fulfilment", namespace=NS, goal=goal_ref)
        engine._clock = lambda: T0 + timedelta(seconds=1)
        relation = await record_fulfilment(
            engine,
            namespace=NS,
            goal=goal_ref,
            event=await claim_reference(engine, event.record_id, namespace=NS),
            relationship_support=[
                RelationshipCitation(
                    source=await source_reference(engine, raw.record_id, namespace=NS),
                    start=0,
                    end=10,
                )
            ],
            actor="host:alice",
        )
        assert (await goal_state(engine, goal.record_id, namespace=NS)).achieved
        assert [r.record_id for r in await engine.due(NS, T0 + timedelta(seconds=2))] == [
            watch.record_id
        ]
        # Another writer can commit an event before this Engine projects it.
        # A lagged read must never count the old visible snapshot as current.
        storage = other._require_started()
        await storage.append_event(
            MemoryEvent(
                kind=EventKind.DECAY_TRANSITION,
                namespace=NS,
                actor="operator",
                payload={
                    "record_id": raw.record_id,
                    "set": {"quarantined": True, "status": "quarantined"},
                    "transition": "activated->quarantined",
                    "reason": "review",
                },
            )
        )
        with pytest.raises(ConflictError, match="behind committed source head"):
            await goal_state(engine, goal.record_id, namespace=NS)
        assert await engine.due(NS, T0 + timedelta(seconds=2)) == []
    finally:
        await other.stop()
        await engine.stop()


@pytest.mark.parametrize("mode", ["full", "rolling", "ephemeral"])
async def test_relation_and_ack_survive_reopen_modes(tmp_path: Any, mode: str) -> None:
    path = str(tmp_path / f"{mode}.sqlite")
    engine = _engine(path, mode)
    await engine.start()
    try:
        engine._clock = lambda: T0
        raw = MemoryRecord(
            record_id="raw-reopen",
            namespace=NS,
            memory_type="episodic",
            content="The visit happened and fulfilled the stated goal.",
            source=SourceInfo(role="user", principal="alice"),
        )
        goal = _claim("goal-reopen", raw, "has_goal", "planned")
        event = _claim("event-reopen", raw, "visited", "asserted")
        for record in (raw, goal, event):
            await _deposit(engine, record)
        goal_ref = await claim_reference(engine, goal.record_id, namespace=NS)
        watch = await engine.watch("Notify", namespace=NS, goal=goal_ref)
        engine._clock = lambda: T0 + timedelta(seconds=1)
        relation = await record_fulfilment(
            engine,
            namespace=NS,
            goal=goal_ref,
            event=await claim_reference(engine, event.record_id, namespace=NS),
            relationship_support=[
                RelationshipCitation(
                    source=await source_reference(engine, raw.record_id, namespace=NS),
                    start=0,
                    end=10,
                )
            ],
            actor="host:alice",
        )
        assert [r.record_id for r in await engine.due(NS, T0 + timedelta(seconds=2))] == [
            watch.record_id
        ]
        await engine.acknowledge_watch(watch.record_id, namespace=NS)
        if mode == "full":
            await engine.rebuild()
            assert (
                await goal_state(engine, goal.record_id, namespace=NS)
            ).fulfilment_record_ids == (relation.record_id,)
        if mode == "rolling":
            assert (
                await engine._require_started().prune_events(datetime.now(UTC) + timedelta(days=1))
                > 0
            )
            with pytest.raises(RebuildUnavailableError):
                await engine.rebuild()
            assert (await goal_state(engine, goal.record_id, namespace=NS)).achieved
    finally:
        await engine.stop()
    reopened = _engine(path, mode)
    await reopened.start()
    try:
        state = await goal_state(reopened, "goal-reopen", namespace=NS)
        assert state.achieved and state.fulfilment_record_ids == (relation.record_id,)
        assert state.relation_known_at == T0 + timedelta(seconds=1)
        assert await reopened.due(NS, T0 + timedelta(seconds=2)) == []
    finally:
        await reopened.stop()


async def test_conjunctive_parent_withdrawal_and_context_only_non_premise() -> None:
    engine = _engine()
    await engine.start()
    try:
        engine._clock = lambda: T0
        raw = MemoryRecord(
            record_id="raw-deps",
            namespace=NS,
            memory_type="episodic",
            content="The visit happened and fulfilled the goal.",
            source=SourceInfo(role="user", principal="alice"),
        )
        required = MemoryRecord(
            record_id="required-dep",
            namespace=NS,
            memory_type="episodic",
            content="The goal belongs to Alice.",
            source=SourceInfo(role="user", principal="alice"),
        )
        context = MemoryRecord(
            record_id="context-only",
            namespace=NS,
            memory_type="episodic",
            content="Nearby context",
            source=SourceInfo(role="user", principal="alice"),
        )
        goal = _claim("goal-deps", raw, "has_goal", "planned")
        envelope = dict(goal.fingerprint.envelope)
        envelope["parents"] = [raw.record_id, required.record_id]
        envelope["evidence"].append(
            Evidence(
                role="context",
                turn=TurnRef(source_id=context.record_id, source_version=1, seg_index=0),
                source_family="alice",
            ).model_dump(mode="json")
        )
        goal = goal.model_copy(
            update={
                "source": goal.source.model_copy(
                    update={"parents": [raw.record_id, required.record_id]}
                ),
                "fingerprint": goal.fingerprint.model_copy(update={"envelope": envelope}),
            }
        )
        event = _claim("event-deps", raw, "visited", "asserted")
        for record in (raw, required, context, goal, event):
            await _deposit(engine, record)
        goal_ref = await claim_reference(engine, goal.record_id, namespace=NS)
        watch = await engine.watch("Notify", namespace=NS, goal=goal_ref)
        engine._clock = lambda: T0 + timedelta(seconds=1)
        relation = await record_fulfilment(
            engine,
            namespace=NS,
            goal=goal_ref,
            event=await claim_reference(engine, event.record_id, namespace=NS),
            relationship_support=[
                RelationshipCitation(
                    source=await source_reference(engine, raw.record_id, namespace=NS),
                    start=0,
                    end=10,
                )
            ],
            actor="host:alice",
        )
        assert {d.record_id for d in relation.fingerprint.goal_fulfilment.dependencies} == {
            raw.record_id,
            required.record_id,
        }
        await engine.forget(context.record_id, namespace=NS, cascade=False)
        assert (await goal_state(engine, goal.record_id, namespace=NS)).achieved
        await engine.forget(required.record_id, namespace=NS, cascade=False)
        with pytest.raises(ConflictError):
            await goal_state(engine, goal.record_id, namespace=NS)
        assert await engine.due(NS, T0 + timedelta(seconds=2)) == []
    finally:
        await engine.stop()


async def test_hard_erasure_of_source_removes_relation_through_replay(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine(str(tmp_path / "erase.sqlite"))
    await engine.start()
    try:
        raw = MemoryRecord(
            record_id="raw-erased",
            namespace=NS,
            memory_type="episodic",
            content="A fulfilled visit with sensitive source details.",
            source=SourceInfo(role="user", principal="alice"),
        )
        goal = _claim("goal-erased", raw, "has_goal", "planned")
        event = _claim("event-erased", raw, "visited", "asserted")
        for record in (raw, goal, event):
            await _deposit(engine, record)
        relation = await record_fulfilment(
            engine,
            namespace=NS,
            goal=await claim_reference(engine, goal.record_id, namespace=NS),
            event=await claim_reference(engine, event.record_id, namespace=NS),
            relationship_support=[
                RelationshipCitation(
                    source=await source_reference(engine, raw.record_id, namespace=NS),
                    start=0,
                    end=10,
                )
            ],
            actor="host:alice",
        )
        assert raw.record_id in relation.source.parents
        assert (await goal_state(engine, goal.record_id, namespace=NS)).achieved
        await _deposit(engine, raw.model_copy(update={"quarantined": True}))
        with pytest.raises(ConflictError):
            await goal_state(engine, goal.record_id, namespace=NS)
        await _deposit(engine, raw)
        assert (await goal_state(engine, goal.record_id, namespace=NS)).achieved
        consent_gate = engine._consent_ok
        with monkeypatch.context() as denied:
            denied.setattr(
                engine,
                "_consent_ok",
                lambda record: record.record_id != raw.record_id and consent_gate(record),
            )
            with pytest.raises(ConflictError):
                await goal_state(engine, goal.record_id, namespace=NS)
        await engine.forget(raw.record_id, namespace=NS, hard=True)
        assert await engine._require_started().get_record(relation.record_id) is None
        await engine.rebuild()
        assert await engine._require_started().get_record(relation.record_id) is None
    finally:
        await engine.stop()


@pytest.mark.parametrize("bad_endpoint", ["goal", "event"])
async def test_r1_wrong_assertion_relation_cannot_write_or_fire(bad_endpoint: str) -> None:
    engine = _engine()
    await engine.start()
    try:
        raw = MemoryRecord(
            record_id="raw-wrong-key",
            namespace=NS,
            memory_type="episodic",
            content="The visit happened and fulfilled the goal.",
            source=SourceInfo(role="user", principal="alice"),
        )
        goal = _claim("goal-wrong-key", raw, "has_goal", "planned")
        event = _claim("event-wrong-key", raw, "visited", "asserted")
        target = goal if bad_endpoint == "goal" else event
        envelope = dict(target.fingerprint.envelope)
        envelope["assertion_key"] = AssertionKey(
            src="alice",
            rel="unrelated_predicate",
            dst="trip",
            kind="goal" if bad_endpoint == "goal" else "event",
        ).model_dump(mode="json")
        assert SemanticEnvelope.model_validate(envelope)
        target = target.model_copy(update={"fingerprint": RecordFingerprint(envelope=envelope)})
        goal, event = (target, event) if bad_endpoint == "goal" else (goal, target)
        for record in (raw, goal, event):
            await _deposit(engine, record)
        goal_ref = await claim_reference(engine, goal.record_id, namespace=NS)
        event_ref = await claim_reference(engine, event.record_id, namespace=NS)
        if bad_endpoint == "event":
            watch = await engine.watch("Notify", namespace=NS, goal=goal_ref)
        else:
            with pytest.raises(ConflictError):
                await engine.watch("Notify", namespace=NS, goal=goal_ref)
        with pytest.raises(ConflictError):
            await record_fulfilment(
                engine,
                namespace=NS,
                goal=goal_ref,
                event=event_ref,
                relationship_support=[
                    RelationshipCitation(
                        source=await source_reference(engine, raw.record_id, namespace=NS),
                        start=0,
                        end=9,
                    )
                ],
                actor="host:alice",
            )
        if bad_endpoint == "event":
            assert not (await goal_state(engine, goal.record_id, namespace=NS)).achieved
            assert await engine.due(NS, T0 + timedelta(days=1)) == []
    finally:
        await engine.stop()


async def test_r1_goal_watch_own_consent_checked_on_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    import memspine.memories.prospective.goals as goals_module

    engine = _engine()
    await engine.start()
    try:
        engine._clock = lambda: T0
        raw = MemoryRecord(
            record_id="raw-watch-r1",
            namespace=NS,
            memory_type="episodic",
            content="The visit happened and fulfilled the goal.",
            source=SourceInfo(role="user", principal="alice"),
        )
        goal = _claim("goal-watch-r1", raw, "has_goal", "planned")
        event = _claim("event-watch-r1", raw, "visited", "asserted")
        for record in (raw, goal, event):
            await _deposit(engine, record)
        goal_ref = await claim_reference(engine, goal.record_id, namespace=NS)
        watch = await engine.watch("Notify", namespace=NS, goal=goal_ref)
        engine._clock = lambda: T0 + timedelta(seconds=1)
        await record_fulfilment(
            engine,
            namespace=NS,
            goal=goal_ref,
            event=await claim_reference(engine, event.record_id, namespace=NS),
            relationship_support=[
                RelationshipCitation(
                    source=await source_reference(engine, raw.record_id, namespace=NS),
                    start=0,
                    end=9,
                )
            ],
            actor="host:alice",
        )
        at = T0 + timedelta(seconds=2)
        assert [r.record_id for r in await engine.due(NS, at)] == [watch.record_id]
        consent_gate = engine._consent_ok
        with monkeypatch.context() as denied:
            denied.setattr(
                engine,
                "_consent_ok",
                lambda record: record.record_id != watch.record_id and consent_gate(record),
            )
            assert await engine.due(NS, at) == []
        with monkeypatch.context() as erased:
            original_visible = goals_module.visible_id
            erased.setattr(
                goals_module,
                "visible_id",
                lambda eng, rid: rid != watch.record_id and original_visible(eng, rid),
            )
            assert await engine.due(NS, at) == []
        with monkeypatch.context() as viewer:
            config = engine._config()
            visible_config = config.model_copy(
                update={"isolation": config.isolation.model_copy(update={"viewer_required": True})}
            )
            viewer.setattr(engine, "_config", lambda: visible_config)
            viewer.setattr(goals_module, "current_principal", lambda: "alice")
            viewer.setattr(
                goals_module,
                "visible_to",
                lambda record, principal: record.record_id != watch.record_id,
            )
            assert await engine.due(NS, at) == []
        assert [r.record_id for r in await engine.due(NS, at)] == [watch.record_id]
    finally:
        await engine.stop()


@pytest.mark.parametrize(
    "bad_source", ["endpoint_span", "endpoint_quote", "role_span", "role_quote"]
)
async def test_r1_bad_endpoint_or_role_evidence_rejected(bad_source: str) -> None:
    engine = _engine()
    await engine.start()
    try:
        raw = MemoryRecord(
            record_id="raw-bad-r1",
            namespace=NS,
            memory_type="episodic",
            content="The visit fulfilled the goal.",
            source=SourceInfo(role="user", principal="alice"),
        )
        goal = _claim("goal-bad-r1", raw, "has_goal", "planned")
        event = _claim("event-bad-r1", raw, "visited", "asserted")
        if bad_source in {"role_span", "role_quote"}:
            event = _claim("event-role-r1", raw, "attempted", "asserted")
            role = RoleBinding(
                binding_id="action-1",
                role_name="action",
                role_version=1,
                value_kind="text",
                value="visit",
                evidence=[
                    Evidence(
                        role="binding",
                        turn=TurnRef(source_id=raw.record_id, source_version=1, seg_index=0),
                        span=Span(
                            start=0,
                            end=1000 if bad_source == "role_span" else 5,
                            quote=None if bad_source == "role_span" else "wrong",
                        ),
                        source_family="alice",
                    )
                ],
            )
            envelope = dict(event.fingerprint.envelope)
            envelope["role_bindings"] = [role.model_dump(mode="json")]
        else:
            envelope = dict(goal.fingerprint.envelope)
            envelope["evidence"] = [dict(envelope["evidence"][0])]
            envelope["evidence"][0]["span"] = (
                {"start": 0, "end": 1000, "quote": "bad"}
                if bad_source == "endpoint_span"
                else {"start": 0, "end": 5, "quote": "wrong"}
            )
        assert SemanticEnvelope.model_validate(envelope)
        target = (event if bad_source.startswith("role_") else goal).model_copy(
            update={"fingerprint": RecordFingerprint(envelope=envelope)}
        )
        goal, event = (goal, target) if bad_source.startswith("role_") else (target, event)
        for record in (raw, goal, event):
            await _deposit(engine, record)
        if bad_source.startswith("endpoint_"):
            with pytest.raises(ConflictError):
                await goal_state(engine, goal.record_id, namespace=NS)
        with pytest.raises(ConflictError):
            await record_fulfilment(
                engine,
                namespace=NS,
                goal=await claim_reference(engine, goal.record_id, namespace=NS),
                event=await claim_reference(engine, event.record_id, namespace=NS),
                relationship_support=[
                    RelationshipCitation(
                        source=await source_reference(engine, raw.record_id, namespace=NS),
                        start=0,
                        end=9,
                    )
                ],
                actor="host:alice",
            )
    finally:
        await engine.stop()


async def test_r1_exact_endpoint_and_role_evidence_remain_eligible() -> None:
    engine = _engine()
    await engine.start()
    try:
        raw = MemoryRecord(
            record_id="raw-good-role-r1",
            namespace=NS,
            memory_type="episodic",
            content="The visit fulfilled the goal.",
            source=SourceInfo(role="user", principal="alice"),
        )
        goal = _claim("goal-good-role-r1", raw, "has_goal", "planned")
        goal_envelope = dict(goal.fingerprint.envelope)
        goal_envelope["evidence"] = [dict(goal_envelope["evidence"][0])]
        goal_envelope["evidence"][0]["span"] = {
            "start": 0,
            "end": 5,
            "quote": raw.content[:5],
        }
        goal = goal.model_copy(update={"fingerprint": RecordFingerprint(envelope=goal_envelope)})
        event = _claim("event-good-role-r1", raw, "attempted", "asserted")
        event_envelope = dict(event.fingerprint.envelope)
        event_envelope["role_bindings"] = [
            RoleBinding(
                binding_id="action-1",
                role_name="action",
                role_version=1,
                value_kind="text",
                value="visit",
                evidence=[
                    Evidence(
                        role="binding",
                        turn=TurnRef(
                            source_id=raw.record_id,
                            source_version=1,
                            seg_index=0,
                        ),
                        span=Span(start=0, end=5, quote=raw.content[:5]),
                        source_family="alice",
                    )
                ],
            ).model_dump(mode="json")
        ]
        event = event.model_copy(update={"fingerprint": RecordFingerprint(envelope=event_envelope)})
        for record in (raw, goal, event):
            await _deposit(engine, record)
        relation = await record_fulfilment(
            engine,
            namespace=NS,
            goal=await claim_reference(engine, goal.record_id, namespace=NS),
            event=await claim_reference(engine, event.record_id, namespace=NS),
            relationship_support=[
                RelationshipCitation(
                    source=await source_reference(engine, raw.record_id, namespace=NS),
                    start=0,
                    end=9,
                )
            ],
            actor="host:alice",
        )
        assert (await goal_state(engine, goal.record_id, namespace=NS)).fulfilment_record_ids == (
            relation.record_id,
        )
    finally:
        await engine.stop()


async def test_r1_goal_state_requires_current_source_without_relation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _engine()
    await engine.start()
    try:
        raw = MemoryRecord(
            record_id="raw-state-r1",
            namespace=NS,
            memory_type="episodic",
            content="Alice has a plan.",
            source=SourceInfo(role="user", principal="alice"),
        )
        goal = _claim("goal-state-r1", raw, "has_goal", "planned")
        await _deposit(engine, raw)
        await _deposit(engine, goal)
        assert not (await goal_state(engine, goal.record_id, namespace=NS)).achieved
        consent_gate = engine._consent_ok
        with monkeypatch.context() as denied:
            denied.setattr(
                engine,
                "_consent_ok",
                lambda record: record.record_id != raw.record_id and consent_gate(record),
            )
            with pytest.raises(ConflictError):
                await goal_state(engine, goal.record_id, namespace=NS)
    finally:
        await engine.stop()


@pytest.mark.parametrize("legacy_fault", ["wrong_relation", "bad_span"])
async def test_r1_old_malformed_carrier_fails_read_and_replay(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, legacy_fault: str
) -> None:
    # Simulate a relation accepted by the old lax validator. The current
    # reader must reject it both before and after a full event replay.
    import memspine.memories.prospective.goals as goals_module

    engine = _engine(str(tmp_path / f"old-{legacy_fault}.sqlite"))
    await engine.start()
    try:
        engine._clock = lambda: T0
        raw = MemoryRecord(
            record_id="raw-old-r1",
            namespace=NS,
            memory_type="episodic",
            content="The visit happened and fulfilled the goal.",
            source=SourceInfo(role="user", principal="alice"),
        )
        goal = _claim("goal-old-r1", raw, "has_goal", "planned")
        event = _claim("event-old-r1", raw, "visited", "asserted")
        event_env = dict(event.fingerprint.envelope)
        if legacy_fault == "wrong_relation":
            event_env["assertion_key"] = AssertionKey(
                src="alice", rel="unrelated_predicate", dst="trip", kind="event"
            ).model_dump(mode="json")
        else:
            event_env["evidence"] = [dict(event_env["evidence"][0])]
            event_env["evidence"][0]["span"] = {
                "start": 0,
                "end": 1000,
                "quote": "not in source",
            }
        event = event.model_copy(update={"fingerprint": RecordFingerprint(envelope=event_env)})
        for record in (raw, goal, event):
            await _deposit(engine, record)
        goal_ref = await claim_reference(engine, goal.record_id, namespace=NS)
        watch = await engine.watch("Notify", namespace=NS, goal=goal_ref)
        engine._clock = lambda: T0 + timedelta(seconds=1)
        with monkeypatch.context() as old_validator:
            if legacy_fault == "wrong_relation":
                registry = load_builtin_registry()
                old_validator.setattr(
                    goals_module,
                    "_registry_valid",
                    lambda envelope: registry.predicates[envelope.registry.predicate],
                )
            else:

                async def old_closure(eng: Any, storage: Any, roots: Any, ns: str) -> Any:
                    return {record.record_id: goals_module._snapshot(record) for record in roots}

                old_validator.setattr(goals_module, "_closure", old_closure)
            relation = await record_fulfilment(
                engine,
                namespace=NS,
                goal=goal_ref,
                event=await claim_reference(engine, event.record_id, namespace=NS),
                relationship_support=[
                    RelationshipCitation(
                        source=await source_reference(engine, raw.record_id, namespace=NS),
                        start=0,
                        end=9,
                    )
                ],
                actor="host:alice",
            )
        assert relation.record_id.startswith("gf_")
        assert not (await goal_state(engine, goal.record_id, namespace=NS)).achieved
        assert await engine.due(NS, T0 + timedelta(seconds=2)) == []
        await engine.rebuild()
        assert not (await goal_state(engine, goal.record_id, namespace=NS)).achieved
        assert await engine.due(NS, T0 + timedelta(seconds=2)) == []
    finally:
        await engine.stop()
