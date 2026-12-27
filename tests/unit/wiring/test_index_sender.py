"""ADR-109: search knows who said a message, by name."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from memspine import Engine
from memspine.models.encoders.query.temporal_query import LegHit, named_speakers, speaker_vector_leg
from memspine.services.rerank.base import concat_background

NS = "acme/chat"
SAID = [
    ("u-123", "Ana Silva", "I went to the market yesterday"),
    ("u-456", "Ben Ito", "Nice, the weather was good"),
]


async def _engine(path: Path, **write: Any) -> Engine:
    eng = Engine(
        template="assistant",
        dotenv_path=None,
        storage={
            "records": {
                "provider": "sqlite",
                "settings": {"path": str(path / "m.db"), "busy_timeout_s": 5.0},
            }
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        write=write,
    )
    await eng.start()
    return eng


async def _talk(eng: Engine) -> list[Any]:
    return await eng.ingest_messages(
        [
            {
                "role": "user",
                "content": text,
                "sender": {"id": who, "name": name},
                "created_at": "2026-03-02T01:00:00+05:30",
            }
            for who, name, text in SAID
        ],
        namespace=NS,
        session_id="s",
    )


async def _found(eng: Engine, query: str) -> set[str]:
    return {h.record_id for h in await eng._lexical.search(NS, query, top_k=5)}  # type: ignore[union-attr]


async def test_the_index_reads_the_name_and_the_message_stays(tmp_path: Path) -> None:
    eng = await _engine(tmp_path, index_sender=True)
    try:
        ana, ben = await _talk(eng)
        assert [r.content for r in (ana, ben)] == [text for _, _, text in SAID]
        assert await _found(eng, "Silva") == {ana.record_id}
        assert await _found(eng, "Ito") == {ben.record_id}
        assert await _found(eng, "123") == set()  # a name is there, so the id is not
        events = await eng._require_started().read_events(0, 100)
        assert all("index_text" not in e.payload for e in events)
        await eng.rebuild()
        assert await _found(eng, "Silva") == {ana.record_id}
    finally:
        await eng.stop()


async def test_off_the_index_reads_the_message_only(tmp_path: Path) -> None:
    eng = await _engine(tmp_path, index_sender=False)
    try:
        await _talk(eng)
        assert await _found(eng, "Silva") == set()
    finally:
        await eng.stop()


async def test_erasing_a_person_takes_the_name_out_of_the_index(tmp_path: Path) -> None:
    eng = await _engine(tmp_path, index_sender=True)
    try:
        ana, ben = await _talk(eng)
        [about] = await eng.ingest_messages(
            [
                {
                    "role": "user",
                    "content": "Ana Silva called",
                    "sender": {"id": "u-456", "name": "Ben Ito"},
                }
            ],
            namespace=NS,
            session_id="s",
        )
        await eng.erase_subject("u-123", namespace=NS)
        assert await _found(eng, "Silva") == set()
        assert await _found(eng, "Ito") == {ben.record_id, about.record_id}  # Ben is still there
    finally:
        await eng.stop()


async def test_the_sorting_step_sees_the_name(tmp_path: Path) -> None:
    eng = await _engine(tmp_path)
    try:
        ana, _ = await _talk(eng)
        assert concat_background(ana).endswith("\nAna Silva: I went to the market yesterday")
        said = ana.model_copy(update={"content": "Ana Silva: hello"})
        assert concat_background(said).endswith("\nAna Silva: hello")
    finally:
        await eng.stop()


@pytest.mark.parametrize(
    ("query", "who"),
    [
        ("What did Ana Silva buy?", ["u-123"]),
        ("What did ana buy?", ["u-123"]),
        ("What did u-123 buy?", ["u-123"]),
        ("Did Ben meet Ana?", ["u-456", "u-123"]),
        ("What did Anabel buy?", []),
    ],
)
async def test_a_speaker_is_known_by_name_and_id(
    tmp_path: Path, query: str, who: list[str]
) -> None:
    eng = await _engine(tmp_path)
    try:
        records = await _talk(eng)
        assert named_speakers(query, records) == who
        hits = [LegHit(r.record_id, 1.0) for r in records]
        got = [h.record_id for h in speaker_vector_leg(query, records, hits)]
        assert got == ([records[0].record_id] if who == ["u-123"] else [])
    finally:
        await eng.stop()


async def test_a_first_name_two_people_share_names_neither(tmp_path: Path) -> None:
    eng = await _engine(tmp_path)
    try:
        records = await _talk(eng)
        records += await eng.ingest_messages(
            [{"role": "user", "content": "hi", "sender": {"id": "u-9", "name": "Ana Costa"}}],
            namespace=NS,
            session_id="s",
        )
        assert named_speakers("What did Ana buy?", records) == []
        assert named_speakers("What did Ana Costa buy?", records) == ["u-9"]
    finally:
        await eng.stop()


@pytest.mark.parametrize("sender", [{"id": "user"}, {"id": "u-1", "name": "User"}, None])
async def test_a_chat_role_is_no_name(tmp_path: Path, sender: dict[str, str] | None) -> None:
    eng = await _engine(tmp_path, index_sender=True)
    try:
        message = {
            "role": "user",
            "content": "I like tea",
            **({"sender": sender} if sender else {}),
        }
        [record] = await eng.ingest_messages([message], namespace=NS, session_id="s")
        assert concat_background(record).endswith("\nI like tea")
        assert await _found(eng, "user") == set()
    finally:
        await eng.stop()
