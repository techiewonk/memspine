"""Transcript building and per-section validation of one window reply (pure functions)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from memspine.config import constants
from memspine.prompts.models import ExtractedEdge, WindowEpisode
from memspine.store.records import MemoryRecord
from memspine.workers.windows.types import _LINE_CHARS, _MISSING

#: ``write.window_extract`` -> the sections one window call fills.
SECTION_MODES: dict[str, tuple[str, ...]] = {
    "off": (),
    "facts": ("facts",),
    "facts_graph": ("facts", "edges"),
    "all": ("facts", "edges", "episode"),
}


_NAME_PREFIX = re.compile(r"^\s*([A-Z][\w'-]{1,30}(?: [A-Z][\w'-]{1,30})?):\s+\S")


# --- pure helpers (transcript, grounding, per-section validation) ---------------------------


def _speaker_label(record: MemoryRecord) -> str:
    for tag in record.tags:
        if tag.startswith("spk:") and tag[4:]:
            return tag[4:]
    return record.source.role or "speaker"


def build_transcript(records: Sequence[MemoryRecord]) -> tuple[str, list[str], list[str]]:
    """``(transcript, line texts, participants)`` of a window: ``[n] [YYYY-MM-DD] Speaker:
    text`` lines (1-based n). A turn whose text already starts with ``Name:`` keeps it;
    otherwise the speaker tag (else the role) is prefixed."""
    lines: list[str] = []
    texts: list[str] = []
    people: list[str] = []
    for n, record in enumerate(records, 1):
        flat = " ".join(record.content.split())[:_LINE_CHARS]
        match = _NAME_PREFIX.match(flat)
        if match:
            who, shown = match.group(1), flat
        else:
            who = _speaker_label(record)
            shown = f"{who}: {flat}"
        if who not in people:
            people.append(who)
        texts.append(shown)
        lines.append(f"[{n}] [{record.valid_from:%Y-%m-%d}] {shown}")
    return "\n".join(lines), texts, people


def _valid_lines(cited: Sequence[int], count: int) -> list[int]:
    return [n for n in dict.fromkeys(cited) if 1 <= n <= count]


@dataclass
class EdgesOutcome:
    edges: list[tuple[ExtractedEdge, list[int]]] = field(default_factory=list)
    returned: int = 0
    invalid: int = 0
    ungrounded: int = 0


def validate_edges(raw: object, count: int) -> EdgesOutcome | None:
    """The ``edges`` section: None unless a list. An edge needs all four text fields and at
    least one valid cited line (``turns``), else it is dropped."""
    if not isinstance(raw, list):
        return None
    out = EdgesOutcome(returned=len(raw))
    for item in raw:
        if not isinstance(item, dict):
            out.invalid += 1
            continue
        data = dict(item)
        data.setdefault("episode_indices", data.get("turns"))
        try:
            edge = ExtractedEdge.model_validate(data)
        except Exception:
            out.invalid += 1
            continue
        parts = (edge.src_entity, edge.rel, edge.dst_entity, edge.fact)
        if not all(p.strip() for p in parts) or any(
            len(p) > constants.MULTIVIEW_FIELD_MAX_CHARS * 4 for p in parts
        ):
            out.invalid += 1
            continue
        lines = _valid_lines(edge.episode_indices, count)
        if not lines:
            out.ungrounded += 1
            continue
        out.edges.append((edge, lines))
    return out


@dataclass
class EpisodeOutcome:
    episode: WindowEpisode | None = None
    lines: list[int] = field(default_factory=list)
    invalid: int = 0
    uncited: int = 0
    truncated: int = 0


def validate_episode(raw: object, count: int) -> EpisodeOutcome | None:
    """The ``episode`` section: None (failed closed) unless an object (a one-element list is
    unwrapped). An empty narrative is a valid "nothing to report"; a narrative over the cap is
    cut at a word; an episode citing no valid line is kept with the whole window as evidence."""
    if isinstance(raw, list) and len(raw) == 1:
        raw = raw[0]
    if raw is None or raw == "" or raw == []:
        return EpisodeOutcome()
    if not isinstance(raw, dict):
        return None
    out = EpisodeOutcome()
    try:
        episode = WindowEpisode.model_validate(raw)
    except Exception:
        out.invalid += 1
        return out
    if not episode.narrative:
        return out
    if len(episode.narrative) > constants.WINDOW_EPISODE_MAX_CHARS:
        cut = episode.narrative[: constants.WINDOW_EPISODE_MAX_CHARS]
        space = cut.rfind(" ")
        episode = episode.model_copy(
            update={"narrative": (cut[:space] if space > len(cut) // 2 else cut).rstrip()}
        )
        out.truncated += 1
    lines = _valid_lines(episode.turns, count)
    if not lines:
        out.uncited += 1
        lines = list(range(1, count + 1))
    out.episode = episode
    out.lines = lines
    return out


def _int_lines(value: object) -> list[int]:
    if not isinstance(value, list):
        return []
    return [n for n in value if isinstance(n, int) and not isinstance(n, bool)]


def split_batch_section(
    section: str, raw: object, spans: Sequence[tuple[int, int]]
) -> tuple[list[Any], int]:
    """Split the reply of a batched call into one reply per window (W2-05).

    ``spans[w] = (lines before window w, its line count)``: the batched transcript numbers lines
    on across the windows, so a cited line names exactly one window. Each item of a ``facts`` /
    ``edges`` list goes to the window all its cited lines fall in, with the citations renumbered
    to that window's own 1..n (so the item validator / :func:`validate_edges` check its span
    against that window's lines only). An item citing lines of two windows is dropped and counted
    (second value); one citing no valid line goes to the first window, where validation counts it
    once. A reply that is not a list goes to every window unchanged (each fails closed alone)."""
    if not isinstance(raw, list):
        return [raw for _ in spans], 0
    parts: list[list[Any]] = [[] for _ in spans]
    cross = 0

    def window_of(line: int) -> int | None:
        for w, (base, count) in enumerate(spans):
            if base < line <= base + count:
                return w
        return None

    for item in raw:
        if not isinstance(item, dict):
            parts[0].append(item)
            continue
        keys = [k for k in ("turns", "episode_indices", "lines") if k in item]
        cited = [n for k in keys for n in _int_lines(item[k])]
        owners = {w for n in cited if (w := window_of(n)) is not None}
        if len(owners) > 1:
            cross += 1
            continue
        if not owners:
            parts[0].append(item)
            continue
        w = owners.pop()
        base = spans[w][0]
        local = dict(item)
        for k in keys:
            local[k] = [n - base for n in _int_lines(item[k]) if window_of(n) == w]
        parts[w].append(local)
    return parts, cross


def split_batch_episodes(raw: object, spans: Sequence[tuple[int, int]]) -> list[Any]:
    """W2-06b: the ``episode`` section of a batched call is a list with one object per window block
    (``window`` = block number from 1; no ``window`` keys: by position). One reply per window, its
    ``turns`` renumbered to the window's own 1..n; a window with no object fails closed alone."""
    n = len(spans)
    if not isinstance(raw, list):
        return [raw for _ in spans]
    by_window: dict[int, Any] = {}
    positional = [e for e in raw if isinstance(e, dict) and "window" not in e]
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            continue
        w = entry.get("window")
        if isinstance(w, int) and not isinstance(w, bool) and 1 <= w <= n:
            by_window.setdefault(w - 1, entry)
        elif len(positional) == len(raw) == n:
            by_window.setdefault(i, entry)
    out: list[Any] = []
    for w, (base, count) in enumerate(spans):
        entry = by_window.get(w)
        if entry is None:
            out.append(_MISSING)
            continue
        local = {k: v for k, v in entry.items() if k != "window"}
        local["turns"] = [
            t - base for t in _int_lines(entry.get("turns")) if base < t <= base + count
        ]
        out.append(local)
    return out
