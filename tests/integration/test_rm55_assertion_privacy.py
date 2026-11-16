"""Participant visibility and operator provenance for typed shared identity."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.integration.test_rm55_shared_identity_boundaries import (
    _engine,
    _identity_evidence,
    _ref,
    _write_entity,
)

from memspine import Engine
from memspine.exceptions import ConflictError
from memspine.trust.privacy import principal_scope
from memspine.trust.visibility import visible_to


async def _private_entity(eng: Engine, namespace: str) -> tuple[str, str]:
    record = await eng.write(
        f"Bram has a private {namespace} profile.",
        namespace=namespace,
        memory_type="semantic",
        entity="Bram",
        tags=["entity_ref:new", "entity_type:person"],
        participants=["alice"],
        visibility="private",
    )
    assert eng._associative is not None
    [entity_id] = await (await eng._associative.entity_lookup(namespace)).get("bram")
    return record.record_id, entity_id


async def test_private_parent_assertion_inherits_visibility_and_blocks_other_viewer(
    tmp_path: Path,
) -> None:
    eng = _engine(tmp_path / "private_assertion.sqlite")
    await eng.start()
    try:
        _, owner_id = await _private_entity(eng, "owner")
        _, reader_id = await _private_entity(eng, "reader")
        grant = await eng.grant("reader", namespace="owner", memory_types=["semantic"])
        cited = await eng.write(
            "Private operator citation.",
            namespace="reader",
            memory_type="semantic",
            participants=["alice"],
            visibility="private",
        )
        with principal_scope("alice"):
            assertion = await eng.assert_shared_identity(
                reader_id,
                owner_id,
                grantee_namespace="reader",
                grant=_ref(grant),
                source_evidence=[_ref(cited)],
            )
            binding = await eng.merge_shared_entities(
                reader_id,
                owner_id,
                grantee_namespace="reader",
                grant=_ref(grant),
                evidence=[_ref(assertion)],
            )
            assert assertion.source.principal == "alice"
            assert visible_to(assertion, "alice")
            assert not visible_to(assertion, "bob")
            assert [b.id for b in await eng.shared_identity_bindings("reader")] == [binding.id]
            assert assertion.record_id in {
                record.record_id
                for record in await eng.retrieve(
                    namespace="reader", memory_type="shared", viewer="alice"
                )
            }
        with principal_scope("bob"):
            assert assertion.record_id not in {
                record.record_id
                for record in await eng.retrieve(
                    namespace="reader", memory_type="shared", viewer="bob"
                )
            }
            assert await eng.shared_identity_bindings("reader") == []
            assert await eng.shared_entity_records(reader_id, "reader") == []
            with pytest.raises(ConflictError):
                await eng.assert_shared_identity(
                    reader_id,
                    owner_id,
                    grantee_namespace="reader",
                    grant=_ref(grant),
                    source_evidence=[_ref(cited)],
                )
    finally:
        await eng.stop()


async def test_public_sources_allow_distinct_operator_assertions_without_provenance_swap(
    tmp_path: Path,
) -> None:
    eng = _engine(tmp_path / "two_operators.sqlite")
    await eng.start()
    try:
        _, owner_id = await _write_entity(eng, "owner", "Bram")
        _, reader_id = await _write_entity(eng, "reader", "Bram")
        grant = await eng.grant("reader", namespace="owner", memory_types=["semantic"])
        cited = await _identity_evidence(eng, "Shared citation open to both operators.")
        with principal_scope("alice"):
            alice = await eng.assert_shared_identity(
                reader_id,
                owner_id,
                grantee_namespace="reader",
                grant=_ref(grant),
                source_evidence=[_ref(cited)],
            )
        with principal_scope("bob"):
            bob = await eng.assert_shared_identity(
                reader_id,
                owner_id,
                grantee_namespace="reader",
                grant=_ref(grant),
                source_evidence=[_ref(cited)],
            )
        assert alice.record_id != bob.record_id
        assert alice.source.principal == "alice"
        assert bob.source.principal == "bob"
        assert alice.content == bob.content
    finally:
        await eng.stop()


async def test_shared_parent_and_bob_private_parent_intersect_to_bob(tmp_path: Path) -> None:
    eng = _engine(tmp_path / "intersect.sqlite")
    await eng.start()
    try:
        local = await eng.write(
            "Bram has a shared reader profile.",
            namespace="reader",
            memory_type="semantic",
            entity="Bram",
            tags=["entity_ref:new", "entity_type:person"],
            participants=["alice", "bob"],
            visibility="participants",
        )
        owner = await eng.write(
            "Bram has a Bob-private owner profile.",
            namespace="owner",
            memory_type="semantic",
            entity="Bram",
            tags=["entity_ref:new", "entity_type:person"],
            participants=["bob"],
            visibility="private",
        )
        assert eng._associative is not None
        [reader_id] = await (await eng._associative.entity_lookup("reader")).get("bram")
        [owner_id] = await (await eng._associative.entity_lookup("owner")).get("bram")
        grant = await eng.grant("reader", namespace="owner", memory_types=["semantic"])
        cited = await eng.write(
            "Bob's cited identity source.",
            namespace="reader",
            memory_type="semantic",
            participants=["bob"],
            visibility="private",
        )
        with principal_scope("bob"):
            assertion = await eng.assert_shared_identity(
                reader_id,
                owner_id,
                grantee_namespace="reader",
                grant=_ref(grant),
                source_evidence=[_ref(cited)],
            )
            binding = await eng.merge_shared_entities(
                reader_id,
                owner_id,
                grantee_namespace="reader",
                grant=_ref(grant),
                evidence=[_ref(assertion)],
            )
            assert assertion.axes.participants == ["bob", "alice"]
            assert {b.id for b in await eng.shared_identity_bindings("reader")} == {binding.id}
            assert {r.record_id for r in await eng.shared_entity_records(reader_id, "reader")} == {
                local.record_id,
                owner.record_id,
            }
        with principal_scope("alice"):
            assert not visible_to(assertion, "alice")
            assert await eng.shared_identity_bindings("reader") == []
            assert {r.record_id for r in await eng.shared_entity_records(reader_id, "reader")} == {
                local.record_id
            }
    finally:
        await eng.stop()
