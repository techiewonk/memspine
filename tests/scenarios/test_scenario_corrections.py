"""RM-168 / ADR-107: a corrected fact was wrong. It is not current and never was."""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime
from pathlib import Path

import pytest
from scenario_harness import boot, by_predicate, claims, msg, read_claims, send, settle

from memspine import Engine
from memspine.store.events import MemoryEvent

HOME = "Where does Ravi live"


async def _say(eng: Engine, *texts: str, by: str = "Ravi", together: bool = False) -> list[object]:
    """One message a minute, each its own window unless ``together``."""
    turns = [msg(f"{by}-{n}", by, t, f"2026-03-01T09:{n:02d}Z") for n, t in enumerate(texts)]
    out: list[object] = []
    for batch in [turns] if together else [[turn] for turn in turns]:
        out += await send(eng, batch)
    await settle(eng)
    return out


async def _homes(eng: Engine) -> dict[str, str]:
    found = by_predicate(await claims(eng, superseded=True), "resides_in")
    return {f"{c.subject} {c.object}": c.status for c in found}


@pytest.mark.parametrize("together", [False, True])
@pytest.mark.parametrize(
    "text",
    [
        "Actually, I live in Lisbon, not Porto.",
        "Correction: I live in Lisbon.",
        "Sorry, it's Lisbon, not Porto.",
        "I meant Lisbon, not Porto.",
        "Oh sorry, I meant Lisbon, not Porto, sorry.",
    ],
)
async def test_a_correction_closes_the_wrong_home_as_never_true(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str, together: bool
) -> None:
    eng = await boot(monkeypatch, tmp_path / "c.db")
    try:
        _, fix = await _say(eng, "I live in Porto.", text, together=together)
        after = {"Ravi Porto": "superseded", "Ravi Lisbon": "active"}
        assert await _homes(eng) == after
        for record in await eng.list_records("a"):
            if "Porto" in record.content and record.memory_type == "semantic":
                assert record.valid_to == record.valid_from
                assert "disputed" not in record.tags
        assert await read_claims(eng, HOME) == ["Ravi resides_in Lisbon"]
        between = datetime(2026, 3, 1, 9, 0, 30, tzinfo=UTC)
        assert "Ravi resides_in Porto" not in await read_claims(eng, HOME, as_of=between)
        await eng.rebuild()
        assert await _homes(eng) == after
        await eng.forget(fix.record_id, namespace="a", hard=True)  # type: ignore[attr-defined]
        assert await _homes(eng) == {"Ravi Porto": "active"}
    finally:
        await eng.stop()


@pytest.mark.parametrize(
    ("texts", "homes"),
    [
        (  # two homes known: nobody says which one was wrong
            ("I live in Porto.", "I live in Faro.", "Correction: I live in Lisbon."),
            {"Ravi Porto": "active", "Ravi Faro": "active", "Ravi Lisbon": "active"},
        ),
        (  # the value it takes back is not the known one
            ("I live in Porto.", "Sorry, it's Lisbon, not Braga."),
            {"Ravi Porto": "active"},
        ),
        (  # "it" may be the meeting
            ("I live in Porto.", "The meeting is in Porto.", "Sorry, it's Lisbon, not Porto."),
            {"Ravi Porto": "active"},
        ),
        (  # known gap: a text to translate is still read as a new fact, but it ends none
            ("I live in Porto.", "Translate: Actually, I live in Lisbon, not Porto."),
            {"Ravi Porto": "active", "Ravi Lisbon": "active"},
        ),
        (("I live in Porto.", "Actually, I love jazz."), {"Ravi Porto": "active"}),
    ],
)
async def test_a_doubtful_correction_closes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    texts: tuple[str, ...],
    homes: dict[str, str],
) -> None:
    eng = await boot(monkeypatch, tmp_path / "d.db")
    try:
        await _say(eng, *texts, together=True)
        assert await _homes(eng) == homes
    finally:
        await eng.stop()


async def test_nobody_corrects_what_another_person_said(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "o.db")
    try:
        await _say(eng, "I live in Porto.")
        await _say(eng, "Actually, I live in Lisbon, not Porto.", by="Mia")
        assert await _homes(eng) == {"Ravi Porto": "active", "Mia Lisbon": "active"}
    finally:
        await eng.stop()


async def _send(eng: Engine, *turns: tuple[str, str, str], **extra: str) -> list[object]:
    """``(sender, text, time)``, each message in a window of its own."""
    out: list[object] = []
    for n, (by, text, at) in enumerate(turns):
        role = "assistant" if by == "Bot" else "user"
        last = extra if n == len(turns) - 1 else {}
        out += await send(eng, [msg(f"m-{n}", by, text, f"2026-{at}Z", role=role, **last)])
    await settle(eng)
    return out


@pytest.mark.parametrize("fix", ["Sorry, it's Lisbon, not Porto.", "I meant Lisbon, not Porto."])
@pytest.mark.parametrize(
    "between",
    [
        ("Ravi", "The meeting is in Porto."),
        ("Ravi", "My sister moved to Porto."),
        ("Ravi", "What is the biggest city in the north?"),
        ("Mia", "The match is in Porto."),
        ("Bot", "The meeting is in Porto."),
        ("Bot", "Nice. Where do your parents live?"),
    ],
)
async def test_it_may_be_what_was_said_in_between(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fix: str, between: tuple[str, str]
) -> None:
    eng = await boot(monkeypatch, tmp_path / "b.db")
    try:
        await _send(
            eng,
            ("Ravi", "I live in Porto.", "03-01T09:00"),
            (*between, "03-01T09:01"),
            ("Ravi", fix, "03-01T09:02"),
        )
        assert (await _homes(eng))["Ravi Porto"] == "active"
        assert "Ravi Lisbon" not in await _homes(eng)
    finally:
        await eng.stop()


