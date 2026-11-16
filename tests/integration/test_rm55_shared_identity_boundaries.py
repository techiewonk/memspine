"""RM-55 negative and independent-support boundaries through the public Engine."""

from __future__ import annotations

from pathlib import Path

import pytest

from memspine import Engine
from memspine.exceptions import ConflictError
from memspine.schemas.durable.common import SourceRef
from memspine.services.graph.qualifiers import QualifierFilter
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import MemoryRecord, SourceInfo


def _engine(path: Path) -> Engine:
    return Engine(
        template="core",
        dotenv_path=None,
        storage={"records": {"provider": "sqlite", "settings": {"path": str(path)}}},
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={
            "semantic": {"enabled": True},
            "shared": {"enabled": True},
            "associative": {"enabled": True, "policies": {"entity_nodes": True}},
        },
    )


async def _write_entity(eng: Engine, namespace: str, name: str):
    record = await eng.write(
        f"{name} has a {namespace} profile.",
        namespace=namespace,
        memory_type="semantic",
        entity=name,
        tags=["entity_ref:new", "entity_type:person"],
        source=SourceInfo(role="user", channel="profile"),
    )
    assert eng._associative is not None
    ids = await (await eng._associative.entity_lookup(namespace)).get(name.lower())
    assert len(ids) == 1
    return record, ids[0]


async def _identity_evidence(
    eng: Engine, content: str, *, namespace: str = "reader", channel: str = "identity_evidence"
):
    return await eng.write(
        content,
        namespace=namespace,
        memory_type="semantic",
        source=SourceInfo(role="user", channel=channel),
    )


def _ref(record) -> SourceRef:
    return SourceRef(id=record.record_id, version=record.version)


async def _bind(eng: Engine, keep: str, absorb: str, grant, evidence):
    assertion = await eng.assert_shared_identity(
        keep,
        absorb,
        grantee_namespace="reader",
        grant=_ref(grant),
        source_evidence=[_ref(evidence)],
    )
    return await eng.merge_shared_entities(
        keep, absorb, grantee_namespace="reader", grant=_ref(grant), evidence=[_ref(assertion)]
    )


async def test_partial_scope_and_grant_alone_do_not_bind(tmp_path: Path) -> None:
    eng = _engine(tmp_path / "scope.sqlite")
    await eng.start()
    try:
        _, owner_id = await _write_entity(eng, "owner", "Bram")
        _, reader_id = await _write_entity(eng, "reader", "Bram")
        grant = await eng.grant("reader", namespace="owner", memory_types=["episodic"])
        evidence = await _identity_evidence(eng, "The owner Bram is my cousin Bram.")
        with pytest.raises(ConflictError):
            await _bind(eng, reader_id, owner_id, grant, evidence)
        assert await eng.shared_identity_bindings("reader") == []

        grant = await eng.grant("reader", namespace="owner", memory_types=["semantic"])
        plain = await _identity_evidence(
            eng, "The owner Bram is my cousin Bram.", channel="profile"
        )
        with pytest.raises(ConflictError):
            await eng.merge_shared_entities(
                reader_id,
                owner_id,
                grantee_namespace="reader",
                grant=_ref(grant),
                evidence=[_ref(plain)],
            )
        names_only = await _identity_evidence(eng, "Bram appears in owner notes.")
        with pytest.raises(ConflictError):
            await eng.merge_shared_entities(
                reader_id,
                owner_id,
                grantee_namespace="reader",
                grant=_ref(grant),
                evidence=[_ref(names_only)],
            )
        conflict = await _identity_evidence(eng, "The owner Bram is not my cousin Bram.")
        with pytest.raises(ConflictError):
            await eng.merge_shared_entities(
                reader_id,
                owner_id,
                grantee_namespace="reader",
                grant=_ref(grant),
                evidence=[_ref(conflict)],
            )
        assert await eng.shared_identity_bindings("reader") == []
    finally:
        await eng.stop()


