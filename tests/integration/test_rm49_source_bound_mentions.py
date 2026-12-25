"""Public writes project source-bound mention occurrences and advance graph replay."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from memspine import Engine
from memspine.derive.information.extract.gliner_mentions import MentionSpan


class _ExactMentionFinder:
    """Deterministic local extraction seam; no checkpoint or network is loaded."""

    async def extract_mentions(self, content: str) -> list[MentionSpan]:
        name = "Mira" if "Mira" in content else "Dana"
        starts = [i for i in range(len(content)) if content.startswith(name, i)]
        return [MentionSpan(text=name, label="person", start=i, end=i + len(name)) for i in starts]

    async def extract(self, content: str) -> list[Any]:
        return []


def _engine(path: Path) -> Engine:
    return Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": "rm49-source-mentions"},
        storage={
            "records": {"provider": "sqlite", "settings": {"path": str(path)}},
            "graph": {"provider": "sql_adjacency", "settings": {}},
        },
        model={"embedding": {"provider": "hash", "settings": {"dim": 64}}},
        memories={
            "semantic": {"enabled": True},
            "associative": {"enabled": True, "policies": {"entity_nodes": True}},
        },
    )


async def _occurrences(eng: Engine, source_id: str, namespace: str) -> list[Any]:
    assert eng._graph is not None
    return [
        edge
        for edge in await eng._graph.edge_list(namespace)
        if edge.src == source_id and edge.rel_type == "has_mention" and edge.weight > 0
    ]


async def test_public_source_mentions_have_distinct_occurrences_cursor_and_reverse_erase(
    tmp_path: Path,
) -> None:
    path = tmp_path / "mentions.sqlite"
    eng = _engine(path)
    await eng.start()
    try:
        assert eng._semantic is not None
        eng._semantic._extractor = _ExactMentionFinder()
        source = await eng.write("Mira met Mira", namespace="owner", memory_type="semantic")
        independent = await eng.write("Dana arrived", namespace="owner", memory_type="semantic")
        assert len(source.fingerprint.entity_mentions) == 2
        assert all(m.asserted is False for m in source.fingerprint.entity_mentions)
        source_edges = await _occurrences(eng, source.record_id, "owner")
        assert len(source_edges) == 2
        assert len({edge.dst for edge in source_edges}) == 2
        assert {edge.properties["start"] for edge in source_edges} == {0, 9}
        assert all(edge.properties["source_version"] == source.version for edge in source_edges)
        assert all(edge.properties["asserted"] is False for edge in source_edges)
        assert await _occurrences(eng, source.record_id, "foreign") == []
        assert await eng._require_started().get_offset("graph") > 0
        await eng.rebuild()
        assert len(await _occurrences(eng, source.record_id, "owner")) == 2
    finally:
        await eng.stop()

    eng = _engine(path)
    await eng.start()
    try:
        assert len(await _occurrences(eng, source.record_id, "owner")) == 2
        await eng.forget(source.record_id, namespace="owner", hard=True)
        await eng.rebuild()
        assert await _occurrences(eng, source.record_id, "owner") == []
        assert len(await _occurrences(eng, independent.record_id, "owner")) == 1
        assert await eng._require_started().get_offset("graph") > 0
    finally:
        await eng.stop()
