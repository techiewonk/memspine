"""ADR-108: a change told in private leaves the facts of a wider group as they are.

"I live in Porto." in the group, then "I moved to Lisbon." in private: the group keeps Porto, with
no sign of a change. Ravi's own chats use Lisbon. Default template."""

from __future__ import annotations

import random
from datetime import UTC, datetime
from itertools import count

import pytest
from tests.scenarios.test_scenario_privacy import NS, eng  # noqa: F401  (``eng`` is a fixture)

from memspine import Engine
from memspine.api.handle import Memory
from memspine.store.records import MemoryRecord

_COUNT = count(1)
GROUP, ALONE = "owner_shared", "private"


async def tell(
    eng: Engine,  # noqa: F811
    text: str,
    seen: str,
    day: int,
    who: str = "ravi",
    ns: str = NS,
) -> MemoryRecord:
    [record] = await eng.ingest_messages(
        [
            {
                "message_id": f"p-{next(_COUNT)}",
                "role": "user",
                "sender": {"id": who},
                "content": text,
                "visibility": seen,
                "created_at": f"2026-03-{day:02}T09:00Z",
            }
        ],
        namespace=ns,
        session_id=f"chat-{seen}",
        conversation_id=f"chat-{seen}",
    )
    await eng.flush_windows(ns, final=True)
    return record


async def facts(eng: Engine, viewer: str, word: str, **when: datetime) -> set[str]:  # noqa: F811
    """What a search, a read and the list of current facts give ``viewer``, all the same."""
    ask = f"Where does Ravi live, work and what does Ravi like? {word}"
    hits = [r for r, _ in await eng.search(ask, namespace=NS, top_k=30, viewer=viewer)]
    if when:
        hits = list((await eng.assemble(ask, namespace=NS, viewer=viewer, **when)).records)
    else:
        listed = await eng.retrieve(NS, "semantic", viewer=viewer)  # type: ignore[call-arg]
        assert _said(listed, word) == _said(hits, word)
    return _said(hits, word)


def _said(records: list[MemoryRecord], word: str) -> set[str]:
    return {
        r.content.split(f" {word} ")[1]
        for r in records
        if f" {word} " in r.content
        and r.status.value == "activated"
        and "atomic_fact" in r.tags
        and "no longer" not in r.content
        and (r.fingerprint.envelope or {}).get("assessment", {}).get("modality") != "negated"
    }


async def group_record(eng: Engine, text: str) -> MemoryRecord:  # noqa: F811
    [found] = [r for r in await eng.list_records(NS) if r.content == text]
    return found


async def test_a_private_move_leaves_the_group_alone(eng: Engine) -> None:  # noqa: F811
    await tell(eng, "I live in Porto.", GROUP, 1)
    before = await group_record(eng, "ravi resides_in Porto")
    await tell(eng, "I moved to Lisbon.", ALONE, 5)
    assert await facts(eng, "bob", "resides_in") == {"Porto"}
    assert await facts(eng, "ravi", "resides_in") == {"Lisbon"}
    assert await group_record(eng, "ravi resides_in Porto") == before  # not even a new version
    me = Memory(eng, NS, principal="ravi", viewer="ravi")
    assert "resides_in Porto" not in str(await me.recall("Where does Ravi live?"))
    await eng.rebuild()
    assert await facts(eng, "bob", "resides_in") == {"Porto"}
    assert await facts(eng, "ravi", "resides_in") == {"Lisbon"}


async def test_the_move_after_that_and_the_group_is_told(eng: Engine) -> None:  # noqa: F811
    await tell(eng, "I live in Porto.", GROUP, 1)
    await tell(eng, "I moved to Lisbon.", ALONE, 5)
    await tell(eng, "I moved to Braga.", ALONE, 9)
    assert await facts(eng, "bob", "resides_in") == {"Porto"}
    assert await facts(eng, "ravi", "resides_in") == {"Braga"}
    await tell(eng, "I moved to Faro.", GROUP, 12)
    assert await facts(eng, "bob", "resides_in") == {"Faro"}
    assert await facts(eng, "ravi", "resides_in") == {"Faro"}


async def test_no_longer_told_in_private(eng: Engine) -> None:  # noqa: F811
    await tell(eng, "I like chess.", GROUP, 1)
    before = await group_record(eng, "ravi likes chess")
    await tell(eng, "I no longer like chess.", ALONE, 5)
    assert await facts(eng, "bob", "likes") == {"chess"}
    assert await facts(eng, "ravi", "likes") == set()
    assert await group_record(eng, "ravi likes chess") == before


