"""The words that say a home changed."""

from __future__ import annotations

import pytest

from memspine.core.change_words import states_change, tells_a_move


@pytest.mark.parametrize(
    ("text", "changed", "moved"),
    [
        ("I moved to Lisbon.", True, True),
        ("I've recently relocated to Lisbon.", True, True),
        ("I moved from Porto to Lisbon.", False, True),
        ("I also moved to Lisbon.", False, False),
        ("I moved from Porto to Lisbon as well.", False, False),
        ("I live in Lisbon.", False, False),
        ("I moved from Porto. I want to rest.", False, False),
        ("Ana moved to Lisbon.", False, False),
    ],
)
def test_words(text: str, changed: bool, moved: bool) -> None:
    assert (states_change(text), tells_a_move(text)) == (changed, moved)
