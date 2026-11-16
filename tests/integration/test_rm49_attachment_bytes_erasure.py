"""RM49: persisted attachment bytes follow their owning records and namespace.

The fetcher is deterministic and local. These tests exercise public message ingestion,
read-triggered materialization, SQLite asset rows, and real filesystem document bytes.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from memspine import Engine
from memspine.services.assets import AssetAdapter, FetchedAsset
from memspine.services.vision import NoopVision
from memspine.store.records import MemoryRecord, RecordStatus

OWNER = "attachment-owner"
FOREIGN = "attachment-foreign"
BYTES = b"\xff\xd8\xff\xe0" + b"RM49 owned attachment pixels " * 5
DIGEST = hashlib.sha256(BYTES).hexdigest()
URIS = {
    "A1": "https://fixture.invalid/a-one.jpg",
    "A2": "https://fixture.invalid/a-two.jpg",
    "B1": "https://fixture.invalid/b-one.jpg",
}
QUESTION = "What is the title of the book Melanie shared?"


class LocalFetcher:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def fetch(self, uri: str, *, max_bytes: int, timeout_s: float) -> FetchedAsset:
        assert uri in URIS.values()
        assert len(BYTES) <= max_bytes
        self.calls.append(uri)
        return FetchedAsset(BYTES, "image/jpeg")


def _engine(tmp_path: Path, *, assets_on: bool = True) -> Engine:
    return Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": "rm49-attachment-byte-erasure"},
        storage={
            "records": {
                "provider": "sqlite",
                "settings": {"path": str(tmp_path / "records.sqlite"), "busy_timeout_s": 5.0},
            },
            "documents": {
                "provider": "filesystem",
                "settings": {"root": str(tmp_path / "documents"), "fsync": False},
            },
        },
        model={"embedding": {"provider": "hash", "settings": {"dim": 64}}},
        memories={"episodic": {"enabled": True}},
        ingest={"assets": "on" if assets_on else "off"},
        read={
            "hybrid": False,
            "record_access": False,
            "asset_evidence": "fetch" if assets_on else "off",
        },
    )


async def _start(tmp_path: Path, fetcher: LocalFetcher | None = None, *, assets_on=True) -> Engine:
    eng = _engine(tmp_path, assets_on=assets_on)
    await eng.start()
    if fetcher is not None:
        eng.set_asset_adapter(
            AssetAdapter(eng._asset_registry(), fetcher, NoopVision(), eng.documents)
        )
    return eng


def _message(key: str) -> dict[str, object]:
    return {
        "message_id": f"RM49:{key}",
        "role": "user",
        "content": f"Melanie shared her favourite bedtime book in photo {key}.",
        "attachments": [{"uri": URIS[key], "caption": "a photo of a book"}],
    }


def _paths(tmp_path: Path, namespace: str) -> tuple[Path, Path]:
    ns = hashlib.sha256(namespace.encode()).hexdigest()[:32]
    base = tmp_path / "documents" / ns / DIGEST[:2] / DIGEST
    return base.with_suffix(".bin"), base.with_suffix(".json")


async def _rows(eng: Engine, namespace: str):
    return {e.source_turn_id: e for e in await eng._asset_registry().all(namespace)}


async def _assert_materialized(
    eng: Engine, tmp_path: Path, namespace: str, expected_refs: set[str]
) -> None:
    blob, meta = _paths(tmp_path, namespace)
    assert blob.read_bytes() == BYTES
    assert hashlib.sha256(blob.read_bytes()).hexdigest() == DIGEST
    assert meta.exists()
    raw = json.loads(meta.read_text(encoding="utf-8"))
    assert raw["namespace"] == namespace
    assert raw["digest"] == DIGEST
    assert raw["size"] == len(BYTES)
    assert raw["media_type"] == "image/jpeg"
    assert set(raw["record_ids"]) == expected_refs
    assert await eng.documents.get(namespace, DIGEST) == BYTES
    head = await eng.documents.head(namespace, DIGEST)
    assert head is not None and set(head.record_ids) == expected_refs
    assert [h.digest for h in await eng.documents.list(namespace)] == [DIGEST]


async def _assert_absent(eng: Engine, tmp_path: Path, namespace: str) -> None:
    blob, meta = _paths(tmp_path, namespace)
    assert not blob.exists() and not meta.exists()
    assert await eng.documents.get(namespace, DIGEST) is None
    assert await eng.documents.head(namespace, DIGEST) is None
    assert all(h.digest != DIGEST for h in await eng.documents.list(namespace))


def _source_snapshot(record: MemoryRecord) -> dict[str, object]:
    """Stable public source identity and content, apart from mutable read scores."""
    assert record.source.message is not None
    return {
        "record_id": record.record_id,
        "namespace": record.namespace,
        "memory_type": record.memory_type,
        "message_id": record.source.message["message_id"],
        "version": record.version,
        "content": record.content,
        "content_fingerprint": record.content_fingerprint,
        "tags": tuple(record.tags),
        "status": record.status,
        "quarantined": record.quarantined,
    }


async def _foreign_snapshot(eng: Engine) -> tuple[dict[str, object], dict[str, object]]:
    row = (await _rows(eng, FOREIGN))["RM49:B1"]
    record = next(r for r in await eng._records(FOREIGN) if r.record_id == row.record_id)
    assert row.content_hash == DIGEST and row.availability == "cached"
    assert record.status is RecordStatus.ACTIVATED and not record.quarantined
    assert record.version == 1 and record.content_fingerprint
    assert f"asset:{row.asset_id}" in record.tags
    return row.as_dict(), _source_snapshot(record)


async def _assert_foreign_survivor(
    eng: Engine,
    tmp_path: Path,
    expected_asset: dict[str, object],
    expected_record: dict[str, object],
) -> None:
    """Foreign bytes alone are insufficient: its registry and source must also survive."""
    assert expected_asset["namespace"] == FOREIGN
    assert expected_asset["source_turn_id"] == "RM49:B1"
    assert expected_asset["uri"] == URIS["B1"]
    assert expected_asset["content_hash"] == DIGEST
    assert expected_asset["mime"] == "image/jpeg"
    assert expected_asset["size"] == len(BYTES)
    assert expected_asset["availability"] == "cached"
    assert expected_record["namespace"] == FOREIGN
    assert expected_record["message_id"] == "RM49:B1"
    assert expected_record["content"] == _message("B1")["content"]
    assert f"asset:{expected_asset['asset_id']}" in expected_record["tags"]
    registry = eng._asset_registry()
    got = await registry.get(FOREIGN, str(expected_asset["asset_id"]))
    assert got is not None and got.as_dict() == expected_asset
    assert [row.as_dict() for row in await registry.all(FOREIGN)] == [expected_asset]
    record = next(
        (r for r in await eng._records(FOREIGN) if r.record_id == expected_record["record_id"]),
        None,
    )
    assert record is not None and _source_snapshot(record) == expected_record
    await _assert_materialized(eng, tmp_path, FOREIGN, {str(expected_record["record_id"])})


@pytest.mark.parametrize("reopened_assets_on", [True, False])
async def test_shared_attachment_bytes_follow_last_owner_across_restart(
    tmp_path: Path, reopened_assets_on: bool
) -> None:
    original = tmp_path / "original.jpg"
    sibling = tmp_path / "sibling.jpg"
    original.write_bytes(BYTES)
    sibling.write_bytes(BYTES)
    fetcher = LocalFetcher()
    eng = await _start(tmp_path, fetcher)
    try:
        await eng.ingest_messages([_message("A1"), _message("A2")], namespace=OWNER, session_id="a")
        await eng.ingest_messages([_message("B1")], namespace=FOREIGN, session_id="b")
        owner = await _rows(eng, OWNER)
        foreign = await _rows(eng, FOREIGN)
        assert set(owner) == {"RM49:A1", "RM49:A2"}
        assert set(foreign) == {"RM49:B1"}
        assert len({e.record_id for e in owner.values()}) == 2
        for ns, rows in ((OWNER, owner), (FOREIGN, foreign)):
            records = {r.record_id: r for r in await eng._records(ns)}
            for source, row in rows.items():
                assert (row.namespace, row.source_turn_id, row.uri) == (
                    ns,
                    source,
                    URIS[source.removeprefix("RM49:")],
                )
                assert row.record_id and row.asset_id and row.availability == "unfetched"
                assert row.record_id in records
                assert records[row.record_id].source.message["message_id"] == source
                assert f"asset:{row.asset_id}" in records[row.record_id].tags
                assert row.content_hash is None and row.size is None
            await _assert_absent(eng, tmp_path, ns)
        assert fetcher.calls == []

        for ns in (OWNER, FOREIGN):
            await eng.read(QUESTION, namespace=ns, mode="retrieve", top_k=20)
        assert set(fetcher.calls) == set(URIS.values()) and len(fetcher.calls) == 3
        for ns in (OWNER, FOREIGN):
            rows = await _rows(eng, ns)
            assert all(
                e.availability == "cached"
                and e.content_hash == DIGEST
                and e.size == len(BYTES)
                and e.evidence_status == "skipped"
                for e in rows.values()
            )
            await _assert_materialized(eng, tmp_path, ns, {e.record_id for e in rows.values()})
        foreign_asset, foreign_record = await _foreign_snapshot(eng)
        await eng.ingest_messages([_message("A1"), _message("A2")], namespace=OWNER, session_id="a")
        await eng.read(QUESTION, namespace=OWNER, mode="retrieve", top_k=20)
        assert len(fetcher.calls) == 3
        assert {
            s: (e.record_id, e.asset_id, e.availability)
            for s, e in (await _rows(eng, OWNER)).items()
        } == {s: (e.record_id, e.asset_id, "cached") for s, e in owner.items()}
        await _assert_materialized(eng, tmp_path, OWNER, {e.record_id for e in owner.values()})
        await _assert_foreign_survivor(eng, tmp_path, foreign_asset, foreign_record)
    finally:
        await eng.stop()

    eng = await _start(tmp_path, assets_on=reopened_assets_on)
    try:
        assert {s: e.record_id for s, e in (await _rows(eng, OWNER)).items()} == {
            s: e.record_id for s, e in owner.items()
        }
        await _assert_materialized(eng, tmp_path, OWNER, {e.record_id for e in owner.values()})
        await _assert_foreign_survivor(eng, tmp_path, foreign_asset, foreign_record)
        await eng.forget(owner["RM49:A1"].record_id, namespace=OWNER, hard=True)
        remaining = await _rows(eng, OWNER)
        assert set(remaining) == {"RM49:A2"}
        assert await eng._asset_registry().get(OWNER, owner["RM49:A1"].asset_id) is None
        assert owner["RM49:A1"].record_id not in {r.record_id for r in await eng._records(OWNER)}
        await _assert_materialized(eng, tmp_path, OWNER, {owner["RM49:A2"].record_id})
        await _assert_foreign_survivor(eng, tmp_path, foreign_asset, foreign_record)

        await eng.forget(owner["RM49:A2"].record_id, namespace=OWNER, hard=True)
        assert await _rows(eng, OWNER) == {}
        assert owner["RM49:A2"].record_id not in {r.record_id for r in await eng._records(OWNER)}
        await _assert_absent(eng, tmp_path, OWNER)
        await _assert_foreign_survivor(eng, tmp_path, foreign_asset, foreign_record)
        await eng.rebuild()
        assert await _rows(eng, OWNER) == {}
        await _assert_absent(eng, tmp_path, OWNER)
        await _assert_foreign_survivor(eng, tmp_path, foreign_asset, foreign_record)
    finally:
        await eng.stop()

    eng = await _start(tmp_path, assets_on=reopened_assets_on)
    try:
        assert await _rows(eng, OWNER) == {}
        await _assert_absent(eng, tmp_path, OWNER)
        await _assert_foreign_survivor(eng, tmp_path, foreign_asset, foreign_record)
        with pytest.raises(ValueError, match="erased message and cannot be reused"):
            await eng.ingest_messages([_message("A1")], namespace=OWNER, session_id="a")
        assert await _rows(eng, OWNER) == {}
        await _assert_absent(eng, tmp_path, OWNER)
        await _assert_foreign_survivor(eng, tmp_path, foreign_asset, foreign_record)
        assert original.read_bytes() == sibling.read_bytes() == BYTES
    finally:
        await eng.stop()


async def test_independent_document_reference_retains_attachment_bytes(tmp_path: Path) -> None:
    original = tmp_path / "original.jpg"
    original.write_bytes(BYTES)
    eng = await _start(tmp_path, LocalFetcher())
    try:
        records = await eng.ingest_messages([_message("A1")], namespace=OWNER, session_id="a")
        assert len(records) == 1
        independent = await eng.ingest_messages(
            [{"message_id": "RM49:independent", "role": "user", "content": "Independent owner"}],
            namespace=OWNER,
            session_id="independent",
        )
        assert len(independent) == 1 and independent[0].record_id != records[0].record_id
        await eng.read(QUESTION, namespace=OWNER, mode="retrieve", top_k=20)
        attachment = (await _rows(eng, OWNER))["RM49:A1"]
        assert attachment.record_id == records[0].record_id
        await eng.documents.put(
            OWNER, BYTES, media_type="image/jpeg", record_ids=(independent[0].record_id,)
        )
        await _assert_materialized(
            eng, tmp_path, OWNER, {attachment.record_id, independent[0].record_id}
        )
    finally:
        await eng.stop()

    eng = await _start(tmp_path, assets_on=False)
    try:
        await eng.forget(attachment.record_id, namespace=OWNER, hard=True)
        assert await _rows(eng, OWNER) == {}
        assert independent[0].record_id in {r.record_id for r in await eng._records(OWNER)}
        await _assert_materialized(eng, tmp_path, OWNER, {independent[0].record_id})
        await eng.forget(independent[0].record_id, namespace=OWNER, hard=True)
        await _assert_absent(eng, tmp_path, OWNER)
        assert original.read_bytes() == BYTES
    finally:
        await eng.stop()


async def test_namespace_erasure_removes_materialized_bytes_only_in_scope(tmp_path: Path) -> None:
    original = tmp_path / "original.jpg"
    sibling = tmp_path / "sibling.jpg"
    original.write_bytes(BYTES)
    sibling.write_bytes(BYTES)
    eng = await _start(tmp_path, LocalFetcher())
    try:
        await eng.ingest_messages([_message("A1")], namespace=OWNER, session_id="a")
        await eng.ingest_messages([_message("B1")], namespace=FOREIGN, session_id="b")
        for ns in (OWNER, FOREIGN):
            await eng.read(QUESTION, namespace=ns, mode="retrieve", top_k=20)
        foreign_asset, foreign_record = await _foreign_snapshot(eng)
        await _assert_materialized(
            eng, tmp_path, OWNER, {(await _rows(eng, OWNER))["RM49:A1"].record_id}
        )
    finally:
        await eng.stop()

    eng = await _start(tmp_path, assets_on=False)
    try:
        await eng.erase_namespace(OWNER)
        assert await _rows(eng, OWNER) == {}
        await _assert_absent(eng, tmp_path, OWNER)
        await _assert_foreign_survivor(eng, tmp_path, foreign_asset, foreign_record)
        await eng.rebuild()
        await _assert_foreign_survivor(eng, tmp_path, foreign_asset, foreign_record)
    finally:
        await eng.stop()
    eng = await _start(tmp_path, assets_on=False)
    try:
        assert await _rows(eng, OWNER) == {}
        await _assert_absent(eng, tmp_path, OWNER)
        await _assert_foreign_survivor(eng, tmp_path, foreign_asset, foreign_record)
        assert original.read_bytes() == sibling.read_bytes() == BYTES
    finally:
        await eng.stop()