@pytest.mark.parametrize("reply", [False, True])
async def test_a_correction_after_an_answer_or_as_a_reply(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reply: bool
) -> None:
    eng = await boot(monkeypatch, tmp_path / "r.db")
    try:
        between = ("Ravi", "The meeting is in Porto.") if reply else ("Bot", "Thanks, noted!")
        await _send(
            eng,
            ("Ravi", "I live in Porto.", "03-01T09:00"),
            (*between, "03-01T09:01"),
            ("Ravi", "Sorry, it's Lisbon, not Porto.", "03-01T09:02"),
            **({"reply_to": "m-0"} if reply else {}),
        )
        assert await _homes(eng) == {"Ravi Porto": "superseded", "Ravi Lisbon": "active"}
    finally:
        await eng.stop()


@pytest.mark.parametrize(
    ("text", "wrong"),
    [("Actually, I live in Lisbon, not Porto.", False), ("Correction: I live in Lisbon.", True)],
)
async def test_long_after_the_fact_only_a_named_mistake_was_never_true(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str, wrong: bool
) -> None:
    eng = await boot(monkeypatch, tmp_path / "l.db")
    try:
        await _send(eng, ("Ravi", "I live in Porto.", "03-01T09:00"), ("Ravi", text, "09-01T09:00"))
        assert await _homes(eng) == {"Ravi Porto": "superseded", "Ravi Lisbon": "active"}
        [porto] = [r for r in await eng.list_records("a") if r.content == "Ravi resides_in Porto"]
        assert (porto.valid_to == porto.valid_from) is wrong
    finally:
        await eng.stop()


@pytest.mark.parametrize(("said", "wrong"), [("03-01T09:05", True), ("09-01T09:00", False)])
async def test_a_correction_that_arrives_first_still_counts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, said: str, wrong: bool
) -> None:
    eng = await boot(monkeypatch, tmp_path / "f.db")
    try:
        await _send(
            eng,
            ("Ravi", "Actually, I live in Lisbon, not Porto.", said),
            ("Ravi", "I live in Porto.", "03-01T09:00"),
        )
        assert await _homes(eng) == {"Ravi Lisbon": "active", "Ravi Porto": "superseded"}
        [porto] = [r for r in await eng.list_records("a") if r.content == "Ravi resides_in Porto"]
        assert (porto.valid_to == porto.valid_from) is wrong
    finally:
        await eng.stop()


async def test_a_corrected_move_went_nowhere_wrong(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "m.db")
    try:
        _, fix = await _send(
            eng,
            ("Ravi", "I moved from Porto to Lisbon.", "03-01T09:00"),
            ("Ravi", "Actually, I live in Braga, not Lisbon.", "03-01T09:01"),
        )
        assert not by_predicate(await claims(eng), "move_destination")
        assert (await _homes(eng))["Ravi Braga"] == "active"
        await eng.forget(fix.record_id, namespace="a", hard=True)  # type: ignore[attr-defined]
        assert [c.object for c in by_predicate(await claims(eng), "move_destination")] == ["Lisbon"]
        assert (await _homes(eng))["Ravi Lisbon"] == "active"
    finally:
        await eng.stop()


@pytest.mark.parametrize("cut", ["never", "at the note", "at the end"])
async def test_without_the_correction_the_move_is_what_ended_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cut: str
) -> None:
    eng = await boot(monkeypatch, tmp_path / "w.db")
    try:
        _, fix, move = await _send(
            eng,
            ("Ravi", "I live in Porto.", "03-01T09:00"),
            ("Ravi", "Actually, I live in Lisbon, not Porto.", "03-01T09:01"),
            ("Ravi", "I moved to Faro.", "05-01T09:00"),
        )
        if cut != "never":
            real = eng._append_and_project

            async def broken(event: MemoryEvent) -> object:
                note = event.payload.get("marker") == "correction_restore_waiting"
                record = event.payload.get("record") or {}
                end = record.get("content") == "Ravi resides_in Porto"
                if note if cut == "at the note" else end:
                    raise RuntimeError("cut")
                return await real(event)

            monkeypatch.setattr(eng, "_append_and_project", broken)
            with contextlib.suppress(RuntimeError):
                await eng.forget(fix.record_id, namespace="a", hard=True)  # type: ignore[attr-defined]
            monkeypatch.setattr(eng, "_append_and_project", real)
            await eng.stop()
            eng = await boot(monkeypatch, tmp_path / "w.db")
        await eng.forget(fix.record_id, namespace="a", hard=True)  # type: ignore[attr-defined]
        assert await _homes(eng) == {"Ravi Porto": "superseded", "Ravi Faro": "active"}
        [porto] = [r for r in await eng.list_records("a") if r.content == "Ravi resides_in Porto"]
        assert porto.valid_to == datetime(2026, 5, 1, 9, tzinfo=UTC)
        await eng.rebuild()
        await eng.forget(move.record_id, namespace="a", hard=True)  # type: ignore[attr-defined]
        assert await _homes(eng) == {"Ravi Porto": "active"}
    finally:
        await eng.stop()
