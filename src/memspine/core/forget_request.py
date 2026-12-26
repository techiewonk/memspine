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
from collections.abc import Iterator

__all__ = [
    "EVERYTHING",
    "asks_about_own_message",
    "forget_target",
    "forget_targets",
    "is_forget_request",
    "split_request",
]

#: Personal data that can be named without "remember" or "memory" in the sentence.
_INFO = (
    r"(?:(?:user|nick|last|first|full|real|maiden|middle)? ?name|nickname|title|address(?:es)?|e-?mail|"
    r"(?:phone |mobile |account |card |id |passport |locker )?numbers?|birthday|birth date|"
    r"date of birth|age|salary|income|job|password|pin|(?:door |pin |zip |post)?codes?|location|"
    r"health|diagnosis|medication|weight|details|data|info(?:rmation)?|messages?|conversations?|"
    r"chats?|history|preferences?|secrets?|allerg(?:y|ies)|religion|politics)"
)
_SAID = r"(?:what|everything|anything|all|the things?) I(?:'ve| have)?(?: just)? (?:said|told you|wrote|mentioned)"
#: Everything there is: only as a whole sentence, "Forget everything, let's dance" is a figure of speech.
_ALL = (
    r"(?:(?:everything|all)(?: (?:about me|you know(?: about me)?|(?:that )?I(?:'ve| have)?(?: ever)? "
    r"(?:said|told you|wrote|mentioned)(?: (?:to )?you)?)(?: please)?(?=\s*(?:[.!]|$))"
    # bare, it is a figure of speech when more follows: "Forget everything! We won!"
    r"|(?: please)?(?=\s*[.!]*\s*$))"
    # "my browser history" and "my phone data" name a topic, not everything
    r"|(?:all )?(?:of )?my (?:(?:whole|entire|complete|full|saved|stored|personal|old|past) )?"
    r"(?:data|messages|chats|conversations|memories|(?:(?:chat|message|conversation) )?history)"
    r"(?:,? please)?(?=\s*(?:[.!?]|$)))"
)
#: "Delete my last message": the one before.
_LAST = r"my (?:last|previous) (?:message|note|sentence)\b"
#: "Forget I asked", "forget my manners": nothing is to be forgotten.
_IDIOM = r"(?!I (?:asked|said anything|mentioned it|brought it up)\b|my manners\b)"
_MY_THING = r"(?:about )?my\b"
#: What a request to forget names, right after the verb: my own things or what I said.
_MINE = (
    rf"{_IDIOM}(?:{_SAID}|{_ALL}|{_MY_THING}|(?:that )?I(?:'m|'ve|'d|'ll)?\b|(?:that )?we(?:'re|'ve)?\b"
    r"|about me\b|that my\b|(?:where|when|who|what|how|which|why)(?: (?:much|many|old))? (?:I|my|we)\b)"
)
#: The same for "don't save" and "stop using", which people also say about a bike or a laptop.
_MY_INFO = (
    rf"{_IDIOM}(?:{_SAID}|(?:that )I(?:'m|'ve|'d|'ll)?\b|that my\b|"
    rf"(?:about )?my (?:[\w'-]+ ){{0,3}}?{_INFO}\b)"
)
#: A request that only points back at what was just said: nothing follows it in its clause, and it
#: is no cheer ("Forget that! What a goal!").
_BACK = r"(?:that|this)(?: (?:please|again|now))?(?=\s*(?:[.?,;:\n]|!\s*$|$))"
#: The start of a request: a new sentence, or a short opening ("ok, ", "hi Sam, ", "btw ").
_OPENING = (
    r"(?:(?:hey|hi|hello)(?: (?-i:[A-Z])\w+)?|ok(?:ay)?|no|oh|sorry|actually|well|please|and|also|so|"
    r"alright|now|btw|by the way)"
)
_ASKING = (
    r"(?:(?:can|could|would|will) you (?:please |kindly )?|you (?:can|may|should|must) (?:now |please )?"
    r"|I(?: want| need|'d like| would like|'d love) you to (?:please )?|please |kindly |just )"
)
_START = rf"(?:^|(?<=[.!?;\n]))[\s\"'(]*(?:{_OPENING}[,!.]?\s+)*{_ASKING}*"
_REQUEST = re.compile(
    _START + r"(?P<request>"
    rf"forget (?:{_MINE}|{_BACK}|that (?:he|she|they|(?-i:[A-Z])\w+)\b)"
    rf"|(?:don't|do not|never|please don't) (?:remember|memori[sz]e) (?:{_MINE}|{_BACK})"
    rf"|(?:don't|do not|never|please don't) (?:store|save|record|keep) (?:{_MY_INFO}|{_BACK})"
    rf"|stop (?:remembering|storing|saving|recording|bringing up|mentioning) (?:{_MINE}|{_BACK})"
    rf"|stop using {_MY_INFO}"
    rf"|(?:delete|erase|remove|wipe) (?:{_LAST}|{_SAID}|{_ALL}|that I(?:'m|'ve|'d)?\b"
    rf"|(?:all )?my (?:[\w'-]+ ){{0,3}}?{_INFO}(?: please)?(?=\s*(?:[.!?,;\n]|$))"
    r"|(?:that|this|it|my|the|what|all|everything)\b[^.!?;\n]*?"
    r"\bfrom (?:your |the )?memor(?:y|ies)\b(?! (?:stick|card|drive|chip|foam)))"
    r")",
    re.IGNORECASE,
)
#: "Don't remember my PIN. Do you know it?": the user does not remember, and asks.
_ASKS_BACK = re.compile(
    r"^\W*(?:(?:do|can|could|would) you (?:know|remember|tell|remind|have|help)|what(?:'s| is| was)|"
    r"remind me|help me|tell me)\b",
    re.IGNORECASE,
)
_NOT_REMEMBER = re.compile(r"^(?:don't|do not) remember\b", re.IGNORECASE)
#: The request ends with its sentence, or where the user goes on to say something new.
_CLAUSE_END = re.compile(
    r"[.!?;\n]|,\s*(?=(?:(?:and|but|because|since|as|now)\s+)?(?:I|we|my|it|he|she|they|let's)\b)"
    r"|\s+(?=(?:but|because)\s)|,(?=\s)(?<=\bthat,)|,(?=\s)(?<=\bthis,)",
    re.IGNORECASE,
)
_ABOUT = re.compile(rf"^.*?{_SAID}(?: to you)?(?: about| regarding|:)?\s*", re.IGNORECASE)
_WHOLE = re.compile(rf"^\s*\w+ {_ALL}", re.IGNORECASE)
_JUST = re.compile(r"\bjust\b|\bwhat I\b|\bthe thing I\b|\banything I\b", re.IGNORECASE)
#: "my address and my phone number", "I live in Porto and that I work at Acme"
_AND = re.compile(
    r"\s*(?:,\s*(?:and\s+)?|\s+and\s+)(?=(?:that\s+)?(?:I|my|what|where|when|how|we)\b)",
    re.IGNORECASE,
)
#: What :func:`forget_targets` gives for "forget everything about me".
EVERYTHING = "*"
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