async def test_independent_evidence_and_known_time(tmp_path: Path) -> None:
    eng = _engine(tmp_path / "independent.sqlite")
    await eng.start()
    try:
        owner_record, owner_id = await _write_entity(eng, "owner", "Bram")
        reader_record, reader_id = await _write_entity(eng, "reader", "Bram")
        grant = await eng.grant("reader", namespace="owner", memory_types=["semantic"])
        first = await _identity_evidence(eng, "The owner Bram is my cousin Bram.")
        cutoff = first.recorded_at
        first_binding = await _bind(eng, reader_id, owner_id, grant, first)
        assert await eng.shared_identity_bindings("reader", known_at=cutoff) == []
        assert {r.record_id for r in await eng.shared_entity_records(reader_id, "reader")} == {
            owner_record.record_id,
            reader_record.record_id,
        }
        assert {
            r.record_id
            for r in await eng.shared_entity_records(reader_id, "reader", known_at=cutoff)
        } == {reader_record.record_id}
        assert await eng.shared_entity_records(reader_id, "owner") == []
        second = await _identity_evidence(eng, "I identify owner Bram as my cousin Bram.")
        second_binding = await _bind(eng, reader_id, owner_id, grant, second)
        assert {b.id for b in await eng.shared_identity_bindings("reader")} == {
            first_binding.id,
            second_binding.id,
        }
        await eng.forget(first.record_id, namespace="reader", hard=True)
        assert [b.id for b in await eng.shared_identity_bindings("reader")] == [second_binding.id]
        assert owner_record.record_id in {
            r.record_id for r in await eng.shared_entity_records(reader_id, "reader")
        }
        assert eng._graph is not None
        live = [
            e
            for e in await eng._graph.edge_list("reader")
            if e.rel_type == "same_as" and e.weight > 0
        ]
        assert len(live) == 1
        assert first.record_id not in str(live[0].properties)
        await eng.revoke("reader", namespace="owner")
        assert await eng.shared_identity_bindings("reader") == []
        assert {r.record_id for r in await eng.shared_entity_records(reader_id, "reader")} == {
            reader_record.record_id
        }
        assert await eng.shared_identity_bindings("reader", known_at=second_binding.known_at) == []
        assert [
            e
            for e in await eng._graph.edge_list("reader")
            if e.rel_type == "same_as" and e.weight > 0
        ] == []
        assert first.record_id not in str(await eng._graph.edge_list("reader"))
    finally:
        await eng.stop()


async def test_no_reverse_or_transitive_grant_and_owner_source_erasure(tmp_path: Path) -> None:
    eng = _engine(tmp_path / "chain.sqlite")
    await eng.start()
    try:
        owner_record, owner_id = await _write_entity(eng, "owner", "Bram")
        _, middle_id = await _write_entity(eng, "middle", "Bram")
        _, reader_id = await _write_entity(eng, "reader", "Bram")
        owner_grant = await eng.grant("middle", namespace="owner", memory_types=["semantic"])
        middle_grant = await eng.grant("reader", namespace="middle", memory_types=["semantic"])
        evidence = await _identity_evidence(eng, "The owner Bram is my cousin Bram.")
        with pytest.raises(ConflictError):
            await _bind(eng, reader_id, owner_id, middle_grant, evidence)
        with pytest.raises(ConflictError):
            await _bind(eng, reader_id, middle_id, owner_grant, evidence)
        assert await eng.shared_identity_bindings("reader") == []
        assert await eng.shared_identity_bindings("owner") == []

        direct = await eng.grant("reader", namespace="owner", memory_types=["semantic"])
        await _bind(eng, reader_id, owner_id, direct, evidence)
        assert len(await eng.shared_identity_bindings("reader")) == 1
        assert await eng.shared_identity_bindings("owner") == []
        await eng.forget(owner_record.record_id, namespace="owner", hard=True)
        assert await eng.shared_identity_bindings("reader") == []
        await eng.rebuild()
        assert await eng.shared_identity_bindings("reader") == []
    finally:
        await eng.stop()


