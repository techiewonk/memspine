"""RM-169, ADR-107: a fact ends without a new value. It stays in history with its end date and no
opposite fact is written. Invented names and wordings; none comes from a benchmark."""

from __future__ import annotations

from pathlib import Path

import pytest
from scenario_harness import (
    assert_replay,
    boot,
    by_predicate,
    claims,
    msg,
    send,
    settle,
    unresolved,
)

from memspine import Engine


async def _say(eng: Engine, *texts: str) -> list[object]:
    out: list[object] = []
    for n, text in enumerate(texts):
        out += await send(eng, [msg(f"e-{n}", "Ravi", text, f"2026-0{n + 1}-01T09:00Z")])
    await settle(eng)
    return out


async def _state(eng: Engine, predicate: str) -> dict[str, str]:
    """text -> active | superseded"""
    found = by_predicate(await claims(eng, superseded=True), predicate)
    out: dict[str, str] = {}
    for claim in found:
        stored = await eng._require_started().get_record(claim.record_id)
        assert stored is not None
        out[stored.content] = claim.status
    return out


KNOWN = {
    "resides_in": ("I live in Porto.", "Porto"),
    "employed_by": ("I work at Northwind.", "Northwind"),
    "likes": ("I like chess.", "chess"),
    "dislikes": ("I hate jazz.", "jazz"),
    "partner_of": ("My girlfriend is called Mia.", "Mia"),
}


@pytest.mark.parametrize(
    ("predicate", "text"),
    [
        ("resides_in", "I no longer live in Porto."),
        ("resides_in", "I don't live in Porto anymore."),
        ("employed_by", "I quit my job."),
        ("employed_by", "I just left my job at Northwind."),
        ("employed_by", "I got laid off last week."),
        ("employed_by", "I stopped working at Northwind."),
        ("employed_by", "I resigned from Northwind."),
        ("likes", "I no longer like chess."),
        ("likes", "I don't like chess anymore."),
        ("likes", "I stopped enjoying chess."),
        ("dislikes", "I no longer hate jazz."),
        ("partner_of", "I broke up with Mia."),
    ],
)
async def test_an_ending_closes_the_fact_and_adds_no_opposite(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, predicate: str, text: str
) -> None:
    first, value = KNOWN[predicate]
    eng = await boot(monkeypatch, tmp_path / "end.db")
    try:
        _, ending = await _say(eng, first, text)
        old, new = f"Ravi {predicate} {value}", f"Ravi no longer {predicate} {value}"
        assert await _state(eng, predicate) == {old: "superseded", new: "active"}
        if predicate == "likes":
            assert await _state(eng, "dislikes") == {}
        [closed] = [c for c in await claims(eng, superseded=True) if c.status == "superseded"]
        before = await eng._require_started().get_record(closed.record_id)
        assert before is not None
        assert before.valid_to is not None and before.valid_to.date().isoformat() == "2026-02-01"
        await assert_replay(eng, ["Ravi"])
        await eng.forget(ending.record_id, namespace="a", hard=True)  # type: ignore[attr-defined]
        assert await _state(eng, predicate) == {old: "active"}
    finally:
        await eng.stop()


@pytest.mark.parametrize(
    ("predicate", "text"),
    [
        ("employed_by", "I'm thinking about quitting my job."),
        ("employed_by", "I almost quit my job."),
        ("employed_by", "If I quit my job, I will travel."),
        ("employed_by", "Should I say I quit my job?"),
        ("employed_by", "My sister quit her job."),
        ("employed_by", "I left my job early today."),
        ("employed_by", "I no longer work at Fabrikam."),
        ("resides_in", "Maybe I no longer live in Porto in ten years."),
        ("resides_in", "I left Porto this morning."),
        ("likes", "I no longer like chess boxing."),
    ],
)
async def test_look_alikes_end_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, predicate: str, text: str
) -> None:
    first, value = KNOWN[predicate]
    eng = await boot(monkeypatch, tmp_path / "look.db")
    try:
        await _say(eng, first, text)
        assert (await _state(eng, predicate))[f"Ravi {predicate} {value}"] == "active"
    finally:
        await eng.stop()


async def test_which_of_two_jobs_ended_is_not_guessed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "two.db")
    try:
        await _say(eng, "I work at Northwind.", "I also work at Acme.", "I quit my job.")
        assert set((await _state(eng, "employed_by")).values()) == {"active"}
        assert [u.reason for u in unresolved(eng)] == ["ambiguous_ending"]
    finally:
        await eng.stop()


