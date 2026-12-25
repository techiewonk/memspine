"""Scenario 08 (RM-174): a fact keeps the day it was said and the time it happened."""

from __future__ import annotations

from pathlib import Path

import pytest
from scenario_harness import NS, boot, msg, send

from memspine.store.records import MemoryRecord

SAID = "2026-05-02T10:00:00+00:00"


async def _fact(eng: object, content: str) -> MemoryRecord:
    records = await eng.list_records(NS)  # type: ignore[attr-defined]
    return next(r for r in records if r.content == content)


@pytest.mark.parametrize(
    ("text", "content", "happened", "precision"),
    [
        ("I moved to Porto last year.", "maya resides_in Porto", "2025-01-01", "year"),
        ("I moved to Porto in May 2024.", "maya resides_in Porto", "2024-05-01", "month"),
        ("I have lived in Porto since 2021.", "maya resides_in Porto", "2021-01-01", "year"),
        ("I've worked at Acme since March 2023.", "maya employed_by Acme", "2023-03-01", "month"),
    ],
)
async def test_both_dates_are_kept(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    text: str,
    content: str,
    happened: str,
    precision: str,
) -> None:
    eng = await boot(monkeypatch, tmp_path / "m.db")
    try:
        await send(eng, [msg("m1", "maya", text, SAID)])
        for _ in range(2):  # the same after a rebuild from the log
            fact = await _fact(eng, content)
            assert fact.valid_from.date().isoformat() == happened
            assert fact.event_precision == precision
            assert fact.source_at is not None
            assert fact.source_at.date().isoformat() == "2026-05-02"
            await eng.rebuild()
    finally:
        await eng.stop()


async def test_an_undated_fact_says_its_date_is_inferred(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "m.db")
    try:
        await send(eng, [msg("m1", "maya", "I live in Porto.", SAID)])
        fact = await _fact(eng, "maya resides_in Porto")
        assert (fact.valid_from.date().isoformat(), fact.event_basis) == ("2026-05-02", "inferred")
    finally:
        await eng.stop()


async def test_an_old_move_never_ends_a_home_before_it_began(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "m.db")
    try:
        await send(eng, [msg("m1", "maya", "I live in Lisbon.", "2026-03-01T10:00:00+00:00")])
        await send(eng, [msg("m2", "maya", "I moved from Lisbon to Porto last year.", SAID)])
        old = await _fact(eng, "maya resides_in Lisbon")
        new = await _fact(eng, "maya resides_in Porto")
        assert old.status.value == "archived" and new.status.value == "activated"
        assert old.valid_to is not None and old.valid_to > old.valid_from
        assert (new.valid_from.year, new.event_precision) == (2025, "year")
    finally:
        await eng.stop()


@pytest.mark.parametrize(
    ("said", "month"),
    [
        ("2026-10-01T02:00:00+05:30", "2026-09-01"),  # still 30 September in UTC
        ("2026-09-30T20:30:00+00:00", "2026-08-01"),  # the same instant, said in UTC
        ("2026-09-30T22:00:00-07:00", "2026-08-01"),  # already 1 October in UTC
    ],
)
async def test_last_month_is_read_in_the_speakers_zone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, said: str, month: str
) -> None:
    eng = await boot(monkeypatch, tmp_path / "m.db")
    try:
        await send(eng, [msg("m1", "maya", "I moved to Porto last month.", said)])
        for _ in range(2):
            fact = await _fact(eng, "maya resides_in Porto")
            assert (fact.valid_from.date().isoformat(), fact.event_precision) == (month, "month")
            assert f"happened:{month[:7]}" in fact.tags
            await eng.rebuild()
    finally:
        await eng.stop()


@pytest.mark.parametrize(
    ("said", "tz", "kept", "month"),
    [
        ("2026-10-01T02:00:00+05:30", None, "+05:30", "2026-09"),  # extracted
        ("2026-09-30T20:30:00Z", "Asia/Kolkata", "Asia/Kolkata", "2026-09"),  # defined wins
        ("2026-10-01T02:00:00", "Europe/Berlin", "Europe/Berlin", "2026-09"),
        ("2026-10-01T02:00:00", None, None, "2026-09"),  # neither: +00:00
    ],
)
async def test_message_and_fact_keep_the_zone(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    said: str,
    tz: str | None,
    kept: str | None,
    month: str,
) -> None:
    eng = await boot(monkeypatch, tmp_path / "m.db")
    try:
        message = msg("m1", "maya", "I moved to Porto last month.", said)
        await send(eng, [{**message, "tz": tz} if tz else message])
        for _ in range(2):  # the same after a rebuild from the log
            records = await eng.list_records(NS)
            assert {r.source_tz for r in records} == {kept}
            fact = await _fact(eng, "maya resides_in Porto")
            assert f"happened:{month}" in fact.tags
            assert "said:2026-10-01" in fact.tags  # the sender's day, also when UTC says 30 Sept
            await eng.rebuild()
    finally:
        await eng.stop()
