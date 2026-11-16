"""Durable cleanup of grantee-owned typed assertions after source erasure."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from tests.integration.test_rm55_shared_identity_boundaries import (
    _bind,
    _engine,
    _identity_evidence,
    _ref,
    _write_entity,
)

from memspine import Engine
from memspine.memories.shared import shared_identity
from memspine.schemas.durable.common import SourceRef
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import MemoryRecord, SourceInfo


async def _one_binding(eng: Engine, owner: str = "owner") -> tuple[str, str, str]:
    owner_record, owner_id = await _write_entity(eng, owner, "Bram")
    _, reader_id = await _write_entity(eng, "reader", "Bram")
    grant = await eng.grant("reader", namespace=owner, memory_types=["semantic"])
    evidence = await _identity_evidence(eng, f"Typed operator evidence for {owner}.")
    binding = await _bind(eng, reader_id, owner_id, grant, evidence)
    return owner_record.record_id, reader_id, binding.evidence[0].id


async def test_owner_hard_erase_removes_derived_assertion_and_replay_copy(tmp_path: Path) -> None:
    path = tmp_path / "owner_erase.sqlite"
    eng = _engine(path)
    await eng.start()
    owner_record_id, reader_id, assertion_id = await _one_binding(eng)
    await eng.forget(owner_record_id, namespace="owner", hard=True)
    storage = eng._require_started()
    assert await storage.get_record(assertion_id) is None
    assert await eng.shared_identity_bindings("reader") == []
    binding_markers = [
        event.payload
        for event in await storage.read_events()
        if event.kind is EventKind.MARKER
        and event.payload.get("marker") == "shared_identity.binding"
    ]
    assert owner_record_id not in str(binding_markers)
    await eng.stop()

    reopened = _engine(path)
    await reopened.start()
    try:
        assert await reopened._require_started().get_record(assertion_id) is None
        assert await reopened.shared_identity_bindings("reader") == []
        assert await reopened.shared_entity_records(reader_id, "reader")
        await reopened.rebuild()
        assert await reopened.shared_identity_bindings("reader") == []
    finally:
        await reopened.stop()


async def test_interrupted_cross_namespace_cleanup_recovers_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "interrupt.sqlite"
    eng = _engine(path)
    await eng.start()
    owner_record_id, _, assertion_id = await _one_binding(eng)

    async def interrupted(_eng: Engine) -> list[str]:
        return []

    with monkeypatch.context() as context:
        context.setattr(shared_identity, "cleanup_invalid_assertions", interrupted)
        await eng.forget(owner_record_id, namespace="owner", hard=True)
    assert await eng._require_started().get_record(assertion_id) is not None
    await eng.stop()

    reopened = _engine(path)
    await reopened.start()
    try:
        assert await reopened._require_started().get_record(assertion_id) is None
        assert await reopened.shared_identity_bindings("reader") == []
    finally:
        await reopened.stop()


async def test_owner_namespace_erasure_cleans_derived_assertion_but_keeps_local_identity(
    tmp_path: Path,
) -> None:
    eng = _engine(tmp_path / "namespace_erase.sqlite")
    await eng.start()
    try:
        _, reader_id, assertion_id = await _one_binding(eng)
        local_before = {
            record.record_id
            for record in await eng.shared_entity_records(reader_id, "reader")
            if record.namespace == "reader"
        }
        assert local_before
        assert await eng.erase_namespace("owner")
        assert await eng._require_started().get_record(assertion_id) is None
        assert await eng.shared_identity_bindings("reader") == []
        assert {
            record.record_id for record in await eng.shared_entity_records(reader_id, "reader")
        } == local_before
    finally:
        await eng.stop()


async def test_disabled_shared_profile_erase_still_cleans_prior_assertion(tmp_path: Path) -> None:
    path = tmp_path / "disabled.sqlite"
    core = _engine(path)
    await core.start()
    owner_record_id, _, assertion_id = await _one_binding(core)
    await core.stop()

    disabled = Engine(
        template="core",
        dotenv_path=None,
        storage={"records": {"provider": "sqlite", "settings": {"path": str(path)}}},
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={
            "semantic": {"enabled": True},
            "shared": {"enabled": False},
            "associative": {"enabled": False},
        },
    )
    await disabled.start()
    try:
        assert disabled._shared is None
        await disabled.forget(owner_record_id, namespace="owner", hard=True)
        assert await disabled._require_started().get_record(assertion_id) is None
    finally:
        await disabled.stop()

    reopened = _engine(path)
    await reopened.start()
    try:
        assert await reopened._require_started().get_record(assertion_id) is None
        assert await reopened.shared_identity_bindings("reader") == []
    finally:
        await reopened.stop()


async def test_concurrent_owner_erasures_rescan_and_leave_no_derived_copies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = _engine(tmp_path / "concurrent.sqlite")
    await eng.start()
    try:
        first_owner, _, first_assertion = await _one_binding(eng, "owner_a")
        second_owner, _, second_assertion = await _one_binding(eng, "owner_b")
        first_cleanup_entered = asyncio.Event()
        resume_first_cleanup = asyncio.Event()
        original_cleanup = shared_identity.cleanup_invalid_assertions
        calls = 0

        async def overlap_cleanup(engine: Engine) -> list[str]:
            nonlocal calls
            calls += 1
            if calls == 1:
                first_cleanup_entered.set()
                await resume_first_cleanup.wait()
            return await original_cleanup(engine)

        with monkeypatch.context() as context:
            context.setattr(shared_identity, "cleanup_invalid_assertions", overlap_cleanup)
            first = asyncio.create_task(eng.forget(first_owner, namespace="owner_a", hard=True))
            await asyncio.wait_for(first_cleanup_entered.wait(), timeout=10)
            # The first source lock and graph holder have been released. A second
            # erasure can finish while its caller is still pending cleanup.
            await eng.forget(second_owner, namespace="owner_b", hard=True)
            resume_first_cleanup.set()
            await first
        storage = eng._require_started()
        assert await storage.get_record(first_assertion) is None
        assert await storage.get_record(second_assertion) is None
        assert await eng.shared_identity_bindings("reader") == []
        await shared_identity.cleanup_invalid_assertions(eng)
        assert await storage.get_record(first_assertion) is None
    finally:
        await eng.stop()


async def test_cleanup_never_erases_unattested_user_shared_record(tmp_path: Path) -> None:
    eng = _engine(tmp_path / "forged.sqlite")
    await eng.start()
    try:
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
        assert await shared_identity.cleanup_invalid_assertions(eng) == []
        assert await eng._require_started().get_record(forged.record_id) is not None
    finally:
        await eng.stop()


async def test_assertion_write_is_atomic_attestation_across_interrupted_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "atomic_assertion.sqlite"
    eng = _engine(path)
    await eng.start()
    owner_record, owner_id = await _write_entity(eng, "owner", "Bram")
    _, reader_id = await _write_entity(eng, "reader", "Bram")
    grant = await eng.grant("reader", namespace="owner", memory_types=["semantic"])
    evidence = await _identity_evidence(eng, "Operator cited identity source.")
    original_append = eng._append_and_project

    async def interrupted(event: MemoryEvent) -> None:
        await original_append(event)
        if event.payload.get(shared_identity.ASSERTION_WRITE_ATTESTATION) is True:
            raise RuntimeError("interrupted after canonical assertion write")

    with monkeypatch.context() as context:
        context.setattr(eng, "_append_and_project", interrupted)
        with pytest.raises(RuntimeError, match="interrupted"):
            await eng.assert_shared_identity(
                reader_id,
                owner_id,
                grantee_namespace="reader",
                grant=_ref(grant),
                source_evidence=[_ref(evidence)],
            )
    assertions = [
        r
        for r in await eng._require_started().list_records("reader", "shared")
        if r.attribute == shared_identity.ASSERTION_ATTRIBUTE
    ]
    assert len(assertions) == 1
    assertion_id = assertions[0].record_id
    assert await shared_identity._attested_assertion(
        eng._require_started(), _ref(assertions[0]), shared_identity._assertion_seal(assertions[0])
    )
    retry = await eng.assert_shared_identity(
        reader_id,
        owner_id,
        grantee_namespace="reader",
        grant=_ref(grant),
        source_evidence=[_ref(evidence)],
    )
    assert retry.record_id == assertion_id
    assert retry.recorded_at == assertions[0].recorded_at
    with monkeypatch.context() as context:

        async def interrupted_cleanup(_eng: Engine) -> list[str]:
            return []

        context.setattr(shared_identity, "cleanup_invalid_assertions", interrupted_cleanup)
        await eng.forget(owner_record.record_id, namespace="owner", hard=True)
    await eng.stop()

    reopened = _engine(path)
    await reopened.start()
    try:
        assert await reopened._require_started().get_record(assertion_id) is None
        assert await reopened.shared_identity_bindings("reader") == []
    finally:
        await reopened.stop()


async def test_exact_retry_keeps_one_assertion_and_binding_marker(tmp_path: Path) -> None:
    eng = _engine(tmp_path / "exact_retry.sqlite")
    await eng.start()
    try:
        _, owner_id = await _write_entity(eng, "owner", "Bram")
        _, reader_id = await _write_entity(eng, "reader", "Bram")
        grant = await eng.grant("reader", namespace="owner", memory_types=["semantic"])
        first = await _identity_evidence(eng, "First operator citation.")
        second = await _identity_evidence(eng, "Second operator citation.")
        assertion = await eng.assert_shared_identity(
            reader_id,
            owner_id,
            grantee_namespace="reader",
            grant=_ref(grant),
            source_evidence=[_ref(first), _ref(second)],
            actor="alice",
        )
        retried = await eng.assert_shared_identity(
            reader_id,
            owner_id,
            grantee_namespace="reader",
            grant=_ref(grant),
            source_evidence=[_ref(second), _ref(first)],
            actor="alice",
        )
        assert assertion.record_id == retried.record_id
        assert assertion.recorded_at == retried.recorded_at
        assert assertion.source.role == "user"
        binding = await eng.merge_shared_entities(
            reader_id,
            owner_id,
            grantee_namespace="reader",
            grant=_ref(grant),
            evidence=[_ref(assertion)],
        )
        retried_binding = await eng.merge_shared_entities(
            reader_id,
            owner_id,
            grantee_namespace="reader",
            grant=_ref(grant),
            evidence=[_ref(assertion)],
        )
        assert binding == retried_binding
        events = await eng._require_started().read_events()
        assert (
            sum(
                event.kind is EventKind.WRITE
                and event.payload.get(shared_identity.ASSERTION_WRITE_ATTESTATION) is True
                for event in events
            )
            == 1
        )
        assert (
            sum(
                event.kind is EventKind.MARKER
                and event.payload.get("marker") == shared_identity.MARKER
                for event in events
            )
            == 1
        )
        assert binding.evidence == (SourceRef(id=assertion.record_id, version=assertion.version),)
    finally:
        await eng.stop()
