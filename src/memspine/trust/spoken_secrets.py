"""Secrets said in ordinary words: "my password is ...", "the door code is ...", "PIN 4821".

A value is taken only next to a cue word, and only when it looks like one, so "the password is easy
to forget" and "the zip code is 94107" stay whole. English only. A secret whose cue is in another
message ("The door code?" - "4821") is not found.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

__all__ = ["spoken_secrets"]

_NUMBER_WORD = r"(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)"
#: what may stand between the cue and its value: "for the wifi", "is now", ":", "changed to"
_ADVERBS = r"(?:(?:now|still|just|actually|always|currently|called)\s+)*"
_LINK = (
    r"(?:"
    # "... for the wifi is", "... of my laptop to": something must join the two
    r"(?:\s+(?:for|to|of|on|at)\s+[^.,;:=\n]{1,40}?"
    r"|\s+(?:that\s+)?(?:I|we)\s+(?:always\s+)?(?:use|have|set|chose|picked)"
    r"(?:\s+(?:for|on|at)\s+[^.,;:=\n]{1,40}?)?)?"
    r"(?:\s*(?:[:=]|->)\s*"
    rf"|(?:['\u2019]s|\s+(?:is|are|was|will be|should be|has been|have been))\s+{_ADVERBS}"
    r"(?:(?:changed|set|reset|updated|back)\s+to\s+|:\s*)?"
    r"|\s+(?:(?:changed|set|reset|updated)\s+)?(?:to|as)\s+)"
    # "PIN 4821": right after the cue
    r"|\s+)"
)
_LINKED = r"(?=['\u2019]s\b|\s*(?:[:=]|->|(?:that|i|we|for|to|of|on|at|is|are|was|will|should|has|have|now|as|changed)\b))"
_QUOTED = r"[\"'\u201c\u2018`](?P<quoted>[^\"'\u201c\u201d\u2018\u2019`\n]{3,64})[\"'\u201d\u2019`]"
_UNIT = r"(?!\s*-?\s*(?:characters?|chars|digits?|letters?|words?|lines?|files?|people|pages?|days?|weeks?|months?|years?|times|minutes?|hours?|%))"
_DIGITS = (
    rf"(?P<digits>(?:\d{{2,4}}(?:[ -]\d{{2,4}}){{1,4}}(?!\w)|\d(?: \d){{2,9}}(?!\w)|\d[\d#*-]{{2,15}}(?![\w/:%])"
    rf"|(?=[A-Za-z]*\d)[A-Za-z0-9]{{4,12}}(?!\w)|{_NUMBER_WORD}(?:[ -]{_NUMBER_WORD}){{2,9}}\b)){_UNIT}"
)
#: more codes of the same list: "1234-5678, 9876-5432 and 1111-2222"
_MORE = r"(?:(?:,? and |,? or |, )\d[\d-]{2,15}(?!\w))*"

#: "bus pass: monthly2024" is a ticket; "wifi pass: ..." is a password
_TICKETS = [
    "mountain",
    "bus",
    "ski",
    "boarding",
    "train",
    "rail",
    "tram",
    "metro",
    "travel",
    "day",
    "night",
    "week",
    "weekly",
    "month",
    "monthly",
    "year",
    "annual",
    "season",
    "hall",
    "gate",
    "visitor",
    "guest",
    "event",
    "festival",
    "concert",
    "backstage",
    "parking",
    "gym",
    "museum",
    "park",
    "press",
    "city",
    "free",
    "first",
    "second",
    "third",
    "next",
    "last",
    "each",
    "every",
    "this",
    "one",
]
_NO_TICKET = "".join(rf"(?<!\b{word} )" for word in _TICKETS)
_PASSWORD = rf"\b(?:pass ?words?|passwd|pass ?phrases?|pwd|pw(?=\s*(?:[:=]|is\b))|{_NO_TICKET}pass(?=\s*[:=]))(?![^\W_])"
_KEY = (
    r"\b(?:(?:api|secret|access|private|recovery|license|licence|encryption)[ _-]?keys?"
    r"|(?:access|auth|api|bearer|refresh)[ _-]?tokens?|client[ _-]?secret|(?:seed|recovery) ?phrase)\b"
)
_CODE_KIND = (
    r"(?:door|front door|back door|gate|garage|alarm|entry|entrance|access|security|safe|vault|lock|"
    r"locker|padlock|keypad|key ?box|building|elevator|unlock|verification|one[- ]time|otp|2fa|mfa|"
    r"two[- ]factor|authentication|log ?in|sign[- ]in|backup|recovery|voicemail|sim|puk|phone|screen|"
    r"bank|card|atm)"
)
_CODE_PLACE = r"(?:door|gate|garage|alarm|safe|vault|lock|locker|padlock|building|house|flat|apartment|office)"
#: a named code; "zip code", "error code" or "promo code" is not one
_CODE = (
    rf"(?:\b{_CODE_KIND} (?:pass)?(?:codes?|combination|combo)\b|\bpass ?codes?\b|\botp\b|\bcv[vc]2?\b"
    rf"|\b(?:code|combination|combo)(?= (?:for|to|of|on) (?:\w+(?:'s)? ){{0,3}}{_CODE_PLACE}\b))"
)
_PIN = r"\b(?:pins?|PINs?|Pins?)(?:[ -]?(?:codes?|numbers?|no\.?))?\b"
#: "the code is 482163": nothing says which code, so it needs four digits or more
_BARE_CODE = r"\b(?:the|my|our|your|his|her|their) (?:new )?code\b"

_AFTER_PASSWORD = re.compile(
    rf"(?i){_PASSWORD}{_LINK}(?:{_QUOTED}|(?P<token>[^\s\"'\u201c\u201d]{{3,64}}))"
)
_PHRASE = re.compile(
    rf"(?i){_PASSWORD}{_LINKED}{_LINK}(?P<phrase>[a-z]+(?:[ -][a-z]+){{2,11}})\s*(?=[.!?,;\n]|$)"
)
_AFTER_KEY = re.compile(rf"(?i){_KEY}{_LINK}(?:{_QUOTED}|(?P<token>[^\s\"'\u201c\u201d]{{6,200}}))")
_SEED = re.compile(
    rf"(?i)\b(?:seed|recovery) ?phrase\b{_LINKED}{_LINK}(?P<phrase>[a-z]+(?:[ ,]+[a-z]+){{5,24}})"
)
#: "My password is blue whale."
_TWO_WORDS = re.compile(
    rf"(?i)\bmy (?:[\w-]+ )?{_PASSWORD}(?:['\u2019]s| is)\s+(?:now\s+)?"
    r"(?P<phrase>[a-z]{3,} [a-z]{3,})\s*(?=[.!?;\n]|$)"
)
#: "I changed my password from OldBird1 to NewBird2"
_FROM_TO = re.compile(
    rf"(?i){_PASSWORD}\s+(?:for \w+ )?from\s+(?P<old>[^\s\"']{{4,64}})\s+to\s+(?P<new>[^\s\"']{{4,64}})"
)
#: "passwords: Alpha11 and Bravo22"
_LIST = re.compile(
    rf"(?i)\bpass ?words{_LINKED}{_LINK}"
    r"(?P<all>[^\s,;]{4,64}(?:(?:,? and |,? or |, )[^\s,;]{4,64})+)"
)
_SAFE_DIAL = re.compile(
    r"(?i)\bcombination\s*(?:[:=]|is|was)\s*(?P<list>(?=[\d-]*\d\d)\d{1,2}(?:-\d{1,2}){2,4})(?![\w-])"
)
#: "my api key is abcdefghijklmnop": no everyday word is that long
_KEY_LETTERS = re.compile(
    r"(?i)\b(?:api|access)[ _-]?(?:key|token)\s*(?:[:=]|is|was)\s*"
    r"(?P<token>[a-z]{16,200})(?=[.!?,;\s]|$)"
)
_AFTER_CODE = re.compile(rf"(?i)(?:{_CODE}){_LINK}(?:{_QUOTED}|(?P<list>{_DIGITS}{_MORE}))")
_AFTER_PIN = re.compile(rf"(?:{_PIN})(?i:{_LINK})(?i:{_QUOTED}|(?P<list>{_DIGITS}{_MORE}))")
_AFTER_BARE = re.compile(
    rf"(?i){_BARE_CODE}\s*(?:[:=]|is|was)\s*(?P<list>\d[\d#*-]{{3,11}}(?![\w/:%])){_UNIT}"
)
#: the value first: "4821 is my PIN", "use hunter2 as the password"
_BEFORE = re.compile(
    rf"(?i)(?<![\w.$])(?:{_QUOTED}|(?P<token>[^\s\"'\u201c\u201d,;]{{3,64}}))\s+(?:is|was|as)\s+"
    rf"(?:now\s+)?(?:the|my|our|your|his|her|their)\s+(?:\w+(?:'s)?\s+){{0,3}}?"
    rf"(?:(?P<word>{_PASSWORD})|{_CODE}|(?-i:{_PIN})|(?P<bare>code\b(?=\s*(?:[.!?,;\n]|$))))"
)

#: words that say something about a password; not a password
_ABOUT = frozenset(
    [
        "a",
        "an",
        "the",
        "my",
        "our",
        "your",
        "his",
        "her",
        "their",
        "its",
        "it",
        "this",
        "that",
        "these",
        "those",
        "there",
        "here",
        "what",
        "which",
        "who",
        "not",
        "no",
        "never",
        "too",
        "very",
        "so",
        "quite",
        "really",
        "also",
        "only",
        "on",
        "in",
        "at",
        "by",
        "from",
        "with",
        "for",
        "to",
        "of",
        "and",
        "or",
        "but",
        "if",
        "when",
        "because",
        "than",
        "about",
        "under",
        "over",
        "out",
        "up",
        "off",
        "easy",
        "hard",
        "weak",
        "strong",
        "simple",
        "complex",
        "wrong",
        "right",
        "correct",
        "incorrect",
        "valid",
        "invalid",
        "expired",
        "required",
        "needed",
        "necessary",
        "optional",
        "missing",
        "lost",
        "gone",
        "secret",
        "private",
        "safe",
        "secure",
        "unsafe",
        "insecure",
        "long",
        "short",
        "old",
        "new",
        "same",
        "different",
        "unique",
        "random",
        "empty",
        "blank",
        "case-sensitive",
        "fine",
        "good",
        "bad",
        "ok",
        "okay",
        "important",
        "ready",
        "available",
        "unknown",
        "public",
        "hidden",
        "broken",
        "enough",
        "unclear",
        "obvious",
        "personal",
        "temporary",
        "permanent",
        "default",
        "something",
        "anything",
        "nothing",
        "somewhere",
        "saved",
        "stored",
        "written",
        "kept",
        "mine",
        "yours",
        "ours",
        "password",
        "passwords",
        "pin",
        "code",
        "protected",
        "manager",
        "policy",
        "again",
        "now",
        "soon",
        "later",
        "today",
        "tomorrow",
        "yesterday",
        "yes",
        "please",
        "thanks",
        "reset",
        "someone",
        "everyone",
        "nobody",
        "both",
        "everywhere",
        "everything",
        "first",
        "last",
        "next",
        "security",
        "memory",
        "work",
        "home",
        "access",
        "i",
        "you",
        "we",
        "they",
        "he",
        "she",
        "how",
        "why",
        "where",
        "while",
        "then",
        "once",
        "can",
        "could",
        "would",
        "will",
        "should",
        "must",
        "may",
        "might",
        "do",
        "does",
        "did",
        "has",
        "have",
        "had",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "am",
        "expire",
        "refresh",
        "rotate",
        "change",
        "remember",
        "forget",
        "share",
        "protect",
        "known",
        "already",
        "still",
        "getting",
        "avoid",
    ]
)
_ABOUT_ENDINGS = ("ed", "ing", "able", "ible", "less", "ful")
#: Indian postal codes are called "PIN code" too: six digits, and no word about a lock or a card
_POSTAL_PIN = re.compile(r"(?i)\bpin ?codes?\b[^\d]{0,40}[1-9]\d{2} ?\d{3}$")
_LOCK_WORDS = re.compile(
    r"(?i)\b(?:door|gate|alarm|safe|lock|locker|card|bank|atm|phone|sim|debit|credit|unlock|log ?in|"
    r"account|app|upi)\b"
)

Span = tuple[int, int, str]


def _strong(token: str) -> bool:
    """Looks like a password whatever stands around it: a digit, a symbol or inner capitals."""
    if token.isdigit():
        return len(token) >= 4
    if not re.search(r"[A-Za-z]", token):
        return bool(re.search(r"\d", token)) and len(token) >= 4 and "/" not in token
    if token.startswith(("http://", "https://", "www.")):
        return False
    return bool(re.search(r"\d|[!@#$%^&*_+=~|<>]|[a-z][A-Z]", token))


def _trim(token: str) -> str:
    return token.rstrip(".,;:?)]}'")


def _plain_word(text: str, token: str, end: int) -> bool:
    """A normal word that ends its clause: "my password is swordfish."; not "is easy to guess"."""
    word = token.lower().rstrip("!")
    ends = re.match(r"[.!?,;:)\]]*\s*(?:$|\n|and\b|but\b|so\b|please\b)", text[end:]) or (
        text[end : end + 1] in {".", ",", ";", "!", "?"}
    )
    return bool(
        ends
        and re.fullmatch(r"[a-z][a-z-]{3,}", word)
        and word not in _ABOUT
        and not word.endswith(_ABOUT_ENDINGS)
    )


def _password_span(text: str, match: re.Match[str], *, linked: bool) -> Span | None:
    if match.group("quoted"):
        return (*match.span("quoted"), "password")
    start = match.start("token")
    token = _trim(match.group("token"))
    end = start + len(token)
    if not token or token.startswith("[REDACTED"):
        return None
    if re.match(rf"\s*(?!{_UNIT})\w", text[end:]) and token.isdigit():
        return None  # "the password is 1200 characters long"
    if _strong(token) or (linked and _plain_word(text, token, end)):
        return start, end, "password"
    return None


def _phrase_span(match: re.Match[str], kind: str) -> Span | None:
    words = re.split(r"[ ,-]+", match.group("phrase").lower())
    if any(w in _ABOUT - {"correct", "right", "random", "secret"} for w in words):
        return None
    return (*match.span("phrase"), kind)


def _code_span(text: str, match: re.Match[str]) -> Span | None:
    if match.group("quoted"):
        value = match.group("quoted")
        return (*match.span("quoted"), "code") if re.search(r"\d", value) else None
    if re.match(r"\d+x\d", match.string[match.start("list") :]):
        return None  # "1920x1080"
    year = re.fullmatch(r"(?:19|20)\d\d", match.group("list")) is not None
    cue = match.group(0)[: match.start("list") - match.start()].rstrip().lower()
    if year and cue.endswith(("building code", "pins")):
        return None  # "the building code 2021", "10 pins 2023"
    if _POSTAL_PIN.search(match.group(0)) and not _LOCK_WORDS.search(text):
        return None
    return (*match.span("list"), "code")


def _reversed_span(match: re.Match[str]) -> Span | None:
    kind = "password" if match.group("word") else "code"
    if re.match(
        r"\s+(?:in|of) (?:the|a|that) (?:\w+ )?(?:film|movie|book|game|story|show|series|play|novel)\b",
        match.string[match.end() :],
    ):
        return None  # "Friend was the password in the film"
    if match.group("quoted"):
        value = match.group("quoted")
        return (*match.span("quoted"), kind) if kind == "password" or value.isdigit() else None
    token = match.group("token")
    lowered = token.lower()
    if token.startswith("[REDACTED") or lowered in _ABOUT:
        return None
    if kind == "password":
        plain = re.fullmatch(r"[a-z]{4,}", lowered) and not lowered.endswith(_ABOUT_ENDINGS)
        return (*match.span("token"), kind) if _strong(token) or plain else None
    least = 4 if match.group("bare") else 3
    digits = re.fullmatch(rf"\d[\d#*-]{{{least - 1},15}}", token)
    return (*match.span("token"), kind) if digits else None


def spoken_secrets(text: str) -> Iterator[Span]:
    """``(start, end, kind)`` of every secret value said in words; spans may overlap."""
    if not re.search(
        r"(?i)pass|pwd|\bpw\b|recovery|\bpin|code|combination|combo|otp|cv[vc]|key|token|secret|seed",
        text,
    ):
        return
    found: list[Span | None] = []
    for match in _AFTER_PASSWORD.finditer(text):
        cue_end = re.match(rf"(?i){_PASSWORD}", match.group(0))
        linked = cue_end is not None and bool(
            re.match(rf"(?i){_LINKED}", match.group(0)[cue_end.end() :])
        )
        if cue_end is not None and cue_end[0].lower().endswith("words"):
            linked = False  # "my passwords: Netflix, ..." lists places; only a strong token counts
        found.append(_password_span(text, match, linked=linked))
    found.extend(_phrase_span(m, "password") for m in _PHRASE.finditer(text))
    found.extend(_phrase_span(m, "key") for m in _SEED.finditer(text))
    for match in _AFTER_KEY.finditer(text):
        span = _password_span(text, match, linked=False)
        found.append(None if span is None else (span[0], span[1], "key"))
    found.extend(_code_span(text, m) for m in _AFTER_CODE.finditer(text))
    found.extend(_code_span(text, m) for m in _AFTER_PIN.finditer(text))
    found.extend(
        (*m.span("list"), "code")
        for m in _AFTER_BARE.finditer(text)
        if not re.fullmatch(r"(?:19|20)\d\d", m["list"])  # "our code was 1998 when we wrote it"
    )
    for m in _TWO_WORDS.finditer(text):
        words = m["phrase"].lower().split()
        if not any(w in _ABOUT or w.endswith((*_ABOUT_ENDINGS, "ly")) for w in words):
            found.append((*m.span("phrase"), "password"))
    for m in _FROM_TO.finditer(text):
        for side in ("old", "new"):
            token = _trim(m[side])
            if _strong(token) and "pass" not in token.lower():  # "from LastPass to 1Password"
                found.append((m.start(side), m.start(side) + len(token), "password"))
    for m in _LIST.finditer(text):
        for part in re.finditer(r"[^\s,;]+", m["all"]):
            token = _trim(part[0])
            # "my passwords: Netflix, Hulu and HBO2" names places
            if len(token) >= 6 and _strong(token) and not token.startswith("[REDACTED"):
                start = m.start("all") + part.start()
                found.append((start, start + len(token), "password"))
    found.extend((*m.span("list"), "code") for m in _SAFE_DIAL.finditer(text))
    found.extend((*m.span("token"), "key") for m in _KEY_LETTERS.finditer(text))
    found.extend(_reversed_span(m) for m in _BEFORE.finditer(text))
    yield from (span for span in found if span is not None)