def _requests(plain: str) -> Iterator[re.Match[str]]:
    at = 0
    while (match := _REQUEST.search(plain, at)) is not None:
        at = match.end()
        if _NOT_REMEMBER.match(match.group("request")):
            end = _CLAUSE_END.search(plain, match.end())
            if end is not None and _ASKS_BACK.match(plain[end.end() - 1 :]):
                continue
            if re.search(r",\s*(?:can|could|do) you\b", plain[match.end() :]):
                continue
        yield match


def is_forget_request(text: str) -> bool:
    """True when ``text`` asks the assistant to forget or stop using something."""
    return next(_requests(_plain(text)), None) is not None


def _clauses(text: str) -> tuple[list[str], list[str]]:
    """The request clauses of ``text``, and what stands before the first, between and after them."""
    plain = _plain(text)
    requests: list[str] = []
    rest: list[str] = []
    at = 0
    for match in _requests(plain):
        if match.start() < at:
            continue
        end = _CLAUSE_END.search(plain, match.end())
        stop = end.end() if end is not None else len(text)
        rest.append(text[at : match.start()])
        requests.append(text[match.start("request") : stop].strip(" ,;\n"))
        at = stop
    if not requests:
        return [], [text]
    rest.append(text[at:])
    return requests, rest


def asks_about_own_message(text: str) -> bool:
    """ "My salary is 50. Don't store that." points at its own first part; "Forget that, I moved to
    Braga" points at the message before."""
    requests, rest = _clauses(text)
    return any(
        not _named(request) and "".join(rest[: n + 1]).strip() for n, request in enumerate(requests)
    )


def split_request(text: str) -> tuple[str, str]:
    """``(request, rest)``: the words that ask to forget, and what else the message says.
    ``("", text)`` when there is no request."""
    requests, parts = _clauses(text)
    if not requests:
        return "", text
    left = " ".join(part.strip() for part in parts if part.strip())
    left = re.sub(r"^(?:and|but|because|since|as)\s+", "", left).strip(" ,;")
    return " ".join(requests), left


def _named(request: str) -> str:
    plain = _plain(request)
    if re.match(rf"\s*\w+ {_LAST}", plain, re.IGNORECASE):
        return ""
    if _WHOLE.search(plain) and not _JUST.search(plain):
        return EVERYTHING
    named = _FROM_MEMORY.sub("", plain)
    named = _ABOUT.sub("", named) if _ABOUT.search(named) else _VERB.sub("", named)
    named = named.strip(" .,!?:;\"'")
    return named if _FILLER.sub("", named).strip(" .,") else ""


def forget_targets(text: str) -> list[str]:
    """What each request of ``text`` names ("my old address", "I live in Porto"); an empty string
    for a request that only points back at what was just said, :data:`EVERYTHING` for all of it."""
    requests, _ = _clauses(text)
    out: list[str] = []
    for request in requests or [text]:
        out.extend(
            re.sub(r"^that\s+(?=\w)", "", part, flags=re.IGNORECASE)
            for part in _AND.split(_named(request))
        )
    return out


def forget_target(text: str) -> str:
    """:func:`forget_targets` as one text."""
    return "; ".join(target for target in forget_targets(text) if target and target != EVERYTHING)
