"""ADR-106 (PRIV-02): take one person out of what other people said.

Their own messages and the facts about them are deleted elsewhere
(``trust.pipeline.erasure.erase_subject``). This module is the pure part: who the person is, which
records are theirs, and how their name leaves a stored record or a logged event that stays."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from memspine.exceptions import ConflictError
from memspine.store.events import fingerprint_payload
from memspine.store.records import MemoryRecord
from memspine.store.visibility_policy import audience_key, written_by
from memspine.trust.erasure import LINKS_KEY

__all__ = ["REMOVED_PERSON", "Person", "person_of", "senders_of"]

#: What stands where the name stood. No fact is ever made from a text that holds it.
REMOVED_PERSON = "[removed person]"

#: Names that are also everyday words: only the capitalised form is the name.
_ALSO_WORDS = frozenset(
    [
        "amber",
        "april",
        "art",
        "august",
        "autumn",
        "bill",
        "chase",
        "daisy",
        "dawn",
        "dean",
        "drew",
        "faith",
        "frank",
        "gene",
        "grace",
        "grant",
        "guy",
        "hope",
        "ivy",
        "jack",
        "joy",
        "june",
        "lily",
        "mark",
        "max",
        "may",
        "miles",
        "nick",
        "pat",
        "pearl",
        "penny",
        "pierce",
        "ray",
        "rich",
        "rob",
        "robin",
        "rose",
        "ruby",
        "sandy",
        "skip",
        "sky",
        "sue",
        "summer",
        "violet",
        "will",
        "page",
        "price",
        "young",
        "long",
        "king",
        "baker",
        "cook",
        "hunter",
        "love",
        "best",
        "rice",
        "stone",
        "wood",
        "brown",
        "green",
        "black",
        "white",
        "gray",
        "field",
        "banks",
        "bush",
        "case",
        "church",
        "cross",
        "day",
        "ford",
        "forest",
        "gold",
        "hill",
        "lane",
        "park",
        "pope",
        "power",
        "river",
        "sharp",
        "short",
        "small",
        "star",
        "street",
        "winter",
    ]
)
#: Names spelled like a grammar word: capitalised, and not where a sentence starts.
_GRAMMAR = frozenset(
    [
        "a",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "but",
        "by",
        "can",
        "do",
        "for",
        "go",
        "had",
        "has",
        "he",
        "her",
        "him",
        "his",
        "how",
        "in",
        "is",
        "it",
        "its",
        "me",
        "my",
        "no",
        "not",
        "of",
        "on",
        "or",
        "our",
        "out",
        "she",
        "so",
        "than",
        "that",
        "the",
        "then",
        "they",
        "this",
        "to",
        "too",
        "up",
        "us",
        "was",
        "we",
        "who",
        "why",
        "you",
    ]
)
#: Ids that say what a sender is, not who.
_ROLES = frozenset(
    [
        "user",
        "users",
        "assistant",
        "system",
        "tool",
        "operator",
        "admin",
        "guest",
        "owner",
        "private",
        "public",
        "shared",
        "default",
        "anonymous",
        "unknown",
        "member",
        "agent",
        "bot",
        "customer",
        "client",
        "me",
        "self",
        "human",
        "person",
        "name",
        "group",
        "team",
    ]
)
#: Fields that hold words or a name. Everything else is a code, a time or an id of the store.
_TEXT_KEYS = frozenset(
    {
        "content", "text", "quote", "surface", "surface_text", "name", "display_name", "entity",
        "speaker", "subject", "object", "principal", "addressee", "asker", "caption", "note",
        "notes", "reason", "title", "summary", "description", "value", "label", "alias",
        "canonical_name", "source_family", "sender_id", "assertion_owner_id", "author", "owner_id", "principal_id",
        "attribute", "query", "task", "raw", "sentence",
        "excerpt", "index_text", "actor", "metadata", "history", "extras", "participants", "aliases", "names",
    }
)  # fmt: skip
#: Fields that address rows or name a kind: never touched, even inside a text field.
_KEYS = frozenset(
    {
        "record_id", "namespace", "group_id", "parents", "source_id", "message_id", "marker",
        "session_id", "conversation_id", "content_fingerprint", "memory_type", "write_id",
        "window_id", "member_record_ids", "evolve_to", "role", "kind", "status", "tier", "channel",
        "visibility", "predicate", "prompt_version", "input_fingerprints", "fingerprint_sha256",
    }
)  # fmt: skip
#: Fields that hold a person, by id or by name.
_PERSON_KEYS = frozenset(
    {
        "entity", "speaker", "subject", "principal", "addressee", "asker", "source_family",
        "sender_id", "assertion_owner_id", "author", "owner_id", "principal_id", "actor",
        "participants", "aliases", "names", "sender",
    }
)  # fmt: skip
_TITLES = frozenset(
    [
        "dr",
        "mr",
        "mrs",
        "ms",
        "miss",
        "mx",
        "prof",
        "sir",
        "madam",
        "lady",
        "lord",
        "phd",
        "md",
        "jr",
        "sr",
        "ii",
        "iii",
        "esq",
    ]
)
#: Perspective tags: the value is a person.
_PERSON_TAG = re.compile(r"^(?:spk|sub|ask|addr|written_by):(?P<who>.*)$", re.DOTALL)
#: Tags whose value is a code of the store.
_CODE_TAG = re.compile(r"^(?:visibility|predicate|kind|role|pii|idem|window|message_id|src):")
_TIME = re.compile(r"^\d{4}-\d{2}(?:-\d{2})?(?:[T ][\d:.+Z-]*)?$")
_GAP = r"[\s_.\-]+"


def _norm(name: object) -> str:
    return " ".join(str(name).split()).casefold()


def _words(name: object) -> list[str]:
    """The words of a name, without a title: "Dr. Ana Silva" is Ana Silva."""
    words = [w for w in re.split(_GAP, str(name).strip()) if w]
    return [w for w in words if w.casefold().strip(",") not in _TITLES] or words


def _text_id(name: str) -> bool:
    """An id people may use as a name: ``ana``, ``ana.silva``; not ``12``, ``u7`` or ``user``."""
    return (
        len(name) > 1
        and re.search(r"[^\W\d_]", name) is not None
        and (len(name) > 5 or re.search(r"\d", name) is None)
        and _norm(name) not in _ROLES
    )


@dataclass(frozen=True)
class Person:
    """The person to erase: their sender ids, and every name they go by."""

    ids: frozenset[str]
    names: frozenset[str]
    _pattern: re.Pattern[str] | None = field(repr=False, compare=False)

    def is_(self, name: object) -> bool:
        return name is not None and _norm(name) in self.names | self.ids

    def _hits(self, text: str) -> Iterable[re.Match[str]]:
        if self._pattern is None:
            return ()
        return (m for m in self._pattern.finditer(text) if m["keep"] is None)

    def named_in(self, text: str | None) -> bool:
        return bool(text) and next(iter(self._hits(str(text))), None) is not None

    def wrote(self, sender: object) -> bool:
        if not isinstance(sender, Mapping):
            return False
        return _norm(sender["id"]) in self.ids if sender.get("id") else self.is_(sender.get("name"))

    def owns(self, record: MemoryRecord) -> bool:
        """Said by the person, about the person, or seen by nobody else."""
        policy, *viewers = audience_key(record)
        return (
            self.is_(record.entity)
            or self.is_(record.source.principal)
            or _norm(record.axes.speaker or "") in self.ids
            or self._writes(record)
            or self.wrote((record.source.message or {}).get("sender"))
            or (policy != "owner_shared" and bool(viewers) and self.ids.issuperset(viewers))
        )

    def _writes(self, record: MemoryRecord) -> bool:
        """Their note. One they share with others goes only when it names them."""
        writers = written_by(record.tags)
        if self.ids.isdisjoint(writers):
            return False
        return writers <= self.ids or self.named_in(record.content)

    def without(self, text: str) -> str:
        if self._pattern is None:
            return text
        return self._pattern.sub(lambda m: m[0] if m["keep"] is not None else REMOVED_PERSON, text)

    def _moved(self, text: str, at: int) -> int:
        """Where position ``at`` of ``text`` is after the name was replaced."""
        shift = 0
        for match in self._hits(text):
            if match.start() >= at:
                break
            shift += len(REMOVED_PERSON) - (min(match.end(), at) - match.start())
        return at + shift

    def scrub(
        self,
        node: Any,
        texts: Mapping[str, str],
        *,
        skip: Collection[str] = (),
        in_text: bool = False,
        of_people: bool = False,
    ) -> bool:
        """Take the person out of ``node`` (a record or event payload) in place; True when it
        changed. Only fields that hold words or people change, never an id, a code or a time.
        ``texts`` holds the old text of each record whose text changes: evidence ranges that point
        into it are moved. Records in ``skip`` stay whole: they still say who the person is."""
        changed = False
        if isinstance(node, dict):
            if skip and (node.get("record_id") in skip or self._holds(node, skip)):
                return False
            changed = self._scrub_evidence(node, texts)
            before = node.get("content")
            sender = node.get("sender")
            if isinstance(sender, dict) and self.wrote(sender) and sender.get("id"):
                sender["id"] = REMOVED_PERSON
                changed = True
            role = node.get("role")
            if not in_text and isinstance(role, str) and self.actor(role) != role:
                node["role"] = "user"  # ``correct(actor="ana")`` stores the actor as the role
                changed = True
            for key in list(node):
                value = node[key]
                if (key in _KEYS and not in_text) or (key == "sender" and not self._was(value)):
                    continue  # what another sender is called is theirs, also when it is the same
                words = in_text or key in _TEXT_KEYS
                if isinstance(value, str):
                    if (key in _PERSON_KEYS and _norm(value) in self.ids) or self._is_id(value):
                        clean = REMOVED_PERSON
                    else:
                        clean = self._clean(value) if words else value
                    if clean != value:
                        node[key] = clean
                        changed = True
                else:
                    changed |= self.scrub(
                        value, texts, skip=skip, in_text=words, of_people=key in _PERSON_KEYS
                    )
                if in_text and (renamed := self._clean(str(key))) != key:
                    node[renamed] = node.pop(key)
                    changed = True
            if isinstance(before, str) and node["content"] != before:
                self._new_text(node)
            delta = node.get("set")
            if node.get("record_id") in texts and isinstance(delta, dict):
                changed |= delta.pop("content_zstd", None) is not None  # the old text, compressed
            if self._holds(node, texts) and node.get(LINKS_KEY):
                node[LINKS_KEY] = []  # each link holds a fingerprint of a name
                changed = True
        elif isinstance(node, list):
            kept = [item for item in node if not self._names_only(item, of_people)]
            if len(kept) != len(node):
                node[:] = kept
                changed = True
            for i, item in enumerate(node):
                if isinstance(item, str):
                    if not _CODE_TAG.match(item) and (clean := self._clean(item)) != item:
                        node[i] = clean
                        changed = True
                else:
                    changed |= self.scrub(
                        item, texts, skip=skip, in_text=in_text, of_people=of_people
                    )
        return changed

    @staticmethod
    def _holds(node: dict[str, Any], ids: Collection[str]) -> bool:
        snapshot = node.get("record")
        return isinstance(snapshot, dict) and snapshot.get("record_id") in ids

    def _clean(self, text: str) -> str:
        return text if _TIME.match(text) else self.without(text)

    def _is_id(self, value: str) -> bool:
        """A whole value that is the person's id and can hardly be anything else."""
        return _norm(value) in self.ids and _norm(value) in self.names

    def _was(self, sender: object) -> bool:
        return self.wrote(sender) or (
            isinstance(sender, Mapping) and sender.get("id") == REMOVED_PERSON
        )

    def actor(self, name: str) -> str:
        """The ``actor`` of a logged event."""
        return REMOVED_PERSON if self.is_(name) and _norm(name) not in _ROLES else name

    def _names_only(self, item: object, of_people: bool) -> bool:
        """An entry of a list of people, or a tag that names one: it goes, nothing takes its place."""
        if not isinstance(item, str):
            return False
        tag = _PERSON_TAG.match(item)
        if tag or of_people:
            return self.is_(tag["who"] if tag else item)
        return _norm(item) in self.names

    def _scrub_evidence(self, node: dict[str, Any], texts: Mapping[str, str]) -> bool:
        turn, span = node.get("turn"), node.get("span")
        if not isinstance(turn, dict) or not isinstance(span, dict):
            return False
        text = texts.get(str(turn.get("source_id")))
        if text is None:
            return False
        start, end = int(span.get("start") or 0), int(span.get("end") or 0)
        moved = self._moved(text, start), self._moved(text, end)
        span["start"], span["end"] = moved
        return moved != (start, end)

    @staticmethod
    def _new_text(snapshot: dict[str, Any]) -> None:
        if snapshot.get("content_fingerprint"):
            snapshot["content_fingerprint"] = fingerprint_payload({"content": snapshot["content"]})
        for sketch in ("simhash", "minhash_sig", "content_zstd"):
            if snapshot.get(sketch) is not None:
                snapshot[sketch] = None


