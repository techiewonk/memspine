"""Does a new value replace the one already known? (RM-166, ADR-103, ADR-107)

It is asked for every kind of fact whose ``change`` rule in the vocabulary is ``one`` (home, job,
partner, ...) or ``fixed`` (birthplace).

The words decide first. "I moved to Y", "I left X for Y" and "no longer live in X" are a change;
"I also live in Y" is not. The newer fact, by when it happened, is then the current one and the
older one is history. A plain "I live in Y" does not say what became of X: that is ``unclear``,
for a decision model, and without a sure answer both facts stay and are flagged.

Pure: no storage, no clock, no model. English wording only (RM-188).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from memspine.schemas.durable.semantic import SemanticEnvelope
from memspine.schemas.durable.temporal import TemporalRef
from memspine.trust.claim_disputes import CHANGEABLE

__all__ = [
    "ASK_MODEL",
    "CHANGEABLE",
    "NOT_A_PLACE",
    "Outcome",
    "Stated",
    "judge",
    "leaves",
    "left_for",
    "only",
    "stated_of",
    "states_change",
]

#: The kinds the local model was asked about and checked on (ADR-105).
ASK_MODEL = frozenset({"resides_in", "employed_by"})

#: "I moved to Marketing" is a job move, not a home.
NOT_A_PLACE = frozenset(
    {
        "accounting", "customer support", "data science", "design", "engineering", "finance",
        "hr", "human resources", "it", "legal", "management", "marketing", "operations",
        "product", "qa", "research", "sales", "security", "support",
    }
)  # fmt: skip

#: ``replaces``: the new fact ends the known one. ``history``: the known one is newer.
#: ``both``: both hold. ``unclear``: the words do not say.
Outcome = Literal["replaces", "history", "both", "unclear"]

_MOVED = re.compile(
    r"\bI(?:['\u2019]ve| have)? (?:just |recently |finally )?(?:moved|relocated) to\b",
    re.IGNORECASE,
)
_NAME = r"(?-i:[A-Z][\w'-]*(?: [A-Z][\w'-]*){0,2})"
_LEFT_FOR = re.compile(
    rf"\bI(?:['\u2019]ve| have)? (?:just |recently )?(?:left|quit) (?P<old>{_NAME})"
    rf" (?:for|to join) (?P<new>{_NAME})\b",
    re.IGNORECASE,
)
_BOTH = re.compile(
    r"\b(?:also|too|as well|besides|second (?:home|house|flat|apartment|job)|part[- ]time)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Stated:
    """One home or job as somebody stated it."""

    value: str
    sentence: str
    said_at: datetime
    event: TemporalRef | None = None

    @property
    def dated(self) -> bool:
        return self.event is not None and self.event.at is not None

    @property
    def known_from(self) -> datetime:
        """The first moment it is known to hold: its stated start, else the day it was said."""
        return self.event.at if self.event is not None and self.event.at else self.said_at

    @property
    def latest_start(self) -> datetime:
        """The last moment it may have started: "last year" can mean December."""
        if self.event is None or self.event.at is None:
            return self.said_at
        days = {"year": 366, "month": 31, "week": 7, "day": 1}.get(str(self.event.precision), 0)
        return self.event.at + timedelta(days=days)


def stated_of(env: SemanticEnvelope, said: Callable[[str], datetime | None]) -> Stated | None:
    """The last statement ``env`` cites; None when a cited source is gone."""
    found: list[tuple[datetime, str]] = []
    for item in env.evidence:
        if item.role != "support" or item.turn is None:
            continue
        at = said(item.turn.source_id)
        if at is None:
            return None
        found.append((at, item.span.quote if item.span is not None and item.span.quote else ""))
    if not found or env.object is None:
        return None
    at, sentence = max(found)
    event = env.time.event
    return Stated(env.object.surface, sentence, at, event.start if event is not None else None)


def states_change(sentence: str) -> bool:
    """The sentence says the speaker moved, without saying it is one home more."""
    return _MOVED.search(sentence) is not None and _BOTH.search(sentence) is None


def leaves(sentence: str, value: str) -> bool:
    """The sentence says the speaker left ``value``."""
    name = re.escape(value)
    return (
        re.search(
            rf"\bI(?:['\u2019]ve| have)? (?:just |recently )?(?:left|quit) {name}\b"
            rf"|\bno longer (?:live|work|living|working) (?:in|at|for) {name}\b"
            rf"|\bnot (?:in |at |for )?{name} any ?more\b",
            sentence,
            re.IGNORECASE,
        )
        is not None
    )


def left_for(text: str) -> re.Match[str] | None:
    """ "I left X for Y": groups ``old`` and ``new``. Only the known facts tell what X is."""
    return _LEFT_FOR.search(text)


def judge(new: Stated, known: Stated) -> Outcome:
    """What ``new`` means for ``known``, from the words and the dates alone."""
    if new.said_at < known.said_at:
        # It arrived late. A move stated afterwards already ended it.
        moved_on = states_change(known.sentence) or leaves(known.sentence, new.value)
        return "history" if moved_on and new.known_from <= known.latest_start else "unclear"
    if leaves(new.sentence, known.value):
        return "replaces"
    if states_change(new.sentence):
        if new.latest_start >= known.known_from:
            return "replaces"
        # an old move: older than a home with a stated start, else the two do not fit
        return "history" if known.dated else "unclear"
    return "both" if _BOTH.search(new.sentence) else "unclear"


def only(outcomes: Sequence[Outcome]) -> Outcome:
    """One outcome for several known facts: a change that may end more than one is unclear."""
    if len(outcomes) == 1 or set(outcomes) == {"both"}:
        return outcomes[0]
    return "unclear"
