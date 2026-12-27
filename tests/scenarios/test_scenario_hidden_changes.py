"""20-05 (ADR-107): a change that is hidden, forgotten on request, or taken back later. What it
closed is open again, unless another message still ends it; an unclear rest is kept and flagged."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from scenario_harness import msg, send

from memspine import Engine


@pytest.fixture
async def eng(tmp_path: Path) -> AsyncIterator[Engine]:
    engine = Engine(
        template="assistant",
        dotenv_path=None,
        storage={"records": {"provider": "sqlite", "settings": {"path": str(tmp_path / "m.db")}}},
        model={
            "embedding": {"provider": "hash", "settings": {}},
            "rerank": {"chain": []},
            "decider": {"change": None},
        },
    )
    await engine.start()
    yield engine
    await engine.stop()


async def _homes(eng: Engine) -> dict[str, bool]:
    """Each current home, and whether it is flagged."""
    return {
        r.content.rsplit(" ", 1)[1]: "disputed" in r.tags
        for r in await eng.list_records("a", "semantic")
        if " resides_in " in r.content and r.status.value == "activated"
    }


P, MOVE, FROM = "I live in Porto.", "I moved to Lisbon.", "I moved from Porto to Lisbon."


@pytest.mark.parametrize(
    ("texts", "steps", "homes"),
    [
        # another message still names Lisbon, but not as a move: both stay, flagged
        ((P, FROM, "I live in Lisbon."), ("soft 1",), {"Porto": True, "Lisbon": True}),
        ((P, FROM, "I live in Lisbon."), ("hard 1",), {"Porto": True, "Lisbon": True}),
        ((P, FROM, "I live in Lisbon."), ("soft 1", "soft 2"), {"Porto": False}),
        ((P, FROM, "I live in Lisbon."), ("soft 2", "soft 1"), {"Porto": False}),
        # another message still says it was a move
        ((P, FROM, MOVE), ("soft 1",), {"Lisbon": False}),
        ((P, FROM, MOVE), ("hard 1",), {"Lisbon": False}),
        ((P, MOVE, MOVE), ("soft 1",), {"Lisbon": False}),
        ((P, FROM, MOVE), ("soft 1", "soft 2"), {"Porto": False}),
        # asked for in the conversation
        ((P, MOVE, "Forget that I live in Lisbon."), ("confirm",), {"Porto": False}),
        ((P, MOVE, "Forget that I live in Lisbon."), ("cancel",), {"Lisbon": False}),
        ((P, MOVE, "Forget that I moved to Lisbon."), ("confirm",), {"Porto": False}),
        ((P, FROM, "Forget that."), ("confirm",), {"Porto": False}),
        # the move goes while the home waits for an answer
        ((P, MOVE, "Forget that I live in Porto."), ("soft 1", "cancel"), {"Porto": False}),
        ((P, MOVE, "Forget that I live in Porto."), ("hard 1", "cancel"), {"Porto": False}),
        ((P, MOVE, "Forget that I live in Porto."), ("hard 1", "confirm"), {}),
        ((P, MOVE, "Forget that I live in Porto."), ("cancel",), {"Lisbon": False}),
    ],
)
async def test_what_is_left(
    eng: Engine, texts: tuple[str, ...], steps: tuple[str, ...], homes: dict[str, bool]
) -> None:
    said = []
    for n, text in enumerate(texts):
        said += await send(eng, [msg(f"m-{n}", "Ravi", text, f"2026-0{n + 1}-01T09:00Z")])
        await eng.flush_windows("a")
    for step in steps:
        verb, _, which = step.partition(" ")
        if which:
            await eng.forget(said[int(which)].record_id, namespace="a", hard=verb == "hard")
            continue
        [request] = await eng.forget_requests("a")
        answer = eng.confirm_forget if verb == "confirm" else eng.cancel_forget
        await answer(str(request["request_id"]), namespace="a")
    assert await _homes(eng) == homes
    await eng.rebuild()
    assert await _homes(eng) == homes