async def test_the_job_that_was_quit_in_private(eng: Engine) -> None:  # noqa: F811
    await tell(eng, "I work at Acme.", GROUP, 1)
    await tell(eng, "I quit my job.", ALONE, 5)
    assert await facts(eng, "bob", "employed_by") == {"Acme"}
    assert await facts(eng, "ravi", "employed_by") == set()


async def test_corrected_in_private(eng: Engine) -> None:  # noqa: F811
    await tell(eng, "I live in Porto.", GROUP, 1)
    await tell(eng, "Actually, I live in Lisbon, not Porto.", ALONE, 1)
    assert await facts(eng, "bob", "resides_in") == {"Porto"}
    assert await facts(eng, "ravi", "resides_in") == {"Lisbon"}


async def test_the_group_message_arrives_after_the_private_one(eng: Engine) -> None:  # noqa: F811
    await tell(eng, "I moved to Lisbon.", ALONE, 5)
    await tell(eng, "I live in Porto.", GROUP, 1)
    assert await facts(eng, "bob", "resides_in") == {"Porto"}
    assert await facts(eng, "ravi", "resides_in") == {"Lisbon"}
    text = str(await eng.list_records(NS, viewer="bob"))  # type: ignore[call-arg]
    assert "Lisbon" not in text


async def test_a_private_fact_ends_when_the_group_is_told(eng: Engine) -> None:  # noqa: F811
    await tell(eng, "I live in Porto.", ALONE, 1)
    await tell(eng, "I moved to Lisbon.", GROUP, 5)
    assert await facts(eng, "bob", "resides_in") == {"Lisbon"}
    assert await facts(eng, "ravi", "resides_in") == {"Lisbon"}


async def test_both_copies_of_a_fact_end_for_the_person(eng: Engine) -> None:  # noqa: F811
    await tell(eng, "I live in Porto.", GROUP, 1)
    await tell(eng, "I live in Porto.", ALONE, 2)
    await tell(eng, "I moved to Lisbon.", ALONE, 5)
    assert await facts(eng, "bob", "resides_in") == {"Porto"}
    assert await facts(eng, "ravi", "resides_in") == {"Lisbon"}


async def test_shared_later_and_taken_back(eng: Engine) -> None:  # noqa: F811
    await tell(eng, "I live in Porto.", GROUP, 1)
    moved = await tell(eng, "I moved to Lisbon.", ALONE, 5)
    await eng.share(moved.record_id, NS)
    assert await facts(eng, "bob", "resides_in") == {"Lisbon"}
    await eng.share(moved.record_id, NS, shared=False)
    assert await facts(eng, "ravi", "resides_in") == {"Lisbon"}
    assert "Lisbon" not in str(await eng.list_records(NS, viewer="bob"))  # type: ignore[call-arg]
    assert await facts(eng, "bob", "resides_in") == {"Porto"}


@pytest.mark.parametrize("how", ["erase", "hide", "edit"])
async def test_without_the_private_message_porto_is_back(eng: Engine, how: str) -> None:  # noqa: F811
    await tell(eng, "I live in Porto.", GROUP, 1)
    before = await group_record(eng, "ravi resides_in Porto")
    moved = await tell(eng, "I moved to Lisbon.", ALONE, 5)
    if how == "edit":
        assert moved.source.message is not None
        await eng.edit_message(moved.source.message["message_id"], "I like tea.", namespace=NS)
        await eng.flush_windows(NS, final=True)
    else:
        await eng.forget(moved.record_id, NS, hard=how == "erase")
    assert await facts(eng, "ravi", "resides_in") == {"Porto"}
    assert await facts(eng, "bob", "resides_in") == {"Porto"}
    assert await group_record(eng, "ravi resides_in Porto") == before


async def test_a_question_about_the_time_before(eng: Engine) -> None:  # noqa: F811
    await tell(eng, "I live in Porto.", GROUP, 1)
    await tell(eng, "I moved to Lisbon.", ALONE, 5)
    early = datetime.fromisoformat("2026-03-03T12:00+00:00")
    assert "Porto" in await facts(eng, "ravi", "resides_in", as_of=early)


