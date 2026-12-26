"""What a message says is no longer so (RM-169, ADR-107): "I quit my job".

A wrong ending hides a true fact, so the whole sentence must be a plain statement by the
speaker: it starts with "I", or with a short opener ("Unfortunately, ..."), and nothing after it
takes it back. It opens the message (after a greeting or another ending), and what follows is the
speaker's own "I ..." too. Text the message only passes on (a pasted chat, a mail to write, a story) ends
nothing. Anything else is left to a decision model. English wordings only (RM-188).
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from memspine.core.rule_miner import asserted_match
from memspine.derive.information.extract.discourse_rules import (
    _MARK,
    _NAME,
    _WHEN,
    _fact,
    _note,
    _sentences,
    _span,
    event_ref,
)
from memspine.derive.information.extract.non_generative_facts import (
    OBJECT_TYPES,
    GroundedFactCandidate,
    UnresolvedFactCandidate,
)
from memspine.schemas.durable.common import OwnerScope
from memspine.schemas.durable.evidence import Span
from memspine.schemas.durable.temporal import TemporalRef
from memspine.store.records import MemoryRecord

__all__ = [
    "NOT_ANY_MORE",
    "ambiguous_ending",
    "ended_fact",
    "endings",
    "job_endings",
    "plain_attitudes",
    "plain_partners",
]

#: A sentence about a change of mind: never read as the opposite fact.
NOT_ANY_MORE = re.compile(r"\bno longer\b|\bany ?more\b|\bany longer\b", re.IGNORECASE)

_RECENT = "yesterday|today|this morning|this week|last week"
_DATED = _WHEN.removeprefix("(?P<when>").removesuffix(")")
_AGO = r"(?:a|an|one|two|three|four|five|six|\d+|a few) (?:day|week|month|year)s? ago"
_OPEN = (
    rf"(?:(?:(?P<pre>{_RECENT}|{_DATED}|{_AGO})|and|but|so|also|well|actually|unfortunately|sadly"
    r"|finally|luckily|update|fyi|by the way|hi|hello|hey)[,:!]? )*"
)
_HAVE = r"I(?:['\u2019]ve| have)? (?:(?:just|recently|finally|actually) )?"
_AM = r"I(?:['\u2019]m| am) "
_NOT = r"I (?:no longer|(?P<not>don['\u2019]t|do not)) (?:really )?"
_THING = r"(?P<v>[^.,!?;:()\n]{2,60}?)"
_ANY = r"(?P<any> any ?more| any longer)?"
_TIME = rf"(?:,? (?P<when>{_RECENT}|{_DATED}|{_AGO}))?"
_WHY = r"(?:,? (?:because|since) (?P<why>[^\n]*?))?"
_MORE = (
    r"(?:,? (?:because|since) (?P<why>[^\n]*?)|,? and (?:I (?:really )?(?:feel|miss|regret)\b[^,\n]*?"
    r"|I(?:['\u2019]m| am) (?:so |very |really )?(?:happy|sad|glad|relieved|proud|free)))?"
)


def _shape(core: str, tail: str = _MORE) -> re.Pattern[str]:
    return re.compile(rf"\s*{_OPEN}{core}{_ANY}{_TIME}{tail}\W*", re.IGNORECASE)


_ENDINGS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (predicate, _shape(core, _MORE if _NAME in core else _WHY))
    for predicate, core in (
        ("resides_in", rf"{_NOT}live in (?P<v>{_NAME})"),
        ("resides_in", rf"{_AM}(?:no longer|(?P<not>not)) living in (?P<v>{_NAME})"),
        ("resides_in", rf"{_HAVE}(?:stopped living in|moved out of) (?P<v>{_NAME})"),
        ("resides_in", rf"I used to live in (?P<v>{_NAME})"),
        ("employed_by", rf"{_NOT}work (?:at|for) (?P<v>{_NAME})"),
        ("employed_by", rf"{_AM}(?:no longer|(?P<not>not)) working (?:at|for) (?P<v>{_NAME})"),
        ("employed_by", rf"{_HAVE}(?:stopped working (?:at|for)|resigned from) (?P<v>{_NAME})"),
        ("employed_by", rf"{_HAVE}(?:quit|left|lost) my job (?:at|with) (?P<v>{_NAME})"),
        ("employed_by", rf"I used to work (?:at|for) (?P<v>{_NAME})"),
        ("partner_of", rf"{_HAVE}(?:broke|broken|split) up with (?P<v>{_NAME})"),
        ("partner_of", rf"{_AM}(?:no longer|(?P<not>not)) (?:with|married to) (?P<v>{_NAME})"),
        ("likes", rf"{_NOT}(?:like|love|enjoy) {_THING}"),
        ("likes", rf"{_HAVE}(?:stopped (?:liking|loving|enjoying)|lost interest in) {_THING}"),
        ("likes", rf"I used to (?:like|love|enjoy) {_THING}"),
        ("likes", rf"{_AM}(?:no longer|(?P<not>not)) into {_THING}"),
        ("dislikes", rf"{_NOT}(?:hate|dislike|mind) {_THING}"),
        ("has_goal", rf"{_NOT}(?:want|plan|intend) to {_THING}"),
    )
)
_JOB_ENDED = _shape(
    rf"(?:{_HAVE}(?:quit|lost|resigned from) my job"
    r"|I (?:was|got|have been) (?:just |recently )?(?:fired|sacked|laid off|made redundant)"
    r"|I (?:was|got) let go from my job)"
)
#: "I left my job at five" is a working day, and one resigns at chess too: these count only alone
#: or with a longer-ago date.
_JOB_LEFT = re.compile(
    rf"\s*{_OPEN}{_HAVE}(?:left my job|resigned)(?: (?P<when>last week|{_DATED}|{_AGO}))?\W*",
    re.IGNORECASE,
)
#: A reason that is about another time, or names somebody new ("because I joined Northwind").
_OTHER_REASON = re.compile(
    r"\d|\b(?:will|won['\u2019]t|going to|only|back|again|still|if|when)\b|\bsa(?:id|ys)\b"
    r"|(?-i:\b(?!I\b)[A-Z])|\b\w+day\b",
    re.IGNORECASE,
)
_GREET = r"(?:and|but|so|also|well|actually|honestly|hi|hello|hey|by the way),?"
_GREETING = re.compile(
    r"\W*(?:hi|hello|hey|good (?:morning|afternoon|evening)|thanks|thank you|(?:big |sad |some )?news"
    r"|update)(?: (?:all|everyone|there|again|you))?\W*",
    re.IGNORECASE,
)
#: The speaker goes on about themselves ...
_OWN_WORDS = re.compile(r"\W*(?:I|I['\u2019]\w+|my|we)\b|\W*$", re.IGNORECASE)
#: ... and neither takes it back nor asks for help with the text.
_TAKES_BACK = re.compile(
    r"\b(?:kidding|joking?|jokes?|almost|nearly|plan\w*|dream\w*|woke|pretend\w*|imagin\w*|not true"
    r"|wish|mean|meant|sa(?:y|id|ying)|sentence|phrase|text|translat\w*|correct\w*|grammar|writ\w*"
    r"|wrote|read|quot\w*|story|novel|character|game|again|back|still|changed my mind|will|going to"
    r"|never|mistake|at the time|line)\b|\?",
    re.IGNORECASE,
)


def _whole(pattern: re.Pattern[str], text: str, start: int, end: int) -> re.Match[str] | None:
    """``pattern`` when it is the whole sentence, without its closing mark; never a question."""
    if text[end - 1] == "?":
        return None
    while end > start and _MARK.match(text, end - 1):
        end -= 1
    return pattern.fullmatch(text, start, end)


def _opens(text: str, start: int, end: int) -> bool:
    """What may stand before an ending: a greeting, or another ending."""
    return _GREETING.fullmatch(text, start, end) is not None or any(
        _whole(p, text, start, end) for p in (*(p for _, p in _ENDINGS), _JOB_ENDED, _JOB_LEFT)
    )


#: "I hate chess", said plainly: only then does it end "I like chess".
_ATTITUDES = tuple(
    (
        predicate,
        re.compile(rf"\s*(?:{_GREET} )?I (?:really |now )?{verb} {_THING}(?: now)?{_WHY}\W*", re.I),
    )
    for predicate, verb in (
        ("likes", "(?:like|love|enjoy|adore)"),
        (
            "dislikes",
            "(?:hate|dislike|can['\u2019]t stand|cannot stand|don['\u2019]t like|do not like)",
        ),
    )
)
_FOR_NOW = re.compile(
    r"\b(?:to(?:day|night)|lately|sometimes|these days|right now|at the moment|this \w+|some \w+)\b",
    re.IGNORECASE,
)
_PARTNER = re.compile(
    rf"\s*(?:{_GREET} )?my (?:wife|husband|partner|boyfriend|girlfriend|fianc\u00e9e?|fiancee?)"
    rf"(?:['\u2019]s name is| is called| is named) (?P<v>{_NAME})\W*",
    re.IGNORECASE,
)
_ABOUT_THEM = re.compile(r"\W*(?:I|I['\u2019]\w+|my|we|s?he|they)\b|\W*$", re.IGNORECASE)
_NOT_NOW = re.compile(
    r"\b(?:died|dead|passed away|late|ex|broke|split|divorc\w*|separat\w*|left|used to|was|were"
    r"|no longer|not together|widow\w*|would be|first|second|third|made (?:her|him|them) up|caption"
    r"|(?:19|20)\d\d)\b",
    re.IGNORECASE,
)


def plain_attitudes(record: MemoryRecord) -> set[tuple[str, str]]:
    """``(likes | dislikes, thing)`` the message says plainly and not just for today."""
    if _FOR_NOW.search(record.content):
        return set()
    return {
        (predicate, " ".join(match["v"].split()).casefold())
        for predicate, pattern in _ATTITUDES
        for match, _, _ in _plain(record, pattern)
    }


def plain_partners(record: MemoryRecord) -> set[str]:
    """Who the speaker says their partner is now; a past or passed-on one is not read."""
    if _NOT_NOW.search(record.content):
        return set()
    return {m["v"].casefold() for m, _, _ in _plain(record, _PARTNER, _ABOUT_THEM)}


def _plain(
    record: MemoryRecord, pattern: re.Pattern[str], follows: re.Pattern[str] = _OWN_WORDS
) -> Iterator[tuple[re.Match[str], Span, TemporalRef | None]]:
    """The sentences that are nothing but the statement ``pattern`` reads, with their date."""
    text = record.content
    sentences = _sentences(text)
    for n, (start, end) in enumerate(sentences):
        if any(follows.match(text[a:b]) is None for a, b in sentences[n + 1 :]) or (
            _TAKES_BACK.search(text[end:])
        ):
            continue
        if not all(_opens(text, a, b) for a, b in sentences[:n]):
            continue
        match = _whole(pattern, text, start, end)
        if match is None or not asserted_match(text, match):
            continue
        groups = match.groupdict()
        if groups.get("not") and not groups.get("any"):
            continue  # "I don't like X" is a dislike, not a change
        if (value := groups.get("v")) and value.casefold() in text[end:].casefold():
            continue  # "I no longer live in Porto. I live in Porto."
        if _OTHER_REASON.search(groups.get("why") or ""):
            continue
        phrase = groups.get("when") or groups.get("pre")
        when = event_ref(phrase, record)
        recent = phrase is None or re.fullmatch(_RECENT, phrase, re.IGNORECASE)
        if not recent and (when is None or when.at is None):
            continue  # a date still to come, or one nobody can place
        end = match.end()
        lead = len(text[start:end]) - len(text[start:end].lstrip())
        words = re.compile(re.escape(text[start + lead : end].rstrip())).match(text, start + lead)
        span = _span(record, words) if words is not None else None
        if span is not None:
            yield match, span, when


def endings(record: MemoryRecord, scope: OwnerScope, owner: str) -> list[GroundedFactCandidate]:
    """The named facts the message ends: "I no longer live in Porto"."""
    return [
        ended_fact(record, scope, owner, span, predicate, match["v"], when)
        for predicate, pattern in _ENDINGS
        for match, span, when in _plain(record, pattern)
    ]


def job_endings(record: MemoryRecord) -> list[tuple[Span, TemporalRef | None]]:
    """ "I quit my job": the known facts must tell which one."""
    return [(s, w) for p in (_JOB_ENDED, _JOB_LEFT) for _, s, w in _plain(record, p)]


def ambiguous_ending(record: MemoryRecord, span: Span) -> UnresolvedFactCandidate:
    return _note(record, "ambiguous_ending", "employed_by", None, span)


def ended_fact(
    record: MemoryRecord,
    scope: OwnerScope,
    owner: str,
    span: Span,
    predicate: str,
    value: str,
    when: TemporalRef | None,
) -> GroundedFactCandidate:
    value = " ".join(value.split())
    fact = _fact(record, scope, owner, span, predicate=predicate, obj=value, event_start=when)
    kind = OBJECT_TYPES[predicate]
    return fact.model_copy(
        update={"polarity": "negative", "object_kind": kind[0], "object_entity_type": kind[1]}
    )
