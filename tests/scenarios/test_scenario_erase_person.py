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
from memspine.exceptions import ConflictError
from memspine.store.records import SourceInfo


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


async def _from(eng: Engine, who: str, name: str | None, *texts: str, **extra: object) -> None:  # noqa: F811
    sender = {"id": who, **({"name": name} if name else {})}
    for text in texts:
        await eng.ingest_messages(
            [{"role": "user", "sender": sender, "content": text, **extra}],
            namespace=NS,
            session_id=f"s-{who}",
            conversation_id=f"s-{who}",
        )
    await eng.flush_windows(NS, final=True)


@pytest.mark.parametrize("odd_id", ["12", "2026", "user", "private", "u1", "T"])
async def test_an_odd_id_harms_nothing_else(eng: Engine, odd_id: str) -> None:  # noqa: F811
    await _from(eng, odd_id, "Anneliese Quorn", "I live in Porto.")
    text = "The user has 12 private dogs since 2026, u1 said T."
    await _from(eng, "bob", "Bob", text)
    await eng.write("For my eyes.", NS, participants=["bob"], visibility="private")
    await eng.erase_subject(odd_id, NS)
    await eng.rebuild()
    records = {r.content: r for r in await eng.list_records(NS)}
    assert "Porto" not in str(list(records))
    assert records[text].source.role == "user" and records[text].source.message is not None
    assert "visibility:private" in records["For my eyes."].tags
    await _from(eng, "bob", "Bob", "I like tea.")


async def test_a_longer_name_of_somebody_else_stays(eng: Engine) -> None:  # noqa: F811
    await _from(eng, "ana", None, "I live in Porto.")
    await _from(eng, "ana maria", None, "I live in Faro.")
    await _from(eng, "bob", None, "Ana Maria called. Ana paid.")
    await eng.erase_subject("ana", NS)
    text = await stored(eng)
    assert "ana maria resides_in Faro" in text and "Porto" not in text
    assert "Ana Maria called. [removed person] paid." in text
    assert "Faro" in await seen(eng, "Faro", viewer="ana maria")


async def test_an_unclear_name_is_refused_and_changes_nothing(eng: Engine) -> None:  # noqa: F811
    await _from(eng, "u1", "Anneliese Quorn", "I live in Porto.")
    await _from(eng, "u2", "Ana Reis", "I live in Faro.")
    await _from(eng, "u3", "Ana Reis", "I live in Braga.")
    await _from(eng, "bob", "Bob", "Anneliese is my boss. Ana Reis paid.")
    before = await stored(eng)
    for unclear in ("Anneliese", "Quorn", "Ana", "Ana Reis"):
        with pytest.raises(ConflictError, match="nothing was erased"):
            await eng.erase_subject(unclear, NS)
    assert await stored(eng) == before
    assert await eng.erase_subject("Anneliese Quorn", NS)
    text = await stored(eng)
    assert "Porto" not in text and "[removed person] is my boss. Ana Reis paid." in text


