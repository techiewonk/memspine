"""REL-08: the benchmark tool sends messages as an app does, so facts are read from them."""

from __future__ import annotations

from memspine_evals.contracts import Turn
from memspine_evals.systems.memspine_system import MemspineSystem

SAID = (("Ravi", "I live in Porto."), ("Mia", "The red kite broke."))


async def _ask(as_app: bool, question: str = "Where does Ravi live?") -> tuple[str, list[object]]:
    system = MemspineSystem(
        config={
            "model": {"embedding": {"provider": "hash", "settings": {}}},
            "write": {"window_async": False},
        },
        as_app=as_app,
    )
    await system.reset("x")
    try:
        for n, (who, text) in enumerate(SAID):
            stamp = f"2024-03-01T10:0{n}:00"
            await system.insert(
                Turn(turn_id=f"t{n}", session_id="s1", speaker=who, text=text, timestamp=stamp)
            )
        await system.build()
        found = await system.query(question, 4096, 10)
        return found.text, [e.meta.get("source_turns") for e in found.evidence]
    finally:
        await system.close()


async def test_a_fact_is_stored_and_names_its_message() -> None:
    text, sources = await _ask(as_app=True)
    assert "ravi resides_in Porto" in text
    assert ["t0"] in sources
    text, _ = await _ask(as_app=True, question="What happened to the red kite?")
    assert "Mia: The red kite broke." in text  # the line still says who spoke


async def test_the_old_way_stores_no_fact() -> None:
    text, sources = await _ask(as_app=False)
    assert "Ravi: I live in Porto." in text and "resides_in" not in text
    assert set(sources) == {None}
