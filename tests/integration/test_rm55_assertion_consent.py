"""Read purpose gates every source of a shared identity binding."""

from __future__ import annotations

from pathlib import Path

import pytest

from memspine import Engine
from memspine.exceptions import ConflictError
from memspine.schemas.durable.common import SourceRef
from memspine.store.events import EventKind, MemoryEvent
from memspine.trust.privacy import read_scope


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
        consent={"enabled": True, "untagged": "allow"},
    )


def _ref(record) -> SourceRef:
    return SourceRef(id=record.record_id, version=record.version)


async def _sources(eng: Engine, *, secret_on: str = "citation"):
    owner = await eng.write(
        "Bram owner profile",
        namespace="owner",
        memory_type="semantic",
        entity="Bram",
        tags=["entity_ref:new", "entity_type:person"],
        purposes=["secret"] if secret_on == "owner" else None,
    )
    local = await eng.write(
        "Bram reader profile",
        namespace="reader",
        memory_type="semantic",
        entity="Bram",
        tags=["entity_ref:new", "entity_type:person"],
        purposes=["secret"] if secret_on == "local" else None,
    )
    citation = await eng.write(
        "Explicit operator citation",
        namespace="reader",
        memory_type="semantic",
        purposes=["secret"] if secret_on == "citation" else None,
    )
    grant = await eng.grant("reader", namespace="owner", memory_types=["semantic"])
    if secret_on == "grant":
        grant = grant.model_copy(update={"consent_tags": ["secret"]})
        await eng._append_and_project(
            MemoryEvent(
                kind=EventKind.WRITE,
                namespace="owner",
                actor="system",
                payload={"record": grant.model_dump(mode="json")},
            )
        )
    assert eng._associative is not None
    [owner_id] = await (await eng._associative.entity_lookup("owner")).get("bram")
    [reader_id] = await (await eng._associative.entity_lookup("reader")).get("bram")
    return owner, local, citation, grant, owner_id, reader_id


@pytest.mark.parametrize("secret_on", ["citation", "owner", "local", "grant"])
async def test_public_purpose_cannot_create_from_secret_identity_source(
    tmp_path: Path, secret_on: str
) -> None:
    eng = _engine(tmp_path / f"deny_{secret_on}.sqlite")
    await eng.start()
    try:
        _, _, citation, grant, owner_id, reader_id = await _sources(eng, secret_on=secret_on)
        before = len(await eng._require_started().read_events())
        with read_scope("public"):
            with pytest.raises(ConflictError, match="readable"):
                await eng.assert_shared_identity(
                    reader_id,
                    owner_id,
                    grantee_namespace="reader",
                    grant=_ref(grant),
                    source_evidence=[_ref(citation)],
                )
        assert len(await eng._require_started().read_events()) == before
        assert await eng._require_started().list_records("reader", "shared") == []
        assert await eng.shared_identity_bindings("reader", purpose="public") == []
    finally:
        await eng.stop()


async def test_secret_binding_remains_valid_but_public_read_cannot_see_it(tmp_path: Path) -> None:
    path = tmp_path / "secret_binding.sqlite"
    eng = _engine(path)
    await eng.start()
    try:
        owner, local, citation, grant, owner_id, reader_id = await _sources(eng)
        with read_scope("secret"):
            assertion = await eng.assert_shared_identity(
                reader_id,
                owner_id,
                grantee_namespace="reader",
                grant=_ref(grant),
                source_evidence=[_ref(citation)],
            )
            binding = await eng.merge_shared_entities(
                reader_id,
                owner_id,
                grantee_namespace="reader",
                grant=_ref(grant),
                evidence=[_ref(assertion)],
            )
        assert assertion.consent_tags == ["secret"]
        before_denied = len(await eng._require_started().read_events())
        with read_scope("public"):
            with pytest.raises(ConflictError, match="readable"):
                await eng.assert_shared_identity(
                    reader_id,
                    owner_id,
                    grantee_namespace="reader",
                    grant=_ref(grant),
                    source_evidence=[_ref(citation)],
                )
            with pytest.raises(ConflictError, match="readable"):
                await eng.merge_shared_entities(
                    reader_id,
                    owner_id,
                    grantee_namespace="reader",
                    grant=_ref(grant),
                    evidence=[_ref(assertion)],
                )
        assert len(await eng._require_started().read_events()) == before_denied
        assert [b.id for b in await eng.shared_identity_bindings("reader", purpose="secret")] == [
            binding.id
        ]
        assert {
            r.record_id
            for r in await eng.shared_entity_records(reader_id, "reader", purpose="secret")
        } == {
            local.record_id,
            owner.record_id,
        }
        assert await eng.shared_identity_bindings("reader", purpose="public") == []
        assert {
            r.record_id
            for r in await eng.shared_entity_records(reader_id, "reader", purpose="public")
        } == {local.record_id}
        assert assertion.record_id not in {
            r.record_id
            for r in await eng.retrieve(namespace="reader", memory_type="shared", purpose="public")
        }
        # A denied read must not erase the independently valid secret binding.
        assert [b.id for b in await eng.shared_identity_bindings("reader", purpose="secret")] == [
            binding.id
        ]
    finally:
        await eng.stop()
    reopened = _engine(path)
    await reopened.start()
    try:
        assert [
            b.id for b in await reopened.shared_identity_bindings("reader", purpose="secret")
        ] == [binding.id]
        assert await reopened.shared_identity_bindings("reader", purpose="public") == []
    finally:
        await reopened.stop()


async def test_current_citation_purpose_rechecked_after_binding(tmp_path: Path) -> None:
    eng = _engine(tmp_path / "purpose_change.sqlite")
    await eng.start()
    try:
        owner, local, citation, grant, owner_id, reader_id = await _sources(eng, secret_on="none")
        with read_scope("public"):
            assertion = await eng.assert_shared_identity(
                reader_id,
                owner_id,
                grantee_namespace="reader",
                grant=_ref(grant),
                source_evidence=[_ref(citation)],
            )
            await eng.merge_shared_entities(
                reader_id,
                owner_id,
                grantee_namespace="reader",
                grant=_ref(grant),
                evidence=[_ref(assertion)],
            )
        changed = citation.model_copy(update={"consent_tags": ["secret"]})
        await eng._append_and_project(
            MemoryEvent(
                kind=EventKind.WRITE,
                namespace="reader",
                actor="system",
                payload={"record": changed.model_dump(mode="json")},
            )
        )
        assert await eng.shared_identity_bindings("reader", purpose="public") == []
        assert {
            r.record_id
            for r in await eng.shared_entity_records(reader_id, "reader", purpose="public")
        } == {local.record_id}
        assert owner.record_id in {
            r.record_id
            for r in await eng.shared_entity_records(reader_id, "reader", purpose="secret")
        }
    finally:
        await eng.stop()
