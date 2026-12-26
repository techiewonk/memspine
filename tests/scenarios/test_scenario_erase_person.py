"""ADR-106 (PRIV-02): erasing a person. Their own words and the facts about them go; what other
people said stays without the name."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.scenarios.test_scenario_privacy import (  # noqa: F401  (``eng`` is a fixture)
    NS,
    eng,
    on_disk,
    say,
    seen,
    stored,
    together,
)

from memspine import Engine


async def _talk(eng: Engine, session: str, *turns: tuple[str, str]) -> None:  # noqa: F811
    for n, (who, text) in enumerate(turns):
        await eng.ingest_messages(
            [
                {
                    "message_id": f"{session}-{n}",
                    "role": "user",
                    "sender": {"id": who, "name": who.title()},
                    "content": text,
                }
            ],
            namespace=NS,
            session_id=session,
            conversation_id=session,
        )
    await eng.flush_windows(NS, final=True)


async def test_the_name_leaves_every_file(eng: Engine, tmp_path: Path) -> None:  # noqa: F811
    # Ids the app gives to conversations and messages stay: they refuse a message sent again.
    await _talk(eng, "s1", ("zorblana", "I live in Quillport."), ("zorblana", "I like green tea."))
    await _talk(eng, "s2", ("bob", "Zorblana came to dinner."), ("bob", "I work at Acme."))
    await _talk(
        eng, "s3", ("bob", "Hello Zorblana!"), ("zorblana", "Hi there."), ("bob", "I like jazz.")
    )
    await eng.sleep()
    gone = await eng.erase_subject("zorblana", NS)
    for record_id in gone:
        assert (await eng.verify_forget(record_id, NS))["clean"] is True
    text = await stored(eng)
    assert "[removed person] came to dinner." in text and "Hello [removed person]!" in text
    assert "Acme" in text and "jazz" in text
    # the same messages sent again bring nothing back
    with pytest.raises(ValueError, match="erased message"):
        await _talk(eng, "s1", ("zorblana", "I live in Quillport."))
    await _talk(eng, "s2", ("bob", "Zorblana came to dinner."))
    assert "Quillport" not in await stored(eng)
    await eng.rebuild()
    assert "zorblana" not in (await stored(eng)).casefold()
    await eng.stop()
    for word in ("Zorblana", "zorblana", "Quillport"):
        assert on_disk(tmp_path, word) == [], word


async def test_no_fact_is_made_from_it_again(eng: Engine) -> None:  # noqa: F811
    await say(eng, "ana", "I like tea.")
    await say(eng, "bob", "Ana lives in Porto.", "I live in Faro.")
    await eng.erase_subject("ana", NS)
    await eng.sleep()
    await eng.rebuild()
    records = await eng.list_records(NS)
    made = [r.content for r in records if r.source.parents]
    assert not any("Porto" in content or "removed person" in content for content in made)
    assert any("Faro" in content for content in made)
    assert "Ana" not in await stored(eng)
    assert "[removed person] lives in Porto." in await seen(eng, "Porto", viewer="bob")


async def test_other_people_keep_their_facts_and_their_audience(eng: Engine) -> None:  # noqa: F811
    await together(eng, ("ana", "I live in Porto."), ("bob", "I live in Faro."))
    before = {r.record_id: r.content for r in await eng.list_records(NS) if "Faro" in r.content}
    await eng.erase_subject("ana", NS)
    after = {r.record_id: r for r in await eng.list_records(NS)}
    assert {i: r.content for i, r in after.items() if i in before} == before
    assert all("ana" not in r.axes.participants for r in after.values())
    assert "Faro" in await seen(eng, "Faro", viewer="bob")
    assert "Faro" not in await seen(eng, "Faro", viewer="cleo")


async def test_another_person_with_the_same_first_name_stays(eng: Engine) -> None:  # noqa: F811
    for who, name, text in (
        ("u1", "Ana Lopes", "I live in Porto."),
        ("u2", "Ana Reis", "I live in Faro."),
    ):
        await eng.ingest_messages(
            [{"role": "user", "sender": {"id": who, "name": name}, "content": text}],
            namespace=NS,
            session_id=who,
        )
    await say(eng, "bob", "Ana Lopes paid.", "Ana Reis called.")
    await eng.erase_subject("u1", NS)
    text = await stored(eng)
    assert "Porto" not in text and "Faro" in text
    assert "[removed person] paid." in text and "Ana Reis called." in text


async def test_a_name_that_is_also_a_word(eng: Engine) -> None:  # noqa: F811
    await say(eng, "will", "I like tea.")
    await say(eng, "bob", "Will came, and I will cook.")
    await eng.erase_subject("will", NS)
    assert "[removed person] came, and I will cook." in await stored(eng)


async def test_erasing_twice_is_safe(eng: Engine) -> None:  # noqa: F811
    await say(eng, "ana", "I live in Porto.")
    await say(eng, "bob", "Ana came to dinner.")
    assert await eng.erase_subject("ana", NS)
    first = await stored(eng)
    assert await eng.erase_subject("ana", NS) == []
    assert await stored(eng) == first
