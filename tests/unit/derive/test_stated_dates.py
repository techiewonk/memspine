"""When a rule fact happened is read from the words; when it was said is never lost."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from memspine.derive.information.extract.stated_dates import phrase_ref, split_stated_date

SAID = datetime(2026, 5, 2, 10, tzinfo=UTC)


@pytest.mark.parametrize(
    ("sentence", "value", "expected"),
    [
        ("I moved to Porto last year.", "Porto", ("Porto", "last year")),
        ("I moved to Porto in May 2024.", "Porto in May 2024", ("Porto", "in May 2024")),
        ("Last year I moved to Porto.", "Porto", ("Porto", "Last year")),
        ("I have lived in Porto since 2021.", "Porto", ("Porto", "since 2021")),
        ("I moved to Porto in September.", "Porto in September", ("Porto", "in September")),
        ("I moved to 5th Avenue in 2020.", "5th Avenue in 2020", ("5th Avenue", "in 2020")),
        # a date of another clause, or of no change at all, is never borrowed
        ("I moved to Porto and visited Rome last year.", "Porto", ("Porto", None)),
        ("I live in Porto.", "Porto", ("Porto", None)),
        ("I live near Studio 2020.", "Studio 2020", ("Studio 2020", None)),
    ],
)
def test_the_date_is_split_from_the_value(
    sentence: str, value: str, expected: tuple[str, str | None]
) -> None:
    assert split_stated_date(sentence, value) == expected


@pytest.mark.parametrize(
    ("phrase", "day", "precision"),
    [
        ("last year", "2025-01-01", "year"),
        ("last month", "2026-04-01", "month"),
        ("yesterday", "2026-05-01", "day"),
        ("in May 2024", "2024-05-01", "month"),
        ("since 2021", "2021-01-01", "year"),
    ],
)
def test_a_phrase_keeps_its_own_precision(phrase: str, day: str, precision: str) -> None:
    ref = phrase_ref(phrase, said_at=SAID, zone=UTC)
    assert ref.at is not None
    assert (ref.at.date().isoformat(), ref.precision, ref.text) == (day, precision, phrase)


@pytest.mark.parametrize("phrase", ["in September", "in 2030", "next year"])
def test_an_unknown_or_future_date_stays_text(phrase: str) -> None:
    ref = phrase_ref(phrase, said_at=SAID, zone=UTC)
    assert (ref.at, ref.basis, ref.text) == (None, "none", phrase)


def test_no_zone_no_date_and_the_speakers_day_counts() -> None:
    assert phrase_ref("last year", said_at=None, zone=None).at is None
    zone = timezone(timedelta(hours=9))  # already 1 January there
    late = datetime(2025, 12, 31, 20, tzinfo=UTC)
    ref = phrase_ref("last year", said_at=late, zone=zone)
    assert ref.at is not None and ref.at.year == 2025
