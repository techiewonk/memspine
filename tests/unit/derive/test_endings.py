"""RM-169: which sentences end a fact. A wrong ending hides a true fact, so doubt ends nothing."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from memspine.derive.information.extract.endings import endings, job_endings, plain_attitudes
from memspine.derive.information.extract.non_generative_facts import mine_grounded_facts
from memspine.schemas.durable.common import OwnerScope
from memspine.store.records import MemoryRecord, SourceInfo

SCOPE = OwnerScope(tenant="tenant", owner="a")
JOB = "employed_by ?"


def _msg(text: str) -> MemoryRecord:
    return MemoryRecord(
        record_id="r",
        namespace="a",
        memory_type="episodic",
        content=text,
        source_at=datetime(2026, 4, 1, 10, tzinfo=UTC),
        source=SourceInfo(role="user", message={"message_id": "m", "sender": {"id": "Asha"}}),
    )


def _read(text: str) -> list[str]:
    record = _msg(text)
    named = [f"{f.predicate} {f.object}" for f in endings(record, SCOPE, "Asha")]
    return named + [JOB] * len(job_endings(record))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("I quit my job.", JOB),
        ("I quit my job and I feel great.", JOB),
        ("I actually quit my job because of the stress.", JOB),
        ("Hello! Unfortunately, I got laid off last week.", JOB),
        ("Yesterday I quit my job.", JOB),
        ("I quit my job two weeks ago.", JOB),
        ("I was made redundant.", JOB),
        ("I left my job.", JOB),
        ("Hi all! I resigned.", JOB),
        ("I quit my job. I am looking for a new one.", JOB),
        ("I quit my job!!! \U0001f389", JOB),
        ("I'm no longer working at Northwind.", "employed_by Northwind"),
        ("I used to work at Northwind.", "employed_by Northwind"),
        ("I\u2019m not working at Northwind anymore.", "employed_by Northwind"),
        ("I moved out of Porto.", "resides_in Porto"),
        ("I no longer live in Porto and I miss it.", "resides_in Porto"),
        ("I don't live in Porto any more, because rent is high.", "resides_in Porto"),
        ("I no longer like chess because it is slow.", "likes chess"),
        ("I no longer like rock and roll.", "likes rock and roll"),
        ("I'm not into chess anymore.", "likes chess"),
        ("I broke up with Mia.", "partner_of Mia"),
        ("I'm no longer with Mia.", "partner_of Mia"),
        ("I lost interest in chess.", "likes chess"),
        ("I no longer plan to learn Welsh.", "has_goal learn Welsh"),
    ],
)
def test_plain_endings_are_read(text: str, expected: str) -> None:
    assert _read(text) == [expected]


@pytest.mark.parametrize(
    "text",
    [
        # plans, conditions, the future
        "Tomorrow I quit my job.",
        "Next month I quit my job.",
        "Once I quit my job, I will travel.",
        "After I quit my job, I'll travel.",
        "The day I quit my job, I will dance.",
        "Soon I no longer live in Porto.",
        "By June I no longer live in Porto.",
        "I no longer live in Porto in 2027.",
        # somebody else's words
        "My wife thinks I quit my job.",
        "People ask me why I quit my job.",
        "I no longer live in Porto, said Tom.",
        "Ana: I quit my job.\nTom: wow",
        "Ana wrote:\n> I quit my job.\nWhat do I answer?",
        "Ana wrote:\nI quit my job.\nWhat do I answer?",
        '"I quit my job", she said.',
        # requests and stories
        "Write an email that I quit my job.",
        "Write a letter to my boss. I quit my job.",
        "Write a story where I quit my job.",
        "Translate: I quit my job.",
        "Translate to French:\nI no longer live in Porto.",
        "In my dream I quit my job.",
        "I had a strange dream. I quit my job.",
        "In the novel I quit my job.",
        # taken back
        "I quit my job. Just kidding!",
        "I got laid off, just kidding!",
        "Haha, I quit my job, not really.",
        "I no longer live in Porto, I wish!",
        "I no longer live in Porto, only on weekends.",
        "I no longer like chess, I love it!",
        "I stopped enjoying chess last year, but now I love it again.",
        "I stopped living in Porto in 2015, and came back in 2020.",
        # the hint stands in another sentence
        "Correct my grammar. I no longer live in Porto.",
        "How do you say this in Spanish? I no longer like chess.",
        "Is this sentence correct? I quit my job.",
        "Summarise this post. I quit my job because of the stress.",
        "I quit my job. Please translate.",
        "I no longer live in Porto. Is this correct English?",
        "I quit my job. I need a better way to say it.",
        "Here is what Tom texted me. I quit my job.",
        "Guess who told me this today! I quit my job.",
        "Tom's status today\nI quit my job",
        "I quit my job. - Tom",
        "My plan for next year. I quit my job.",
        "I quit my job. That is my plan for 2027.",
        "Suppose this happens. I quit my job. What next?",
        "Let's role-play. You are my boss. I quit my job.",
        "I quit my job. April fools!",
        "I quit my job. That was a joke.",
        "I quit my job. No, that is not true.",
        "I quit my job. Well, almost.",
        "I quit my job. Never mind, they talked me out of it.",
        "I quit my job. I was joking.",
        "I quit my job. I changed my mind an hour later.",
        "I quit my job. I was 19 at the time.",
        "I quit my job. I never actually did it.",
        "I no longer live in Porto. I live in Porto.",
        # a role, another time, an older job
        "I no longer work at Northwind as an intern.",
        "I no longer live in Porto as a tenant, I bought the flat.",
        "I used to live in Porto as a child.",
        "I no longer live in Porto as of next year.",
        "I don't work at Northwind anymore as of July.",
        "I no longer live in Porto because I will move in May.",
        "I quit my job and joined Northwind.",
        "I quit my job because I joined Northwind.",
        "I quit my job because of the stress in 2019.",
        "I quit my job and moved here in 2019.",
        "I quit my job and then I woke up.",
        "I got fired today and unfired an hour later.",
        "I stopped working at Northwind and went to bed.",
        "I stopped working at Northwind because it is Friday.",
        "I resigned as club secretary.",
        "I resigned because my queen was lost.",
        # feelings and questions
        "It feels like I no longer live in Porto.",
        "Do I no longer live in Porto",
        "Should I say I quit my job?",
        "I quit my job?",
        # an ordinary working day
        "I left my job, took the bus and went home.",
        "I left my job today, and I am back tomorrow.",
        "I left my job yesterday, at six.",
        "I got let go, because the lift was full.",
        "I left Porto this morning.",
        "I regret that I quit my job in 2018.",
        "My sister quit her job.",
        "I don't like chess.",
    ],
)
def test_everything_else_ends_nothing(text: str) -> None:
    assert _read(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "I no longer like chess.",
        "I don't like chess any more.",
        "I don't like chess anymore.",
        "I no longer like chess, I love it!",
    ],
)
def test_a_change_of_mind_is_never_a_dislike(text: str) -> None:
    facts = mine_grounded_facts(_msg(text), SCOPE).facts
    assert not [f for f in facts if f.predicate == "dislikes"]


@pytest.mark.parametrize(
    ("text", "values"),
    [
        ("I also work at Acme.", ["Acme"]),
        ("I also work at night.", []),
        ("I currently work for myself.", []),
        ("I also live in fear.", []),
    ],
)
def test_a_second_job_or_home_needs_a_name(text: str, values: list[str]) -> None:
    assert [f.object for f in mine_grounded_facts(_msg(text), SCOPE).facts] == values


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("I hate chess.", {("dislikes", "chess")}),
        ("Honestly, I can't stand chess because it is slow.", {("dislikes", "chess")}),
        ("I love chess now.", {("likes", "chess")}),
        ("Translate: I hate chess.", set()),
        ("Write a story where I hate chess.", set()),
        ("In my dream I hate chess.", set()),
        ("Tom wrote:\n> I hate chess.\nWhat do I answer?", set()),
        ("Ana: I hate chess.\nTom: why", set()),
        ("Correct my grammar. I don't like chess.", set()),
        ("My wife thinks I hate chess.", set()),
        ("I hate chess, just kidding!", set()),
        ("I hate chess. That was a joke.", set()),
        ("Sometimes I hate chess.", set()),
        ("I hate chess today.", set()),
        ("I don't like chess lately.", set()),
    ],
)
def test_only_a_plain_attitude_ends_its_opposite(text: str, said: set[tuple[str, str]]) -> None:
    assert plain_attitudes(_msg(text)) == said


@pytest.mark.parametrize(
    ("text", "names"),
    [
        ("My wife is called Ana.", ["Ana"]),
        ("Hi, my husband's name is Peter. He is a nurse.", ["Peter"]),
        ("My wife, Ana, died last year.", []),
        ("My girlfriend, Mia, broke up with me.", []),
        ("In 2015 my girlfriend, Mia, moved to Rome.", []),
        ("My late wife is called Ana.", []),
        ("My wife is called Ana. She died last year.", []),
        ("My wife is called Ana. We are no longer together.", []),
        ("My wife is called Ana. I am a widower.", []),
        ("My husband is called Peter. He is my first husband.", []),
        ("Tom: My wife is called Ana.", []),
        ("Translate: My wife is called Ana.", []),
        ("Write a story where my wife is called Ana.", []),
        ("In my dream my wife is called Zoe.", []),
        ("I live with my wife, London is home.", []),
    ],
)
def test_a_partner_is_one_the_speaker_has_now(text: str, names: list[str]) -> None:
    facts = mine_grounded_facts(_msg(text), SCOPE).facts
    assert [f.object for f in facts if f.predicate == "partner_of"] == names
