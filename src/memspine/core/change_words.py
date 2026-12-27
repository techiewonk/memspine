"""Words that say a home or job changed, for the write path and for erasing (ADR-103, ADR-107).

Pure, English only (RM-188)."""

from __future__ import annotations

import re

__all__ = ["one_more", "states_change", "tells_a_move"]

_I_MOVED = r"\bI(?:['\u2019]ve| have)? (?:just |recently |finally )?(?:moved|relocated)"
_MOVED = re.compile(rf"{_I_MOVED} to\b", re.IGNORECASE)
_FROM_TO = re.compile(rf"{_I_MOVED} from\b[^.!?;]{{1,80}}? to\b", re.IGNORECASE)
_BOTH = re.compile(
    r"\b(?:also|too|as well|besides|second (?:home|house|flat|apartment|job)|part[- ]time)\b",
    re.IGNORECASE,
)


def one_more(sentence: str) -> bool:
    """The sentence names one home or job more, not another one."""
    return _BOTH.search(sentence) is not None


def states_change(sentence: str) -> bool:
    """The sentence says the speaker moved, without saying it is one home more."""
    return _MOVED.search(sentence) is not None and not one_more(sentence)


def tells_a_move(sentence: str) -> bool:
    """:func:`states_change`, or "I moved from X to Y"."""
    return states_change(sentence) or (
        _FROM_TO.search(sentence) is not None and not one_more(sentence)
    )
