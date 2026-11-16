"""Public nine-surface cutover continuity on a durable offline local profile.

The focused behavior tests named in rm49_acceptance_map.json remain necessary;
this case checks that their public write paths coexist through rebuild/reopen,
then source erasure without retaining an erased dependent or losing independent
support. It uses hash embeddings and makes no model or native-service call.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from memspine import Engine
from memspine.store.records import SourceInfo
from memspine.trust.families import (
    RestateState,
    SourceDescriptor,
    Statement,
    StoredRecord,
    families_of,
    restate,
)
from memspine.trust.pipeline.gates import _lineage

NS = "rm49/owner"
READER = "rm49/reader"
NOW = datetime(2026, 11, 16, 10, tzinfo=UTC)


def _engine(path: Path) -> Engine:
    return Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": "rm49-nine-surface"},
        storage={
            "records": {
                "provider": "sqlite",
                "settings": {"path": str(path), "busy_timeout_s": 5.0},
            },
            "vector": {"provider": "lancedb", "settings": {"isolation": "shared"}},
            "lexical": {"provider": "tantivy", "settings": {}},
            "graph": {"provider": "sql_adjacency", "settings": {}},
        },
        model={"embedding": {"provider": "hash", "settings": {"dim": 64}}},
        write={"lineage_table": True},
        read={"hybrid": True},
        memories={
            "working": {"enabled": True, "policies": {"page_size": 2}},
            "episodic": {"enabled": True},
            "semantic": {"enabled": True},
            "resource": {"enabled": True},
            "procedural": {"enabled": True},
            "reflective": {"enabled": True},
            "associative": {"enabled": True, "policies": {"entity_nodes": True}},
            "prospective": {"enabled": True},
            "shared": {"enabled": True},
        },
    )


async def test_all_nine_public_surfaces_survive_rebuild_and_reopen_then_erase(
    tmp_path: Path,
) -> None:
    path = tmp_path / "all-nine.sqlite"
    eng = _engine(path)
    await eng.start()
    try:
        # Working: overflow pages one turn into episodic, with persona pinned.
        persona = await eng.set_persona(NS, "A careful observatory assistant")
        turns = [
            await eng.write(
                f"working note {i}",
                namespace=NS,
                memory_type="working",
                source=SourceInfo(role="user", channel="conversation", principal="mira"),
            )
            for i in range(3)
        ]
        assert persona.record_id in {r.record_id for r in await eng.retrieve(NS, "working")}
        assert turns[0].record_id in {r.record_id for r in await eng.retrieve(NS, "episodic")}
        paged = await eng.get_record(turns[0].record_id, NS)
        assert paged is not None and paged.source.principal == "mira"
        assert paged.namespace == NS and paged.version == turns[0].version + 1

        # Episodic: canonical raw message acceptance, stable ID and sender/time axes.
        message = {
            "message_id": "rm49-episode",
            "role": "user",
            "content": "I checked the cobalt observatory at dawn.",
            "sender": {"id": "mira", "kind": "human"},
            "created_at": NOW.isoformat(),
        }
        (episode,) = await eng.ingest_messages([message], namespace=NS, session_id="s49")
        assert episode.source.message is not None
        assert episode.source.message["message_id"] == "rm49-episode"
        assert episode.source.message["sender"]["id"] == "mira"
        assert episode.valid_from == NOW
        (same,) = await eng.ingest_messages([message], namespace=NS, session_id="s49")
        assert same.record_id == episode.record_id

        # Semantic: two independent source records; one later erased, one survives.
        source = SourceInfo(role="user", channel="profile", principal="mira")
        fact = await eng.write(
            "The cobalt observatory opens at dawn.",
            namespace=NS,
            memory_type="semantic",
            source=source,
        )
        independent = await eng.write(
            "The cobalt observatory has a stone dome.",
            namespace=NS,
            memory_type="semantic",
            source=source,
        )
        assert fact.source.principal == independent.source.principal == "mira"

        # Resource: the public document adapter creates source-bound chunks.
        asset = tmp_path / "field-note.txt"
        asset.write_text("Cobalt observatory calibration field note. " * 30, encoding="utf-8")
        chunks = await eng.ingest_data(asset, namespace=NS)
        assert chunks and all(r.source.doc_path == str(asset) for r in chunks)

        # Procedural: a draft skill is not usable until explicit promotion.
        skill = await eng.add_skill("Check the calibration clock", "clock", NS)
        assert skill.record_id not in {r.record_id for r in await eng.skills(NS, usable_only=True)}
        skill = await eng.promote_skill(skill.record_id, NS)
        skill = await eng.promote_skill(skill.record_id, NS)
        skill = await eng.promote_skill(skill.record_id, NS, dry_run_passed=True)
        assert skill.record_id in {r.record_id for r in await eng.skills(NS, usable_only=True)}
        plan = await eng.record_plan("Inspect the independent stone dome", "1. Inspect dome", NS)
        assert await eng.recall_plan("Inspect the independent stone dome", NS) is None
        plan = await eng.promote_skill(plan.record_id, NS)
        plan = await eng.promote_skill(plan.record_id, NS, dry_run_passed=True)
        assert (
            await eng.recall_plan("Inspect the independent stone dome", NS)
        ).record_id == plan.record_id

        # Reflective: the caller supplies text and a live same-namespace parent.
        reflection = await eng.reflect(
            "A dawn check helps the observatory team.", [episode.record_id], namespace=NS
        )
        assert reflection.source.parents == [episode.record_id]
        assert reflection.trust <= episode.trust
        family_reflection = await eng.reflect(
            "The cobalt dome family has one cited source.", [fact.record_id], namespace=NS
        )
        assert family_reflection.source.parents == [fact.record_id]
        assert family_reflection.corroborations == 0
        parent_family = families_of(
            StoredRecord(
                record_id=fact.record_id,
                source=SourceDescriptor(kind="person", principal=fact.source.principal),
                trust=fact.trust,
            ),
            lambda _: (),
        )
        lineage = await _lineage(eng._require_started(), family_reflection)
        assert {edge.parent for edge in lineage[family_reflection.record_id]} == {fact.record_id}
        reflection_family = families_of(
            StoredRecord(
                record_id=family_reflection.record_id,
                source=SourceDescriptor(kind="derived"),
                trust=family_reflection.trust,
            ),
            lambda rid: lineage.get(rid, ()),
        )
        assert parent_family == reflection_family == {"person:mira"}
        original_support = restate(
            RestateState(), Statement(families=parent_family, content_fingerprint="source")
        )
        derived_support = restate(
            original_support,
            Statement(families=reflection_family, content_fingerprint="source", derived=True),
        )
        assert original_support.independent == derived_support.independent == 1

        # Associative: LINK passes through the event/outbox projector.
        await eng.associate(fact.record_id, independent.record_id, namespace=NS)
        assert independent.record_id in {r.record_id for r in await eng.related(fact.record_id, NS)}

        # Prospective: explicit due time and once-only acknowledge transition.
        due = NOW + timedelta(hours=1)
        watch = await eng.watch("Check cobalt calibration", namespace=NS, due_at=due)
        assert watch.record_id in {r.record_id for r in await eng.due(NS, now=due)}
        await eng.acknowledge_watch(watch.record_id, namespace=NS)
        assert watch.record_id not in {r.record_id for r in await eng.due(NS, now=due)}

        # Shared: a grant is a canonical record; revocation is checked on each read.
        grant = await eng.grant(READER, namespace=NS, memory_types=["semantic"])
        assert grant.memory_type == "shared"
        assert fact.record_id in {
            r.record_id for r, _ in await eng.shared_search("cobalt observatory dawn", READER)
        }
        assert not await eng.search("cobalt observatory dawn", namespace=READER)
        assert len(await eng._require_started().read_events()) >= 10

        counts = await eng.rebuild()
        assert counts and all(count >= 0 for count in counts.values())
    finally:
        await eng.stop()

    reopened = _engine(path)
    await reopened.start()
    try:
        assert persona.record_id in {r.record_id for r in await reopened.retrieve(NS, "working")}
        reopened_page = await reopened.get_record(turns[0].record_id, NS)
        assert reopened_page is not None and reopened_page.source.principal == "mira"
        assert episode.record_id in {r.record_id for r in await reopened.timeline(NS)}
        assert independent.record_id in {
            r.record_id for r in await reopened.retrieve(NS, "semantic")
        }
        resource_ids = {r.record_id for r in await reopened.retrieve(NS, "resource")}
        assert all(chunk.record_id in resource_ids for chunk in chunks)
        assert skill.record_id in {r.record_id for r in await reopened.skills(NS, usable_only=True)}
        assert (
            await reopened.recall_plan("Inspect the independent stone dome", NS)
        ).record_id == plan.record_id
        assert reflection.record_id in {
            r.record_id for r in await reopened.retrieve(NS, "reflective")
        }
        assert family_reflection.record_id in {
            r.record_id for r in await reopened.retrieve(NS, "reflective")
        }
        reopened_family_reflection = await reopened.get_record(family_reflection.record_id, NS)
        assert reopened_family_reflection is not None
        reopened_lineage = await _lineage(reopened._require_started(), reopened_family_reflection)
        assert (
            families_of(
                StoredRecord(
                    record_id=reopened_family_reflection.record_id,
                    source=SourceDescriptor(kind="derived"),
                    trust=reopened_family_reflection.trust,
                ),
                lambda rid: reopened_lineage.get(rid, ()),
            )
            == parent_family
        )
        assert reopened_family_reflection.corroborations == 0
        assert independent.record_id in {
            r.record_id for r in await reopened.related(fact.record_id, NS)
        }
        assert watch.record_id not in {r.record_id for r in await reopened.due(NS, now=due)}
        assert fact.record_id in {
            r.record_id for r, _ in await reopened.shared_search("cobalt observatory dawn", READER)
        }

        # Each source family now takes its own lifecycle path. Independent
        # records, including a second watch and the pinned persona, remain.
        second_watch = await reopened.watch(
            "Check the stone dome", namespace=NS, due_at=due + timedelta(hours=1)
        )
        await reopened.deprecate_skill(skill.record_id, NS)
        assert skill.record_id not in {
            r.record_id for r in await reopened.skills(NS, usable_only=True)
        }
        await reopened.forget(skill.record_id, namespace=NS, hard=True)
        await reopened.forget(turns[0].record_id, namespace=NS, hard=True)
        for chunk in chunks:
            await reopened.forget(chunk.record_id, namespace=NS, hard=True, cascade=False)
        await reopened.forget(watch.record_id, namespace=NS, hard=True)
        await reopened.forget(episode.record_id, namespace=NS, hard=True)
        await reopened.forget(fact.record_id, namespace=NS, hard=True)
        await reopened.revoke(READER, namespace=NS)
        await reopened.forget(grant.record_id, namespace=NS, hard=True)
        await reopened.rebuild()
        assert persona.record_id in {r.record_id for r in await reopened.retrieve(NS, "working")}
        assert turns[0].record_id not in {
            r.record_id for r in await reopened.retrieve(NS, "episodic")
        }
        assert episode.record_id not in {r.record_id for r in await reopened.timeline(NS)}
        assert reflection.record_id not in {
            r.record_id for r in await reopened.retrieve(NS, "reflective")
        }
        assert family_reflection.record_id not in {
            r.record_id for r in await reopened.retrieve(NS, "reflective")
        }
        assert not (
            {chunk.record_id for chunk in chunks}
            & {r.record_id for r in await reopened.retrieve(NS, "resource")}
        )
        assert skill.record_id not in {
            r.record_id for r in await reopened.skills(NS, usable_only=True)
        }
        assert (
            await reopened.recall_plan("Inspect the independent stone dome", NS)
        ).record_id == plan.record_id
        assert fact.record_id not in {r.record_id for r in await reopened.retrieve(NS, "semantic")}
        assert independent.record_id in {
            r.record_id for r in await reopened.retrieve(NS, "semantic")
        }
        assert fact.record_id not in {
            r.record_id for r in await reopened.related(independent.record_id, NS)
        }
        assert watch.record_id not in {r.record_id for r in await reopened.due(NS, now=due)}
        assert second_watch.record_id in {
            r.record_id for r in await reopened.due(NS, now=due + timedelta(hours=1))
        }
        assert await reopened.grants_from(NS) == []
        assert fact.record_id not in {
            r.record_id for r, _ in await reopened.shared_search("cobalt observatory dawn", READER)
        }
    finally:
        await reopened.stop()