async def test_a_new_home_in_the_same_message_is_no_dispute(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "same.db")
    try:
        await _say(eng, "I live in Porto.", "I no longer live in Porto. I live in Lisbon.")
        found = await _state(eng, "resides_in")
        assert found["Ravi resides_in Porto"] == "superseded"
        assert found["Ravi resides_in Lisbon"] == "active"
        assert not any("disputed" in r.tags for r in await eng.list_records("a"))
    finally:
        await eng.stop()


async def test_liking_it_again_and_a_late_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "again.db")
    try:
        await _say(eng, "I like chess.", "I no longer like chess.", "I like chess.")
        found = await _state(eng, "likes")
        assert found == {"Ravi likes chess": "active", "Ravi no longer likes chess": "superseded"}
        await send(eng, [msg("j-2", "Ravi", "I no longer hate jazz.", "2026-05-01T09:00Z")])
        await send(eng, [msg("j-1", "Ravi", "I hate jazz.", "2026-04-01T09:00Z")])
        await settle(eng)
        assert (await _state(eng, "dislikes"))["Ravi dislikes jazz"] == "superseded"
    finally:
        await eng.stop()


@pytest.mark.parametrize(
    "text",
    [
        "I was laid off in 2015.",
        "In 2019 I quit my job.",
        "I quit my job. I start at Northwind on Monday.",
    ],
)
async def test_an_old_ending_leaves_todays_job(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str
) -> None:
    eng = await boot(monkeypatch, tmp_path / "old.db")
    try:
        await _say(eng, "I work at Northwind.", text)
        assert await _state(eng, "employed_by") == {"Ravi employed_by Northwind": "active"}
    finally:
        await eng.stop()


async def test_a_late_ending_is_history_beside_the_newer_fact(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "late.db")
    try:
        await send(eng, [msg("l-2", "Ravi", "I live in Porto.", "2026-06-01T09:00Z")])
        await send(eng, [msg("l-1", "Ravi", "I no longer live in Porto.", "2026-04-01T09:00Z")])
        await settle(eng)
        assert await _state(eng, "resides_in") == {
            "Ravi resides_in Porto": "active",
            "Ravi no longer resides_in Porto": "superseded",
        }
    finally:
        await eng.stop()


async def test_a_goal_ends(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    eng = await boot(monkeypatch, tmp_path / "goal.db")
    try:
        await _say(eng, "I plan to learn Welsh.", "I no longer plan to learn Welsh.")
        found = await _state(eng, "has_goal")
        assert found["Ravi has_goal learn Welsh"] == "superseded"
    finally:
        await eng.stop()


async def test_erasing_a_message_that_ended_two_facts_restores_both(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "both.db")
    try:
        *_, ending = await _say(
            eng,
            "I live in Porto.",
            "I work at Northwind.",
            "I quit my job. I no longer live in Porto.",
        )
        assert (await _state(eng, "resides_in"))["Ravi resides_in Porto"] == "superseded"
        assert (await _state(eng, "employed_by"))["Ravi employed_by Northwind"] == "superseded"
        await eng.forget(ending.record_id, namespace="a", hard=True)  # type: ignore[attr-defined]
        await eng.rebuild()
        assert await _state(eng, "resides_in") == {"Ravi resides_in Porto": "active"}
        assert await _state(eng, "employed_by") == {"Ravi employed_by Northwind": "active"}
    finally:
        await eng.stop()


async def test_a_fact_can_be_restored_more_than_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "twice.db")
    try:
        await _say(eng, "I live in Porto.")
        for n in (2, 3):
            text = "I no longer live in Porto."
            [ending] = await send(eng, [msg(f"r-{n}", "Ravi", text, f"2026-0{n}-02T09:00Z")])
            await settle(eng)
            assert (await _state(eng, "resides_in"))["Ravi resides_in Porto"] == "superseded"
            await eng.forget(ending.record_id, namespace="a", hard=True)
            assert await _state(eng, "resides_in") == {"Ravi resides_in Porto": "active"}
    finally:
        await eng.stop()