async def test_nobody_is_sure_and_the_group_sees_no_flag(eng: Engine) -> None:  # noqa: F811
    await tell(eng, "I live in Porto.", GROUP, 1)
    await tell(eng, "I live in Lisbon.", ALONE, 5)
    porto = await group_record(eng, "ravi resides_in Porto")
    lisbon = await group_record(eng, "ravi resides_in Lisbon")
    assert "disputed" not in porto.tags and "disputed" in lisbon.tags
    assert await facts(eng, "ravi", "resides_in") == {"Porto", "Lisbon"}


async def test_what_another_person_said_stays_theirs(eng: Engine) -> None:  # noqa: F811
    await tell(eng, "I live in Porto.", GROUP, 1)
    await tell(eng, "I live in Porto.", GROUP, 1, who="bob")
    await tell(eng, "I moved to Lisbon.", ALONE, 5)
    found = await eng.retrieve(NS, "semantic", viewer="ravi")  # type: ignore[call-arg]
    assert "bob resides_in Porto" in {r.content for r in found}


async def _batch(eng: Engine, session: str, *turns: tuple[str, str, str]) -> None:  # noqa: F811
    """Several messages of one conversation, read together: who, what, for whom."""
    await eng.ingest_messages(
        [
            {
                "message_id": f"b-{next(_COUNT)}",
                "role": "user",
                "sender": {"id": who},
                "content": text,
                "visibility": seen,
                "created_at": f"2026-04-{n + 1:02}T09:00Z",
            }
            for n, (who, text, seen) in enumerate(turns)
        ],
        namespace=NS,
        session_id=session,
        conversation_id=session,
    )
    await eng.flush_windows(NS, final=True)


async def test_group_and_private_in_one_batch(eng: Engine) -> None:  # noqa: F811
    await _batch(
        eng,
        "table",
        ("bob", "Good morning.", GROUP),
        ("ravi", "I live in Porto.", GROUP),
        ("ravi", "I moved to Lisbon.", ALONE),
    )
    assert await facts(eng, "bob", "resides_in") == {"Porto"}
    assert await facts(eng, "ravi", "resides_in") == {"Lisbon"}


async def test_a_late_group_message_in_the_same_batch(eng: Engine) -> None:  # noqa: F811
    await tell(eng, "I like chess.", GROUP, 1)
    await _batch(
        eng,
        "table",
        ("ravi", "I moved to Lisbon.", ALONE),
        ("ravi", "I no longer like chess.", ALONE),
        ("ravi", "I like chess.", GROUP),
    )
    assert await facts(eng, "bob", "likes") == {"chess"}
    assert await facts(eng, "ravi", "likes") == {"chess"}  # said again after the ending


async def test_two_groups_with_different_people(eng: Engine) -> None:  # noqa: F811
    both = "participants"
    await _batch(eng, "one", ("ana", "Hello.", both), ("ravi", "I live in Porto.", both))
    await _batch(eng, "two", ("carl", "Hello.", both), ("ravi", "I moved to Lisbon.", both))
    porto = await group_record(eng, "ravi resides_in Porto")
    assert "ana" in map(str.casefold, porto.axes.participants), porto.axes.participants
    assert await facts(eng, "ana", "resides_in") == {"Porto"}
    assert await facts(eng, "carl", "resides_in") == {"Lisbon"}
    assert await facts(eng, "ravi", "resides_in") == {"Lisbon"}


HOME, JOB = "resides_in", "employed_by"


@pytest.mark.parametrize("together", [False, True])
@pytest.mark.parametrize(
    ("said", "word", "group", "ravi"),
    [
        (["g I live in Porto.", "a I moved to Faro.", "g I moved to Faro."], HOME, "Faro", "Faro"),
        (
            ["g I live in Porto.", "a I moved to Lisbon.", "g I moved to Porto."],
            HOME,
            "Porto",
            "Porto",
        ),
        (["g I live in Porto.", "a I live in Lisbon.", "g I moved to Faro."], HOME, "Faro", "Faro"),
        (["g I work at Acme.", "a I now work at Fabrikam.", "g I quit my job."], JOB, "", ""),
        (
            ["g I live in Porto.", "a I moved to Lisbon.", "a I moved to Porto."],
            HOME,
            "Porto",
            "Porto",
        ),
    ],
)
async def test_the_private_message_first_then_the_group(
    eng: Engine,  # noqa: F811
    said: list[str],
    word: str,
    group: str,
    ravi: str,
    together: bool,
) -> None:
    turns = [("ravi", text[2:], GROUP if text[0] == "g" else ALONE) for text in said]
    if together:
        await _batch(eng, "table", *turns)
    else:
        for day, (_, text, seen) in enumerate(turns, 1):
            await tell(eng, text, seen, day)
    for _ in range(2):
        assert await facts(eng, "bob", word) == set(group.split())
        assert await facts(eng, "ravi", word) == set(ravi.split())
        assert not any("disputed" in r.tags for r in await eng.list_records(NS, viewer="bob"))  # type: ignore[call-arg]
        await eng.rebuild()