@pytest.mark.parametrize("step", ["rewrite_event_payloads", "redact_event_payloads"])
async def test_a_crash_part_way_can_be_repeated_by_id(
    eng: Engine,  # noqa: F811
    step: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _from(eng, "u1", "Anneliese Quorn", "I live in Porto.")
    await _from(eng, "bob", "Bob", "Anneliese Quorn owes me money.")

    async def crash(*args: object, **kwargs: object) -> None:
        raise RuntimeError("crash")

    with monkeypatch.context() as patch, pytest.raises(RuntimeError):
        patch.setattr(eng._require_started(), step, crash)
        await eng.erase_subject("u1", NS)
    await eng.erase_subject("u1", NS)
    events = [e.payload for e in await eng._require_started().read_events()]
    for word in ("Anneliese", "Quorn", "Porto"):
        assert word not in str(events) and word not in await stored(eng)
    assert "[removed person] owes me money." in await stored(eng)


async def test_what_only_the_person_could_see_goes(eng: Engine) -> None:  # noqa: F811
    await _from(eng, "u1", "Anneliese Quorn", "Hello.")
    await eng.write("Salary 50.", NS, participants=["u1", "u2"], visibility="private")
    await eng.erase_subject("u1", NS)
    assert "Salary" not in await stored(eng)


@pytest.mark.parametrize(
    ("name", "said", "left"),
    [
        ("Can Demir", "I can swim. Then Can paid.", "I can swim. Then [removed person] paid."),
        ("An Tran", "An apple a day, says An.", "An apple a day, says [removed person]."),
        ("Ana Silva", "Ana M. Silva and @ana_silva.", "[removed person] and @[removed person]."),
        ("Ana Quorn", "Ms Quorn paid.", "Ms [removed person] paid."),
        ("Dr Ana Silva", "Dr Costa met Dr Silva.", "Dr Costa met Dr [removed person]."),
        ("Ana Silva PhD", "I have a PhD. Silva called.", "I have a PhD. [removed person] called."),
    ],
)
async def test_ways_to_write_a_name(eng: Engine, name: str, said: str, left: str) -> None:  # noqa: F811
    await _from(eng, "u1", name, "Hello.")
    await _from(eng, "bob", "Bob", said)
    await eng.erase_subject("u1", NS)
    assert left in await stored(eng)


async def test_the_name_leaves_metadata_too(eng: Engine, tmp_path: Path) -> None:  # noqa: F811
    await _from(eng, "u1", "Anneliese Quorn", "Hello.")
    meta = {"Anneliese Quorn": "boss", "cc": ["Anneliese Quorn", "Cleo"]}
    await _from(eng, "bob", "Bob", "See the list.", metadata=meta)
    await eng.erase_subject("u1", NS)
    (kept,) = [r for r in await eng.list_records(NS) if r.content == "See the list."]
    assert kept.source.message is not None
    assert kept.source.message["metadata"] == {"[removed person]": "boss", "cc": ["Cleo"]}
    await eng.stop()
    assert on_disk(tmp_path, "Anneliese") == [] and on_disk(tmp_path, "Quorn") == []


@pytest.mark.parametrize(
    ("odd_id", "text"),
    [
        ("red", "I like red wine. Red is nice."),
        ("mom", "Tom's mom lives in Faro."),
        ("12", "12"),
    ],
)
async def test_an_id_that_is_a_word_leaves_the_word(eng: Engine, odd_id: str, text: str) -> None:  # noqa: F811
    await _from(eng, odd_id, "Anneliese Quorn", "Hello.")
    await _from(eng, "bob", "Bob", text, metadata={"count": "12", "list": ["12", "3"]})
    await eng.erase_subject(odd_id, NS)
    (kept,) = [r for r in await eng.list_records(NS) if r.content == text]
    assert kept.source.message is not None
    assert kept.source.message["metadata"] == {"count": "12", "list": ["12", "3"]}


async def test_somebody_else_keeps_the_same_name(eng: Engine) -> None:  # noqa: F811
    await _from(eng, "ana", "Ana Silva", "I live in Porto.")
    await _from(eng, "u2", "Ana", "I live in Faro.")
    await eng.erase_subject("ana", NS)
    assert "Faro" in await stored(eng) and "Porto" not in await stored(eng)
    assert await eng.erase_subject("Ana", NS)
    assert "Faro" not in await stored(eng)


async def test_a_nickname_is_given_by_the_app(eng: Engine) -> None:  # noqa: F811
    await _from(eng, "u1", "Anneliese Quorn", "Hello.")
    await _from(eng, "bob", "Bob", "Annie and annie q came.")
    await eng.erase_subject("u1", NS, names=["Annie", "Annie Q"])
    assert "[removed person] and [removed person] came." in await stored(eng)


async def test_what_the_person_corrected_holds_again(eng: Engine) -> None:  # noqa: F811
    note = await eng.write("The meeting is on Monday.", NS)
    await eng.correct(
        note.record_id,
        "The meeting is on Friday.",
        namespace=NS,
        actor="anneliese",
        source=SourceInfo(role="user", principal="anneliese"),
    )
    await eng.erase_subject("anneliese", NS)
    text = await stored(eng)
    assert "Monday" in text and "Friday" not in text
    events = await eng._require_started().read_events()
    assert "anneliese" not in str([(e.actor, e.payload) for e in events])


async def _by_anneliese(eng: Engine, record_id: str, text: str) -> str:  # noqa: F811
    source = SourceInfo(role="user", principal="anneliese")
    done = await eng.correct(record_id, text, namespace=NS, actor="anneliese", source=source)
    return done.record_id


@pytest.mark.parametrize("later", ["corrected", "forgotten", "taken back"])
async def test_what_was_closed_later_stays_closed(eng: Engine, later: str) -> None:  # noqa: F811
    await _from(eng, "bob", "Bob", "My boat is red.")
    (boat,) = [r for r in await eng.list_records(NS) if r.content == "My boat is red."]
    if later == "taken back":
        await eng.share(boat.record_id, NS)
    blue = await _by_anneliese(eng, boat.record_id, "My boat is blue.")
    if later == "corrected":
        await eng.correct(blue, "My boat is green.", namespace=NS)
    elif later == "forgotten":
        await eng.forget(blue, NS)
    else:
        await eng.share(blue, NS, shared=False)
    await eng.erase_subject("anneliese", NS)
    await eng.rebuild()
    assert "red" not in await seen(eng, "boat", viewer="carl")
    if later != "taken back":
        assert "red" not in await seen(eng, "boat", viewer="bob")


async def test_the_audit_chain_still_verifies(tmp_path: Path) -> None:
    async with Engine(template="core", dotenv_path=None, audit={"actions": True}) as eng:  # noqa: F811
        note = await eng.write("A note.", NS)
        await eng.forget(note.record_id, namespace=NS, actor="anneliese")
        await eng.write("Anneliese is my boss.", NS)
        await eng.erase_subject("anneliese", NS)
        assert (await eng.verify_audit_chain()).ok
        assert "Anneliese" not in await stored(eng)


async def test_an_id_the_person_wrote_themselves_is_no_word(eng: Engine) -> None:  # noqa: F811
    await _from(eng, "anneliese", None, "hi, anneliese here")
    await _from(eng, "bob", None, "Anneliese owes me money.")
    await eng.erase_subject("anneliese", NS)
    assert "[removed person] owes me money." in await stored(eng)


async def test_a_nickname_must_be_clear(eng: Engine) -> None:  # noqa: F811
    await _from(eng, "u1", "Anneliese Quorn", "Hello.")
    await _from(eng, "u2", "Annie", "Hello too.")
    with pytest.raises(ConflictError, match="nothing was erased"):
        await eng.erase_subject("u1", NS, names=["Annie"])
    with pytest.raises(ValueError, match="list of names"):
        await eng.erase_subject("u1", NS, names="Lisi")