async def test_revoke_during_binding_commit_cannot_leave_live_edge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = _engine(tmp_path / "race.sqlite")
    await eng.start()
    try:
        _, owner_id = await _write_entity(eng, "owner", "Bram")
        _, reader_id = await _write_entity(eng, "reader", "Bram")
        grant = await eng.grant("reader", namespace="owner", memory_types=["semantic"])
        source = await _identity_evidence(eng, "Identidad compartida.")
        assertion = await eng.assert_shared_identity(
            reader_id,
            owner_id,
            grantee_namespace="reader",
            grant=_ref(grant),
            source_evidence=[_ref(source)],
        )
        original = eng._append_and_project
        fired = False

        async def revoke_after_marker(event):
            nonlocal fired
            await original(event)
            if (
                not fired
                and event.kind is EventKind.MARKER
                and event.payload.get("marker") == "shared_identity.binding"
            ):
                fired = True
                await eng.revoke("reader", namespace="owner")

        monkeypatch.setattr(eng, "_append_and_project", revoke_after_marker)
        with pytest.raises(ConflictError, match="changed during shared merge"):
            await eng.merge_shared_entities(
                reader_id,
                owner_id,
                grantee_namespace="reader",
                grant=_ref(grant),
                evidence=[_ref(assertion)],
            )
        assert fired
        assert await eng.shared_identity_bindings("reader") == []
        assert eng._graph is not None
        assert [
            e
            for e in await eng._graph.edge_list("reader")
            if e.rel_type == "same_as" and e.weight > 0
        ] == []
        await eng.rebuild()
        assert await eng.shared_identity_bindings("reader") == []
    finally:
        await eng.stop()


async def test_regrant_does_not_revive_old_binding_or_cached_foreign_read(tmp_path: Path) -> None:
    path = tmp_path / "regrant.sqlite"
    eng = _engine(path)
    await eng.start()
    try:
        owner_record, owner_id = await _write_entity(eng, "owner", "Bram")
        _, reader_id = await _write_entity(eng, "reader", "Bram")
        grant = await eng.grant("reader", namespace="owner", memory_types=["semantic"])
        evidence = await _identity_evidence(eng, "Bram es mi primo.")
        await _bind(eng, reader_id, owner_id, grant, evidence)
        for _ in range(2):
            assert owner_record.record_id in {
                r.record_id for r, _ in await eng.shared_search("profile", namespace="reader")
            }
        await eng.revoke("reader", namespace="owner")
        assert owner_record.record_id not in {
            r.record_id for r, _ in await eng.shared_search("profile", namespace="reader")
        }
        assert await eng.shared_identity_bindings("reader") == []
        new_grant = await eng.grant("reader", namespace="owner", memory_types=["semantic"])
        assert new_grant.record_id != grant.record_id
        assert await eng.shared_identity_bindings("reader") == []
        with pytest.raises(ConflictError):
            await _bind(eng, reader_id, owner_id, grant, evidence)
        await _bind(eng, reader_id, owner_id, new_grant, evidence)
        assert len(await eng.shared_identity_bindings("reader")) == 1
    finally:
        await eng.stop()

    reopened = _engine(path)
    await reopened.start()
    try:
        assert len(await reopened.shared_identity_bindings("reader")) == 1
        assert await reopened.shared_identity_bindings("owner") == []
    finally:
        await reopened.stop()