def senders_of(messages: Iterable[object]) -> dict[str, set[str]]:
    """Sender id -> the names it wrote under, from stored message envelopes. A sender without an id
    is known by the name."""
    senders: dict[str, set[str]] = {}
    for message in messages:
        sender = message.get("sender") if isinstance(message, Mapping) else None
        if not isinstance(sender, Mapping):
            continue
        name = " ".join(str(sender.get("name") or "").split())
        key = _norm(sender.get("id") or name)
        if key and key != _norm(REMOVED_PERSON):
            senders.setdefault(key, set()).update({name} if name else ())
    return senders


def _resolve(subject: str, senders: Mapping[str, set[str]]) -> str | None:
    """The one sender ``subject`` means; None when no sender is meant (a person only talked about).
    Refused when it could be somebody else: an erase cannot be taken back."""
    wanted = _norm(subject)
    if wanted in senders:
        return wanted
    having = sorted(who for who, names in senders.items() if wanted in map(_norm, names))
    if not having:
        parts = set(map(str.casefold, _words(subject)))
        having = sorted(
            who
            for who, names in senders.items()
            if any(parts <= set(map(str.casefold, _words(name))) for name in (who, *names))
        )
        if having:
            raise ConflictError(
                f"{len(having)} sender(s) have this as a part of their name; nothing was erased. "
                "Give the sender id or the whole name"
            )
        return None
    if len(having) > 1:
        raise ConflictError(
            f"{len(having)} senders have this name; nothing was erased. Give the sender id"
        )
    return having[0]


