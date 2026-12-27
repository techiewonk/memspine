"""REL-08: the word comparison between listed and stored facts."""

from __future__ import annotations

from memspine_evals.stored_facts import compare

POINTS = [
    {"memory_content": "User's name is Ana Silva", "memory_source": "system"},
    {"memory_content": "Ana Silva lives in Porto", "memory_source": "system"},
    {"memory_content": "Ana Silva plays the violin", "memory_source": "secondary"},
    {"memory_content": "Ana Silva owns a red boat", "memory_source": "interference"},
    {"memory_content": 'Ana Silva\'s job updated title from "Nurse" to "Head Nurse"'},
    {"memory_content": 'Ana Silva\'s mood changed from "Sad" to "Hopeful"'},
]


def test_counts() -> None:
    now = [
        "user resides_in Porto",
        "user owns red boat",
        "user job_title Head Nurse",
        "user feels sad",
    ]
    found = compare(POINTS, (now, ["user job_title Nurse"]))
    assert (found["listed"], found["stored"]) == (
        3,
        0,
    )  # "lives" / "resides" share one of two words
    assert (found["not_to_store"], found["wrongly_stored"]) == (1, 1)
    assert (found["changes"], found["new_value"], found["old_value"]) == (2, 1, 1)
    assert (found["facts_current"], found["facts_ended"]) == (4, 1)


def test_the_name_alone_is_no_match() -> None:
    assert compare(POINTS, (["Ana Silva likes tea"], []))["stored"] == 0
