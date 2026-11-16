"""F13 public acceptance: a read grant authorizes cited, reversible identity binding.

This is an intentionally red RM-55 contract gate until a public shared identity
operation and its durable projection exist. No graph edge is inserted by the test.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from memspine import Engine
from memspine.exceptions import ConflictError
from memspine.schemas.durable.common import SourceRef
from memspine.services.graph.qualifiers import edge_qualifiers
from memspine.store.records import SourceInfo


async def _entity(eng: Engine, namespace: str, name: str) -> str:
    assert eng._associative is not None
    ids = await (await eng._associative.entity_lookup(namespace)).get(name.lower())
    assert len(ids) == 1
    return ids[0]


def _engine(path: Path) -> Engine:
    return Engine(
        template="core",
        dotenv_path=None,
        storage={
            "records": {
                "provider": "sqlite",
                "settings": {"path": str(path), "busy_timeout_s": 5.0},
            }
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={
            "semantic": {"enabled": True},
            "shared": {"enabled": True},
            "associative": {"enabled": True, "policies": {"entity_nodes": True}},
        },
    )


async def _merges(eng: Engine, namespace: str) -> list[object]:
    assert eng._graph is not None
    # edge_list is an administrative view that includes ADR-015 tombstones.
    return [
        edge
        for edge in await eng._graph.edge_list(namespace)
        if edge.rel_type == "same_as" and edge.weight > 0
    ]


async def _bind(eng: Engine, keep: str, absorb: str, grant: SourceRef, evidence: SourceRef) -> None:
    # Identity is an explicit typed operator assertion; prose is cited support,
    # never a language-specific automatic identity rule.
    assertion_verb = "assert_shared_identity"
    assertion = await getattr(eng, assertion_verb)(
        keep=keep,
        absorb=absorb,
        grantee_namespace="reader",
        grant=grant,
        source_evidence=[evidence],
    )
    verb = "merge_shared_entities"
    await getattr(eng, verb)(
        keep=keep,
        absorb=absorb,
        grantee_namespace="reader",
        grant=grant,
        evidence=[SourceRef(id=assertion.record_id, version=assertion.version)],
    )


async def test_f13_public_cited_merge_revoke_rebuild_and_erasure(tmp_path: Path) -> None:
    path = tmp_path / "f13.sqlite"
    eng = _engine(path)
    await eng.start()
    try:
        source = SourceInfo(role="user", channel="profile")
        owner = await eng.write(
            "Bram owns the observatory notes.",
            namespace="owner",
            memory_type="semantic",
            entity="Bram",
            tags=["entity_ref:new", "entity_type:person"],
            source=source,
        )
        local = await eng.write(
            "Bram is my cousin in the city.",
            namespace="reader",
            memory_type="semantic",
            entity="Bram",
            tags=["entity_ref:new", "entity_type:person"],
            source=source,
        )
        grant = await eng.grant("reader", namespace="owner", memory_types=["semantic"])
        evidence = await eng.write(
            "The Bram in the owner observatory notes is my cousin Bram.",
            namespace="reader",
            memory_type="semantic",
            source=SourceInfo(role="user", channel="identity_evidence"),
        )
        owner_entity = await _entity(eng, "owner", "Bram")
        local_entity = await _entity(eng, "reader", "Bram")
        assert owner_entity != local_entity

        # RM-55's public operation is separate from same-namespace merge_entities.
        # The exact signature is provisional until the runtime owner freezes it.
        await _bind(
            eng,
            local_entity,
            owner_entity,
            SourceRef(id=grant.record_id, version=grant.version),
            SourceRef(id=evidence.record_id, version=evidence.version),
        )
        assert eng._graph is not None
        merged = [
            edge
            for edge in await eng._graph.edge_list("reader")
            if edge.rel_type == "same_as"
            and edge.weight > 0
            and {edge.src, edge.dst} == {local_entity, owner_entity}
        ]
        assert len(merged) == 1
        qualifiers = edge_qualifiers(merged[0].properties)
        assert qualifiers is not None and qualifiers.scope == "reader"
        assert owner.record_id in {
            r.record_id for r, _ in await eng.shared_search("observatory notes", namespace="reader")
        }
        assert evidence.record_id not in {
            r.record_id for r, _ in await eng.shared_search("cousin Bram", namespace="owner")
        }, "a grant to the reader must not expose reader evidence to the owner"
        assert local.record_id in {r.record_id for r in await eng.retrieve("reader", "semantic")}

        # Erase the only cited evidence while the grant remains live; neither
        # source-row replay nor the grant alone may recreate the binding.
        await eng.forget(evidence.record_id, namespace="reader", hard=True)
        assert await _merges(eng, "reader") == []
        with pytest.raises(ConflictError):
            await _bind(
                eng,
                local_entity,
                owner_entity,
                SourceRef(id=grant.record_id, version=grant.version),
                SourceRef(id=evidence.record_id, version=evidence.version),
            )
        replacement = await eng.write(
            "I independently identify the owner-note Bram as my cousin Bram.",
            namespace="reader",
            memory_type="semantic",
            source=SourceInfo(role="user", channel="identity_evidence"),
        )
        await _bind(
            eng,
            local_entity,
            owner_entity,
            SourceRef(id=grant.record_id, version=grant.version),
            SourceRef(id=replacement.record_id, version=replacement.version),
        )
        assert len(await _merges(eng, "reader")) == 1
        await eng.revoke("reader", namespace="owner")
        assert await _merges(eng, "reader") == []
        with pytest.raises(ConflictError):
            await _bind(
                eng,
                local_entity,
                owner_entity,
                SourceRef(id=grant.record_id, version=grant.version),
                SourceRef(id=replacement.record_id, version=replacement.version),
            )
        await eng.rebuild()
        assert await _merges(eng, "reader") == []
        assert local.record_id in {r.record_id for r in await eng.retrieve("reader", "semantic")}
    finally:
        await eng.stop()

    reopened = _engine(path)
    await reopened.start()
    try:
        assert await _merges(reopened, "reader") == []
        assert local.record_id in {
            r.record_id for r in await reopened.retrieve("reader", "semantic")
        }
        assert owner.record_id not in {
            r.record_id
            for r, _ in await reopened.shared_search("observatory notes", namespace="reader")
        }
    finally:
        await reopened.stop()