async def test_pinned_version_advance_and_assertion_payload_tamper(tmp_path: Path) -> None:
    eng = _engine(tmp_path / "versions.sqlite")
    await eng.start()
    try:
        _, owner_id = await _write_entity(eng, "owner", "Bram")
        _, reader_id = await _write_entity(eng, "reader", "Bram")
        grant = await eng.grant("reader", namespace="owner", memory_types=["semantic"])
        source = await _identity_evidence(eng, "Una identificación explícita.")
        assertion = await eng.assert_shared_identity(
            reader_id,
            owner_id,
            grantee_namespace="reader",
            grant=_ref(grant),
            source_evidence=[_ref(source)],
        )
        # A same-ID/same-version changed payload is not the attested assertion.
        tampered = assertion.model_copy(update={"content": "{}"})
        await eng._append_and_project(
            MemoryEvent(
                kind=EventKind.WRITE,
                namespace="reader",
                actor="system",
                payload={"record": tampered.model_dump(mode="json")},
            )
        )
        with pytest.raises(ConflictError, match="attested"):
            await eng.merge_shared_entities(
                reader_id,
                owner_id,
                grantee_namespace="reader",
                grant=_ref(grant),
                evidence=[_ref(assertion)],
            )
        # The tampered deterministic assertion cannot be retried. A distinct
        # cited source creates an independently valid assertion path.
        source2 = await _identity_evidence(eng, "Otra identificación explícita.")
        assertion2 = await eng.assert_shared_identity(
            reader_id,
            owner_id,
            grantee_namespace="reader",
            grant=_ref(grant),
            source_evidence=[_ref(source2)],
        )
        await eng.merge_shared_entities(
            reader_id,
            owner_id,
            grantee_namespace="reader",
            grant=_ref(grant),
            evidence=[_ref(assertion2)],
        )
        assert len(await eng.shared_identity_bindings("reader")) == 1
        revised = source2.model_copy(update={"version": source2.version + 1})
        await eng._append_and_project(
            MemoryEvent(
                kind=EventKind.WRITE,
                namespace="reader",
                actor="system",
                payload={"record": revised.model_dump(mode="json")},
            )
        )
        assert await eng.shared_identity_bindings("reader") == []
        assert eng._graph is not None
        assert [
            e
            for e in await eng._graph.edge_list("reader")
            if e.rel_type == "same_as" and e.weight > 0
        ] == []
        await eng.rebuild()
        assert await eng.shared_identity_bindings("reader") == []
    finally:
        await eng.stop()


async def test_subject_erasure_direct_path_invalidates_binding(tmp_path: Path) -> None:
    eng = _engine(tmp_path / "subject.sqlite")
    await eng.start()
    try:
        owner_record, owner_id = await _write_entity(eng, "owner", "Bram")
        _, reader_id = await _write_entity(eng, "reader", "Bram")
        grant = await eng.grant("reader", namespace="owner", memory_types=["semantic"])
        source = await _identity_evidence(eng, "Se trata de la misma persona.")
        await _bind(eng, reader_id, owner_id, grant, source)
        assert len(await eng.shared_identity_bindings("reader")) == 1
        erased = await eng.erase_subject("Bram", namespace="owner")
        assert erased
        assert await eng.shared_identity_bindings("reader") == []
        markers = [
            event.payload
            for event in await eng._require_started().read_events()
            if event.kind is EventKind.MARKER
            and event.payload.get("marker") == "shared_identity.binding"
        ]
        assert owner_record.record_id not in str(markers)
        assert eng._graph is not None
        assert [
            e
            for e in await eng._graph.edge_list("reader")
            if e.rel_type == "same_as" and e.weight > 0
        ] == []
        await eng.rebuild()
        assert await eng.shared_identity_bindings("reader") == []
    finally:
        await eng.stop()


