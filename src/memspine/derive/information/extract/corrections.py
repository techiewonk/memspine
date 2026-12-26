"""RM-168 / ADR-107: "Actually, I live in Lisbon, not Porto". The known fact was wrong.

A correction is read only when it is the whole sentence and the message is the speaker's own,
with the same check as :mod:`~memspine.derive.information.extract.endings`: a wrong reading
removes a true fact, so doubt corrects nothing. Which known fact is meant is decided later,
against the store (``ResolvePart._resolve_corrections``)."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

from memspine.derive.information.extract.discourse_rules import _NAME, _fact, _note
from memspine.derive.information.extract.endings import _plain
from memspine.derive.information.extract.non_generative_facts import (
    OBJECT_TYPES,
    GroundedFactCandidate,
    UnresolvedFactCandidate,
    UnresolvedReason,
)
from memspine.schemas.durable.common import OwnerScope
from memspine.schemas.durable.evidence import Span
from memspine.store.records import MemoryRecord

__all__ = ["Correction", "corrected_fact", "corrections", "unresolved_correction"]


@dataclass(frozen=True)
class Correction:
    """``new`` holds instead of ``old`` (None: the one known value). ``predicate`` is None when
    the words do not name the kind of fact ("it's Lisbon, not Porto")."""

    predicate: str | None
    new: str
    old: str | None
    span: Span
    #: "I meant X, not Y"
    meant: bool = False
    #: the words say it was a mistake; "actually" long after the fact may be a change instead
    mistake: bool = False


_SEP = r"\s*[,:\u2013\u2014-]?\s+"
_STRONG = rf"(?:(?:oh|ah|sorry|oops|no){_SEP})?(?:correction|my mistake|I made a mistake){_SEP}"
_CUE = rf"(?:{_STRONG}|(?:(?:oh|ah|actually|sorry|oops|no|nope){_SEP}){{1,2}})"
_NEW = rf"(?P<new>{_NAME})"
_NOT = rf",? (?:and )?not (?:in |at |for )?(?P<old>{_NAME})"
_KINDS = (
    ("resides_in", "I live in"),
    ("employed_by", "I work (?:at|for)"),
    (
        "partner_of",
        r"my (?:wife|husband|partner|boyfriend|girlfriend)(?:['\u2019]s name is| is called| is named)",
    ),
)


def _whole(pattern: str) -> re.Pattern[str]:
    return re.compile(rf"\s*{pattern}(?:,? sorry)?\W*", re.IGNORECASE)


_NAMED = tuple((kind, _whole(rf"{_CUE}{verb} {_NEW}{_NOT}")) for kind, verb in _KINDS)
#: Without the old value: a girlfriend's name says nothing about a wife's, so no partners here.
_ONLY = tuple((kind, _whole(rf"{_STRONG}{verb} {_NEW}")) for kind, verb in _KINDS[:2])
_MISTAKE = re.compile(rf"\s*{_STRONG}", re.IGNORECASE)
_IT_IS = _whole(rf"{_CUE}(?:it['\u2019]s|it is) (?:in |at )?{_NEW}{_NOT}")
_MEANT = _whole(rf"(?:{_CUE})?I meant {_NEW},? (?:not|rather than) (?P<old>{_NAME})")
_AFTER = re.compile(r"\W*(?:I|I['\u2019]\w+|my|we|sorry)\b|\W*$", re.IGNORECASE)


def corrections(record: MemoryRecord) -> Iterator[Correction]:
    """The corrections ``record`` states, each as a whole sentence of the speaker's own."""
    for kind, pattern in (*_NAMED, *_ONLY, (None, _IT_IS), (None, _MEANT)):
        for match, span, _ in _plain(record, pattern, _AFTER):
            new, old = match["new"], match.groupdict().get("old")
            if old is None or old.casefold() != new.casefold():
                meant = pattern is _MEANT
                mistake = meant or _MISTAKE.match(match.group()) is not None
                yield Correction(kind, new, old, span, meant, mistake)


def corrected_fact(
    record: MemoryRecord, scope: OwnerScope, owner: str, found: Correction, predicate: str
) -> GroundedFactCandidate:
    """The value that holds, stated by the correction itself."""
    kind, entity_type = OBJECT_TYPES[predicate]
    fact = _fact(record, scope, owner, found.span, predicate=predicate, obj=found.new)
    return fact.model_copy(update={"object_kind": kind, "object_entity_type": entity_type})


def unresolved_correction(
    record: MemoryRecord, found: Correction, ambiguous: bool
) -> UnresolvedFactCandidate:
    reason: UnresolvedReason = (
        "correction_target_ambiguous" if ambiguous else "correction_target_not_found"
    )
    return _note(record, reason, "correction", found.new, found.span)