async def test_erasing_the_first_of_two_moves_leaves_one_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "chain.db")
    try:
        _, first, second = await _say(
            eng,
            "I live in Porto.",
            "I moved from Porto to Lisbon.",
            "I moved from Lisbon to Braga.",
        )
        await eng.forget(first.record_id, namespace="a", hard=True)  # type: ignore[attr-defined]
        await eng.rebuild()
        found = await _state(eng, "resides_in")
        assert [k for k, v in found.items() if v == "active"] == ["Ravi resides_in Braga"]
        await eng.forget(second.record_id, namespace="a", hard=True)  # type: ignore[attr-defined]
        found = await _state(eng, "resides_in")
        assert found == {"Ravi resides_in Porto": "active"}
        await eng.rebuild()
        assert await _state(eng, "resides_in") == found
    finally:
        await eng.stop()


async def test_a_dislike_ends_the_like_of_the_same_thing_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "opposite.db")
    try:
        *_, last = await _say(eng, "I like chess.", "I like tea.", "I hate chess.")
        assert await _state(eng, "likes") == {
            "Ravi likes chess": "superseded",
            "Ravi likes tea": "active",
        }
        assert await _state(eng, "dislikes") == {"Ravi dislikes chess": "active"}
        await eng.forget(last.record_id, namespace="a", hard=True)  # type: ignore[attr-defined]
        assert (await _state(eng, "likes"))["Ravi likes chess"] == "active"
    finally:
        await eng.stop()


async def test_a_second_partner_is_flagged_not_replaced(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "partner.db")
    try:
        await _say(eng, "My girlfriend is called Mia.", "My girlfriend is called Lena.")
        assert set((await _state(eng, "partner_of")).values()) == {"active"}
        flagged = [r for r in await eng.list_records("a") if "disputed" in r.tags]
        assert len(flagged) == 2
    finally:
        await eng.stop()


async def test_a_passed_on_dislike_leaves_the_like(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "passed.db")
    try:
        await _say(eng, "I like chess.", "Translate: I hate chess.", "I hate chess today.")
        assert (await _state(eng, "likes"))["Ravi likes chess"] == "active"
    finally:
        await eng.stop()


async def test_a_settled_dispute_is_no_longer_flagged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "settled.db")
    try:
        await _say(eng, "I work at Northwind.", "I work at Acme.", "I no longer work at Northwind.")
        found = await _state(eng, "employed_by")
        assert found["Ravi employed_by Acme"] == "active"
        active = [r for r in await eng.list_records("a") if r.status.value == "activated"]
        assert not [r for r in active if "disputed" in r.tags]
    finally:
        await eng.stop()


async def test_erasing_a_move_after_leaving_the_new_home_restores_the_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "left.db")
    try:
        _, move, _ = await _say(
            eng, "I live in Porto.", "I moved from Porto to Lisbon.", "I no longer live in Lisbon."
        )
        await eng.forget(move.record_id, namespace="a", hard=True)  # type: ignore[attr-defined]
        assert (await _state(eng, "resides_in"))["Ravi resides_in Porto"] == "active"
    finally:
        await eng.stop()


async def test_a_fact_said_to_be_over_does_not_come_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "over.db")
    try:
        _, move, ending = await _say(
            eng, "I live in Porto.", "I moved from Porto to Lisbon.", "I no longer live in Porto."
        )
        await eng.forget(move.record_id, namespace="a", hard=True)  # type: ignore[attr-defined]
        assert (await _state(eng, "resides_in"))["Ravi resides_in Porto"] == "superseded"
        await eng.forget(ending.record_id, namespace="a", hard=True)  # type: ignore[attr-defined]
        assert await _state(eng, "resides_in") == {"Ravi resides_in Porto": "active"}
    finally:
        await eng.stop()


async def test_erasing_the_middle_move_first_leaves_one_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "middle.db")
    try:
        _, first, middle, last = await _say(
            eng,
            "I live in Porto.",
            "I moved from Porto to Lisbon.",
            "I moved from Lisbon to Braga.",
            "I moved from Braga to Faro.",
        )
        for gone, home in ((middle, "Faro"), (first, "Faro"), (last, "Porto")):
            await eng.forget(gone.record_id, namespace="a", hard=True)  # type: ignore[attr-defined]
            await eng.rebuild()
            found = await _state(eng, "resides_in")
            assert [k for k, v in found.items() if v == "active"] == [f"Ravi resides_in {home}"]
    finally:
        await eng.stop()