async def test_ordinary_writes_do_not_scan_all_graph_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = _engine(tmp_path / "no_global_scan.sqlite")
    await eng.start()
    try:
        assert eng._graph is not None
        original = eng._graph.edge_list
        global_scans = 0

        async def watched(namespace=None):
            nonlocal global_scans
            if namespace is None:
                global_scans += 1
            return await original(namespace)

        monkeypatch.setattr(eng._graph, "edge_list", watched)
        await eng.write("Ordinary unrelated note.", namespace="reader", memory_type="semantic")
        assert global_scans == 0
        _, owner_id = await _write_entity(eng, "owner", "Bram")
        _, reader_id = await _write_entity(eng, "reader", "Bram")
        grant = await eng.grant("reader", namespace="owner", memory_types=["semantic"])
        source = await _identity_evidence(eng, "Une identité déclarée.")
        await _bind(eng, reader_id, owner_id, grant, source)
        await eng.write("Another unrelated note.", namespace="reader", memory_type="semantic")
        assert global_scans == 0
    finally:
        await eng.stop()


async def test_graph_known_time_uses_earliest_live_support(tmp_path: Path) -> None:
    eng = _engine(tmp_path / "known_graph.sqlite")
    await eng.start()
    try:
        _, owner_id = await _write_entity(eng, "owner", "Bram")
        _, reader_id = await _write_entity(eng, "reader", "Bram")
        grant = await eng.grant("reader", namespace="owner", memory_types=["semantic"])
        first_source = await _identity_evidence(eng, "Identité une.")
        first = await _bind(eng, reader_id, owner_id, grant, first_source)
        second_source = await _identity_evidence(eng, "Identité deux.")
        second = await _bind(eng, reader_id, owner_id, grant, second_source)
        assert first.known_at < second.known_at
        assert eng._graph is not None
        before = QualifierFilter(known_as_of=first.known_at)
        snapshot = await eng._graph.subgraph(
            [reader_id], depth=1, namespace="reader", qualifier_filter=before
        )
        identity_edges = [e for e in snapshot if e.rel_type == "same_as"]
        assert len(identity_edges) == 1
        assert second_source.record_id not in str(identity_edges[0].properties)
        assert second.evidence[0].id not in str(identity_edges[0].properties)
        reached = await eng._graph.neighbors(
            reader_id, rel_type="same_as", namespace="reader", qualifier_filter=before
        )
        assert owner_id in {node.node_id for node in reached}
        await eng.forget(first_source.record_id, namespace="reader", hard=True)
        reached = await eng._graph.neighbors(
            reader_id, rel_type="same_as", namespace="reader", qualifier_filter=before
        )
        assert owner_id not in {node.node_id for node in reached}
        assert [b.id for b in await eng.shared_identity_bindings("reader")] == [second.id]
        assert await eng.shared_identity_bindings("reader", known_at=first.known_at) == []
    finally:
        await eng.stop()


async def test_delayed_graph_projection_cannot_hydrate_revoked_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = _engine(tmp_path / "lag.sqlite")
    await eng.start()
    try:
        owner_record, owner_id = await _write_entity(eng, "owner", "Bram")
        reader_record, reader_id = await _write_entity(eng, "reader", "Bram")
        grant = await eng.grant("reader", namespace="owner", memory_types=["semantic"])
        source = await _identity_evidence(eng, "Identité déclarée.")
        binding = await _bind(eng, reader_id, owner_id, grant, source)
        assert owner_record.record_id in {
            r.record_id for r in await eng.shared_entity_records(reader_id, "reader")
        }
        projector = next(p for p in eng._projectors if p.name == "graph")
        original = projector.apply

        async def delayed(event):
            if (
                event.kind is EventKind.DECAY_TRANSITION
                and event.payload.get("transition") == "grant->archived"
            ) or (
                event.kind is EventKind.FORGET
                and event.payload.get("record_id") == binding.evidence[0].id
            ):
                return
            await original(event)

        monkeypatch.setattr(projector, "apply", delayed)
        await eng.revoke("reader", namespace="owner")
        assert eng._graph is not None
        assert [
            e
            for e in await eng._graph.edge_list("reader")
            if e.rel_type == "same_as" and e.weight > 0
        ], "projection is deliberately stale"
        assert await eng.shared_identity_bindings("reader") == []
        assert {r.record_id for r in await eng.shared_entity_records(reader_id, "reader")} == {
            reader_record.record_id
        }
        assert owner_record.record_id not in {
            r.record_id for r, _ in await eng.shared_search("profile", namespace="reader")
        }
        bundle = await eng.assemble("profile", namespace="reader", shared=True)
        assert owner_record.record_id not in {r.record_id for r in bundle.records}
        await eng.rebuild()
        assert await eng.shared_identity_bindings("reader") == []
    finally:
        await eng.stop()


