"""G25 (plan v3.2, W14) and ADR-106: a user's "forget that" said in dialogue. Rules only.

"Please forget what I said about my ex", "forget that I live in Porto", "don't remember my
address", "delete that from your memory". :func:`split_request` separates the request from the rest
of the message, so "forget that I live in Porto, I moved to Lisbon" still tells where the user
lives now. :func:`forget_target` names what to forget; it is empty when the request only points
back ("forget that", "forget what I just said").

Only a request to the assistant counts. "I always forget my keys", "don't forget I like tea",
"did you forget that I called?", "forget it" and "delete that file" ask for nothing here.
"""

from __future__ import annotations

import re

__all__ = ["forget_target", "forget_targets", "is_forget_request", "split_request"]

_SAID = r"(?:what|everything|anything|the things?) I(?:'ve| have)?(?: just)? (?:said|told you|wrote|mentioned)"
#: What a request to forget names, right after the verb: my own things or what I said.
_MINE = rf"(?:{_SAID}|(?:that |about )?my\b|(?:that )?I(?:'m|'ve|'d|'ll)?\b|(?:that )?we(?:'re|'ve)?\b|about me\b)"
#: A request that only points back at what was just said: nothing follows it in its clause.
_BACK = r"(?:that|this)(?: (?:please|again|now))?(?=\s*(?:[.!?,;:\n]|$))"
#: The start of a request: a new sentence, or a short opening ("ok, ", "no, actually, ").
_OPENING = r"(?:ok(?:ay)?|hey|hi|no|oh|sorry|actually|well|please|and|also|so|alright|now)"
_START = rf"(?:^|(?<=[.!?;\n]))[\s\"'(]*(?:{_OPENING}[,!.]?\s+)*(?:(?:can|could|would|will) you (?:please |kindly )?|please |kindly |just )*"
_REQUEST = re.compile(
    _START + r"(?P<request>"
    rf"forget (?:{_MINE}|{_BACK}|that (?:he|she|they|(?-i:[A-Z])\w+)\b|about (?!it\b|that\b|this\b|the\b)\w+)"
    rf"|(?:don't|do not|never|please don't) (?:remember|store|save|record|memori[sz]e) (?:{_MINE}|{_BACK})"
    rf"|stop (?:remembering|storing|saving|recording|using|bringing up|mentioning) (?:{_MINE}|{_BACK})"
    rf"|(?:delete|erase|remove|wipe) (?:{_SAID}|(?:that|this|it|my|the|what)\b[^.!?;\n]*?"
    r"\bfrom (?:your |the )?memor(?:y|ies))"
    r")",
    re.IGNORECASE,
)
#: The request ends with its sentence, or where the user goes on to say something new.
_CLAUSE_END = re.compile(
    r"[.!?;\n]|,\s*(?=(?:(?:and|but|because|since|as|now)\s+)?(?:I|we|my|it|he|she|they|let's)\b)"
    r"|\s+(?=(?:but|because)\s)|,(?=\s)(?<=\bthat,)|,(?=\s)(?<=\bthis,)",
    re.IGNORECASE,
)
_ABOUT = re.compile(rf"^.*?{_SAID}(?: about| regarding|:)?\s*", re.IGNORECASE)
_VERB = re.compile(
    r"^\s*(?:forget|(?:don't|do not|never|please don't) \w+|stop (?:bringing up|\w+)"
    r"|delete|erase|remove|wipe)\b\s*(?:about\b\s*)?(?:(?:that|this|it)\b[\s:]*)?",
    re.IGNORECASE,
)
_FROM_MEMORY = re.compile(r"\s*\bfrom (?:your |the )?memor(?:y|ies)\b.*$", re.IGNORECASE)
_FILLER = re.compile(r"\b(?:please|again|now|just|earlier|before|ok|okay)\b", re.IGNORECASE)


def _plain(text: str) -> str:
    """Typographic apostrophes as ``'``; the length stays the same, so offsets hold."""
    return text.replace("\u2019", "'").replace("\u2018", "'")


def is_forget_request(text: str) -> bool:
    """True when ``text`` asks the assistant to forget or stop using something."""
    return _REQUEST.search(_plain(text)) is not None


def _clauses(text: str) -> tuple[list[str], str]:
    """The request clauses of ``text`` and what is left without them."""
    plain = _plain(text)
    requests: list[str] = []
    rest: list[str] = []
    at = 0
    while (match := _REQUEST.search(plain, at)) is not None:
        end = _CLAUSE_END.search(plain, match.end())
        stop = end.end() if end is not None else len(text)
        rest.append(text[at : match.start()])
        requests.append(text[match.start("request") : stop].strip(" ,;\n"))
        at = stop
    if not requests:
        return [], text
    rest.append(text[at:])
    left = " ".join(part.strip() for part in rest if part.strip())
    return requests, re.sub(r"^(?:and|but|because|since|as)\s+", "", left).strip(" ,;")


def split_request(text: str) -> tuple[str, str]:
    """``(request, rest)``: the words that ask to forget, and what else the message says.
    ``("", text)`` when there is no request."""
    requests, rest = _clauses(text)
    return " ".join(requests), rest


def _named(request: str) -> str:
    plain = _plain(request)
    named = _FROM_MEMORY.sub("", plain)
    named = _ABOUT.sub("", named) if _ABOUT.search(named) else _VERB.sub("", named)
    named = named.strip(" .,!?:;\"'")
    return named if _FILLER.sub("", named).strip(" .,") else ""


def forget_targets(text: str) -> list[str]:
    """What each request of ``text`` names ("my old address", "I live in Porto"); an empty string
    for a request that only points back at what was just said."""
    requests, _ = _clauses(text)
    return [_named(request) for request in requests or [text]]


def forget_target(text: str) -> str:
    """:func:`forget_targets` as one text."""
    return "; ".join(target for target in forget_targets(text) if target)