@pytest.mark.parametrize(
    ("predicate", "texts", "last"),
    [
        ("resides_in", ("I live in Porto.", "I moved to Lisbon.", "I moved to Braga."), "Porto"),
        (
            "employed_by",
            ("I work at Northwind.", "I left Northwind for Acme.", "I left Acme for Initech."),
            "Northwind",
        ),
    ],
)
async def test_erasing_two_changes_in_order_restores_the_first_value(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    predicate: str,
    texts: tuple[str, ...],
    last: str,
) -> None:
    eng = await boot(monkeypatch, tmp_path / "order.db")
    try:
        _, first, second = await _say(eng, *texts)
        await eng.forget(first.record_id, namespace="a", hard=True)  # type: ignore[attr-defined]
        active = [k for k, v in (await _state(eng, predicate)).items() if v == "active"]
        assert len(active) == 1 and last not in active[0]
        await eng.rebuild()
        await eng.forget(second.record_id, namespace="a", hard=True)  # type: ignore[attr-defined]
        assert await _state(eng, predicate) == {f"Ravi {predicate} {last}": "active"}
    finally:
        await eng.stop()


@pytest.mark.parametrize(
    ("predicate", "texts", "back"),
    [
        (  # an ending about an old year says nothing about today
            "resides_in",
            (
                "I live in Porto.",
                "I moved from Porto to Lisbon.",
                "I stopped living in Porto in 2015.",
            ),
            "Porto",
        ),
        (  # leaving the new home names no later one
            "resides_in",
            ("I live in Porto.", "I moved to Lisbon.", "I no longer live in Lisbon."),
            "Porto",
        ),
        ("likes", ("I like chess.", "I hate chess.", "I no longer hate chess."), "chess"),
    ],
)
async def test_nothing_left_against_a_fact_brings_it_back(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    predicate: str,
    texts: tuple[str, ...],
    back: str,
) -> None:
    eng = await boot(monkeypatch, tmp_path / "back.db")
    try:
        _, change, _ = await _say(eng, *texts)
        await eng.forget(change.record_id, namespace="a", hard=True)  # type: ignore[attr-defined]
        assert (await _state(eng, predicate))[f"Ravi {predicate} {back}"] == "active"
    finally:
        await eng.stop()


@pytest.mark.parametrize(
    "change",
    ["I moved to Lisbon.", "I no longer live in Porto.", "Actually, I live in Lisbon, not Porto."],
)
async def test_hiding_a_change_brings_the_home_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: str
) -> None:
    eng = await boot(monkeypatch, tmp_path / "hide.db")
    try:
        _, moved = await _say(eng, "I live in Porto.", change)
        await eng.forget(moved.record_id, namespace="a")  # type: ignore[attr-defined]
        assert await _state(eng, "resides_in") == {"Ravi resides_in Porto": "active"}
        await eng.rebuild()
        assert await _state(eng, "resides_in") == {"Ravi resides_in Porto": "active"}
        await eng.forget(moved.record_id, namespace="a", hard=True)  # type: ignore[attr-defined]
        assert await _state(eng, "resides_in") == {"Ravi resides_in Porto": "active"}
    finally:
        await eng.stop()


@pytest.mark.parametrize("hard", [False, True])
async def test_hiding_two_changes_in_any_order_leaves_the_right_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, hard: bool
) -> None:
    eng = await boot(monkeypatch, tmp_path / "hide2.db")
    try:
        _, first, second = await _say(
            eng, "I live in Porto.", "I moved to Lisbon.", "I moved to Braga."
        )
        await eng.forget(first.record_id, namespace="a")  # type: ignore[attr-defined]
        active = [k for k, v in (await _state(eng, "resides_in")).items() if v == "active"]
        assert active == ["Ravi resides_in Braga"]
        await eng.forget(second.record_id, namespace="a", hard=hard)  # type: ignore[attr-defined]
        active = [k for k, v in (await _state(eng, "resides_in")).items() if v == "active"]
        assert active == ["Ravi resides_in Porto"]
    finally:
        await eng.stop()


async def test_a_hidden_change_that_somebody_repeated_still_holds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "hide3.db")
    try:
        _, moved, _ = await _say(eng, "I live in Porto.", "I moved to Lisbon.", "I live in Lisbon.")
        await eng.forget(moved.record_id, namespace="a")  # type: ignore[attr-defined]
        assert (await _state(eng, "resides_in"))["Ravi resides_in Lisbon"] == "active"
    finally:
        await eng.stop()