async def test_unattested_assertion_cannot_merge_and_reads_do_not_scan_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = _engine(tmp_path / "attestation.sqlite")
    await eng.start()
    try:
        _, owner_id = await _write_entity(eng, "owner", "Bram")
        _, reader_id = await _write_entity(eng, "reader", "Bram")
        grant = await eng.grant("reader", namespace="owner", memory_types=["semantic"])
        source = await _identity_evidence(eng, "Identidad explícita.")
        forged = MemoryRecord(
            namespace="reader",
            memory_type="shared",
            attribute="identity_assertion",
            content="{}",
            source=SourceInfo(role="user", channel="shared_identity_assertion"),
        )
        await eng._append_and_project(
            MemoryEvent(
                kind=EventKind.WRITE,
                namespace="reader",
                actor="user",
                payload={"record": forged.model_dump(mode="json")},
            )
        )
        with pytest.raises(ConflictError, match="attested"):
            await eng.merge_shared_entities(
                reader_id,
                owner_id,
                grantee_namespace="reader",
                grant=_ref(grant),
                evidence=[_ref(forged)],
            )
        await _bind(eng, reader_id, owner_id, grant, source)
        storage = eng._require_started()
        original = storage.read_events
        calls = 0

        async def tracked(*args, **kwargs):
            nonlocal calls
            calls += 1
            return await original(*args, **kwargs)

        monkeypatch.setattr(storage, "read_events", tracked)
        assert len(await eng.shared_identity_bindings("reader")) == 1
        assert len(await eng.shared_entity_records(reader_id, "reader")) == 2
        assert calls == 0, "current authorized reads use pinned binding proof, not log scans"
    finally:
        await eng.stop()


async def test_two_independent_grantors_keep_only_surviving_identity_path(tmp_path: Path) -> None:
    eng = _engine(tmp_path / "two_grants.sqlite")
    await eng.start()
    try:
        local, local_id = await _write_entity(eng, "reader", "Bram")
        first, first_id = await _write_entity(eng, "owner_a", "Bram")
        second, second_id = await _write_entity(eng, "owner_b", "Bram")
        grant_a = await eng.grant("reader", namespace="owner_a", memory_types=["semantic"])
        grant_b = await eng.grant("reader", namespace="owner_b", memory_types=["semantic"])
        evidence_a = await _identity_evidence(eng, "Identidad A.")
        evidence_b = await _identity_evidence(eng, "Identidad B.")
        await _bind(eng, local_id, first_id, grant_a, evidence_a)
        await _bind(eng, local_id, second_id, grant_b, evidence_b)
        assert {r.record_id for r in await eng.shared_entity_records(local_id, "reader")} == {
            local.record_id,
            first.record_id,
            second.record_id,
        }
        await eng.revoke("reader", namespace="owner_a")
        assert {r.record_id for r in await eng.shared_entity_records(local_id, "reader")} == {
            local.record_id,
            second.record_id,
        }
        assert {
            (b.absorb.namespace, b.absorb.id) for b in await eng.shared_identity_bindings("reader")
        } == {("owner_b", second_id)}
        await eng.rebuild()
        assert {r.record_id for r in await eng.shared_entity_records(local_id, "reader")} == {
            local.record_id,
            second.record_id,
        }
    finally:
        await eng.stop()
