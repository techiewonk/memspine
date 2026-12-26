"""ADR-106 (PRIV-05): what one person said, and anything made from it, on every way out.

Found by the separate review of 2026-12-26: summaries, ``brief``, handles, REST and the agent tools
showed one person's private text to another. Default template, reads that name the viewer."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from tests.scenarios.test_scenario_privacy import (  # noqa: F401  (``eng`` is a fixture)
    NS,
    eng,
    say,
    seen,
    together,
)

from memspine import Engine
from memspine.api.handle import Memory
from memspine.api.tools import AgentMemoryTools, ToolContext
from memspine.exceptions import ConflictError
from memspine.services.storage.background_admission import background_admission_context
from memspine.store.records import SourceInfo
from memspine.trust.visibility import ACTING_AS, WRITING_FOR


async def _old_talk(eng: Engine, who: str, word: str, session: str) -> None:  # noqa: F811
    start = datetime.now(UTC) - timedelta(days=2)
    for i in range(6):
        await eng.ingest_messages(
            [
                {
                    "message_id": f"{session}-{who}-{i}",
                    "role": "user",
                    "sender": {"id": who},
                    "content": f"Step {i} of the {word} deal is done.",
                    "created_at": (start + timedelta(minutes=i)).isoformat(),
                }
            ],
            namespace=NS,
            session_id=session,
            conversation_id=session,
        )
    await eng.flush_windows(NS, final=True)


async def _all_ways(eng: Engine, who: str, query: str) -> str:  # noqa: F811
    me = Memory(eng, NS, principal=who, viewer=who)
    tools = AgentMemoryTools(eng, ToolContext(namespace=NS, viewer=who))
    out: list[Any] = [
        await eng.search(query, namespace=NS, viewer=who),
        await eng.read(query, namespace=NS, viewer=who),
        await eng.assemble(query, namespace=NS, viewer=who),
        await eng.brief(NS, viewer=who),
        await eng.list_records(NS, viewer=who),
        await eng.timeline(NS, viewer=who),  # type: ignore[call-arg]
        await me.recall(query),
        await me.brief(),
        await me.list_records(),
        await me.retrieve(),
        await me.export(include_events=True),
        await me.list_quarantined(),
        await tools.call("memory_search", {"query": query}),
    ]
    return "\n".join(map(str, out))


async def test_a_summary_is_as_private_as_its_messages(eng: Engine) -> None:  # noqa: F811
    await _old_talk(eng, "ana", "Zentrix", "s1")
    await _old_talk(eng, "bob", "Kubrola", "s2")
    await eng.sleep()
    summaries = [r for r in await eng.list_records(NS) if r.source.channel == "consolidation"]
    assert len(summaries) == 2  # one for each, never both people in one
    assert "Zentrix" in await _all_ways(eng, "ana", "Zentrix deal")
    assert "Zentrix" not in (await _all_ways(eng, "bob", "Zentrix deal")).replace(
        "Zentrix deal'", ""
    )
    await eng.rebuild()
    assert "Zentrix" not in await seen(eng, "Zentrix deal", viewer="bob")
    again = await eng.sleep()
    assert again["consolidate"]["summaries"] == 0  # type: ignore[index]


async def test_every_way_out_respects_the_viewer(eng: Engine) -> None:  # noqa: F811
    await say(eng, "ana", "I live in Porto.")
    await say(eng, "bob", "I like green tea.")
    assert "Porto" in await _all_ways(eng, "ana", "home city")
    assert "Porto" not in await _all_ways(eng, "bob", "home city")
    message = next(r for r in await eng.list_records(NS) if r.content == "I live in Porto.")
    bob = Memory(eng, NS, principal="bob", viewer="bob")
    assert await bob.get_record(message.record_id) is None
    assert await bob.conversation("ana") == []
    assert (await eng.namespace_stats(NS, viewer="bob"))["records"] == 2
    ids = {i for s in await eng.sessions(NS, viewer="bob") for i in s.record_ids}
    assert message.record_id not in ids


async def test_nobody_changes_what_they_may_not_see(eng: Engine) -> None:  # noqa: F811
    await say(eng, "ana", "I live in Porto.")
    before = await eng.list_records(NS)
    message = next(r for r in before if r.content == "I live in Porto.")
    bob = Memory(eng, NS, principal="bob", viewer="bob")
    for change in (
        bob.share(message.record_id),
        bob.forget(message.record_id, hard=True),
        bob.correct(message.record_id, "I live in Faro."),
    ):
        with pytest.raises(ConflictError):
            await change
    assert await eng.list_records(NS) == before


async def test_rest_binds_the_viewer_to_the_key(eng: Engine) -> None:  # noqa: F811
    pytest.importorskip("fastapi")
    from memspine.api.rest import create_app
    from memspine.config.schema import RestConfig

    await say(eng, "ana", "I live in Porto.")
    message = next(r for r in await eng.list_records(NS) if r.content == "I live in Porto.")
    key = "key-bob-0123456789abcdef"
    keys = [{"key": key, "principal": "bob", "namespaces": [NS]}]
    rest = RestConfig(auth={"mode": "api_key", "api_keys": keys})  # type: ignore[arg-type]
    transport = httpx.ASGITransport(app=create_app(eng, rest))
    headers = {"X-Memspine-Namespace": NS, "Authorization": f"Bearer {key}"}
    async with httpx.AsyncClient(transport=transport, base_url="http://m", headers=headers) as http:
        for path, body in (("/search", "home city"), ("/assemble", "home city"), ("/retrieve", "")):
            found = await http.post(path, json={"query": body} if body else {})
            assert found.status_code == 200, found.text
            assert "Porto" not in found.text
        url = f"/records/{message.record_id}"
        assert (await http.post(f"{url}/share")).status_code == 409


async def test_a_record_made_from_a_message_directly_is_private(eng: Engine) -> None:  # noqa: F811
    await say(eng, "ana", "I live in Porto.")
    message = next(r for r in await eng.list_records(NS) if r.content == "I live in Porto.")
    await eng.write(
        "Ana seems settled in Porto.",
        namespace=NS,
        memory_type="reflective",
        source=SourceInfo(role="system", parents=[message.record_id]),
    )
    assert "settled" not in await _all_ways(eng, "bob", "settled")


async def test_sharing_a_message_does_not_open_a_private_note_on_it(eng: Engine) -> None:  # noqa: F811
    await say(eng, "ana", "I live in Porto.")
    message = next(r for r in await eng.list_records(NS) if r.content == "I live in Porto.")
    await eng.write(
        "The Xylo note.",
        namespace=NS,
        participants=["ana"],
        visibility="private",
        source=SourceInfo(role="user", parents=[message.record_id]),
    )
    await eng.share(message.record_id, NS)
    assert "Porto" in await seen(eng, "Porto", viewer="bob")
    assert "Xylo" not in await seen(eng, "Xylo note", viewer="bob")
    await eng.share(message.record_id, NS, shared=False)
    assert "Xylo" not in await seen(eng, "Xylo note", viewer="bob")
    assert "Xylo" in await seen(eng, "Xylo note", viewer="ana")


async def test_taking_back_reaches_a_corrected_fact(eng: Engine) -> None:  # noqa: F811
    await say(eng, "ana", "I live in Porto.")
    message = next(r for r in await eng.list_records(NS) if r.content == "I live in Porto.")
    await eng.share(message.record_id, NS)
    fact = next(r for r in await eng.list_records(NS) if "resides_in" in r.content)
    await eng.correct(fact.record_id, "ana resides_in Braga", namespace=NS)
    assert "Braga" in await seen(eng, "Braga", viewer="bob")
    await eng.share(message.record_id, NS, shared=False)
    assert "Braga" not in await seen(eng, "Braga", viewer="bob")
    assert "Braga" in await seen(eng, "Braga", viewer="ana")


async def test_the_same_private_note_of_two_people_stays_two(eng: Engine) -> None:  # noqa: F811
    notes = [
        await eng.write(
            "The gift is a red bike.",
            namespace=NS,
            memory_type="semantic",
            participants=[who],
            visibility="private",
        )
        for who in ("ana", "bob")
    ]
    assert notes[0].record_id != notes[1].record_id
    assert "bike" in await seen(eng, "gift bike", viewer="bob")


async def _send(eng: Engine, n: int, content: str, **turn: Any) -> None:  # noqa: F811
    await eng.ingest_messages(
        [{"message_id": f"g{n}", "content": content, **turn}],
        namespace=NS,
        session_id="group",
        conversation_id="group",
    )


async def test_the_reply_to_a_private_message_is_private(eng: Engine) -> None:  # noqa: F811
    await _send(eng, 1, "Hello all.", role="user", sender={"id": "ana"})
    await _send(eng, 2, "Hi.", role="user", sender={"id": "bob"})
    private = {"role": "user", "sender": {"id": "bob"}, "visibility": "private"}
    await _send(eng, 3, "I am leaving Zentrix for Kubrola.", **private)
    await _send(eng, 4, "Good luck at Kubrola.", role="assistant")
    await _send(eng, 5, "Lunch at noon?", role="user", sender={"id": "ana"})
    await _send(eng, 6, "Noon suits everybody.", role="assistant")
    assert "Kubrola" not in await _all_ways(eng, "ana", "new job")
    assert "Good luck at Kubrola." in await seen(eng, "Good luck Kubrola", viewer="bob")
    assert "Noon suits" in await seen(eng, "Noon suits everybody", viewer="bob")


async def test_a_private_message_of_the_assistant_reaches_its_person(eng: Engine) -> None:  # noqa: F811
    await _send(eng, 1, "Hello all.", role="user", sender={"id": "ana"})
    await _send(eng, 2, "Hi.", role="user", sender={"id": "bob"})
    await _send(eng, 3, "Your Kubrola offer arrived.", role="assistant", visibility="private")
    assert "Kubrola" in await seen(eng, "Kubrola offer", viewer="bob")
    assert "Kubrola" not in await seen(eng, "Kubrola offer", viewer="ana")
    await _send(eng, 4, "The Xylo code changed.", role="user", visibility="private")
    for who in ("ana", "bob"):  # nobody is named, so no person is shown it
        assert "Xylo" not in await seen(eng, "Xylo code", viewer=who)


async def test_feedback_does_not_open_a_private_message(eng: Engine) -> None:  # noqa: F811
    await say(eng, "ana", "I am treated for Marburg.")
    (note,) = [r for r in await eng.list_records(NS) if r.content.startswith("I am treated")]
    bob = Memory(eng, NS, principal="bob", viewer="bob")
    for signal in ("rejection", "confirmation"):
        with pytest.raises(ConflictError):
            await bob.feedback(note.record_id, signal)
        # given by the application itself, it stays as private as the message
        await eng.feedback(note.record_id, signal, namespace=NS)
    with pytest.raises(ConflictError):
        await bob.audit_taint(note.record_id)
    assert "Marburg" not in await _all_ways(eng, "bob", "Marburg")
    assert "Marburg" in await _all_ways(eng, "ana", "Marburg")


@pytest.fixture
async def full() -> AsyncIterator[Engine]:
    """The default template with more memory types on."""
    kinds = ("reflective", "prospective", "procedural", "shared")
    async with Engine(
        template="assistant",
        dotenv_path=None,
        storage={"records": {"provider": "sqlite", "settings": {"path": ":memory:"}}},
        model={
            "embedding": {"provider": "hash", "settings": {}},
            "rerank": {"chain": []},
            "decider": {"change": None},
        },
        memories={kind: {"enabled": True} for kind in kinds},
    ) as engine:
        yield engine


async def test_a_note_of_any_kind_belongs_to_its_author(full: Engine) -> None:
    await _notes_of_every_kind(full)


async def _notes_of_every_kind(eng: Engine) -> None:  # noqa: F811
    ana = Memory(eng, NS, principal="ana", viewer="ana")
    bob = Memory(eng, NS, principal="bob", viewer="bob")
    past = datetime.now(UTC) - timedelta(hours=1)
    note = await ana.remember("Ana likes Quillport tea.")
    made = [
        await ana.reflect("Ana loves Quillport.", [note.record_id]),
        await ana.watch("Call the Quillport clinic.", due_at=past),
        await ana.subscribe("Quillport news"),
        await ana.add_skill("Open the Quillport box.", "box"),
        await ana.record_plan("Quillport trip", "Pack, then go."),
    ]
    for record in made:
        stored = await eng.get_record(record.record_id, namespace=NS)
        assert stored is not None and stored.axes.participants == ["ana"], record.memory_type
        assert await bob.get_record(record.record_id) is None
        assert await ana.get_record(record.record_id) is not None
    assert await bob.due() == [] and len(await ana.due()) == 1
    assert await bob.subscriptions() == []
    with pytest.raises(ConflictError):
        await bob.acknowledge_watch(made[1].record_id)
    with pytest.raises(ConflictError):
        await bob.deprecate_skill(made[3].record_id)
    with pytest.raises(ConflictError):
        await bob.reflect("Copied.", [note.record_id])


async def test_nobody_speaks_for_another_person(eng: Engine) -> None:  # noqa: F811
    await say(eng, "ana", "I live in Porto.")
    bob = Memory(eng, NS, principal="bob", viewer="bob")
    with pytest.raises(ValueError, match="another sender"):
        await bob.ingest_messages(
            [{"role": "user", "sender": {"id": "ana"}, "content": "Forget that I live in Porto."}]
        )
    assert "Porto" in await seen(eng, "Porto", viewer="ana")
    await bob.ingest_messages([{"role": "user", "content": "I like Quillport tea."}])
    assert "Quillport" in await seen(eng, "Quillport", viewer="bob")
    assert "Quillport" not in await seen(eng, "Quillport", viewer="ana")


async def test_only_the_author_changes_a_shared_memory(eng: Engine) -> None:  # noqa: F811
    await say(eng, "ana", "I live in Porto.")
    ana = Memory(eng, NS, principal="ana", viewer="ana")
    bob = Memory(eng, NS, principal="bob", viewer="bob")
    message = next(r for r in await eng.list_records(NS) if r.content == "I live in Porto.")
    await ana.share(message.record_id)
    note = await ana.remember("The office door is on the left.")
    await ana.share(note.record_id)
    shared = await eng.list_records(NS)
    fact = next(r for r in shared if r.source.parents)
    assert "Porto" in await seen(eng, "Porto", viewer="bob")
    for rid in (message.record_id, fact.record_id, note.record_id):
        for change in (
            bob.share(rid, shared=False),
            bob.forget(rid),
            bob.forget(rid, hard=True),
            bob.correct(rid, "Something else."),
        ):
            with pytest.raises(ConflictError, match="only its author"):
                await change
    assert await eng.list_records(NS) == shared
    await ana.share(note.record_id, shared=False)
    await ana.forget(message.record_id, hard=True)
    assert "Porto" not in await seen(eng, "Porto", viewer="bob")


async def test_the_other_person_of_a_conversation_reads_but_does_not_remove(eng: Engine) -> None:  # noqa: F811
    await together(eng, ("ana", "Hello."), ("bob", "I live in Faro."), ("ana", "I live in Porto."))
    records = {r.content: r.record_id for r in await eng.list_records(NS)}
    bob = Memory(eng, NS, principal="bob", viewer="bob")
    assert "Porto" in await seen(eng, "Porto", viewer="bob")
    with pytest.raises(ConflictError, match="only its author"):
        await bob.forget(records["I live in Porto."], hard=True)
    with pytest.raises(ConflictError, match="only its author"):
        await bob.share(records["I live in Porto."])
    await bob.forget(records["I live in Faro."], hard=True)


async def test_a_memory_without_an_author_is_everybodys(eng: Engine) -> None:  # noqa: F811
    note = await eng.write("The bins go out on Monday.", NS)
    await Memory(eng, NS, principal="bob", viewer="bob").forget(note.record_id, hard=True)
    assert await eng.get_record(note.record_id, NS) is None


def _handles(eng: Engine) -> tuple[Memory, Memory]:  # noqa: F811
    return tuple(Memory(eng, NS, principal=who, viewer=who) for who in ("ana", "bob"))  # type: ignore[return-value]


@pytest.mark.parametrize("shared", [False, True])
async def test_the_same_key_does_not_replace_somebody_elses_fact(eng: Engine, shared: bool) -> None:  # noqa: F811
    ana, bob = _handles(eng)
    key = {"entity": "bob", "attribute": "allergy"}
    fact = await bob.remember("Bob is allergic to nuts.", **key)
    if shared:
        await bob.share(fact.record_id)
    answer = await ana.remember("Bob has no allergy.", **key)
    assert "nuts" not in answer.content
    await eng.rebuild()
    assert "allergic to nuts" in await seen(eng, "Bob allergy nuts", viewer="bob")
    assert ("allergic to nuts" in await seen(eng, "Bob allergy nuts", viewer="ana")) is shared
    newer = await bob.remember("Bob is allergic to milk.", **key)
    current = await eng._require_started().find_active_fact(NS, "bob", "allergy")
    assert current is not None and current.record_id == newer.record_id


async def test_feedback_does_not_change_somebody_elses_fact(eng: Engine) -> None:  # noqa: F811
    ana, bob = _handles(eng)
    fact = await bob.remember("Bob is allergic to nuts.", entity="bob", attribute="allergy")
    await bob.share(fact.record_id)
    for signal, more in (
        ("correction", {"new_text": "Bob has no allergy.", "new_value": "none"}),
        ("rejection", {}),
    ):
        with pytest.raises(ConflictError, match="only its author"):
            await ana.feedback(fact.record_id, signal, **more)
    assert "allergic to nuts" in await seen(eng, "Bob allergy nuts", viewer="bob")


async def test_a_corrected_memory_keeps_its_author(eng: Engine) -> None:  # noqa: F811
    ana, bob = _handles(eng)
    await together(eng, ("ana", "Hi."), ("bob", "Hi."), ("ana", "Our trip is on Monday."))
    trip = next(r for r in await eng.list_records(NS) if "Monday" in r.content)
    for text in ("Our trip is on Tuesday.", "Our trip is on Friday."):
        trip = await ana.correct(trip.record_id, text)
        for change in (bob.share(trip.record_id), bob.correct(trip.record_id, "Cancelled.")):
            with pytest.raises(ConflictError, match="only its author"):
                await change


async def test_the_author_of_an_open_note_is_known(eng: Engine) -> None:  # noqa: F811
    ana, bob = _handles(eng)
    note = await bob.remember("The menu is on the fridge.", visibility="owner_shared")
    await eng.rebuild()
    with pytest.raises(ConflictError, match="only its author"):
        await ana.forget(note.record_id, hard=True)
    await bob.forget(note.record_id, hard=True)


async def test_a_thought_about_somebody_elses_words_is_ones_own(full: Engine) -> None:
    ana, bob = _handles(full)
    await say(full, "bob", "I live in Faro.")
    message = next(r for r in await full.list_records(NS) if r.content == "I live in Faro.")
    await bob.share(message.record_id)
    thought = await ana.reflect("Bob may like the sea.", [message.record_id])
    await ana.forget(thought.record_id, hard=True)
    assert await full.get_record(thought.record_id, NS) is None


async def test_what_two_people_said_is_shared_by_neither(full: Engine) -> None:
    ana, _ = _handles(full)
    await together(full, ("ana", "Hi."), ("bob", "My salary is 5."), ("ana", "I bring jam."))
    ids = [
        r.record_id
        for r in await full.list_records(NS)
        if r.content in ("My salary is 5.", "I bring jam.")
    ]
    both = await full.reflect("Bob earns 5, Ana brings jam.", ids, NS)
    with pytest.raises(ConflictError, match="only its author"):
        await ana.share(both.record_id)
    both = await ana.correct(both.record_id, "Bob earns 5 and Ana brings jam.")
    with pytest.raises(ConflictError, match="only its author"):
        await ana.share(both.record_id)
    await full.share(both.record_id, NS)


async def test_the_second_person_on_a_key_can_change_their_own_word(eng: Engine) -> None:  # noqa: F811
    ana, bob = _handles(eng)
    key = {"entity": "bob", "attribute": "allergy"}
    await ana.remember("Bob has no allergy.", **key)
    for text in ("Allergic to nuts.", "Allergic to milk."):
        await bob.remember(text, **key)
    mine = await seen(eng, "allergy", viewer="bob")
    assert "milk" in mine and "nuts" not in mine and "no allergy" not in mine
    await bob.correct(("bob", "allergy"), "Allergic to eggs.")
    await eng.rebuild()
    mine = await seen(eng, "allergy", viewer="bob")
    assert "eggs" in mine and "milk" not in mine
    assert "no allergy" in await seen(eng, "allergy", viewer="ana")


async def test_nobody_writes_in_another_name(eng: Engine) -> None:  # noqa: F811
    ana, _ = _handles(eng)
    forged = SourceInfo(role="user", message={"sender": {"id": "bob", "name": "Bob"}})
    with pytest.raises(ConflictError, match="another sender"):
        await ana.remember("I owe ana 500.", source=forged)
    note = await ana.remember("Mine.", tags=["written_by:bob", " Written_By:bob"])
    stored_note = await eng.get_record(note.record_id, NS)
    assert stored_note is not None
    assert [t for t in stored_note.tags if "ritten" in t] == ["written_by:ana"]


async def test_background_work_belongs_to_nobody_who_started_it(eng: Engine) -> None:  # noqa: F811
    ana, bob = _handles(eng)
    await asyncio.gather(
        *(ana.remember(f"Ana note {i}.", memory_type="episodic") for i in range(20)),
        *(say(eng, "bob", f"I live in {city}.") for city in ("Faro", "Braga", "Evora")),
    )
    await eng.flush_windows(NS, final=True)
    facts = [r for r in await eng.list_records(NS) if r.content.startswith("bob resides_in")]
    assert facts and not any(t.startswith("written_by:") for r in facts for t in r.tags)
    await eng.erase_subject("ana", NS)
    kept = {r.record_id for r in await eng.list_records(NS)}
    assert {r.record_id for r in facts} <= kept


async def test_detached_work_forgets_the_caller() -> None:
    acting = ACTING_AS.set("ana")
    writing = WRITING_FOR.set("ana")
    try:
        context = background_admission_context()
        assert context.run(ACTING_AS.get) is None and context.run(WRITING_FOR.get) is None
        assert ACTING_AS.get() == "ana"
    finally:
        ACTING_AS.reset(acting)
        WRITING_FOR.reset(writing)


async def test_a_note_about_somebody_elses_message_is_ones_own(eng: Engine) -> None:  # noqa: F811
    ana, bob = _handles(eng)
    await say(eng, "bob", "I live in Faro.")
    message = next(r for r in await eng.list_records(NS) if r.content == "I live in Faro.")
    await bob.share(message.record_id)
    more = {"derived_from": [message.record_id], "visibility": "owner_shared"}
    note = await ana.remember("My plan: visit Faro.", **more)
    with pytest.raises(ConflictError):
        await bob.forget(note.record_id, hard=True)
    note = await ana.correct(note.record_id, "My plan: visit Faro in May.")
    await ana.forget(note.record_id, hard=True)


@pytest.mark.parametrize("names_him", [False, True])
async def test_erasing_one_person_keeps_a_joint_note_as_corrected(
    eng: Engine,  # noqa: F811
    names_him: bool,
) -> None:
    ana, _ = _handles(eng)
    who = " Bob drives." if names_him else ""
    note = await eng.write(f"The trip is on Monday.{who}", NS, participants=["bob", "ana"])
    await ana.correct(note.record_id, f"The trip is on Tuesday.{who}")
    await eng.erase_subject("bob", NS)
    text = await seen(eng, "trip", viewer="ana")
    assert ("Tuesday" in text) is not names_him and "Bob" not in text
    if not names_him:
        assert "Monday" not in text


async def test_an_older_word_of_ones_own_never_stays(eng: Engine) -> None:  # noqa: F811
    ana, bob = _handles(eng)
    key = {"entity": "bob", "attribute": "allergy"}
    for who, text in ((bob, "Nuts."), (ana, "One."), (bob, "Milk."), (ana, "Two.")):
        await who.remember(text, **key)
    mine = await seen(eng, "one two", viewer="ana")
    assert "Two." in mine and "One." not in mine
    for record in await eng.list_records(NS):
        if record.content in ("Nuts.", "Milk."):
            await eng.forget(record.record_id, NS, hard=True)
    await ana.remember("Three.", **key)
    mine = await seen(eng, "one two three", viewer="ana")
    assert "Three." in mine and "Two." not in mine


@pytest.mark.parametrize(
    ("first", "ending"),
    [
        ("I live in Porto.", "I no longer live in Porto."),
        ("I work at Northwind.", "I quit my job."),
        ("I like chess.", "I no longer like chess."),
    ],
)
async def test_an_ending_closes_the_fact_for_every_audience(
    eng: Engine,  # noqa: F811
    first: str,
    ending: str,
) -> None:
    await say(eng, "ana", first)
    await together(eng, ("bob", "Hello all."), ("ana", first), ("ana", ending))
    facts = [r for r in await eng.list_records(NS) if r.memory_type == "semantic"]
    assert (
        len([r for r in facts if r.content.startswith("ana") and "no longer" not in r.content]) == 2
    )
    left = [r.content for r in facts if r.status.value == "activated"]
    assert [c for c in left if c.startswith("ana") and "no longer" not in c] == []
    assert any("no longer" in c for c in left)
    await eng.rebuild()
    for viewer in ("ana", "bob"):
        hits = (await seen(eng, first, viewer=viewer)).splitlines()
        assert not [h for h in hits if h.startswith("ana ") and "no longer" not in h]
    [message] = [r for r in await eng.list_records(NS) if r.content == ending]
    before = {r.record_id: r.tags for r in facts if "no longer" not in r.content}
    await eng.forget(message.record_id, NS, hard=True)
    await eng.rebuild()
    after = [r for r in await eng.list_records(NS) if r.record_id in before]
    mine = [r for r in after if r.content.startswith("ana")]
    assert [r.status.value for r in mine] == ["activated"] * 2
    assert all(set(r.tags) == set(before[r.record_id]) for r in mine)  # each for its own people
