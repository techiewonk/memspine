"""One conversation through the whole engine: write, extract, sleep, read, forget, rebuild.

Runs the shipped ``assistant`` template twice: as it is, and with the graph and every offline
layer that needs no language model on (the profile card does). Hash embedder, rules only.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from memspine import Engine

NS = "u"
EVERY_LAYER: dict[str, Any] = {
    "memories": {
        "associative": {"enabled": True, "policies": {"entity_nodes": True}},
        **{
            name: {"enabled": True}
            for name in ("reflective", "procedural", "prospective", "shared", "resource")
        },
    },
    "graph": {"edge_compiler": True},
    "offline": {name: True for name in ("patterns", "standing", "communities", "histories")}
    | {"reconcile": True, "decay": True},
}
TURNS = (
    ("m1", "I live in Lisbon.", "2026-03-01T10:00:00+00:00"),
    ("m2", "I work at Northwind.", "2026-03-01T10:01:00+00:00"),
    ("m3", "I like green tea.", "2026-03-02T10:00:00+00:00"),
    ("m4", "I moved from Lisbon to Porto.", "2026-05-02T10:00:00+00:00"),
)


async def _facts(eng: Engine) -> dict[str, str]:
    return {
        r.content: r.status.value for r in await eng.list_records(NS) if "atomic_fact" in r.tags
    }


async def _shown(eng: Engine, query: str) -> str:
    context = (await eng.read(query, namespace=NS)).context
    return "\n".join(r.content for r in context.records)


@pytest.mark.parametrize(
    ("extra", "rederive"),
    [({}, False), (EVERY_LAYER, False), (EVERY_LAYER, True)],
    ids=["default", "every-layer", "every-layer-rederive"],
)
async def test_a_memory_passes_through_every_stage(
    tmp_path: Path, extra: dict[str, Any], rederive: bool
) -> None:
    eng = Engine(
        template="assistant",
        dotenv_path=None,
        storage={"records": {"provider": "sqlite", "settings": {"path": str(tmp_path / "m.db")}}},
        model={"embedding": {"provider": "hash", "settings": {}}, "rerank": {"chain": []}},
        privacy={"erasure_rederive": rederive},  # on by default
        **extra,
    )
    await eng.start()
    try:
        await eng.ingest_messages(
            [
                {
                    "message_id": mid,
                    "role": "user",
                    "sender": {"id": "maya"},
                    "content": text,
                    "created_at": at,
                }
                for mid, text, at in TURNS
            ],
            namespace=NS,
            session_id="s",
            conversation_id="s",
        )
        await eng.flush_windows(NS, final=True)
        facts = await _facts(eng)
        assert facts["maya resides_in Porto"] == "activated"
        assert facts["maya resides_in Lisbon"] == "archived"

        stages = await eng.sleep()
        assert {s.get("status") for s in stages.values()} <= {"ok", "noop", "skipped"}
        summaries = [r for r in await eng.list_records(NS) if "community_summary" in r.tags]
        assert bool(summaries) is bool(extra)
        assert "Porto" in await _shown(eng, "Where does Maya live now?")

        moved = next(
            r
            for r in await eng.list_records(NS)
            if r.memory_type == "episodic" and "Porto" in r.content
        )
        await eng.forget(moved.record_id, namespace=NS, hard=True)
        assert (await eng.verify_forget(moved.record_id, namespace=NS))["clean"] is True
        assert (await _facts(eng))["maya resides_in Lisbon"] == "activated"
        # No public door returns the erased text, not even from a summary built on it.
        assert "Porto" not in await _shown(eng, "Porto")
        assert not any("Porto" in r.content for r in await eng.list_records(NS))
        assert "Porto" not in "\n".join(await eng.export(NS, include_events=True))
        for summary in summaries:
            assert await eng.get_record(summary.record_id, NS) is None

        await eng.sleep()
        before = sorted((r.record_id, r.content) for r in await eng.list_records(NS))
        await eng.rebuild()
        assert sorted((r.record_id, r.content) for r in await eng.list_records(NS)) == before
        assert "green tea" in await _shown(eng, "What does Maya drink?")
        if rederive:  # the rewritten summary replaced the hidden one: nothing is left on disk
            raw = await eng._require_started().list_records(NS)
            assert not any("Porto" in r.content for r in raw)
    finally:
        await eng.stop()
