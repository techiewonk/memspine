"""ADR-106 (PRIV-02): take one person out of what other people said.

Their own messages and the facts about them are deleted elsewhere
(``trust.pipeline.erasure.erase_subject``). This module is the pure part: which records are the
person's, and how their name leaves a stored record or a logged event that stays."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from memspine.store.events import fingerprint_payload
from memspine.store.records import MemoryRecord
from memspine.trust.erasure import LINKS_KEY

__all__ = ["REMOVED_PERSON", "Person", "person_of"]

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
        "rose",
        "ruby",
        "sandy",
        "skip",
        "sky",
        "sue",
        "summer",
        "violet",
        "will",
    ]
)
#: Values the application chose to address rows by; changing one would split a conversation.
_KEYS = frozenset(
    {
        "record_id", "namespace", "group_id", "parents", "source_id", "message_id", "marker",
        "session_id", "conversation_id", "content_fingerprint", "memory_type", "write_id",
        "window_id", "member_record_ids", "evolve_to",
    }
)  # fmt: skip
#: Perspective tags: the value is a person.
_PERSON_TAG = re.compile(r"^(?:spk|sub|ask|addr):(?P<who>.*)$", re.DOTALL)


def _norm(name: object) -> str:
    return " ".join(str(name).split()).casefold()


@dataclass(frozen=True)
class Person:
    """The person to erase: every name they go by (their id among them)."""

    names: frozenset[str]
    _pattern: re.Pattern[str] = field(repr=False, compare=False)

    def is_(self, name: object) -> bool:
        return name is not None and _norm(name) in self.names

    def named_in(self, text: str | None) -> bool:
        return bool(text) and self._pattern.search(str(text)) is not None

    def owns(self, record: MemoryRecord) -> bool:
        """Said by the person, about the person, or seen by nobody else."""
        source = record.source
        sender = (source.message or {}).get("sender")
        sender = sender if isinstance(sender, Mapping) else {}
        own_id = sender.get("id")
        people = record.axes.participants
        return (
            self.is_(record.entity)
            or self.is_(source.principal)
            or self.is_(record.axes.speaker)
            or (self.is_(own_id) if own_id is not None else self.is_(sender.get("name")))
            or (bool(people) and all(self.is_(who) for who in people))
        )

    def without(self, text: str) -> str:
        return self._pattern.sub(REMOVED_PERSON, text)

    def _moved(self, text: str, at: int) -> int:
        """Where position ``at`` of ``text`` is after the name was replaced."""
        shift = 0
        for match in self._pattern.finditer(text):
            if match.start() >= at:
                break
            shift += len(REMOVED_PERSON) - (min(match.end(), at) - match.start())
            if match.end() > at:
                break
        return at + shift

    def scrub(self, node: Any, texts: Mapping[str, str]) -> bool:
        """Take the person out of ``node`` (a record or event payload) in place; True when it
        changed. ``texts`` holds the old text of each record whose text changes: evidence ranges
        that point into it are moved."""
        changed = False
        if isinstance(node, dict):
            changed = self._scrub_evidence(node, texts)
            before = node.get("content")
            for key, value in node.items():
                if key in _KEYS:
                    continue
                if isinstance(value, str):
                    if (clean := self.without(value)) != value:
                        node[key] = clean
                        changed = True
                else:
                    changed |= self.scrub(value, texts)
            if isinstance(before, str) and node["content"] != before:
                self._new_text(node)
            delta = node.get("set")
            if node.get("record_id") in texts and isinstance(delta, dict):
                changed |= delta.pop("content_zstd", None) is not None  # the old text, compressed
            snapshot = node.get("record")
            if (
                isinstance(snapshot, dict)
                and snapshot.get("record_id") in texts
                and node.get(LINKS_KEY)
            ):
                node[LINKS_KEY] = []  # each link holds a fingerprint of a name
                changed = True
        elif isinstance(node, list):
            kept = [item for item in node if not self._names_only(item)]
            if len(kept) != len(node):
                node[:] = kept
                changed = True
            for i, item in enumerate(node):
                if isinstance(item, str):
                    if (clean := self.without(item)) != item:
                        node[i] = clean
                        changed = True
                else:
                    changed |= self.scrub(item, texts)
        return changed

    def _names_only(self, item: object) -> bool:
        """An entry of a list of people, or a tag that names one: it goes, nothing takes its place."""
        if not isinstance(item, str):
            return False
        tag = _PERSON_TAG.match(item)
        return self.is_(tag["who"] if tag else item)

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


def person_of(subject: str, records: Iterable[MemoryRecord]) -> Person:
    """``subject`` (an id or a name) with the names its messages were sent under.

    A first name on its own counts too, unless another sender of the space has it."""
    wanted = _norm(subject)
    if not wanted:
        raise ValueError("subject must not be empty")
    senders: dict[str, set[str]] = {}
    for record in records:
        sender = (record.source.message or {}).get("sender")
        if isinstance(sender, Mapping) and sender.get("id") is not None:
            names = senders.setdefault(_norm(sender["id"]), set())
            if sender.get("name"):
                names.add(" ".join(str(sender["name"]).split()))
    ids = {wanted} if wanted in senders else set()
    if not ids:  # given by name: only a name that one sender has points at that sender
        having = {who for who, names in senders.items() if wanted in map(_norm, names)}
        ids = having if len(having) == 1 else set()
    names = {" ".join(subject.split()), *ids, *(n for who in ids for n in senders[who])}
    others = {
        _norm(part)
        for who, theirs in senders.items()
        if who not in ids
        for name in (who, *theirs)
        for part in (name, name.split()[0])
    }
    names |= {
        first
        for name in list(names)
        if len(first := name.split()[0]) > 1 and _norm(first) not in others
    }
    parts = []
    for name in sorted(names, key=lambda n: (-len(n), n)):
        body = r"\s+".join(re.escape(word) for word in name.split())
        if _norm(name) in _ALSO_WORDS:
            word = name.split()[0]
            parts.append(rf"(?-i:{re.escape(word.capitalize())}|{re.escape(word.upper())})")
        else:
            parts.append(body)
    return Person(
        names=frozenset(map(_norm, names)),
        _pattern=re.compile(rf"(?<!\w)(?:{'|'.join(parts)})(?!\w)", re.IGNORECASE),
    )
