"""RM-51: typed resolver projection through accepted canonical rule facts."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select, update

from memspine import Engine
from memspine.config.schema import MemspineConfig
from memspine.derive.knowledge.entity_registry import EntityRegistry
from memspine.exceptions import StorageError
from memspine.schemas.durable.semantic import SemanticEnvelope
from memspine.services.graph.qualifier_columns import (
    QUALIFIER_COLUMNS_VERSION,
    compile_filter,
    qualifier_columns,
)
from memspine.services.graph.qualifiers import EdgeQualifiers, QualifierFilter, with_qualifiers
from memspine.services.llm.base import LLMRouter
from memspine.services.storage.outbox_tables import outbox_source_membership
from memspine.services.storage.sql_base import SqlStorage
from memspine.services.storage.sqlite.schema import (
    memory_events,
    memory_records,
    projector_offsets,
    records_projection_state,
)
from memspine.store.events import EventKind
from memspine.store.resolver_projection import (
    ResolverProjectionProof,
    projection_event_id,
    projection_input_digest,
)


def test_graph_type_filter_shared_and_native_shape_are_conjunctive() -> None:
    typed = EdgeQualifiers(subject_entity_type="concept", object_entity_type="document")
    flt = QualifierFilter(
        subject_entity_types=frozenset({"concept"}),
        object_entity_types=frozenset({"document"}),
    )
    assert flt.matches(typed)
    assert not flt.matches(EdgeQualifiers())
    assert not flt.matches(
        EdgeQualifiers(subject_entity_type="document", object_entity_type="concept")
    )
    columns = qualifier_columns(with_qualifiers({}, typed))
    assert columns["q_v"] == QUALIFIER_COLUMNS_VERSION == 3
    assert columns["q_subject_entity_type"] == "concept"
    assert columns["q_object_entity_type"] == "document"
    assert qualifier_columns(with_qualifiers({}, EdgeQualifiers()))["q_subject_entity_type"] is None
    params: dict[str, Any] = {}
    where = compile_filter(flt, "e", params)
    assert where is not None
    assert "e.q_v" in where
    assert "e.q_subject_entity_type" in where
    assert "e.q_object_entity_type" in where
    assert {"concept", "document"}.issubset(
        {value for values in params.values() if isinstance(values, list) for value in values}
    )


async def _engine(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    *,
    outbox: bool,
    resolver: bool = True,
    rolling: bool = False,
    ephemeral: bool = False,
    start: bool = True,
) -> Engine:
    async def router(
        config: MemspineConfig, hooks: object = None, wiring: object = None
    ) -> LLMRouter:
        return LLMRouter({})

    monkeypatch.setattr("memspine.runtime.container.build_llm_router", router)
    eng = Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": "rm51-test"},
        storage={"records": {"provider": "sqlite", "settings": {"path": path}}},
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={
            "episodic": {"enabled": True},
            "semantic": {"enabled": True},
            "associative": {"enabled": True, "policies": {"entity_nodes": True}},
        },
        write={
            "online_extractor": True,
            "window_extract": "facts",
            "window_async": False,
            "window_max_turns": 1,
            "window_idle_s": 0.0,
            "resolver": resolver,
        },
        workers={"outbox": outbox},
        **(
            {"event_log": {"mode": "rolling", "retention_days": 30}}
            if rolling
            else {"event_log": {"mode": "ephemeral"}}
            if ephemeral
            else {}
        ),
    )
    if start:
        await eng.start()
    return eng


@pytest.mark.parametrize("outbox", [False, True])
async def test_rule_fact_projects_typed_subject_and_object(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, outbox: bool
) -> None:
    eng = await _engine(monkeypatch, str(tmp_path / "rm51.db"), outbox=outbox)
    try:
        await eng.ingest_messages(
            [
                {
                    "message_id": "typed-1",
                    "role": "user",
                    "sender": {"id": "Mira"},
                    "content": "I work for Acme.",
                    "created_at": "2026-10-24T10:00:00+00:00",
                }
            ],
            namespace="a",
            session_id="s1",
            conversation_id="s1",
        )
        await eng.flush_windows("a")
        facts = [
            record
            for record in await eng._require_started().list_records("a", "semantic")
            if "non_generative" in record.tags
        ]
        assert len(facts) == 1
        events = await eng._require_started().read_events(after_seq=0, limit=1000)
        markers = [
            event
            for event in events
            if event.kind is EventKind.MARKER and event.actor == "resolver_projection"
        ]
        assert {event.payload["type"] for event in markers} == {"person", "organisation"}
        assert {event.payload["projection"]["selector"] for event in markers} == {
            "subject",
            "object",
        }
        storage = eng._require_started()
        for original in markers:
            recovered = await storage.append_registry_projection(
                original.model_copy(update={"seq": None})
            )
            assert recovered.seq == original.seq
            assert recovered.payload == original.payload
        after_retry = await storage.read_events(after_seq=0, limit=1000)
        assert len([event for event in after_retry if event.actor == "resolver_projection"]) == 2
        assert eng._sql is not None
        async with eng._sql.engine.connect() as conn:
            head = await conn.scalar(select(func.max(memory_events.c.seq)))
            cursor = await conn.scalar(select(records_projection_state.c.cursor))
            offset = await conn.scalar(
                select(projector_offsets.c.last_seq).where(
                    projector_offsets.c.projector_name == "records"
                )
            )
        assert head == cursor == offset
    finally:
        await eng.stop()


async def test_native_duplicate_certifies_prior_marker_only_lag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    eng = await _engine(monkeypatch, str(tmp_path / "marker-suffix.db"), outbox=False)
    try:
        storage = eng._require_started()
        append = storage.append_event

        async def stop_after_resolver_markers(event: Any) -> Any:
            if event.kind is EventKind.MARKER and event.actor == "system":
                prior = await storage.read_events(after_seq=0, limit=1000)
                if len([item for item in prior if item.actor == "resolver_projection"]) == 2:
                    raise RuntimeError("stop before the next nonresolver event")
            return await append(event)

        monkeypatch.setattr(storage, "append_event", stop_after_resolver_markers)
        await eng.ingest_messages(
            [
                {
                    "message_id": "typed-marker-suffix",
                    "role": "user",
                    "sender": {"id": "Mira"},
                    "content": "I work for Acme.",
                    "created_at": "2026-10-24T10:00:00+00:00",
                }
            ],
            namespace="a",
            session_id="s1",
            conversation_id="s1",
        )
        try:
            await eng.flush_windows("a")
        except RuntimeError as exc:
            assert "stop before the next nonresolver event" in str(exc)
        monkeypatch.setattr(storage, "append_event", append)
        markers = [
            event
            for event in await storage.read_events(after_seq=0, limit=1000)
            if event.actor == "resolver_projection"
        ]
        assert len(markers) == 2 and eng._sql is not None
        prior_head = min(event.seq or 0 for event in markers) - 1
        suffix = [event for event in await storage.read_events(after_seq=prior_head, limit=1000)]
        assert {event.actor for event in suffix} == {"resolver_projection"}, [
            (event.seq, event.kind, event.actor) for event in suffix
        ]
        async with eng._sql.engine.begin() as conn:
            await conn.execute(update(records_projection_state).values(cursor=prior_head))
            await conn.execute(
                update(projector_offsets)
                .where(projector_offsets.c.projector_name == "records")
                .values(last_seq=prior_head)
            )
        replay = await storage.append_registry_projection(
            markers[0].model_copy(update={"seq": None})
        )
        assert replay.seq == markers[0].seq
        async with eng._sql.engine.connect() as conn:
            assert await conn.scalar(select(records_projection_state.c.cursor)) == max(
                event.seq or 0 for event in markers
            )
            assert await conn.scalar(
                select(projector_offsets.c.last_seq).where(
                    projector_offsets.c.projector_name == "records"
                )
            ) == max(event.seq or 0 for event in markers)
    finally:
        await eng.stop()


@pytest.mark.parametrize(
    "mutation",
    ["type", "name", "scope", "citations", "schema", "claim_version", "claim_digest", "claim_id"],
)
async def test_native_suffix_rejects_marker_not_bound_to_canonical_claim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, mutation: str
) -> None:
    eng = await _engine(monkeypatch, str(tmp_path / f"suffix-{mutation}.db"), outbox=False)
    try:
        await eng.ingest_messages(
            [
                {
                    "message_id": f"typed-{mutation}",
                    "role": "user",
                    "sender": {"id": "Mira"},
                    "content": "I work for Acme.",
                    "created_at": "2026-10-24T10:00:00+00:00",
                }
            ],
            namespace="a",
            session_id="s1",
            conversation_id="s1",
        )
        await eng.flush_windows("a")
        storage = eng._require_started()
        valid = next(
            event
            for event in await storage.read_events(after_seq=0, limit=1000)
            if event.actor == "resolver_projection"
        )
        old_proof = ResolverProjectionProof.model_validate(valid.payload["projection"])
        key = f"replay:untrusted-{mutation}"
        claim = old_proof.claim
        if mutation == "claim_version":
            claim = claim.model_copy(update={"version": claim.version + 1})
        elif mutation == "claim_digest":
            claim = claim.model_copy(update={"envelope_digest": "0" * 64})
        elif mutation == "claim_id":
            claim = claim.model_copy(update={"record_id": "not-the-canonical-claim"})
        proof = old_proof.model_copy(
            update={
                "authorization_key": key,
                "claim": claim,
                "input_digest": projection_input_digest(key, claim, old_proof.selector),
            }
        )
        payload = deepcopy(valid.payload)
        payload["projection"] = proof.model_dump(mode="json")
        if mutation == "type":
            payload["type"] = "fictional_wrong_type"
        elif mutation == "name":
            payload["name" if payload["marker"] == "entity.create" else "surface"] = "Wrong"
        elif mutation == "scope":
            payload["scope"] = ["default", "different-owner"]
        elif mutation == "citations":
            payload["source_versions"] = [int(item) + 1 for item in payload["source_versions"]]
        elif mutation == "schema":
            payload["projection"]["unexpected"] = True
        forged = valid.model_copy(
            update={
                "seq": None,
                "event_id": projection_event_id(key, claim.record_id, old_proof.selector),
                "payload": payload,
            }
        )
        # Out-of-band test corruption retains the adversarial lagged canonical
        # marker. The replay API itself now refuses caller-supplied events.
        assert isinstance(storage, SqlStorage)
        assert eng._sql is not None
        async with eng._sql.engine.begin() as conn:
            await conn.execute(storage._event_insert(forged))
        assert eng._windows is not None and eng._windows._resolver is not None
        warm_before = set(eng._windows._resolver._projection_events)
        async with eng._sql.engine.connect() as conn:
            before_cursor = await conn.scalar(select(records_projection_state.c.cursor))
            before_offset = await conn.scalar(
                select(projector_offsets.c.last_seq).where(
                    projector_offsets.c.projector_name == "records"
                )
            )
        with pytest.raises(StorageError, match="records projection lags committed events"):
            await storage.append_registry_projection(valid.model_copy(update={"seq": None}))
        assert eng._windows._resolver._projection_events == warm_before
        async with eng._sql.engine.connect() as conn:
            assert await conn.scalar(select(records_projection_state.c.cursor)) == before_cursor
            assert (
                await conn.scalar(
                    select(projector_offsets.c.last_seq).where(
                        projector_offsets.c.projector_name == "records"
                    )
                )
                == before_offset
            )
    finally:
        await eng.stop()


@pytest.mark.parametrize(
    "mutation",
    [
        "valid",
        "type",
        "name",
        "scope",
        "citations",
        "schema",
        "claim_version",
        "claim_digest",
        "claim_id",
        "namespace",
        "actor",
        "kind",
    ],
)
async def test_mongo_suffix_uses_canonical_marker_validation_before_cursor_fold(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, mutation: str
) -> None:
    pytest.importorskip("pymongo")
    from memspine.services.storage.mongodb import MongoRecordsStore

    eng = await _engine(monkeypatch, str(tmp_path / f"mongo-suffix-{mutation}.db"), outbox=False)
    try:
        await eng.ingest_messages(
            [
                {
                    "message_id": f"mongo-typed-{mutation}",
                    "role": "user",
                    "sender": {"id": "Mira"},
                    "content": "I work for Acme.",
                    "created_at": "2026-10-24T10:00:00+00:00",
                }
            ],
            namespace="a",
            session_id="s1",
            conversation_id="s1",
        )
        await eng.flush_windows("a")
        storage = eng._require_started()
        valid = next(
            event
            for event in await storage.read_events(after_seq=0, limit=1000)
            if event.actor == "resolver_projection"
        )
        proof = ResolverProjectionProof.model_validate(valid.payload["projection"])
        canonical = (await storage.get_records([proof.claim.record_id]))[proof.claim.record_id]
        payload = deepcopy(valid.payload)
        if mutation == "type":
            payload["type"] = "fictional_wrong_type"
        elif mutation == "name":
            payload["name" if payload["marker"] == "entity.create" else "surface"] = "Wrong"
        elif mutation == "scope":
            payload["scope"] = ["default", "different-owner"]
        elif mutation == "citations":
            payload["source_versions"] = [int(item) + 1 for item in payload["source_versions"]]
        elif mutation == "schema":
            payload["projection"]["unexpected"] = True
        elif mutation in {"claim_version", "claim_digest", "claim_id"}:
            claim = proof.claim.model_copy(
                update={
                    "version": proof.claim.version + 1
                    if mutation == "claim_version"
                    else proof.claim.version,
                    "envelope_digest": "0" * 64
                    if mutation == "claim_digest"
                    else proof.claim.envelope_digest,
                    "record_id": "not-the-canonical-claim"
                    if mutation == "claim_id"
                    else proof.claim.record_id,
                }
            )
            payload["projection"] = proof.model_copy(
                update={
                    "claim": claim,
                    "input_digest": projection_input_digest(
                        proof.authorization_key, claim, proof.selector
                    ),
                }
            ).model_dump(mode="json")
        old = valid.model_copy(
            update={
                "payload": payload,
                "event_id": projection_event_id(
                    proof.authorization_key,
                    "not-the-canonical-claim" if mutation == "claim_id" else proof.claim.record_id,
                    proof.selector,
                ),
                "namespace": "different-owner" if mutation == "namespace" else valid.namespace,
                "actor": "other-writer" if mutation == "actor" else valid.actor,
                "kind": EventKind.WRITE if mutation == "kind" else valid.kind,
            }
        )
        cursor = (old.seq or 0) - 1
        folds: list[str] = []

        class ReachedLaterGuard(Exception):
            pass

        class Collection:
            def __init__(self, name: str) -> None:
                self.name = name

            async def update_one(self, *_args: Any, **_kwargs: Any) -> Any:
                if self.name in {"records_projection_state", "offsets"}:
                    folds.append(self.name)
                return SimpleNamespace(matched_count=1)

            async def find_one(self, *_args: Any, **_kwargs: Any) -> Any:
                if self.name == "events":
                    return {"_id": old.seq}
                if self.name == "records":
                    return {"_id": canonical.record_id}
                raise AssertionError(self.name)

            def find(self, *_args: Any, **_kwargs: Any) -> Any:
                if self.name == "records":
                    raise ReachedLaterGuard
                assert self.name == "events"

                async def rows() -> Any:
                    yield {"event": old}

                return rows()

        mongo = MongoRecordsStore.__new__(MongoRecordsStore)
        monkeypatch.setattr(mongo, "_c", lambda name: Collection(name))
        monkeypatch.setattr(mongo, "_doc_to_event", lambda doc: doc["event"])
        monkeypatch.setattr(mongo, "_doc_to_record", lambda _doc: canonical)

        async def noop(*_args: Any, **_kwargs: Any) -> None:
            return None

        async def transaction(body: Any) -> Any:
            return await body(None)

        async def guard(_session: Any) -> Any:
            return {"pruned_through": 0}, cursor

        monkeypatch.setattr(mongo, "_graph_source_guard", noop)
        monkeypatch.setattr(mongo, "_records_guard", guard)
        monkeypatch.setattr(mongo, "_records_register", noop)
        monkeypatch.setattr(mongo, "_transaction", transaction)
        fresh = valid.model_copy(update={"seq": None})
        if mutation == "valid":
            with pytest.raises(ReachedLaterGuard):
                await mongo.append_registry_projection(fresh)
            assert folds == ["records_projection_state", "offsets"]
        else:
            with pytest.raises(StorageError, match="records projection lags committed events"):
                await mongo.append_registry_projection(fresh)
            assert folds == []
    finally:
        await eng.stop()


async def test_rolling_prune_keeps_receipt_markers_and_certified_cursor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    eng = await _engine(
        monkeypatch, str(tmp_path / "rolling-marker.db"), outbox=False, rolling=True
    )
    try:
        await eng.ingest_messages(
            [
                {
                    "message_id": "typed-rolling",
                    "role": "user",
                    "sender": {"id": "Mira"},
                    "content": "I work for Acme.",
                    "created_at": "2026-10-24T10:00:00+00:00",
                }
            ],
            namespace="a",
            session_id="s1",
            conversation_id="s1",
        )
        await eng.flush_windows("a")
        storage = eng._require_started()
        markers = [
            event
            for event in await storage.read_events(after_seq=0, limit=1000)
            if event.actor == "resolver_projection"
        ]
        assert len(markers) == 2
        assert await storage.prune_events(datetime.now(UTC) + timedelta(days=1)) > 0
        retained = await storage.read_events(after_seq=0, limit=1000)
        assert {event.event_id for event in retained if event.actor == "resolver_projection"} == {
            event.event_id for event in markers
        }
        assert eng._sql is not None
        async with eng._sql.engine.connect() as conn:
            head = await conn.scalar(select(func.max(memory_events.c.seq)))
            cursor = await conn.scalar(select(records_projection_state.c.cursor))
            offset = await conn.scalar(
                select(projector_offsets.c.last_seq).where(
                    projector_offsets.c.projector_name == "records"
                )
            )
        assert head is not None and cursor == offset and cursor >= head
        replay = await storage.append_registry_projection(
            markers[0].model_copy(update={"seq": None})
        )
        assert replay.seq == markers[0].seq
    finally:
        await eng.stop()


async def test_ephemeral_resolver_off_preserves_rule_facts_without_durable_markers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    eng = await _engine(
        monkeypatch, str(tmp_path / "ephemeral.db"), outbox=False, resolver=False, ephemeral=True
    )
    try:
        await eng.ingest_messages(
            [
                {
                    "message_id": "ephemeral-rule",
                    "role": "user",
                    "sender": {"id": "Mira"},
                    "content": "I work for Acme.",
                    "created_at": "2026-10-24T10:00:00+00:00",
                }
            ],
            namespace="a",
            session_id="s1",
            conversation_id="s1",
        )
        await eng.flush_windows("a")
        storage = eng._require_started()
        assert len(await storage.list_records("a", "semantic")) == 1
        assert not [
            event
            for event in await storage.read_events(after_seq=0, limit=1000)
            if event.actor == "resolver_projection"
        ]
        from memspine.store.events import MemoryEvent

        with pytest.raises(StorageError, match="fresh durable marker"):
            await storage.append_registry_projection(
                MemoryEvent(
                    kind=EventKind.MARKER,
                    namespace="a",
                    actor="resolver_projection",
                    payload={},
                )
            )
    finally:
        await eng.stop()


@pytest.mark.parametrize("outbox", [False, True])
async def test_ephemeral_resolver_on_warms_without_durable_obligation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, outbox: bool
) -> None:
    eng = await _engine(
        monkeypatch, str(tmp_path / "ephemeral-on.db"), outbox=outbox, resolver=True, ephemeral=True
    )
    try:
        assert eng._windows is not None
        assert eng._entity_resolve_stage is not None
        deposit = eng._windows._deposit_fact
        assert deposit is not None

        async def observed_deposit(*args: Any, **kwargs: Any) -> Any:
            assert not eng._entity_resolve_stage.registry._history
            stored = await deposit(*args, **kwargs)
            assert not eng._entity_resolve_stage.registry._history
            return stored

        eng._windows._deposit_fact = observed_deposit
        raw_rows = await eng.ingest_messages(
            [
                {
                    "message_id": "ephemeral-resolver-on",
                    "role": "user",
                    "sender": {"id": "Mira"},
                    "content": "I work for Acme.",
                    "created_at": "2026-10-24T10:00:00+00:00",
                }
            ],
            namespace="a",
            session_id="s1",
            conversation_id="s1",
        )
        await eng.flush_windows("a")
        claims = await eng._require_started().list_records("a", "semantic")
        assert len(claims) == 1
        assert not [
            claim
            for claim in claims
            if isinstance(claim.fingerprint.envelope, dict)
            and "resolver_projection_inline" in claim.fingerprint.envelope.get("extras", {})
        ]
        assert len(eng._entity_resolve_stage.registry._history) == 2
        assert not [
            event
            for event in await eng._require_started().read_events(after_seq=0, limit=1000)
            if event.actor == "resolver_projection"
        ]
        assert len(raw_rows) == 1
        await eng._entity_resolve_stage.forget_sources([raw_rows[0].record_id])
        assert all(
            not payload.get("name") and not payload.get("alias") and not payload.get("type")
            for payload in eng._entity_resolve_stage.registry._history
        )
    finally:
        await eng.stop()


@pytest.mark.parametrize("outbox", [False, True])
async def test_ephemeral_resolver_reopen_does_not_invent_durable_marker_history(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, outbox: bool
) -> None:
    path = str(tmp_path / "ephemeral-reopen.db")
    first = await _engine(monkeypatch, path, outbox=outbox, ephemeral=True)
    try:
        await first.ingest_messages(
            [
                {
                    "message_id": "ephemeral-reopen",
                    "role": "user",
                    "sender": {"id": "Mira"},
                    "content": "I work for Acme.",
                    "created_at": "2026-10-24T10:00:00+00:00",
                }
            ],
            namespace="a",
            session_id="s1",
            conversation_id="s1",
        )
        await first.flush_windows("a")
        assert first._entity_resolve_stage is not None
        assert len(first._entity_resolve_stage.registry._history) == 2
    finally:
        await first.stop()
    reopened = await _engine(monkeypatch, path, outbox=outbox, ephemeral=True)
    try:
        assert len(await reopened._require_started().list_records("a", "semantic")) == 1
        assert reopened._entity_resolve_stage is not None
        await reopened._entity_resolve_stage._load()
        assert not reopened._entity_resolve_stage.registry._history
    finally:
        await reopened.stop()


@pytest.mark.parametrize("source_change", ["erase", "quarantine", "namespace", "version"])
async def test_ephemeral_resolver_refuses_changed_raw_before_warm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, source_change: str
) -> None:
    eng = await _engine(
        monkeypatch, str(tmp_path / "ephemeral-stale.db"), outbox=False, ephemeral=True
    )
    try:
        raw_rows = await eng.ingest_messages(
            [
                {
                    "message_id": "ephemeral-stale",
                    "role": "user",
                    "sender": {"id": "Mira"},
                    "content": "I work for Acme.",
                    "created_at": "2026-10-24T10:00:00+00:00",
                }
            ],
            namespace="a",
            session_id="s1",
            conversation_id="s1",
        )
        await eng.flush_windows("a")
        assert len(raw_rows) == 1
        raw = raw_rows[0]
        storage = eng._require_started()
        claim = (await storage.list_records("a", "semantic"))[0]
        assert eng._entity_resolve_stage is not None
        stage = eng._entity_resolve_stage
        stage.registry = EntityRegistry()
        stage._projection_events.clear()
        source_proof = {
            "namespace": "a",
            "record_id": raw.record_id,
            "version": raw.version,
            "content_hash": raw.content_fingerprint,
            "erasure_generation": 0,
        }
        if source_change == "erase":
            await storage.delete_record(raw.record_id)
        elif source_change == "namespace":
            source_proof["namespace"] = "other"
        else:
            changes = {
                "quarantine": {"quarantined": True},
                "version": {"version": raw.version + 1},
            }[source_change]
            await storage.upsert_record(raw.model_copy(update=changes))
        with pytest.raises(ValueError, match="volatile resolver raw source changed"):
            await stage.project_volatile_claim("a", claim, [source_proof])
        assert not stage.registry._history
    finally:
        await eng.stop()


async def test_ephemeral_resolver_revalidates_old_support_before_later_name_use(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    eng = await _engine(
        monkeypatch, str(tmp_path / "ephemeral-revalidate.db"), outbox=False, ephemeral=True
    )
    try:
        raw_rows = await eng.ingest_messages(
            [
                {
                    "message_id": "ephemeral-revalidate",
                    "role": "user",
                    "sender": {"id": "Mira"},
                    "content": "I work for Acme.",
                    "created_at": "2026-10-24T10:00:00+00:00",
                }
            ],
            namespace="a",
            session_id="s1",
            conversation_id="s1",
        )
        await eng.flush_windows("a")
        raw = raw_rows[0]
        storage = eng._require_started()
        claim = (await storage.list_records("a", "semantic"))[0]
        envelope = SemanticEnvelope.model_validate(claim.fingerprint.envelope)
        assert eng._entity_resolve_stage is not None
        stage = eng._entity_resolve_stage
        assert len(stage.registry._history) == 2
        await storage.upsert_record(raw.model_copy(update={"version": raw.version + 1}))
        await stage.resolve_surface(
            "Other",
            scope=envelope.scope,
            key=(envelope.scope.tenant, envelope.scope.owner),
            source_refs=((raw.record_id, raw.version + 1),),
            namespace="a",
        )
        assert all(
            not payload.get("name") and not payload.get("alias") and not payload.get("type")
            for payload in stage.registry._history[:2]
        )
    finally:
        await eng.stop()


@pytest.mark.parametrize("recovery_outbox", [False, True])
async def test_inline_accepted_intent_recovers_after_resolver_flag_turns_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, recovery_outbox: bool
) -> None:
    path = str(tmp_path / "recover.db")
    eng = await _engine(monkeypatch, path, outbox=False)
    try:
        assert eng._windows is not None

        async def fail_projection(*args: Any, **kwargs: Any) -> int:
            raise RuntimeError("injected post-write projection failure")

        eng._windows._resolver.project_inline_claim = fail_projection
        await eng.ingest_messages(
            [
                {
                    "message_id": "typed-recover",
                    "role": "user",
                    "sender": {"id": "Mira"},
                    "content": "I work for Acme.",
                    "created_at": "2026-10-24T10:00:00+00:00",
                }
            ],
            namespace="a",
            session_id="s1",
            conversation_id="s1",
        )
        with pytest.raises(RuntimeError, match="injected post-write"):
            await eng.flush_windows("a")
        facts = await eng._require_started().list_records("a", "semantic")
        assert len(facts) == 1
        assert "resolver_projection_inline" in facts[0].fingerprint.envelope["extras"]
    finally:
        await eng.stop()
    reopened = await _engine(monkeypatch, path, outbox=recovery_outbox, resolver=False)
    try:
        # Startup must complete accepted pending intent before any flush or read.
        events = await reopened._require_started().read_events(after_seq=0, limit=1000)
        markers = [event for event in events if event.actor == "resolver_projection"]
        assert {event.payload["type"] for event in markers} == {"person", "organisation"}
        await reopened.flush_windows("a")
        raw_id = markers[0].payload["projection"]["claim"]["raw_sources"][0]["record_id"]
        await reopened.forget(raw_id, namespace="a", hard=True, cascade=False)
    finally:
        await reopened.stop()
    after_erasure = await _engine(monkeypatch, path, outbox=recovery_outbox, resolver=False)
    try:
        assert not [
            event
            for event in await after_erasure._require_started().read_events(after_seq=0, limit=1000)
            if event.actor == "resolver_projection" and event.payload.get("name")
        ]
        await after_erasure.flush_windows("a")
    finally:
        await after_erasure.stop()


async def test_pending_inline_projection_failure_refuses_start_then_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    path = str(tmp_path / "startup-retry.db")
    writer = await _engine(monkeypatch, path, outbox=False)
    try:
        assert writer._windows is not None

        async def fail_before_marker(*args: Any, **kwargs: Any) -> int:
            raise RuntimeError("leave accepted inline claim pending")

        writer._windows._resolver.project_inline_claim = fail_before_marker
        await writer.ingest_messages(
            [
                {
                    "message_id": "pending-startup",
                    "role": "user",
                    "sender": {"id": "Mira"},
                    "content": "I work for Acme.",
                    "created_at": "2026-10-24T10:00:00+00:00",
                }
            ],
            namespace="a",
            session_id="s1",
            conversation_id="s1",
        )
        with pytest.raises(RuntimeError, match="leave accepted inline claim"):
            await writer.flush_windows("a")
        assert len(await writer._require_started().list_records("a", "semantic")) == 1
    finally:
        await writer.stop()

    async def fail_native_append(self: SqlStorage, event: Any) -> Any:
        raise RuntimeError("injected startup marker append failure")

    with monkeypatch.context() as patch:
        patch.setattr(SqlStorage, "append_registry_projection", fail_native_append)
        failed = await _engine(monkeypatch, path, outbox=False, resolver=False, start=False)
        with pytest.raises(RuntimeError, match="injected startup marker append failure"):
            await failed.start()
        assert failed._started is False

    reopened = await _engine(monkeypatch, path, outbox=False, resolver=False)
    try:
        markers = [
            event
            for event in await reopened._require_started().read_events(after_seq=0, limit=1000)
            if event.actor == "resolver_projection"
        ]
        assert {event.payload["type"] for event in markers} == {"person", "organisation"}
    finally:
        await reopened.stop()


async def test_outbox_complete_receipt_recovers_before_changed_extractor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    path = str(tmp_path / "complete.db")
    eng = await _engine(monkeypatch, path, outbox=True)
    try:
        assert eng._windows is not None

        async def fail_projection(*args: Any, **kwargs: Any) -> int:
            raise RuntimeError("injected completed projection failure")

        eng._windows._resolver.project_finalized_receipt = fail_projection
        await eng.ingest_messages(
            [
                {
                    "message_id": "typed-complete",
                    "role": "user",
                    "sender": {"id": "Mira"},
                    "content": "I work for Acme.",
                    "created_at": "2026-10-24T10:00:00+00:00",
                }
            ],
            namespace="a",
            session_id="s1",
            conversation_id="s1",
        )
        await eng.flush_windows("a")
        facts = await eng._require_started().list_records("a", "semantic")
        assert len(facts) == 1
        events = await eng._require_started().read_events(after_seq=0, limit=1000)
        assert not [event for event in events if event.actor == "resolver_projection"]
    finally:
        await eng.stop()
    reopened = await _engine(monkeypatch, path, outbox=True, resolver=False)
    try:
        assert reopened._windows is not None

        class FailingExtractor:
            identity = "changed-failing-extractor"

            async def extract(self, record: Any, scope: Any) -> Any:
                raise AssertionError("completed receipt must bypass extractor")

        reopened._windows._non_generative_extractor = FailingExtractor()
        await reopened.flush_windows("a")
        events = await reopened._require_started().read_events(after_seq=0, limit=1000)
        assert {
            event.payload["type"] for event in events if event.actor == "resolver_projection"
        } == {
            "person",
            "organisation",
        }
        assert len(await reopened._require_started().list_records("a", "semantic")) == 1
    finally:
        await reopened.stop()


async def test_native_outbox_projection_rejects_changed_erasure_generation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    eng = await _engine(monkeypatch, str(tmp_path / "generation.db"), outbox=True)
    try:
        await eng.ingest_messages(
            [
                {
                    "message_id": "typed-generation",
                    "role": "user",
                    "sender": {"id": "Mira"},
                    "content": "I work for Acme.",
                    "created_at": "2026-10-24T10:00:00+00:00",
                }
            ],
            namespace="a",
            session_id="s1",
            conversation_id="s1",
        )
        await eng.flush_windows("a")
        storage = eng._require_started()
        marker = next(
            event
            for event in await storage.read_events(after_seq=0, limit=1000)
            if event.actor == "resolver_projection"
        )
        source_id = marker.payload["projection"]["claim"]["raw_sources"][0]["record_id"]
        assert eng._sql is not None
        async with eng._sql.engine.begin() as conn:
            await conn.execute(
                update(outbox_source_membership)
                .where(outbox_source_membership.c.record_id == source_id)
                .values(erasure_generation=outbox_source_membership.c.erasure_generation + 1)
            )
        with pytest.raises(StorageError, match="membership changed"):
            await storage.append_registry_projection(marker.model_copy(update={"seq": None}))
    finally:
        await eng.stop()


@pytest.mark.parametrize(
    ("target", "change"),
    [
        ("claim", {"version": 2}),
        ("raw", {"content_fingerprint": "replaced-raw-content"}),
        ("raw", {"quarantined": True}),
    ],
)
async def test_native_duplicate_marker_rechecks_current_claim_and_raw_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, target: str, change: dict[str, Any]
) -> None:
    eng = await _engine(monkeypatch, str(tmp_path / "native-current.db"), outbox=True)
    try:
        await eng.ingest_messages(
            [
                {
                    "message_id": "typed-current",
                    "role": "user",
                    "sender": {"id": "Mira"},
                    "content": "I work for Acme.",
                    "created_at": "2026-10-24T10:00:00+00:00",
                }
            ],
            namespace="a",
            session_id="s1",
            conversation_id="s1",
        )
        await eng.flush_windows("a")
        storage = eng._require_started()
        marker = next(
            event
            for event in await storage.read_events(after_seq=0, limit=1000)
            if event.actor == "resolver_projection"
        )
        proof = marker.payload["projection"]["claim"]
        record_id = (
            proof["record_id"] if target == "claim" else proof["raw_sources"][0]["record_id"]
        )
        assert eng._sql is not None
        async with eng._sql.engine.begin() as conn:
            await conn.execute(
                update(memory_records)
                .where(memory_records.c.record_id == record_id)
                .values(**change)
            )
        with pytest.raises(StorageError, match="canonical claim is unavailable|raw source changed"):
            await storage.append_registry_projection(marker.model_copy(update={"seq": None}))
    finally:
        await eng.stop()