def _one_word(name: str, *, word_like: bool = False) -> str:
    word = _norm(name)
    capital = rf"(?-i:{re.escape(name[:1].upper() + name[1:].lower())}|{re.escape(name.upper())})"
    if word in _GRAMMAR or word_like:
        return rf"(?<=[^\W\d_][ ,]){capital}|(?<=[^\W\d_], ){capital}"
    if word in _ALSO_WORDS or len(word) <= 2:
        return capital
    return re.escape(name)


def person_of(
    subject: str,
    senders: Mapping[str, set[str]],
    *,
    also: Iterable[str] = (),
    texts: Iterable[str] = (),
) -> Person:
    """The person ``subject`` (a sender id or a whole name) means.

    A first or last name alone counts too, unless another sender has it. An id that is no part of a
    name the person wrote under counts only where it is written like a name; when ``texts`` also
    use it as a word ("red"), not at the start of a sentence either. ``also`` holds more names to
    take out, such as a nickname, written in any way."""
    wanted = _norm(subject)
    if not wanted:
        raise ValueError("subject must not be empty")
    who = _resolve(subject, senders)
    ids = frozenset({who or wanted})
    spoken = set(senders[who]) if who is not None else {" ".join(subject.split())}
    known = {w.casefold() for name in spoken for w in (*_words(name), name)}
    only_id = who is not None and who not in known
    if isinstance(also, str):
        raise ValueError("names is a list of names, not one string")
    explicit = {" ".join(name.split()) for name in also if name.strip()}
    spoken |= explicit
    if _text_id(who or wanted):
        spoken.add(who or " ".join(subject.split()))
    others = {
        name for other, names in senders.items() if other != who for name in (other, *names) if name
    }
    taken = {w.casefold() for name in others for w in _words(name)} | {_norm(n) for n in others}
    if clash := sorted(n for n in explicit if _norm(n) in taken):
        raise ConflictError(f"{clash} also names somebody else; nothing was erased")
    whole = {name for name in spoken if len(_words(name)) > 1}
    single = {name for name in spoken if len(_words(name)) == 1}
    for name in whole:
        first, *_, last = _words(name)
        single.add(first)
        if len(last) > 2:
            single.add(last)
    single = {
        n
        for n in single
        if _norm(n) == who or (n.casefold() not in taken and _norm(n) not in _ROLES and len(n) > 1)
    }
    # Somebody else's longer name that contains one of these stays whole.
    ours = {w.casefold() for name in spoken for w in _words(name)}
    keep = [re.escape(REMOVED_PERSON)] + [
        _GAP.join(map(re.escape, _words(name)))
        for name in sorted(others, key=len, reverse=True)
        if len(_words(name)) > 1 and ours & {w.casefold() for w in _words(name)}
    ]
    parts = []
    for name in sorted(whole, key=len, reverse=True):
        first, *middle, last = _words(name)
        between = "".join(rf"(?:{_GAP}{re.escape(w)})?" for w in middle)
        parts.append(rf"{re.escape(first)}{between}(?:{_GAP}\w\b\.?)?{_GAP}{re.escape(last)}")
    for name in sorted(single, key=lambda n: (-len(n), n)):
        if name in explicit:
            parts.append(re.escape(name))
        elif only_id and _norm(name) == who:
            lower = re.compile(rf"(?<!\w){re.escape(_norm(name))}(?!\w)")
            capital = rf"(?-i:{re.escape(name[:1].upper() + name[1:])}|{re.escape(name.upper())})"
            # a name is also written with a capital inside a sentence; a word is not
            inside = re.compile(rf"(?<=[a-z,;] ){re.escape(name[:1].upper() + name[1:])}(?!\w)")
            texts = list(texts)
            used = any(lower.search(t) for t in texts) and not any(inside.search(t) for t in texts)
            parts.append(_one_word(name, word_like=True) if used else capital)
        else:
            parts.append(_one_word(name))
    pattern = (
        re.compile(
            rf"(?P<keep>(?:{'|'.join(keep)})(?!\w))|(?<![^\W_])(?:{'|'.join(parts)})(?![^\W_])",
            re.IGNORECASE,
        )
        if parts
        else None
    )
    return Person(
        ids=ids,
        names=frozenset(map(_norm, {*whole, *single})),
        _pattern=pattern,
    )
