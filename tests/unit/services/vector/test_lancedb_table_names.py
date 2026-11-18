"""LanceDB table names retain short names and fit long model and space identities."""

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from memspine.clients.lancedb import LanceDBClient, LanceDBSpec
from memspine.config import constants
from memspine.services.embedding.base import EmbeddingService
from memspine.services.vector.lancedb_store import LanceDBVectorStore, _table_name
from memspine.services.vector.per_namespace import PerNamespaceVectorStore, namespace_suffix
from memspine.store.vector_spaces import VectorSpace

_DIM = 4
_VECTOR = [1.0, 0.0, 0.0, 0.0]


def _embedder(embedder_id: str) -> EmbeddingService:
    return cast(EmbeddingService, SimpleNamespace(embedder_id=embedder_id, dim=_DIM))


def _split(client: LanceDBClient, embedder_id: str) -> PerNamespaceVectorStore:
    embedder = _embedder(embedder_id)

    def make(suffix: str) -> LanceDBVectorStore:
        return LanceDBVectorStore(client, embedder, table_suffix=suffix)

    return PerNamespaceVectorStore(client, embedder, make)


@pytest.fixture
async def client(tmp_path: Path) -> AsyncIterator[LanceDBClient]:
    client = LanceDBClient(LanceDBSpec(tmp_path / "db"))
    await client.open()
    try:
        yield client
    finally:
        await client.close()


@pytest.mark.parametrize("suffix", ["", namespace_suffix("alice")])
@pytest.mark.parametrize("legacy_length", [127, 128, 129])
def test_full_table_name_length_boundary(legacy_length: int, suffix: str) -> None:
    padding = "x" * (legacy_length - len("memspine_st_X__fixture_") - len(suffix))
    embedder_id = "st:X:/fixture/" + padding
    legacy = "memspine_st_X__fixture_" + padding
    name = _table_name(embedder_id, suffix)
    if legacy_length <= 128:
        assert name == legacy + suffix
    else:
        assert len(name.encode()) <= 128
        assert name != legacy + suffix
        assert name.endswith(suffix)
    if suffix:
        assert _table_name(embedder_id) == legacy


def test_overflow_hashes_raw_identity_and_suffix() -> None:
    common = "st:X:/invented/" + "x" * 140
    first, second = common + "/fixture", common + ":fixture"
    suffixes = ("", namespace_suffix("alice"), namespace_suffix("bob"), "_" + "s" * 128)
    names = {_table_name(identity, suffix) for identity in (first, second) for suffix in suffixes}
    assert len(names) == 2 * len(suffixes)
    assert all(len(name.encode()) <= 128 for name in names)


async def test_long_shared_table_indexes_reopens_and_purges(
    client: LanceDBClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(constants, "NAMESPACE_INDEX_EVERY", 1)
    monkeypatch.setattr(constants, "NAMESPACE_INDEX_MIN_ROWS", 1)
    embedder_id = "st:X:/invented/snapshots/" + "x" * 140
    embedder = _embedder(embedder_id)
    store = LanceDBVectorStore(client, embedder, namespace_index=True)
    await store.upsert("erase", "alice", embedder_id, _VECTOR)
    await store.upsert("keep", "bob", embedder_id, _VECTOR)
    name = _table_name(embedder_id)
    assert set(client.db.table_names()) == {name}
    assert any("namespace" in index.columns for index in client.db.open_table(name).list_indices())

    await client.close()
    await client.open()
    store = LanceDBVectorStore(client, embedder)
    hits = await store.query("alice", _VECTOR, embedder_id)
    assert [hit.record_id for hit in hits] == ["erase"]
    assert await store.history_absent("erase") is False
    await store.delete("erase")
    assert await store.purge_deleted()
    assert await store.history_absent("erase") is True
    assert await store.exists("keep")
    assert set(client.db.table_names()) == {name}


async def test_long_namespace_tables_discover_and_delete_only_their_space(
    client: LanceDBClient,
) -> None:
    model_id = "st:" + "x" * 116
    current = VectorSpace(model_id, _DIM).qualified_id
    other = VectorSpace(model_id, _DIM, query_instruction="invented query").qualified_id
    plain = LanceDBVectorStore(client, _embedder(model_id))
    by_model, by_space, other_space = (_split(client, key) for key in (model_id, current, other))
    await plain.upsert("same", "alice", model_id, _VECTOR)
    await by_model.upsert("same", "alice", model_id, _VECTOR)
    await by_space.upsert("same", "alice", current, _VECTOR)
    await by_space.upsert("keep", "bob", current, _VECTOR)
    await other_space.upsert("same", "alice", other, _VECTOR)
    await other_space.upsert("other-only", "bob", other, _VECTOR)
    plain_name = "memspine_st_" + "x" * 116
    alice, bob = namespace_suffix("alice"), namespace_suffix("bob")
    names = set(client.db.table_names())
    assert names == {
        plain_name,
        _table_name(model_id, alice),
        _table_name(current, alice),
        _table_name(current, bob),
        _table_name(other, alice),
        _table_name(other, bob),
    }
    assert len(names) == 6

    await client.close()
    await client.open()
    plain = LanceDBVectorStore(client, _embedder(model_id))
    by_model, by_space, other_space = (_split(client, key) for key in (model_id, current, other))
    assert await by_space.exists("same")
    assert await by_space.history_absent("same") is False
    assert not await by_space.exists("other-only")
    assert await by_model.exists("same")
    await by_space.delete("same")
    assert not await by_space.exists("same")
    assert await by_space.exists("keep")
    assert await by_space.purge_deleted()
    assert await by_space.history_absent("same") is True

    # Use a fresh router to drop a table that it has never opened.
    await _split(client, current).drop_namespace("alice")
    assert _table_name(current, alice) not in client.db.table_names()
    await _split(client, current).delete_all()
    assert not await _split(client, current).exists("keep")
    assert await other_space.exists("same")
    assert await other_space.exists("other-only")
    assert await by_model.exists("same")
    assert await plain.exists("same")


async def test_legacy_namespace_discovery_ignores_a_prefixed_embedder(
    client: LanceDBClient,
) -> None:
    model_id, sibling_id = "hash:model", "hash:model__ns_sibling"
    namespace = "alice"
    await _split(client, model_id).upsert("own", namespace, model_id, _VECTOR)
    await _split(client, sibling_id).upsert("sibling", namespace, sibling_id, _VECTOR)
    suffix = namespace_suffix(namespace)
    assert set(client.db.table_names()) == {
        "memspine_hash_model" + suffix,
        "memspine_hash_model__ns_sibling" + suffix,
    }

    fresh = _split(client, model_id)
    assert await fresh.exists("own")
    assert not await fresh.exists("sibling")
    await fresh.delete_all()
    assert not await fresh.exists("own")
    assert await _split(client, sibling_id).exists("sibling")
