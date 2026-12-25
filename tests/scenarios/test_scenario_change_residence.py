"""RM-167, memory scenario 1: a fact changes (owner decision 2026-12-25, ADR-099).

"I moved from X to Y" is explicit support that X ended: the sender's current home X is closed
and kept as history, and Y is current. Everything weaker keeps both homes: a plain "I live in
Y", a move that names no origin, a plan, a negation, a visit, another person's move. The names
and wordings here are invented; none comes from a benchmark."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from scenario_harness import (
    Claim,
    assert_erased,
    assert_replay,
    by_predicate,
    claims,
    edges,
    edges_of,
    msg,
    read_claims,
    semantic_hits,
    send,
    settle,
    tick,
    unresolved,
)
from scenario_harness import boot as _boot

from memspine import Engine

QUERY = "Where does Ravi live"
HOME = "I live in Lisbon."
MOVE = "I moved from Lisbon to Porto."


async def _homes(eng: Engine, *, superseded: bool = False) -> dict[str, Claim]:
    found = by_predicate(await claims(eng, superseded=superseded), "resides_in")
    assert len({(c.subject, c.object) for c in found}) == len(found)
    return {f"{c.subject}:{c.object}": c for c in found}


async def test_move_closes_the_named_home_and_keeps_it_as_history(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await _boot(monkeypatch, tmp_path / "move.db")
    try:
        [home_src] = await send(eng, [msg("c-1", "Ravi", HOME, "2026-03-01T09:00Z")])
        cut = await tick()
        [move_src] = await send(eng, [msg("c-2", "Ravi", MOVE, "2026-06-01T09:00Z")])
        await settle(eng)

        assert set(await _homes(eng)) == {"Ravi:Porto"}
        every = await _homes(eng, superseded=True)
        old, new = every["Ravi:Lisbon"], every["Ravi:Porto"]
        assert (old.status, new.status) == ("superseded", "active")
        assert old.sources == (home_src.record_id,)  # history keeps its own evidence
        assert new.sources == (move_src.record_id,)
        stored = await eng._require_started().get_record(old.record_id)
        assert stored is not None
        assert stored.valid_to == datetime(2026, 6, 1, 9, tzinfo=UTC)
        # the move itself is still recorded, and nothing is left unresolved
        found = await claims(eng)
        assert [c.object for c in by_predicate(found, "move_origin")] == ["Lisbon"]
        [event] = by_predicate(found, "move_destination")
        assert event.object == "Porto"
        assert stored.evolve_to == event.record_id  # the move is what ended the old home
        assert unresolved(eng) == []

        assert "Ravi resides_in Lisbon" not in await read_claims(eng, QUERY)
        assert "Ravi resides_in Porto" in await read_claims(eng, QUERY)
        # what was known before the move, and what was true before it
        assert await semantic_hits(eng, QUERY, recorded_before=cut) == ["Ravi resides_in Lisbon"]
        april = datetime(2026, 4, 1, tzinfo=UTC)
        assert "Ravi resides_in Lisbon" in await read_claims(eng, QUERY, as_of=april)

        states = {e.claim_state for e in edges_of(await edges(eng), old.record_id)}
        assert "current" not in states
        await assert_replay(eng, ["Ravi", "Lisbon", "Porto"])
    finally:
        await eng.stop()


async def test_erasing_the_move_restores_the_earlier_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await _boot(monkeypatch, tmp_path / "erase.db")
    try:
        await send(eng, [msg("e-1", "Ravi", HOME, "2026-03-01T09:00Z")])
        [move_src] = await send(eng, [msg("e-2", "Ravi", MOVE, "2026-06-01T09:00Z")])
        await settle(eng)
        gone = [c.record_id for c in await claims(eng) if move_src.record_id in c.sources]
        assert len(gone) == 3
        await assert_erased(eng, move_src, gone, QUERY)
        assert set(await _homes(eng)) == {"Ravi:Lisbon"}
    finally:
        await eng.stop()


async def test_erasing_the_move_keeps_a_new_home_that_was_already_known(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await _boot(monkeypatch, tmp_path / "erase-known.db")
    try:
        await send(eng, [msg("x-1", "Ravi", HOME, "2026-03-01T09:00Z")])
        await send(eng, [msg("x-2", "Ravi", "I live in Porto.", "2026-05-01T09:00Z")])
        [move_src] = await send(eng, [msg("x-3", "Ravi", MOVE, "2026-06-01T09:00Z")])
        await settle(eng)
        assert set(await _homes(eng)) == {"Ravi:Porto"}
        await eng.forget(move_src.record_id, namespace="a", hard=True)
        assert set(await _homes(eng)) == {"Ravi:Lisbon", "Ravi:Porto"}
    finally:
        await eng.stop()


@pytest.mark.parametrize(
    "text",
    [
        "I have moved from Lisbon to Porto.",
        "I've moved from Lisbon to Porto.",
        "I recently moved from Lisbon to Porto.",
        "I relocated from Lisbon to Porto last month.",
        "I moved to Porto.",  # ADR-103: the one known home is the one that ended
    ],
)
async def test_other_wordings_of_the_same_move(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str
) -> None:
    eng = await _boot(monkeypatch, tmp_path / "words.db")
    try:
        await send(eng, [msg("w-1", "Ravi", HOME, "2026-03-01T09:00Z")])
        await send(eng, [msg("w-2", "Ravi", text, "2026-06-01T09:00Z")])
        assert set(await _homes(eng)) == {"Ravi:Porto"}
    finally:
        await eng.stop()


@pytest.mark.parametrize(
    ("text", "homes"),
    [
        ("I live in Porto.", {"Lisbon", "Porto"}),  # a second home, or a change: not stated
        ("I moved from Madrid to Porto.", {"Lisbon", "Porto"}),  # ends Madrid, not Lisbon
        ("I might have moved from Lisbon to Porto.", {"Lisbon"}),
        ("I never moved from Lisbon to Porto.", {"Lisbon"}),
        ("I plan to move from Lisbon to Porto.", {"Lisbon"}),
        ("If I moved from Lisbon to Porto, I would miss the sea.", {"Lisbon"}),
        ("My brother moved from Lisbon to Porto.", {"Lisbon"}),
        ("I visited the city of Porto.", {"Lisbon"}),
    ],
)
async def test_weaker_statements_never_end_the_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str, homes: set[str]
) -> None:
    eng = await _boot(monkeypatch, tmp_path / "weak.db")
    try:
        await send(eng, [msg("k-1", "Ravi", HOME, "2026-03-01T09:00Z")])
        await send(eng, [msg("k-2", "Ravi", text, "2026-06-01T09:00Z")])
        assert set(await _homes(eng)) == {f"Ravi:{h}" for h in homes}
    finally:
        await eng.stop()


async def test_another_persons_move_ends_only_their_own_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await _boot(monkeypatch, tmp_path / "other.db")
    try:
        await send(eng, [msg("o-1", "Ravi", HOME, "2026-03-01T09:00Z")])
        await send(eng, [msg("o-2", "Mina", HOME, "2026-03-02T09:00Z")])
        await send(eng, [msg("o-3", "Mina", MOVE, "2026-06-01T09:00Z")])
        assert set(await _homes(eng)) == {"Ravi:Lisbon", "Mina:Porto"}
    finally:
        await eng.stop()


async def test_a_second_home_is_untouched_by_the_move(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await _boot(monkeypatch, tmp_path / "second.db")
    try:
        await send(eng, [msg("s-1", "Ravi", HOME, "2026-03-01T09:00Z")])
        await send(eng, [msg("s-2", "Ravi", "I live in Faro.", "2026-03-02T09:00Z")])
        await send(eng, [msg("s-3", "Ravi", MOVE, "2026-06-01T09:00Z")])
        assert set(await _homes(eng)) == {"Ravi:Faro", "Ravi:Porto"}
    finally:
        await eng.stop()


async def test_a_chain_of_moves_and_a_move_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await _boot(monkeypatch, tmp_path / "chain.db")
    try:
        for n, text in enumerate(
            (HOME, MOVE, "I moved from Porto to Faro.", "I moved from Faro to Lisbon.")
        ):
            await send(eng, [msg(f"h-{n}", "Ravi", text, f"2026-0{n + 1}-01T09:00Z")])
        found = by_predicate(await claims(eng), "resides_in")
        assert [c.object for c in found] == ["Lisbon"]
        history = by_predicate(await claims(eng, superseded=True), "resides_in")
        assert sorted(c.object or "" for c in history) == ["Faro", "Lisbon", "Lisbon", "Porto"]
    finally:
        await eng.stop()


async def test_repeating_the_same_move_later_closes_the_home_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await _boot(monkeypatch, tmp_path / "again.db")
    try:
        for n, text in enumerate((HOME, MOVE, "I moved from Porto to Lisbon.", MOVE)):
            await send(eng, [msg(f"r-{n}", "Ravi", text, f"2026-0{n + 1}-01T09:00Z")])
        assert set(await _homes(eng)) == {"Ravi:Porto"}
        storage = eng._require_started()
        for claim in await claims(eng, superseded=True):
            stored = await storage.get_record(claim.record_id)
            if stored is not None and stored.evolve_to is not None:
                assert await storage.get_record(stored.evolve_to) is not None
    finally:
        await eng.stop()


async def test_a_restated_home_is_closed_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await _boot(monkeypatch, tmp_path / "twice.db")
    try:
        await send(eng, [msg("t-1", "Ravi", HOME, "2026-03-01T09:00Z")])
        await send(eng, [msg("t-2", "Ravi", "Yes, I live in Lisbon.", "2026-04-01T09:00Z")])
        await send(eng, [msg("t-3", "Ravi", MOVE, "2026-06-01T09:00Z")])
        assert set(await _homes(eng)) == {"Ravi:Porto"}
    finally:
        await eng.stop()


async def test_the_new_home_was_already_known(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await _boot(monkeypatch, tmp_path / "known.db")
    try:
        await send(eng, [msg("n-1", "Ravi", HOME, "2026-03-01T09:00Z")])
        await send(eng, [msg("n-2", "Ravi", "I live in Porto.", "2026-05-01T09:00Z")])
        await send(eng, [msg("n-3", "Ravi", MOVE, "2026-06-01T09:00Z")])
        assert set(await _homes(eng)) == {"Ravi:Porto"}
    finally:
        await eng.stop()


async def test_an_older_move_arriving_late_does_not_end_a_later_statement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await _boot(monkeypatch, tmp_path / "late.db")
    try:
        await send(eng, [msg("l-1", "Ravi", HOME, "2026-06-01T09:00Z")])
        await send(eng, [msg("l-2", "Ravi", MOVE, "2026-03-01T09:00Z")])
        assert set(await _homes(eng)) == {"Ravi:Lisbon", "Ravi:Porto"}
    finally:
        await eng.stop()


async def test_home_and_move_in_one_window(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    eng = await _boot(monkeypatch, tmp_path / "window.db", max_turns=2)
    try:
        await send(
            eng,
            [
                msg("b-1", "Ravi", HOME, "2026-03-01T09:00Z"),
                msg("b-2", "Ravi", MOVE, "2026-06-01T09:00Z"),
            ],
        )
        assert set(await _homes(eng)) == {"Ravi:Porto"}
        assert set(await _homes(eng, superseded=True)) == {"Ravi:Lisbon", "Ravi:Porto"}
    finally:
        await eng.stop()