async def test_a_late_group_message_about_the_time_between(eng: Engine) -> None:  # noqa: F811
    await tell(eng, "I live in Porto.", GROUP, 1)
    await tell(eng, "I moved to Lisbon.", ALONE, 20)
    await tell(eng, "I moved to Braga.", GROUP, 10)
    assert await facts(eng, "bob", HOME) == {"Braga"}
    assert await facts(eng, "ravi", HOME) == {"Lisbon"}


async def test_the_old_home_said_again_to_the_group(eng: Engine) -> None:  # noqa: F811
    await tell(eng, "I live in Porto.", GROUP, 1)
    await tell(eng, "I moved to Lisbon.", ALONE, 5)
    await tell(eng, "I live in Porto.", GROUP, 9)
    assert await facts(eng, "bob", HOME) == {"Porto"}
    assert await facts(eng, "ravi", HOME) == {"Porto", "Lisbon"}  # nobody knows which


async def test_no_reader_sees_a_note(eng: Engine) -> None:  # noqa: F811
    await tell(eng, "I live in Porto.", GROUP, 1)
    await tell(eng, "I moved to Lisbon.", ALONE, 5)
    ask = "Where does Ravi live?"
    seen = [
        await eng.list_records(NS, viewer="ravi"),  # type: ignore[call-arg]
        await eng.retrieve(NS, "semantic", viewer="ravi"),  # type: ignore[call-arg]
        await eng.search(ask, namespace=NS, viewer="ravi"),
        (await eng.assemble(ask, namespace=NS, viewer="ravi")).records,
    ]
    assert "Lisbon" in str(seen[0]) and "for_readers" not in str(seen)


async def test_what_was_known_before_the_private_message(eng: Engine) -> None:  # noqa: F811
    await tell(eng, "I live in Porto.", GROUP, 1)
    known = datetime.now(UTC)
    await tell(eng, "I moved to Lisbon.", ALONE, 5)
    ask = "Where does Ravi live? resides_in"
    hits = await eng.search(ask, namespace=NS, viewer="ravi", recorded_before=known)
    assert _said([r for r, _ in hits], HOME) == {"Porto"}


SAY = [
    "I live in Porto.",
    "I moved to Lisbon.",
    "I moved to Braga.",
    "I moved to Porto.",
    "I no longer live in Porto.",
    "Actually, I live in Faro, not Porto.",
    "I moved from Porto to Lisbon.",
    "I live in Lisbon.",
    "I work at Acme.",
    "I now work at Fabrikam.",
    "I quit my job.",
]


@pytest.mark.parametrize("seed", range(6))
async def test_the_group_gets_what_it_gets_without_the_private_messages(
    eng: Engine,  # noqa: F811
    seed: int,
) -> None:
    """Whatever is told in private, in any order: the group's facts are the same, to the letter."""
    pick = random.Random(seed)
    for case in range(4):
        said = [(pick.choice(SAY), pick.choice([GROUP, ALONE])) for _ in range(4)]
        order = pick.sample(range(4), 4)
        got = []
        for ns, only in ((f"x/{case}", None), (f"y/{case}", GROUP)):
            for n in order:
                if only is None or said[n][1] == only:
                    await tell(eng, *said[n], n + 1, ns=ns)
            listed = await eng.list_records(ns, "semantic", viewer="bob")  # type: ignore[call-arg]
            got.append(sorted(map(_told, listed)))
        assert got[0] == got[1], [(*said[n], n + 1) for n in order]


def _told(record: MemoryRecord) -> str:
    tags = sorted(t for t in record.tags if t in ("disputed", "atomic_fact") or "readers" in t)
    extras = ((record.fingerprint.envelope or {}).get("extras") or {}).get("claim_change")
    return str((record.content, record.status, record.valid_from, record.valid_to, tags, extras))
