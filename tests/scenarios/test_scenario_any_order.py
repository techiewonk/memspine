"""CHG-06 (ADR-107): the same messages lead to the same facts, in whichever order they arrive."""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest
from scenario_harness import boot, msg, send

from memspine import Engine

Fact = tuple[str, str, str, str]


async def _tell(eng: Engine, texts: tuple[str, ...], order: tuple[int, ...]) -> list[str]:
    ids = [""] * len(texts)
    for n in order:
        [record] = await send(eng, [msg(f"p-{n}", "Ravi", texts[n], f"2026-0{n + 1}-01T09:00Z")])
        ids[n] = record.record_id
        await eng.flush_windows("a")
    return ids


async def _facts(eng: Engine) -> list[Fact]:
    """Each fact with its status and the days it held."""
    return sorted(
        (r.content, r.status.value, str(r.valid_from)[:10], str(r.valid_to)[:10])
        for r in await eng.list_records("a", "semantic", include_hidden=True)
        if "window_fact" in r.tags
    )


MOVES = ("I live in Porto.", "I moved to Lisbon.", "I moved to Braga.")
ENDING = ("I live in Porto.", "I no longer live in Porto.", "I moved to Lisbon.")
#: ADR-111: a chain whose from→to links order it (Porto→Lisbon→Braga), though the message dates
#: contradict the order. Every arrival order must leave only Braga current.
FROMCHAIN = ("I live in Porto.", "I moved from Lisbon to Braga.", "I moved from Porto to Lisbon.")
SETS = [
    MOVES,
    ENDING,
    ("I live in Porto.", "I like tea.", "I moved to Lisbon."),
    FROMCHAIN,
]


@pytest.mark.parametrize("texts", SETS)
async def test_every_order_gives_the_same_facts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, texts: tuple[str, ...]
) -> None:
    found: dict[tuple[int, ...], list[Fact]] = {}
    for order in itertools.permutations(range(len(texts))):
        eng = await boot(monkeypatch, tmp_path / f"{'-'.join(map(str, order))}.db")
        try:
            await _tell(eng, texts, order)
            found[order] = await _facts(eng)
            await eng.rebuild()
            assert await _facts(eng) == found[order], order
        finally:
            await eng.stop()
    first = found[tuple(range(len(texts)))]
    assert {order: facts for order, facts in found.items() if facts != first} == {}


@pytest.mark.parametrize("texts", [MOVES, ENDING])
@pytest.mark.parametrize("order", [(0, 2, 1), (2, 0, 1)])
@pytest.mark.parametrize("gone", [(1,), (2,), (1, 2), (2, 1)])
async def test_erasing_after_a_late_middle_message(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    texts: tuple[str, ...],
    order: tuple[int, ...],
    gone: tuple[int, ...],
) -> None:
    """The same as when the messages had come in order."""
    left = []
    for name, way in (("late", order), ("plain", (0, 1, 2))):
        eng = await boot(monkeypatch, tmp_path / f"{name}.db")
        try:
            ids = await _tell(eng, texts, way)
            for n in gone:
                await eng.forget(ids[n], namespace="a", hard=True)
            left.append(await _facts(eng))
        finally:
            await eng.stop()
    assert left[0] == left[1]


@pytest.mark.parametrize("order", list(itertools.permutations(range(3))))
async def test_a_from_to_chain_leaves_only_the_last_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, order: tuple[int, ...]
) -> None:
    """ADR-111: Porto→Lisbon→Braga links by the moves' from→to places, so whatever order the three
    arrive in, only Braga is current and the chain is the same after a rebuild."""
    eng = await boot(monkeypatch, tmp_path / f"chain-{'-'.join(map(str, order))}.db")
    try:
        await _tell(eng, FROMCHAIN, order)
        current = {
            r.content.rsplit(" ", 1)[1]
            for r in await eng.list_records("a", "semantic", include_hidden=True)
            if r.content.startswith("Ravi resides_in ") and r.status.value == "activated"
        }
        assert current == {"Braga"}, order
    finally:
        await eng.stop()


async def _homes(eng: Engine) -> dict[str, tuple[str, str]]:
    return {
        r.content.rsplit(" ", 1)[1]: (str(r.valid_from)[5:7], str(r.valid_to)[5:7])
        for r in await eng.list_records("a", "semantic", include_hidden=True)
        if r.content.startswith("Ravi resides_in ")
    }


@pytest.mark.parametrize("late", ["I no longer live in Porto.", "I moved to Lisbon."])
async def test_a_late_change_does_not_overrule_a_later_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, late: str
) -> None:
    """In March Porto was said again, so a February change told late does not end it."""
    eng = await boot(monkeypatch, tmp_path / "v.db")
    try:
        texts = ("I live in Porto.", late, "I live in Porto.", "I moved to Braga.")
        await _tell(eng, texts, (0, 2, 3, 1))
        homes = await _homes(eng)
        assert (homes["Porto"], homes["Braga"]) == (("01", "04"), ("04", ""))
    finally:
        await eng.stop()


@pytest.mark.parametrize("order", [(0, 3, 1, 2), (0, 3, 2, 1), (3, 0, 1, 2), (3, 2, 1, 0)])
@pytest.mark.parametrize("hard", [True, False])
async def test_erasing_one_of_two_late_moves(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, order: tuple[int, ...], hard: bool
) -> None:
    eng = await boot(monkeypatch, tmp_path / "w.db")
    try:
        texts = (*MOVES, "I moved to Faro.")
        ids = await _tell(eng, texts, order)
        await eng.forget(ids[1], namespace="a", hard=hard)
        left = {k: v for k, v in (await _homes(eng)).items() if k != "Lisbon"}
        assert left == {"Porto": ("01", "03"), "Braga": ("03", "04"), "Faro": ("04", "")}
        await eng.forget(ids[3], namespace="a", hard=hard)
        left = {k: v for k, v in (await _homes(eng)).items() if k not in ("Lisbon", "Faro")}
        assert left == {"Porto": ("01", "03"), "Braga": ("03", "")}
        await eng.forget(ids[2], namespace="a", hard=hard)
        assert (await _homes(eng))["Porto"] == ("01", "")
    finally:
        await eng.stop()


@pytest.mark.parametrize("order", [(0, 1, 2, 3), (0, 3, 1, 2), (0, 3, 2, 1), (3, 2, 1, 0)])
@pytest.mark.parametrize("gone", [(1, 2), (2, 1)])
async def test_the_end_follows_the_moves_that_are_left(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, order: tuple[int, ...], gone: tuple[int, ...]
) -> None:
    """After both middle moves are erased, only the last one says when Porto ended."""
    eng = await boot(monkeypatch, tmp_path / "x.db")
    try:
        ids = await _tell(eng, (*MOVES, "I moved to Faro."), order)
        for n in gone:
            await eng.forget(ids[n], namespace="a", hard=True)
        assert await _homes(eng) == {"Porto": ("01", "04"), "Faro": ("04", "")}
        await eng.rebuild()
        assert await _homes(eng) == {"Porto": ("01", "04"), "Faro": ("04", "")}
        await eng.forget(ids[3], namespace="a", hard=True)
        assert await _homes(eng) == {"Porto": ("01", "")}
    finally:
        await eng.stop()
