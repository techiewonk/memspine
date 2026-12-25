"""When a rule fact happened, read from the words next to it; when it was said stays apart.

``I moved to Porto last year`` said on 2 May 2026 happened in 2025, at year precision. The date
is read only when the words mark a change or a start (moved, started, got, graduated, since ...)
and the time phrase touches the value or opens the sentence, so a date of another clause is never
borrowed. The date itself comes from the shared resolver (:func:`resolve_text`), which never
claims a finer precision than was written. A date after the message is not used. Pure; no clock.
"""

from __future__ import annotations

import re
from datetime import datetime, tzinfo

from memspine.derive.information.check.temporal_stage import (
    find_explicit,
    find_relative,
    resolve_text,
)
from memspine.schemas.durable.temporal import TemporalRef

__all__ = ["DATED_ATTRIBUTES", "phrase_ref", "split_stated_date"]

#: Rule slots whose value can start at a stated time. A liking has no such start.
DATED_ATTRIBUTES = frozenset(
    {"home", "job", "employer", "education", "pets", "activities", "relationship_status"}
)
_CHANGE = re.compile(
    r"\bI\b.*\b(?:moved|relocated|started|began|joined|got|adopted|graduated|took up|taken up|"
    r"picked up)\b[^.!?;\n]*$",
    re.IGNORECASE,
)
_ONGOING = re.compile(r"\bI(?:['\u2019]ve| have) [^.!?;\n]*$", re.IGNORECASE)
_LEAD = r"(?:back in|in|on|since|during|around|about)"
#: "in September": a time, but without a year it stays text.
_MONTH_ONLY = re.compile(
    r"in (?:january|february|march|april|may|june|july|august|september|october|november|"
    r"december)",
    re.IGNORECASE,
)
_CLAUSE = re.compile(r"[.,!?;:()\n]|\b(?:and|but|because|so|which|when|after|before)\b", re.I)


def _phrase(text: str) -> str | None:
    """``text`` when all of it is one time phrase (with an optional preposition), else None."""
    body = " ".join(text.split()).strip(" ,")
    if not body or len(body) > 40:
        return None
    if _MONTH_ONLY.fullmatch(body):
        return body
    bare = re.sub(rf"^{_LEAD}\s+", "", body, flags=re.IGNORECASE)
    for form in dict.fromkeys((body, bare)):
        found = find_explicit(form, whole=True) or find_relative(form, whole=True)
        if found is None:
            continue
        rest = " ".join(form.lower().split()).replace(found.matched.strip().lower(), "", 1)
        if re.fullmatch(rf"\s*(?:{_LEAD}|the)?\s*", rest):
            return body
    return None


def phrase_ref(phrase: str, *, said_at: datetime | None, zone: tzinfo | None) -> TemporalRef:
    """The event start ``phrase`` states. It stays plain text when it cannot be resolved: no
    aware source time, no year given, or a date later than the message."""
    text = " ".join(phrase.split()).strip(" ,")
    if said_at is None or zone is None:
        return TemporalRef(text=text, basis="none")
    bare = re.sub(rf"^{_LEAD}\s+", "", text, flags=re.IGNORECASE)
    local = said_at.astimezone(zone)
    found = resolve_text(
        [(text, True), (bare, True)],
        turn_time=local,
        window_time=None,
        session_anchor=None,
        tz=zone,
    )
    if found is None or found.ref.at is None or found.ref.at > said_at:
        return TemporalRef(text=text, basis="none")
    return found.ref.model_copy(update={"text": text})


def _leading(clause: str) -> str | None:
    """The time phrase at the start of ``clause``, longest first."""
    words = clause.split()
    for n in range(min(6, len(words)), 0, -1):
        if (found := _phrase(" ".join(words[:n]))) is not None:
            return found
    return None


def split_stated_date(sentence: str | None, value: str) -> tuple[str, str | None]:
    """``(value without its date, time phrase)`` for a rule value found in ``sentence``."""
    at = sentence.casefold().find(value.casefold()) if sentence else -1
    if sentence is None or at < 0:
        return value, None
    before = sentence[:at]
    tail = sentence[at + len(value) :]
    cut = _CLAUSE.search(tail.lstrip(" ,"))
    after = tail.lstrip(" ,")[: cut.start() if cut else None]
    ongoing = _ONGOING.search(before) is not None and "since" in f"{value} {after}".lower().split()
    if _CHANGE.search(before) is None and not ongoing:
        return value, None
    words = value.split()
    for i in range(1, len(words)):  # the longest trailing phrase that is only a time
        if (found := _phrase(" ".join(words[i:]))) is not None:
            return " ".join(words[:i]), found
    if (found := _leading(after)) is not None:
        return value, found
    opening = re.split(r"\bI\b", before, maxsplit=1)[0]
    return value, _phrase(opening) if opening.strip() else None
