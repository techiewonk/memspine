"""REL-08: compare the facts in a saved memory with the facts HaluMem lists for a user.

No model decides. A listed fact counts as stored when one stored fact holds enough of its telling
words (all words but the user's name, function words, common verbs such as "lives" and the wording of
a change).
It is a count of words, so it is only good for comparing two versions of memspine.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

ENOUGH = 0.6
_CHANGE = re.compile(r"""\bfrom\s+['"]([^'"]+)['"]\s+to\s+['"]([^'"]+)['"]""")
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_PLAIN = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "by",
        "for",
        "from",
        "had",
        "has",
        "have",
        "he",
        "her",
        "his",
        "in",
        "into",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "she",
        "that",
        "the",
        "their",
        "they",
        "this",
        "to",
        "user",
        "was",
        "were",
        "which",
        "who",
        "will",
        "with",
        "updated",
        "changed",
        "status",
        "name",
        "user's",
        "s",
    ]
)


def words(text: str, without: Iterable[str] = ()) -> frozenset[str]:
    """The telling words of ``text``, without plain ones and those of ``without``."""
    drop = _PLAIN | {w.lower() for name in without for w in _WORD.findall(name)}
    return frozenset(w for w in (m.lower() for m in _WORD.findall(text)) if w not in drop)


def stored(store: Path) -> tuple[list[str], list[str]]:
    """The facts of a saved memory that are current, and those that have ended."""
    con = sqlite3.connect(f"file:{(store / 'memspine.db').as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT content, status, valid_to FROM memory_records WHERE memory_type = 'semantic'"
        ).fetchall()
    finally:
        con.close()
    now = [c for c, status, end in rows if status == "activated" and end is None]
    return now, [c for c, status, end in rows if not (status == "activated" and end is None)]


def _holds(facts: Sequence[frozenset[str]], wanted: frozenset[str]) -> bool:
    return bool(wanted) and any(len(wanted & f) / len(wanted) >= ENOUGH for f in facts)


def compare(
    points: Iterable[Mapping[str, Any]], facts: tuple[list[str], list[str]]
) -> dict[str, int]:
    """Counts over the listed facts: stored, wrongly stored, and changes that were followed."""
    points = list(points)
    names = {
        str(p["memory_content"]).split(" is ", 1)[1]
        for p in points
        if str(p.get("memory_content", "")).lower().startswith("user's name is ")
    }
    current = [words(f, names) for f in facts[0]]
    out = dict.fromkeys(
        ("listed", "stored", "not_to_store", "wrongly_stored", "changes", "new_value", "old_value"),
        0,
    )
    out["facts_current"], out["facts_ended"] = len(facts[0]), len(facts[1])
    for point in points:
        text = str(point.get("memory_content", ""))
        held = _holds(current, words(text, names))
        if point.get("memory_source") == "interference":
            out["not_to_store"] += 1
            out["wrongly_stored"] += held
            continue
        change = _CHANGE.search(text)
        if change is None:
            out["listed"] += 1
            out["stored"] += held
            continue
        out["changes"] += 1
        old, new = (words(value, names) for value in change.groups())
        out["new_value"] += _holds(current, new)
        out["old_value"] += _holds(current, old - new)
    return out


def origin_of(store: Path) -> dict[str, Any]:
    found: dict[str, Any] = json.loads((store / "eval_origin.json").read_text(encoding="utf-8"))
    return found
