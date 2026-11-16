"""Public document adapter version and scoped replay acceptance."""

from __future__ import annotations

from pathlib import Path

from memspine import Engine
from memspine.ingest import asset_describer


def _engine(path: Path) -> Engine:
    return Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": "rm49-document-versions"},
        storage={"records": {"provider": "sqlite", "settings": {"path": str(path)}}},
        model={"embedding": {"provider": "hash", "settings": {"dim": 64}}},
        write={"lineage_table": True},
        memories={"resource": {"enabled": True}},
    )


def _asset_engine(path: Path) -> Engine:
    return Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": "rm49-asset-description"},
        storage={"records": {"provider": "sqlite", "settings": {"path": str(path)}}},
        model={"embedding": {"provider": "hash", "settings": {"dim": 64}}},
        write={"asset_describer": "ingest", "lineage_table": True},
        memories={"resource": {"enabled": True}},
    )


async def test_document_versions_replace_stale_chunks_and_replay(tmp_path: Path) -> None:
    path = tmp_path / "resource.sqlite"
    document = tmp_path / "report.txt"
    document.write_text("Cobalt calibration report, version one. " * 30, encoding="utf-8")
    eng = _engine(path)
    await eng.start()
    try:
        first = await eng.ingest_data(document, namespace="owner")
        assert first and all("srcver:1" in r.tags for r in first)
        assert all(r.source.doc_path == str(document) for r in first)
        assert await eng.ingest_data(document, namespace="owner") == []
        document.write_text("Violet calibration report, version two. " * 30, encoding="utf-8")
        second = await eng.ingest_data(document, namespace="owner")
        assert second and all("srcver:2" in r.tags for r in second)
        assert {r.record_id for r in first}.isdisjoint(r.record_id for r in second)
        current = {r.record_id: r for r in await eng.retrieve("owner", "resource")}
        assert {r.record_id for r in second} <= current.keys()
        assert all(current[r.record_id].status == "archived" for r in first)
        assert all(current[r.record_id].status == "activated" for r in second)
        assert await eng.retrieve("foreign", "resource") == []
        await eng.rebuild()
    finally:
        await eng.stop()

    eng = _engine(path)
    await eng.start()
    try:
        persisted = {r.record_id: r for r in await eng.retrieve("owner", "resource")}
        assert {r.record_id for r in first + second} <= persisted.keys()
        assert all(
            persisted[r.record_id].status == "archived"
            and "srcver:1" in persisted[r.record_id].tags
            and persisted[r.record_id].source.doc_path == str(document)
            for r in first
        )
        assert all(
            persisted[r.record_id].status == "activated"
            and "srcver:2" in persisted[r.record_id].tags
            and persisted[r.record_id].source.doc_path == str(document)
            for r in second
        )
        assert {r.record_id for r in first}.isdisjoint(
            r.record_id
            for r, _ in await eng.search("Cobalt calibration report version one", namespace="owner")
        )
        lineage = await eng._require_started().lineage_parents([r.record_id for r in second])
        assert any(
            edge.role == "version_of" and edge.parent in {r.record_id for r in first}
            for edges in lineage.values()
            for edge in edges
        )
        assert await eng.ingest_data(document, namespace="owner") == []
        for chunk in second:
            await eng.forget(chunk.record_id, namespace="owner", hard=True)
        await eng.rebuild()
        assert {r.record_id for r in second}.isdisjoint(
            r.record_id for r in await eng.retrieve("owner", "resource")
        )
    finally:
        await eng.stop()


async def test_public_asset_source_erasure_removes_derived_description(tmp_path: Path) -> None:
    """The asset record is the parent; one source erase removes its copied description."""
    document = tmp_path / "asset.txt"
    document.write_text("Cobalt source asset for archival review.", encoding="utf-8")
    db_path = tmp_path / "asset.sqlite"
    eng = _asset_engine(db_path)
    await eng.start()
    try:
        asset = await eng.ingest_asset(document, namespace="owner")
        assert asset is not None
        descriptions = [
            record
            for record in await eng.retrieve("owner", "resource")
            if asset_describer.DESC_TAG in record.tags
        ]
        assert len(descriptions) == 1
        assert descriptions[0].source.parents == [asset.record_id]
        assert await eng.ingest_asset(document, namespace="owner") is None
        independent_chunks = await eng.ingest_data(document, namespace="owner")
        assert independent_chunks
        assert all(asset.record_id not in chunk.source.parents for chunk in independent_chunks)
        await eng.rebuild()
    finally:
        await eng.stop()

    eng = _asset_engine(db_path)
    await eng.start()
    try:
        assert descriptions[0].record_id in {
            record.record_id for record in await eng.retrieve("owner", "resource")
        }
        await eng.forget(asset.record_id, namespace="owner", hard=True)
        await eng.rebuild()
        assert asset.record_id not in {
            record.record_id for record in await eng.retrieve("owner", "resource")
        }
        assert descriptions[0].record_id not in {
            record.record_id for record in await eng.retrieve("owner", "resource")
        }
        assert {chunk.record_id for chunk in independent_chunks} <= {
            record.record_id for record in await eng.retrieve("owner", "resource")
        }
        assert (await eng.verify_forget(asset.record_id, "owner"))["clean"] is True
    finally:
        await eng.stop()
