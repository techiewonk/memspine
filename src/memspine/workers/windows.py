"""W1: call 1 of the adaptive-window write (``write.window_extract``).

``docs/ENGINE_COMPARISON_AND_WRITE_PATH_DESIGN.html`` ("Decided design"): a store's turns are
cut into adaptive windows (:mod:`memspine.core.window`) and ONE structured ``window_extract``
call per window yields independent per-layer sections:

* ``facts``: atomic, dated, grounded facts (a verbatim ``span`` of a cited turn), deposited as
  semantic ``atomic_fact`` records through the mined-fact door (``parents`` = the cited turns,
  so the forget cascade, the firewall, the trust cap and the I72 liveness re-check all apply);
* ``edges``: typed entity relationships, handed to the sleep stage ``extract_graph`` (call 3),
  which resolves, invalidates and summarises them like its own extraction;
* ``episode``: a narrative fragment of the window, citing its turns.

Each section is validated on its own and fails closed alone: a malformed section is dropped and
counted, the others still land. Split mode turns the one call into two (facts+edges / episode)
when the JSON of the combined call keeps failing. Calls are cached by the window's text, so a
re-run on the same history is free.

Plain async step functions and one small manager; no runner imports (D-17). Nothing here reads
gold or a benchmark; the topic level is the store's own (see :class:`~memspine.core.window.
WindowSegmenter`).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Protocol
from uuid import uuid4

from memspine.config import constants
from memspine.core.window import (
    Window,
    WindowSettings,
    WindowTurn,
    estimate_tokens,
)
from memspine.derive.information.check import role_filter
from memspine.derive.information.check.temporal_stage import happened_label_for
from memspine.derive.information.envelope.compile import WindowLine
from memspine.derive.information.envelope.envelope_compiler import EnvelopeCompiler, storage_kind
from memspine.derive.information.envelope.envelope_stages import (
    EnvelopeStage,
    EnvelopeStageContext,
    run_envelope_stages,
)
from memspine.derive.information.envelope.items import (
    ItemsOutcome,
    ItemValidator,
    RepairAsk,
    process_items,
)
from memspine.derive.information.extract.gliner_mentions import (
    GlinerMentionError,
    bind_gliner_mentions,
)
from memspine.derive.information.extract.online_extractor import _flush_timeout
from memspine.derive.information.extract.prompt_context import PromptContextBuilder
from memspine.derive.knowledge.integration_stage import deposit_attribute as integration_attribute
from memspine.derive.knowledge.integration_stage import deposit_tags as integration_deposit_tags
from memspine.derive.pipeline.stages.context import SessionClosed, WindowEdgeBatch
from memspine.derive.pipeline.stages.mining import _fact_date
from memspine.derive.run.backpressure import BackpressureRejected
from memspine.derive.run.call_batcher import BatchItem, CallBatcher
from memspine.derive.run.failure_ledger import FailureLedgerPort
from memspine.derive.run.segmenter import SegmentationSettings, StreamSegmenter
from memspine.economy import ledger as _costs
from memspine.exceptions import LLMError
from memspine.observability import inspect as insp
from memspine.observability import tap
from memspine.observability.logging import get_logger
from memspine.ops import ledger as _ops
from memspine.prompts.base import Prompt
from memspine.prompts.layout_language import detect_language
from memspine.prompts.models import (
    ExtractedEdge,
    WindowEpisode,
)
from memspine.prompts.structured import (
    default_partial,
    extraction_messages,
    window_messages,
    window_schema,
)
from memspine.schemas.durable import SemanticEnvelope
from memspine.schemas.durable.common import OwnerScope
from memspine.schemas.durable.ingestion import AnnotationBatch, IngestionSourceSnapshot
from memspine.scope import Scope
from memspine.services.concurrency import Priority, priority_scope
from memspine.services.llm.base import LLMService, lenient_json
from memspine.services.llm.capabilities import schema_options
from memspine.services.storage.background_admission import background_admission_context
from memspine.store.events import fingerprint_payload
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.store.source_binding import source_binding

__all__ = [
    "SECTION_MODES",
    "WINDOW_STAGE",
    "PromptWindowExtractor",
    "WindowCallFailed",
    "WindowExtractor",
    "WindowPipeline",
    "build_transcript",
    "split_batch_episodes",
    "split_batch_section",
    "validate_edges",
    "validate_episode",
]

_log = get_logger(__name__)

#: ``write.window_extract`` -> the sections one window call fills.
SECTION_MODES: dict[str, tuple[str, ...]] = {
    "off": (),
    "facts": ("facts",),
    "facts_graph": ("facts", "edges"),
    "all": ("facts", "edges", "episode"),
}

#: F-04: the outbox stage (and read-barrier capability) of the window pipeline.
WINDOW_STAGE = "window"
DISCOVERY_STAGE = "window.discovery"
#: F-04: the tenant of a window job's ``OwnerScope`` (the namespace is the owner).
_TENANT = "default"
_LINE_CHARS = 2000
#: ``stop()`` waits this long for the window call in hand before cancelling it.
_STOP_GRACE_S = 5.0
_NAME_PREFIX = re.compile(r"^\s*([A-Z][\w'-]{1,30}(?: [A-Z][\w'-]{1,30})?):\s+\S")


@dataclass(frozen=True)
class _PendingReadinessOutcome:
    """Conservative read result when a deadline expires before a native snapshot."""

    pending: tuple[str, ...]
    status: str = "partial"
    targets: Mapping[str, int] = field(default_factory=dict)
    ready: tuple[str, ...] = ()
    unavailable: tuple[str, ...] = ()
    holes: Mapping[str, tuple[int, ...]] = field(default_factory=dict)

    @property
    def missing(self) -> tuple[str, ...]:
        return self.pending


class WindowExtractor(Protocol):
    """The call-1 model call: ``(sections, prompt variables) -> raw section payload``.

    ``identity`` names the model and prompt version; it is part of the cache key. Raising
    means the whole call failed (unparseable reply, transport error)."""

    identity: str

    async def __call__(
        self, sections: Sequence[str], variables: Mapping[str, object]
    ) -> Mapping[str, Any]: ...


class PromptWindowExtractor:
    """:class:`WindowExtractor` over the ``window_extract`` prompt and a structured call."""

    def __init__(
        self,
        llm: LLMService,
        prompt: Prompt,
        model: str = "",
        *,
        partial: Callable[[str], str] | None = None,
        use_schema: bool = True,
    ) -> None:
        self._llm = llm
        #: W2-06b (the base prompt layout): ONE call for every requested section (needs ``items``).
        self._partial = partial or default_partial
        self._use_schema = use_schema
        self._schema_rejected = False
        #: FU-GAPS: whole-reply repair re-asks made by the one-call path.
        self.reparse_calls = 0
        self._prompt = prompt
        #: W2-06a (the base extraction envelope): the ``facts`` section is an ``ExtractionItem`` list from the
        #: ``structured`` prompt, returned raw (each item is validated alone by the pipeline).
        self.identity = f"{model}|{prompt.prompt_version}"
        self.identity += "|structured-window"

    async def __call__(
        self, sections: Sequence[str], variables: Mapping[str, object]
    ) -> Mapping[str, Any]:
        options: dict[str, Any] = {"temperature": 0.0}
        if self._prompt.token_budget:
            options["max_tokens"] = self._prompt.token_budget
        return await self._unified_call(sections, variables, options)

    async def _unified_call(
        self, sections: Sequence[str], variables: Mapping[str, object], options: dict[str, Any]
    ) -> Mapping[str, Any]:
        """W2-06b: one chat call for all of ``sections``; the schema goes with it when the provider
        supports it, else the W2-06a validator plus its one repair take over downstream."""
        content = str(variables.get("content", ""))
        batched = int(variables.get("windows", 0) or 0) > 1  # type: ignore[call-overload]
        messages = window_messages(
            sections,
            content,
            str(variables.get("participants", "")),
            int(variables["turn_count"]) if "turn_count" in variables else None,  # type: ignore[call-overload]
            context=str(variables.get("context", "")),
            known=str(variables.get("known", "")),
            batched=batched,
            language=detect_language(content),
            partial=self._partial,
        )
        mode: str = "off"
        extra: dict[str, Any] = {}
        if self._use_schema and not self._schema_rejected:
            mode, extra = schema_options(
                self._llm, window_schema(sections, batched=batched), "window_extract"
            )
        tap.event(
            "write.prompt",
            sections=list(sections),
            known_count=int(variables.get("known_count", 0) or 0),  # type: ignore[call-overload]
            schema_mode=mode,
            batched=batched,
        )
        try:
            reply = await self._llm.chat(messages, **options, **extra)
        except LLMError as exc:
            if not extra or not _SCHEMA_REJECTED.search(str(exc)):
                raise
            # The backend refused the schema: stop sending it, answer this call without it.
            self._schema_rejected = True
            tap.event("write.prompt", sections=list(sections), schema_mode="rejected")
            reply = await self._llm.chat(messages, **options)
        if insp.io_active():  # TI-1: what the model saw and said
            _note_io(messages, reply)
        data = _salvage_sections(_parse_window_reply(reply, sections), sections)
        if data is None:
            # FU-GAPS: the whole reply is unusable: ONE repair re-ask (the reply is echoed back,
            # the model resends it as the JSON object) before the window's sections are dropped.
            self.reparse_calls += 1
            tap.event("write.prompt", sections=list(sections), reparse=True)
            retry = [
                *messages,
                {"role": "assistant", "content": reply[:4000]},
                {
                    "role": "user",
                    "content": "That reply was not a valid JSON object. Reply again with ONLY the "
                    f"JSON object with the keys: {', '.join(sections)}.",
                },
            ]
            try:
                again = await self._llm.chat(
                    retry, **options, **({} if self._schema_rejected else extra)
                )
            except LLMError:
                again = ""
            if insp.io_active():
                insp.io_note(reparse=True, reply_retry=insp.ic(again))
            data = _salvage_sections(_parse_window_reply(again, sections), sections)
        if data is None:
            raise LLMError("structured window reply failed validation: not a JSON object")
        return {name: data[name] for name in sections if name in data}


_SCHEMA_REJECTED = re.compile(r"schema|response_format|grammar|format|unsupported", re.I)


def _excluded(window: Window | None, member_ids: Sequence[str]) -> list[str]:
    """TI-1: the window's turns that were not live members (quarantined, role-blocked ...)."""
    if window is None:
        return []
    live = set(member_ids)
    return [t.record_id for t in window.turns if t.record_id not in live]


def _evidence_sources(envelope: Any) -> list[str]:
    """The distinct source records an envelope's evidence cites, in order."""
    return list(
        dict.fromkeys(
            evidence.turn.source_id for evidence in envelope.evidence if evidence.turn is not None
        )
    )


def _claim_object_tags(envelope: Any) -> list[str]:
    """ADR-088/089 (RM-22 F1): the graph-edge tags of a rules claim whose registry object is
    an entity (``rel:``, ``dst:``, ``dst_type:``, ``entity_type:``), so the entity index links
    the object and the edge compiler binds the object role from the claim. A text, number or
    temporal object, or a claim without registry typing, adds none."""
    typing = envelope.registry
    obj = envelope.object
    if typing is None or typing.object_kind != "entity" or obj is None or not obj.surface.strip():
        return []
    tags = [f"rel:{typing.predicate}", f"dst:{obj.surface}", f"entity_type:{typing.subject_type}"]
    if typing.object_entity_type is not None:
        tags.append(f"dst_type:{typing.object_entity_type}")
    return tags


def _known_horizon(records: Sequence[MemoryRecord]) -> int | None:
    """Inclusive maximum canonical WRITE seq among the source snapshots in one window."""
    values = [record.fingerprint.source_seq for record in records]
    if not values or any(value is None for value in values):
        return None
    return max(int(value) for value in values if value is not None)


def _known_batch_horizon(windows: Sequence[Sequence[MemoryRecord]]) -> tuple[int, bool]:
    """Safe shared cutoff for one batched prompt; unknown sources fail closed at zero."""
    horizons = [_known_horizon(records) for records in windows]
    if not horizons or any(value is None for value in horizons):
        return 0, True
    resolved = [int(value) for value in horizons if value is not None]
    return min(resolved), len(set(resolved)) > 1


def _snapshot_matches(snapshot: Mapping[str, Any] | None, record: MemoryRecord) -> bool:
    """Whether a live record is still exactly the version its membership snapshot pinned."""
    return snapshot is not None and (
        int(snapshot.get("source_version", -1)) == record.version
        and snapshot.get("content_hash") == fingerprint_payload({"content": record.content})
    )


def _generation(snapshots: Mapping[str, Mapping[str, Any]] | None, record_id: str) -> int:
    snapshot = snapshots.get(record_id) if snapshots is not None else None
    return int(snapshot.get("erasure_generation", 0)) if snapshot is not None else 0


def _source_snapshot(
    record: MemoryRecord, snapshots: Mapping[str, Mapping[str, Any]] | None
) -> IngestionSourceSnapshot:
    """The source fence of one live window input (the annotation batch's binding)."""
    message = record.source.message or {}
    sender = message.get("sender") if isinstance(message, dict) else None
    return IngestionSourceSnapshot(
        namespace=record.namespace,
        record_id=record.record_id,
        source_id=record.record_id,
        source_version=record.version,
        content_hash=fingerprint_payload({"content": record.content}),
        sender=sender.get("id") if isinstance(sender, dict) else None,
        role=record.source.role,
        source_at=record.source_at,
        erasure_generation=_generation(snapshots, record.record_id),
    )


def _excluded_batches(
    excluded: Sequence[str],
    snapshots: Mapping[str, Mapping[str, Any]] | None,
    producer_revision: str,
) -> list[AnnotationBatch]:
    """RM-143 (c): an explicit empty batch for every source of the item that is not a live
    input, so the batches cover exactly the effect identity's sources."""
    out: list[AnnotationBatch] = []
    for record_id in dict.fromkeys(excluded):
        snapshot = snapshots.get(record_id) if snapshots is not None else None
        if snapshot is None:
            continue  # no membership (no outbox): no effect identity to match
        out.append(
            AnnotationBatch(
                source=IngestionSourceSnapshot.model_validate(snapshot),
                producer_revision=producer_revision,
            )
        )
    return out


def _conversation_id(record: MemoryRecord) -> str | None:
    """Canonical conversation boundary, absent on pre-metadata/raw records."""
    message = record.source.message
    value = message.get("conversation_id") if isinstance(message, dict) else None
    return value if isinstance(value, str) and value else None


def _session_id(record: MemoryRecord) -> str | None:
    """A stored turn's session: the message envelope's, else the episodic session key."""
    message = record.source.message
    value = message.get("session_id") if isinstance(message, dict) else None
    if isinstance(value, str) and value:
        return value
    return record.source.message_id or None


def _note_io(messages: Sequence[Mapping[str, str]], reply: str) -> None:
    """TI-1: hand the rendered prompt and the raw reply of this model call to the window call
    that is capturing them (``write.extract.io``)."""
    rendered = "\n".join(f"[{m.get('role', '')}] {m.get('content', '')}" for m in messages)
    insp.io_note(
        prompt_hash=insp.digest(rendered),
        prompt=insp.ic(rendered),
        reply=insp.ic(reply),
        reply_chars=len(reply),
    )


def _parse_window_reply(reply: str, sections: Sequence[str]) -> dict[str, Any] | None:
    text = reply.strip()
    fence = re.match(r"^```[a-zA-Z0-9_-]*\s*\n(.*?)\n?```\s*$", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    try:
        data: Any = json.loads(text)
    except ValueError:
        try:
            data = lenient_json(text)
        except Exception:
            return None
    if isinstance(data, list) and tuple(sections) == ("facts",):
        return {"facts": data}
    return data if isinstance(data, dict) and data else None


def _salvage_sections(
    data: dict[str, Any] | None, sections: Sequence[str]
) -> dict[str, Any] | None:
    """FU-GAPS: keep the sections of a parsed reply that are present; a malformed one stays in
    place so the writer fails THAT section closed (``_drop``) and keeps its siblings. A list
    wrapped in an object under its own name is unwrapped. None when no requested section is
    present (the caller re-asks once)."""
    if data is None:
        return None
    out: dict[str, Any] = {}
    for name in sections:
        if name not in data:
            continue
        value = data[name]
        wrapped = isinstance(value, dict) and isinstance(value.get(name), list)
        if name in ("facts", "edges") and wrapped:
            value = value[name]
        out[name] = value
    return out or None


#: ``(namespace, text, entity, attribute, parents, valid_from, session_key, **views)``: the
#: engine's mined-fact door (:class:`~memspine.derive.pipeline.stages.context.DepositFact`).
DepositFactFn = Callable[..., Awaitable[object]]
#: ``(namespace, text, parents, valid_from, window_id, require_live)``: the episode door.
DepositEpisodeFn = Callable[..., Awaitable[object]]
#: ``(namespace, session_id, info)``: the session-closed hook (call 2 interface).
SessionClosedFn = Callable[[SessionClosed], Awaitable[object]]
GetRecord = Callable[[str], Awaitable[MemoryRecord | None]]
#: ``(namespace, record_id)``: tag a live record ``disputed`` through a normal tag-update event;
#: True when the tag was added (FU-GAPS).
MarkDisputedFn = Callable[[str, str], Awaitable[bool]]
#: ``(namespace, window_id) -> removed``: remove the derived records (facts, summaries) one window
#: deposited (RM-141 compensation of a projection the fence refused after the fact).
RemoveDerivedFn = Callable[[str, str], Awaitable[int]]
Embed = Callable[[list[str]], Awaitable[list[list[float]]]]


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


# --- the manager ----------------------------------------------------------------------------


def _cost_scope(namespace: str, layer: str) -> contextlib.AbstractContextManager[None]:
    """W2-12: attribute a window call to its namespace, layer and the ``window_extract`` stage;
    a plain null context when no cost ledger is installed (flag off: nothing changes)."""
    if _costs.installed() is None:
        return nullcontext()
    return _costs.cost_scope(namespace=namespace, layer=layer, stage="window_extract")


class WindowCallFailed(RuntimeError):
    """Every model call of a window failed (outbox mode): the offset becomes a hole and is
    retried within the per-hole budget instead of being dropped."""


@dataclass
class EnvelopeWrite:
    """W2-06a (the base extraction envelope): what the pipeline needs to validate and compile items."""

    compiler: EnvelopeCompiler
    validator: ItemValidator
    repair: RepairAsk
    ledger: FailureLedgerPort
    #: W2-06c hook list: ordered post-compile stages (W2-14, W2-08, W2-09, W2-10, W2-13); empty = none
    stages: tuple[EnvelopeStage, ...] = ()
    #: W2-06c (``write.online_extractor``): report the stage list and notes in the window stats
    report_stages: bool = False
    #: FU-GAPS (``write.learned_persist``): the learned kind and alias registries, logged and reloaded
    learned: Any = None


@dataclass
class _Prepared:
    """Output of the lock-free phase of one window (F-04): validated inputs for the commit."""

    job: _Job
    records: list[MemoryRecord]
    merged: dict[str, Any]
    line_texts: list[str]
    window_id: str
    groups: int
    failed: bool
    rule_facts: tuple[Any, ...] = ()
    unresolved: tuple[Any, ...] = ()
    annotation_batches: tuple[Any, ...] = ()
    #: RM-22 / RM-54: rule envelope write id -> the prior claim it supersedes or closes
    rule_targets: Mapping[str, Any] = field(default_factory=dict)
    window_context: dict[str, Any] | None = None
    #: Actual canonical claim records deposited during authorized commit (quote-free receipt).
    rule_deposits: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class _Job:
    namespace: str
    window: Window | None = None
    #: a session-closed sentinel (processed in queue order, after the session's windows)
    closed_session: str | None = None
    cancelled: bool = False
    members: frozenset[str] = frozenset()
    conversation_id: str | None = None
    #: W2-05: what the batcher needs (estimated tokens, when the window closed)
    tokens: int = 0
    queued_at: float = 0.0


#: ADR-090 item 2: the window of a turn with no conversation, session or reply parent.
_DEFAULT_WINDOW = "namespace"
#: RM-163: how many reply parents the window key follows before it falls back to the default.
_PARENT_DEPTH = 8


@dataclass
class _Open:
    """One open window of a namespace (ADR-090 item 2), keyed by ``conversation:<id>``, else
    ``session:<id>``, else the reply parent's window (RM-36), else :data:`_DEFAULT_WINDOW`.
    Interleaved windows never cut or close each other; idle and close cuts apply per window."""

    key: str
    segmenter: StreamSegmenter
    session: str | None = None
    conversation_id: str | None = None
    idle: asyncio.TimerHandle | None = None
    touch: int = 0
    #: record id -> (source version, content hash) of each open turn, for the restart draft
    sources: dict[str, tuple[int, str]] = field(default_factory=dict)


@dataclass(frozen=True)
class _DraftChange:
    generation: int
    seq: int
    signature: tuple[Any, ...] | None
    row: dict[str, Any] | None


class _OpenTurnsView:
    """Read view over every open window of a namespace: what one segmenter per namespace used
    to expose (``open_turns``, and the namespace's own topic level)."""

    def __init__(self, store: _Store) -> None:
        self._store = store

    @property
    def open_turns(self) -> list[WindowTurn]:
        return [t for w in self._store.windows.values() for t in w.segmenter.open_turns]

    @property
    def pairs(self) -> int:
        return self._store.topic.pairs

    @property
    def topic_level(self) -> float | None:
        return self._store.topic.topic_level


@dataclass
class _Store:
    #: holds the namespace's topic statistics; every window's segmenter shares them
    topic: StreamSegmenter
    windows: dict[str, _Open] = field(default_factory=dict)
    #: sessions with an observed turn that were not closed yet (insertion order), and the latest
    open_sessions: dict[str, None] = field(default_factory=dict)
    last_session: str | None = None
    queue: deque[_Job] = field(default_factory=deque)
    run_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    worker: asyncio.Task[None] | None = None
    pending: list[WindowEdgeBatch] = field(default_factory=list)
    inflight: _Job | None = None
    #: W2-05: the jobs of a batched call in hand (a forget cancels the one it touches)
    inflight_batch: list[_Job] = field(default_factory=list)
    batch_timer: asyncio.TimerHandle | None = None
    session_windows: Counter[str] = field(default_factory=Counter)
    #: W2-06b: the last turns of the previous window (the CONTEXT part of the prompt)
    tails: dict[str | None, list[str]] = field(default_factory=dict)

    @property
    def segmenter(self) -> _OpenTurnsView:
        return _OpenTurnsView(self)


class WindowPipeline:
    """The window manager of one engine: buffers turns into windows, runs call 1 per window
    (async in live mode, at ``flush`` in batch mode), counts everything (G-W13)."""

    def __init__(
        self,
        *,
        settings: WindowSettings,
        sections: Sequence[str],
        extractor: WindowExtractor,
        get_record: GetRecord,
        deposit_fact: DepositFactFn | None,
        deposit_episode: DepositEpisodeFn | None = None,
        embed: Embed | None = None,
        lock: Callable[[str], AbstractAsyncContextManager[None]] | None = None,
        cache: Any = None,
        use_cache: bool = True,
        asynchronous: bool = True,
        on_session_closed: SessionClosedFn | None = None,
        outbox: Any
        | None = None,  # runtime.runner.InlineRunner; untyped (workers is below runtime)
        segmentation: SegmentationSettings | None = None,
        clock: Callable[[], float] = time.time,
        role_policy: bool = False,
        envelope: EnvelopeWrite | None = None,
        context_builder: PromptContextBuilder | None = None,
        prepass: Any = None,
        mark_disputed: MarkDisputedFn | None = None,
        rule_only: bool = False,
        non_generative_extractor: Any = None,
        remove_derived: RemoveDerivedFn | None = None,
        list_claims: Callable[[str], Awaitable[list[MemoryRecord]]] | None = None,
        resolver: Any = None,
        resolver_enabled: bool = False,
        list_resolver_claims: Callable[[str], Awaitable[list[MemoryRecord]]] | None = None,
        list_namespaces: Callable[[], Awaitable[list[str]]] | None = None,
    ) -> None:
        #: RM-22 / RM-54: the live (visible, active) canonical claims of a namespace, the
        #: targets a correction or cancellation of the rules path resolves against
        self._list_claims = list_claims
        self._resolver = resolver
        self._resolver_enabled = resolver_enabled
        self._list_resolver_claims = list_resolver_claims
        self._list_namespaces = list_namespaces
        #: W2-06b (the base prompt layout): one call per window or batch, NEW / CONTEXT / KNOWN.
        self._ctx = context_builder
        self._role_policy = role_policy  # W2-03: write.role_policy
        #: W2-13 (``write.prepass``): a ``derive.prepass.Prepass``; windows with nothing extractable
        #: skip the extraction call. None = off.
        self._prepass = prepass
        self.settings = settings
        self.sections = tuple(sections)
        self._extract = extractor
        self._get = get_record
        self._deposit_fact = deposit_fact
        self._rule_only = rule_only
        self._non_generative_extractor = non_generative_extractor
        self._deposit_episode = deposit_episode
        #: FU-GAPS (``write.integration``): marks the older live peer of a contest ``disputed``.
        self._mark_disputed = mark_disputed
        self._remove_derived = remove_derived
        self._embed = embed
        self._lock = lock or (lambda _ns: nullcontext())
        self._cache = cache if use_cache else None
        self._async = asynchronous
        self._on_closed = on_session_closed
        self._stores: dict[str, _Store] = {}
        self._counts: Counter[str] = Counter()
        self._reasons: Counter[str] = Counter()
        self._calls_by_layer: Counter[str] = Counter()
        self._dropped_by_layer: Counter[str] = Counter()
        self._dead_by_code: Counter[str] = Counter()
        self._stage_notes: Counter[str] = Counter()
        self._keys_by_record: dict[str, set[str]] = {}
        self._stopped = False
        #: F-04 (``workers.outbox``): the durable queue and its runner; None = in-memory deque.
        self._outbox = outbox
        self._recover_task: asyncio.Task[Any] | None = None
        self._readiness_stages: dict[str, asyncio.Task[None]] = {}
        self._stop_task: asyncio.Task[None] | None = None
        self._wake_tasks: set[asyncio.Task[Any]] = set()
        self._startup_forget_wakes_deferred = False
        self._deferred_forget_wake_namespaces: set[str] = set()
        #: W2-06a: only present with the base extraction envelope.
        self._env = envelope if "facts" in self.sections else None
        self._staged: list[tuple[str, dict[str, Any]]] = []
        self._persist_retry: asyncio.Task[None] | None = None  # RT-02 backpressure retry
        self._persist_lock = asyncio.Lock()
        self._bounded_flush_names: ContextVar[frozenset[str] | None] = ContextVar(
            "window_bounded_flush_names", default=None
        )
        self._recovered = outbox is None
        self._draft_restored: set[str] = set()
        self._restore_lock = asyncio.Lock()
        #: RM-163: what the durable draft holds per namespace, ``(window key, record id) ->
        #: (seq, row signature)``, so a persist writes only the turns that changed.
        self._draft_rows: dict[str, dict[tuple[str, str], tuple[int, tuple[Any, ...]]]] = {}
        #: Only touched turns enter this map. The generation protects a mutation made while
        #: update_draft is awaiting its transactional write from an older completion.
        self._draft_pending: dict[str, dict[tuple[str, str], _DraftChange]] = {}
        self._draft_inflight: dict[str, set[tuple[str, str]]] = {}
        self._draft_keys_by_record: dict[str, dict[str, set[tuple[str, str]]]] = {}
        self._draft_generation = 0
        self._draft_seq = 0
        self._draft_lock = asyncio.Lock()
        #: RM-143 (a): record ids whose observe is in progress (discovery must not replay them)
        #: and accepted sources whose membership waits until their work is durable.
        self._observing: set[str] = set()
        self._unmarked: dict[str, tuple[str, dict[str, Any]]] = {}
        #: record id -> forgotten while its membership was being written
        self._marking: dict[str, bool] = {}
        #: W2-05 (stream segmentation): time-gap/adaptive segmenter and the call batcher.
        self._seg = segmentation or SegmentationSettings()
        self._clock = clock
        self._policy_revision = fingerprint_payload(
            {
                "settings": {
                    "max_turns": settings.max_turns,
                    "max_tokens": settings.max_tokens,
                    "topic_k": settings.topic_k,
                    "idle_s": settings.idle_s,
                },
                "sections": list(self.sections),
                "segmentation": vars(self._seg),
                "role_policy": role_policy,
            }
        )
        self._batch_sections = self.sections
        self._batcher: CallBatcher | None = None
        if segmentation is not None and segmentation.batching and self._batch_sections:
            self._batcher = CallBatcher(
                max_tokens=segmentation.batch_max_tokens,
                max_windows=segmentation.batch_max_windows,
                max_age_s=segmentation.batch_max_age_s,
            )
        #: outbox mode: results of a batched call for the offsets after the one that made it
        self._prefetched: dict[tuple[str, int], _Prepared | None] = {}
        self._batch_reason = ""
        if outbox is not None:
            # Discovery must drain before windows.  A crash can leave an applied raw
            # intent without the foreground observer call; replaying that source first
            # lets the same drain consume the canonical window item it creates.
            outbox.register(
                DISCOVERY_STAGE,
                prepare=self._discovery_prepare,
                commit=self._discovery_commit,
            )
            outbox.register(
                WINDOW_STAGE,
                prepare=self._outbox_prepare,
                commit=self._outbox_commit,
                effect_results=self._outbox_effect_results,
                compensate=self._outbox_compensate,
                finalization_artifacts=(
                    self._outbox_finalization_artifacts if resolver is not None else None
                ),
                project_finalized=(
                    self._outbox_project_finalized if resolver is not None else None
                ),
            )
        #: (namespace, session) -> what the session-closed hook returned (the last 100).
        self.closed_results: dict[tuple[str, str], object] = {}

    @property
    def rule_only(self) -> bool:
        """The rules-only path (no model call): it also derives document chunks (RM-54)."""
        return self._rule_only

    @property
    def failure_ledger(self) -> FailureLedgerPort | None:
        """The dead-letter list (the base extraction envelope), else None."""
        return self._env.ledger if self._env is not None else None

    @property
    def asynchronous(self) -> bool:
        """True when window calls run in background tasks (live mode), False when they run
        only at ``flush`` / ``close_session`` / ``sleep`` (batch mode)."""
        return self._async

    # -- feeding ------------------------------------------------------------------------

    def _store(self, namespace: str) -> _Store:
        store = self._stores.get(namespace)
        if store is None:
            store = _Store(topic=StreamSegmenter(self.settings, segmentation=self._seg))
            self._stores[namespace] = store
        return store

    def _window(self, store: _Store, key: str) -> _Open:
        """The open window ``key`` of ``store`` (created empty on first use)."""
        win = store.windows.get(key)
        if win is None:
            segmenter = StreamSegmenter(
                self.settings, segmentation=self._seg, _stats=store.topic._stats
            )
            win = store.windows[key] = _Open(key=key, segmenter=segmenter)
        return win

    @staticmethod
    def _prune(store: _Store, win: _Open) -> None:
        """Forget a window left with no open turn (its timer goes with it)."""
        if win.segmenter.open_turns:
            return
        if win.idle is not None:
            win.idle.cancel()
            win.idle = None
        if store.windows.get(win.key) is win:
            del store.windows[win.key]

    async def _window_key(
        self, record: MemoryRecord, session: str | None, *, depth: int = 0
    ) -> tuple[str, str | None, str | None]:
        """ADR-090 amendment: ``(window key, conversation id, session)`` of a turn. The key is
        the conversation, else the session, else the inherited reply-parent conversation or
        session (RM-36: an omitted session inherits the stored parent's), else the
        namespace's default window.

        RM-163: only a caller-given conversation or session keys a window. Message identity
        assigns every message both ids (a root without a conversation gets a fresh one); an
        assigned id (envelope ``conversation_generated`` / ``session_generated``) is identity
        only, else every such message opened a one-turn window that only the idle timer
        closed. A reply that inherited its parent's conversation joins the parent's window."""
        message = record.source.message if isinstance(record.source.message, dict) else {}
        conversation_id = _conversation_id(record)
        if conversation_id is not None and not message.get("conversation_generated"):
            return f"conversation:{conversation_id}", conversation_id, session
        parent_id = next(
            (
                t[len(constants.REPLY_TO_PREFIX) :]
                for t in record.tags
                if t.startswith(constants.REPLY_TO_PREFIX)
            ),
            None,
        )
        parent = await self._get(parent_id) if parent_id else None
        if parent is not None and parent.namespace != record.namespace:
            parent = None
        if depth >= _PARENT_DEPTH:
            parent = None
        if (
            parent is not None
            and conversation_id is not None
            and conversation_id == _conversation_id(parent)
        ):
            return await self._window_key(parent, _session_id(parent), depth=depth + 1)
        if session is not None and not message.get("session_generated"):
            return f"session:{session}", None, session
        if parent is not None:
            key, parent_conversation, parent_session = await self._window_key(
                parent, _session_id(parent), depth=depth + 1
            )
            if key != _DEFAULT_WINDOW:
                return key, parent_conversation, parent_session
        # The default window has no session: an assigned session would cut it per message.
        return _DEFAULT_WINDOW, None, None

    async def _restore_draft(self, namespace: str) -> None:
        """Restore an incomplete window once per namespace after a restart.

        RM-143 (b): the namespace counts as restored only once the draft and its turns were
        read; a transient error leaves it unrestored, so the next call tries again."""
        if (
            self._outbox is None
            or not hasattr(self._outbox, "load_draft")
            or namespace in self._draft_restored
        ):
            return
        async with self._restore_lock:  # two first writes must not restore the draft twice
            if namespace not in self._draft_restored:
                await self._restore_draft_once(namespace)

    async def _restore_draft_once(self, namespace: str) -> None:
        """ADR-090 item 2: the draft holds the open turns of every window of the namespace,
        each with its window key, session, conversation, source version and content hash. A
        turn whose record changed since (another version or content) is never used from the
        draft: it is refreshed, i.e. observed again from the current record."""
        assert self._outbox is not None
        payload = await self._outbox.load_draft(self._scope(namespace), WINDOW_STAGE)
        if not payload:
            self._draft_restored.add(namespace)
            return
        by_key: dict[str, list[tuple[WindowTurn, dict[str, Any]]]] = {}
        stale: list[tuple[MemoryRecord, str | None]] = []
        stored: dict[tuple[str, str], tuple[int, tuple[Any, ...]]] = {}
        invalid: set[tuple[str, str]] = set()
        staged_sources = self._outbox.staged_sources(self._scope(namespace), WINDOW_STAGE)
        for item in payload.get("turns", []):
            seq = int(item.get("seq") or 0)
            self._draft_seq = max(self._draft_seq, seq)
            row_key = (str(item.get("window_key") or _DEFAULT_WINDOW), str(item["record_id"]))
            # every stored row is known, so the first persist deletes the ones not kept
            stored[row_key] = (seq, ())
            record = await self._get(str(item["record_id"]))
            if record is None or record.status is not RecordStatus.ACTIVATED:
                invalid.add(row_key)
                continue
            if staged_sources.get(record.record_id) == (
                record.version,
                fingerprint_payload({"content": record.content}),
            ):
                invalid.add(row_key)
                continue  # a cut survived, but its old open draft had not yet been deleted
            if item.get("source_version") != record.version or item.get(
                "content_hash"
            ) != fingerprint_payload({"content": record.content}):
                invalid.add(row_key)
                stale.append((record, item.get("session")))
                continue
            when = item.get("when")
            turn = WindowTurn(
                record_id=record.record_id,
                text=record.content,
                session=item.get("session"),
                when=datetime.fromisoformat(when) if isinstance(when, str) else record.valid_from,
                tokens=int(item.get("tokens", 0)),
            )
            by_key.setdefault(row_key[0], []).append((turn, item))
            stored[row_key] = (  # the row as the next persist would write it: left unchanged
                seq,
                (
                    turn.session,
                    item.get("conversation_id") or None,
                    record.version,
                    item["content_hash"],
                    turn.when,
                    turn.tokens,
                ),
            )
        current = payload.get("policy_revision") == self._policy_revision
        if current:  # RM-163: the draft stores no vectors; the topic boundary needs them back
            await self._embed_restored([turn for entries in by_key.values() for turn, _ in entries])
        # Every read succeeded: from here the turns live in memory, so a second restore
        # would add them twice.
        self._draft_restored.add(namespace)
        self._draft_rows[namespace] = stored
        keys_by_record = self._draft_keys_by_record.setdefault(namespace, {})
        for draft_key in stored:
            keys_by_record.setdefault(draft_key[1], set()).add(draft_key)
        for draft_key in invalid:
            self._draft_delete(namespace, draft_key)
        store = self._store(namespace)
        for key, entries in by_key.items():
            win = self._window(store, key)
            for turn, item in entries:
                win.sources[turn.record_id] = (int(item["source_version"]), item["content_hash"])
                win.session = turn.session
                if item.get("conversation_id"):
                    win.conversation_id = str(item["conversation_id"])
                if turn.session is not None:
                    store.open_sessions[turn.session] = None
                    store.last_session = turn.session
                    store.session_windows.setdefault(turn.session, 0)
            turns = [turn for turn, _ in entries]
            if not current:  # another policy: the restored turns are cut as they are
                self._enqueue(
                    namespace, store, Window(turns, "flush", session=turns[0].session), win
                )
            else:
                for turn in turns:
                    for closed in win.segmenter.add(turn):
                        self._enqueue(namespace, store, closed, win)
            self._prune(store, win)
            if key in store.windows:
                self._arm_idle(namespace, store, win)
        if stale:
            self._counts["draft_turns_stale"] += len(stale)
            tap.event("write.window.draft_stale", turns=len(stale))
        await self._persist_staged()
        await self._persist_draft(namespace, store)
        for record, session in stale:  # refreshed through the one canonical observer
            await self.observe(record, session if isinstance(session, str) else None)

    async def _embed_restored(self, turns: list[WindowTurn]) -> None:
        """Recompute the topic vectors of restored turns from their records' text (one batch)."""
        if not turns or self._embed is None or self.settings.topic_k <= 0.0:
            return
        try:
            vectors = await self._embed([turn.text for turn in turns])
        except Exception as exc:  # the topic boundary is an enhancer, never a gate
            _log.warning("window.embed_failed", error=str(exc))
            return
        for turn, vector in zip(turns, vectors, strict=False):
            turn.vector = vector

    def _draft_upsert(self, namespace: str, win: _Open, turn: WindowTurn) -> None:
        """Record the changed turn at its mutation site, without visiting other open turns."""
        if self._outbox is None:
            return
        key = (win.key, turn.record_id)
        version, content_hash = win.sources.get(turn.record_id, (0, ""))
        signature = (
            turn.session,
            win.conversation_id,
            version,
            content_hash,
            turn.when,
            turn.tokens,
        )
        known = self._draft_rows.setdefault(namespace, {})
        pending = self._draft_pending.setdefault(namespace, {})
        previous = pending.get(key)
        if previous is None and known.get(key, (0, ()))[1] == signature:
            return
        if key in known:
            seq = known[key][0]
        elif previous is not None and previous.row is not None:
            seq = previous.seq
        else:
            self._draft_seq += 1
            seq = self._draft_seq
        self._draft_generation += 1
        pending[key] = _DraftChange(
            self._draft_generation,
            seq,
            signature,
            {
                "record_id": turn.record_id,
                "window_key": win.key,
                "session": turn.session,
                "conversation_id": win.conversation_id,
                "source_version": version,
                "content_hash": content_hash,
                "when": turn.when.isoformat() if turn.when is not None else None,
                "tokens": turn.tokens,
                "seq": seq,
                "policy_revision": self._policy_revision,
            },
        )
        self._draft_keys_by_record.setdefault(namespace, {}).setdefault(turn.record_id, set()).add(
            key
        )

    def _draft_delete(self, namespace: str, key: tuple[str, str]) -> None:
        """A cut or erasure removes a turn, including one whose upsert is still in flight."""
        if self._outbox is None:
            return
        known = self._draft_rows.setdefault(namespace, {})
        pending = self._draft_pending.setdefault(namespace, {})
        previous = pending.get(key)
        if key not in known and key not in self._draft_inflight.get(namespace, set()):
            if previous is not None:
                del pending[key]  # the new turn never reached the draft
            self._draft_unindex(namespace, key)
            return
        self._draft_generation += 1
        pending[key] = _DraftChange(self._draft_generation, 0, None, None)
        self._draft_keys_by_record.setdefault(namespace, {}).setdefault(key[1], set()).add(key)

    def _draft_unindex(self, namespace: str, key: tuple[str, str]) -> None:
        by_record = self._draft_keys_by_record.get(namespace, {})
        keys = by_record.get(key[1])
        if keys is not None:
            keys.discard(key)
            if not keys:
                del by_record[key[1]]

    async def _persist_draft(self, namespace: str, store: _Store) -> None:
        """Atomically persist only explicit mutations, retaining failed and later deltas."""
        if self._outbox is None or not hasattr(self._outbox, "update_draft"):
            return
        async with self._draft_lock:
            known = self._draft_rows.setdefault(namespace, {})
            pending = self._draft_pending.setdefault(namespace, {})
            if not pending:
                return
            snapshot = pending.copy()
            rows = [change.row for change in snapshot.values() if change.row is not None]
            removed = [key for key, change in snapshot.items() if change.row is None]
            self._draft_inflight[namespace] = set(snapshot)
            # InlineRunner offloads update_draft to a thread. Cancelling its await does
            # not cancel that SQL transaction, so keep the draft lock until that exact
            # operation settles. Otherwise a later delete can commit first and the
            # abandoned upsert can resurrect an erased turn.
            writing = asyncio.create_task(
                self._outbox.update_draft(self._scope(namespace), WINDOW_STAGE, rows, removed)
            )
            cancelled = False
            try:
                while not writing.done():
                    try:
                        await asyncio.shield(writing)
                    except asyncio.CancelledError:
                        cancelled = True
                        if not writing.done():
                            continue  # another cancellation cannot detach the SQL worker
                written = writing.result()
                for key, change in snapshot.items():
                    if change.signature is None:
                        known.pop(key, None)
                    else:
                        known[key] = (change.seq, change.signature)
                    if pending.get(key) is change:
                        del pending[key]
                        if change.signature is None:
                            self._draft_unindex(namespace, key)
                self._counts["draft_rows_written"] += len(rows)
                self._counts["draft_rows_deleted"] += len(removed)
                self._counts["draft_bytes_written"] += int(written or 0)
            finally:
                self._draft_inflight.pop(namespace, None)
            if cancelled:
                raise asyncio.CancelledError

    async def observe(self, record: MemoryRecord, session: str | None) -> None:
        """Add one just-written episodic turn. Quarantined or instruction-flagged turns never
        enter a window (text from them is excluded from every extraction input)."""
        if self._stopped or record.quarantined or record.instruction_flag:
            return
        if record.status is not RecordStatus.ACTIVATED:
            return
        # WRITE projection stamps the canonical source snapshot sequence. Refresh the just
        # committed record here; the pre-append object passed by the caller cannot know it.
        projected = await self._get(record.record_id)
        if (
            projected is not None
            and projected.version == record.version
            and projected.content == record.content
            and projected.source == record.source
        ):
            record = projected
        self._recover_in_background()
        ns = record.namespace
        await self._restore_draft(ns)
        self._observing.add(record.record_id)
        try:
            await self._observe(record, session)
        finally:
            self._observing.discard(record.record_id)
        # RM-143 (a): membership last. Discovery treats an active membership row as "this turn
        # is in durable window state"; written before the item and the draft, a crash between
        # them made discovery skip the replay and lost the turn. Written after them, a crash
        # leaves the turn in durable work without membership, which discovery repairs.
        await self._flush_marks()
        if self._async and not self._stopped and self._outbox is not None:
            self._ensure_worker(ns, self._store(ns))

    @staticmethod
    def _source_of(record: MemoryRecord) -> dict[str, Any]:
        """The versioned source snapshot the effect door fences on."""
        return {
            "record_id": record.record_id,
            "source_id": record.record_id,
            "source_version": record.version,
            "content_hash": fingerprint_payload({"content": record.content}),
        }

    def _staged_ids(self) -> set[str]:
        return {
            str(rid)
            for _, payload in self._staged
            for rid in payload.get("record_ids", ())  # a "closed" item has none
        }

    async def _flush_marks(self, accepted_namespaces: frozenset[str] | None = None) -> None:
        """Publish the membership of accepted turns whose work is durable now (RM-143 (a)).

        A turn still in an unaccepted staged item (deferred by backpressure) or in an observe
        that has not persisted the draft yet waits; it is published by a later flush."""
        if self._outbox is None or not self._unmarked:
            return
        if accepted_namespaces is None:
            accepted_namespaces = self._bounded_flush_names.get()
        waiting = self._staged_ids() | self._observing
        ready: dict[str, list[dict[str, Any]]] = {}
        for record_id, (ns, source) in list(self._unmarked.items()):
            if (
                accepted_namespaces is None or ns in accepted_namespaces
            ) and record_id not in waiting:
                del self._unmarked[record_id]  # claimed: a concurrent flush never marks it too
                self._marking[record_id] = False
                ready.setdefault(ns, []).append(source)
        for ns, sources in ready.items():
            try:
                await self._outbox.mark_sources(self._scope(ns), WINDOW_STAGE, sources)
            except BaseException:
                for source in sources:  # not published: a later flush tries again
                    record_id = str(source["record_id"])
                    if not self._marking.pop(record_id, False):
                        self._unmarked[record_id] = (ns, source)
                raise
            for source in sources:
                record_id = str(source["record_id"])
                if self._marking.pop(record_id, False):
                    # forgotten while the membership was being written: its erase found no
                    # row to fence, so fence the row just written
                    await self._outbox.erase_source(self._scope(ns), WINDOW_STAGE, record_id)

    async def _observe(self, record: MemoryRecord, session: str | None) -> None:
        ns = record.namespace
        if self._outbox is not None:
            self._unmarked[record.record_id] = (ns, self._source_of(record))
        store = self._store(ns)
        # The turn's own session is its window's (None in the default window, RM-163); the
        # session-closed bookkeeping keeps the message's session either way.
        key, conversation_id, turn_session = await self._window_key(record, session)
        if turn_session is not None or key != _DEFAULT_WINDOW:
            session = turn_session
        win = self._window(store, key)
        if conversation_id is not None:
            win.conversation_id = conversation_id
        vector: list[float] | None = None
        if self._embed is not None and self.settings.topic_k > 0.0:
            try:
                vector = (await self._embed([record.content]))[0]
            except Exception as exc:  # the topic boundary is an enhancer, never a gate
                _log.warning("window.embed_failed", error=str(exc))
        turn = WindowTurn(
            record_id=record.record_id,
            text=record.content,
            session=turn_session,
            when=record.valid_from,
            vector=vector,
            tokens=estimate_tokens(record.content),
        )
        self._counts["turns"] += 1
        win.sources[record.record_id] = (
            record.version,
            fingerprint_payload({"content": record.content}),
        )
        self._draft_upsert(ns, win, turn)
        # DS-06/DS-07: only this turn's own window is cut; another conversation or session of
        # the namespace is never flushed or closed by it.
        for window in win.segmenter.add(turn):
            self._enqueue(ns, store, window, win)
        win.session = turn_session
        if session is not None:
            store.session_windows.setdefault(session, 0)
            store.open_sessions[session] = None
            store.last_session = session
        self._prune(store, win)
        if key in store.windows:
            self._arm_idle(ns, store, win)
        # The workers wake after the membership is published (``observe``): a worker woken
        # here would meet the source fence for this turn and stop until the next write.
        await self._persist_staged(wake=False)
        await self._persist_draft(ns, store)

    def _scope(self, ns: str) -> OwnerScope:
        return OwnerScope(tenant=_TENANT, owner=ns)

    def _enqueue(self, ns: str, store: _Store, window: Window, win: _Open) -> None:
        snapshots = [
            {
                "record_id": record_id,
                "source_version": win.sources[record_id][0],
                "content_hash": win.sources[record_id][1],
            }
            for record_id in window.record_ids
            if record_id in win.sources
        ]
        for record_id in window.record_ids:
            self._draft_delete(ns, (win.key, record_id))
            win.sources.pop(record_id, None)
        if self._outbox is not None:
            self._staged.append(
                (
                    ns,
                    {
                        "kind": "window",
                        "_staging_id": uuid4().hex,
                        "window_key": win.key,
                        "session": window.session,
                        "conversation_id": win.conversation_id,
                        "reason": window.reason,
                        "record_ids": window.record_ids,
                        "source_snapshots": snapshots,
                        **(
                            {"tokens": window.tokens, "staged_at": self._clock()}
                            if self._batcher is not None
                            else {}
                        ),
                    },
                )
            )
        else:
            job = _Job(
                ns,
                window=window,
                members=frozenset(window.record_ids),
                conversation_id=win.conversation_id,
                tokens=window.tokens,
                queued_at=self._clock(),
            )
            store.queue.append(job)
        self._counts["windows"] += 1
        self._reasons[window.reason] += 1
        if self._seg is not None and tap.enabled():
            tap.event(
                "write.segment.cut",
                reason=window.reason,
                turns=len(window.turns),
                tokens=window.tokens,
                grown=len(window.turns) > self.settings.max_turns,
            )
        if tap.enabled():
            tap.event(
                "write.window.cut",
                reason=window.reason,
                turns=len(window.turns),
                tokens=window.tokens,
                session=window.session,
                queued=len(store.queue),
            )
        if window.session is not None:
            store.session_windows[window.session] += 1
        if self._async and self._outbox is None:
            self._ensure_worker(ns, store)

    def _enqueue_closed(self, ns: str, store: _Store, session: str) -> None:
        if self._outbox is not None:
            self._staged.append(
                (
                    ns,
                    {
                        "kind": "closed",
                        "_staging_id": uuid4().hex,
                        "session": session,
                        # the count travels with the item: the in-memory tally dies with the process
                        "windows": store.session_windows.pop(session, 0),
                    },
                )
            )
        else:
            store.queue.append(_Job(ns, closed_session=session))
        if self._async and self._outbox is None:
            self._ensure_worker(ns, store)

    async def _persist_staged(
        self,
        *,
        force: bool = False,
        wake: bool = True,
        namespace: str | None = None,
        accepted_namespaces: frozenset[str] | None = None,
    ) -> None:
        """Durably hand off every cut before promotion and before deleting its draft rows.
        A rejected cut remains in the staged stream and is retried in order through normal
        admission. The staging ID and atomic promotion marker settle unknown acknowledgments."""
        if self._outbox is None:
            return
        if accepted_namespaces is None:
            accepted_namespaces = self._bounded_flush_names.get()
        deferred_s: float | None = None
        promoted: set[str] = set()
        async with self._persist_lock:
            if self._staged:
                # One transaction per scope. Keep memory staging until the write is known
                # durable; a cancelled thread can finish afterward and the IDs dedupe retry.
                if accepted_namespaces is None:
                    staged, self._staged = self._staged, []
                else:
                    staged = [item for item in self._staged if item[0] in accepted_namespaces]
                    self._staged = [
                        item for item in self._staged if item[0] not in accepted_namespaces
                    ]
                try:
                    for ns in dict.fromkeys(ns for ns, _ in staged):
                        payloads = [payload for item_ns, payload in staged if item_ns == ns]
                        await self._outbox.stage_items(self._scope(ns), WINDOW_STAGE, payloads)
                except BaseException:
                    self._staged = staged + self._staged
                    raise
            for scope in self._outbox.staged_scopes(WINDOW_STAGE):
                if namespace is not None and scope.owner != namespace:
                    continue
                if accepted_namespaces is not None and scope.owner not in accepted_namespaces:
                    continue
                for offset, payload in self._outbox.staged_items(scope, WINDOW_STAGE):
                    try:
                        if await self._outbox.promote_staged(
                            scope, WINDOW_STAGE, offset, payload, force=force
                        ):
                            promoted.add(scope.owner)
                    except BackpressureRejected as rejected:
                        self._counts["windows_deferred_backpressure"] += 1
                        deferred_s = rejected.receipt.retry_after_s
                        break  # preserve order within this namespace
        if self._async and not self._stopped:
            if wake:
                for ns in promoted:
                    self._ensure_worker(ns, self._store(ns))
            if deferred_s is not None:
                self._retry_persist_later(deferred_s)

    def _retry_persist_later(self, delay_s: float) -> None:
        """Offer the deferred (backpressured) items again after the receipt's retry time."""
        if self._persist_retry is not None and not self._persist_retry.done():
            return
        loop = asyncio.get_running_loop()

        async def again() -> None:
            await asyncio.sleep(max(delay_s, 0.01))
            self._persist_retry = None
            if not self._stopped:
                await self._persist_staged()
                await self._flush_marks()

        self._persist_retry = loop.create_task(again(), context=background_admission_context())

    # -- timers and workers ---------------------------------------------------------------

    def _arm_idle(self, ns: str, store: _Store, win: _Open) -> None:
        """(Re)arm the idle timer of one window; a write to another window never touches it."""
        win.touch += 1
        if not self._async or self.settings.idle_s <= 0.0:
            return
        if win.idle is not None:
            win.idle.cancel()
        token = win.touch
        loop = asyncio.get_running_loop()
        win.idle = loop.call_later(
            self.settings.idle_s,
            lambda: loop.create_task(
                self._idle_cut(ns, store, win, token), context=background_admission_context()
            ),
            context=background_admission_context(),
        )

    async def _idle_cut(self, ns: str, store: _Store, win: _Open, token: int) -> None:
        if self._stopped or token != win.touch:
            return  # a later write to this window re-armed its timer
        win.idle = None
        window = win.segmenter.close("idle")
        self._prune(store, win)
        if window is not None:
            self._enqueue(ns, store, window, win)
            await self._persist_staged()
            await self._persist_draft(ns, store)
            await self._flush_marks()

    def _ensure_worker(self, ns: str, store: _Store) -> None:
        if store.worker is not None and not store.worker.done():
            return

        async def run() -> None:
            await self._drain(ns, store)

        with priority_scope(Priority.DERIVE):  # RT-02: window work is background derive
            store.worker = asyncio.get_running_loop().create_task(
                run(), context=background_admission_context()
            )

    async def _drain(self, ns: str, store: _Store, *, final: bool = False) -> dict[str, int]:
        """Run what is queued. ``final`` (a flush, a session close) never holds a window back
        for company (W2-05 batching); the background worker does, up to the batch age."""
        totals = {"steps": 0, "items": 0, "holes": 0}
        if self._outbox is not None:
            if self._batcher is not None and not final and not self._outbox_batch_ready(ns, store):
                return totals
            scope = self._scope(ns)
            while True:
                report = await self._outbox.drain(scope)
                totals["steps"] += report.jobs
                totals["items"] += report.items
                totals["holes"] += report.holes
                before = len(self._outbox.staged_items(scope, WINDOW_STAGE))
                if not before:
                    break
                await self._persist_staged(namespace=ns)
                if len(self._outbox.staged_items(scope, WINDOW_STAGE)) == before:
                    break  # still rejected: the retry timer or next drain offers it later
            if not self._staged:
                await self._outbox.prune_promoted_staged(scope, WINDOW_STAGE)
            return totals
        async with store.run_lock:
            while store.queue and not self._stopped:
                if self._batcher is not None:
                    jobs = self._take_batch(ns, store, final)
                    if jobs is None:
                        return totals  # held: the timer (or the next window) wakes the worker
                    if len(jobs) > 1:
                        await self._drain_batch(ns, store, jobs)
                        continue
                    job = jobs[0]
                    store.queue.remove(job)
                else:
                    job = store.queue.popleft()
                store.inflight = job
                try:
                    if job.closed_session is not None:
                        with tap.request("job", stage="window_session_closed"):
                            await self._session_closed(ns, store, job.closed_session)
                    else:
                        with (
                            tap.request("job", stage="window_extract"),
                            _ops.stage("write", "window_extract"),
                        ):
                            await self._run_job(ns, store, job)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # one bad window never stops the queue
                    self._counts["jobs_failed"] += 1
                    tap.event("write.window.job_failed", error=type(exc).__name__)
                    _log.warning("window.job_failed", namespace=ns, error=str(exc), exc_info=True)
                finally:
                    store.inflight = None
        return totals

    async def drain_durable(self, namespace: str | None = None) -> dict[str, int]:
        """Drain persisted discovery/window work through the normal staged handoff path.

        Used by the CLI; it does not close open windows or sessions. An explicit
        namespace stays scoped, while an all-scope drain discovers stored rows even
        when this process has not observed that namespace yet.
        """
        if self._outbox is None:
            raise RuntimeError("durable window drain requires an outbox")
        await self._await_recovery()
        await self._persist_staged(namespace=namespace)
        if namespace is None:
            outbox = self._outbox
            names = dict.fromkeys(
                [
                    *self._stores,
                    *(scope.owner for scope in outbox.staged_scopes(WINDOW_STAGE)),
                    *(scope.owner for scope in outbox.store.item_scopes(DISCOVERY_STAGE)),
                    *(scope.owner for scope in outbox.store.item_scopes(WINDOW_STAGE)),
                    *(scope.owner for scope in outbox.store.hole_scopes(DISCOVERY_STAGE)),
                    *(scope.owner for scope in outbox.store.hole_scopes(WINDOW_STAGE)),
                    *(scope.owner for scope, _ in outbox.store.live_scopes()),
                ]
            )
        else:
            names = {namespace: None}
        totals = {"steps": 0, "items": 0, "holes": 0}
        for ns in names:
            report = await self._drain(ns, self._store(ns), final=True)
            for key in totals:
                totals[key] += report[key]
        return totals

    async def recover_inline_resolver(self, namespace: str | None = None) -> int:
        """Reconcile accepted inline canonical WRITE intents without re-extracting text.

        Called from an awaited startup hook before serving, and from explicit
        flush. The canonical claim is the durable pending-work queue in this mode.
        """
        # Persisted inline intents remain inline obligations after a config
        # change enables the outbox. The current worker mode cannot erase them.
        if self._resolver is None or self._list_resolver_claims is None:
            return 0
        namespaces = (
            [namespace]
            if namespace is not None
            else await self._list_namespaces()
            if self._list_namespaces is not None
            else []
        )
        total = 0
        for ns in namespaces:
            for claim in await self._list_resolver_claims(ns):
                total += await self._resolver.project_inline_claim(ns, claim)
        return total

    async def flush(
        self, namespace: str | None = None, *, final: bool = True, timeout_s: float = 0.0
    ) -> dict[str, Any]:
        """Process every closed window now. ``final`` also closes the open ones (and fires the
        session-closed hook for the sessions still open): the end of a stream or a batch."""
        budget = _flush_timeout(timeout_s)
        if budget > 0:
            if not final:
                raise ValueError("bounded flush requires final=True")
            if self._outbox is None:
                raise ValueError("bounded flush requires a durable outbox")
            return await self._flush_final_durable_bounded(namespace, budget)
        if final and self._outbox is not None:
            return await self._flush_final_durable(namespace)
        await self.recover_inline_resolver(namespace)
        if self._outbox is not None:
            await self._await_recovery()
        if namespace is not None:
            await self._restore_draft(namespace)
        await self._persist_staged(force=final, namespace=namespace)
        names = [namespace] if namespace is not None else list(self._stores)
        for ns in names:
            store = self._stores.get(ns)
            if store is None:
                if self._outbox is not None:
                    store = self._store(ns)
                else:
                    continue
            for win in store.windows.values():
                if win.idle is not None:
                    win.idle.cancel()
                    win.idle = None
            if final:
                for win in list(store.windows.values()):
                    window = win.segmenter.close("flush")
                    if window is not None:
                        self._enqueue(ns, store, window, win)
                    self._prune(store, win)
                for session in list(store.open_sessions):
                    self._enqueue_closed(ns, store, session)
                store.open_sessions.clear()
                store.last_session = None
                await self._persist_staged(force=True, namespace=ns)  # explicit flush
                await self._persist_draft(ns, store)
                await self._flush_marks()
            if store.worker is not None and not store.worker.done():
                await asyncio.shield(store.worker)
            await self._drain(ns, store, final=True)
        if self._outbox is not None and namespace is None:
            await self._outbox.drain()  # leftovers of namespaces not seen since start
        elif self._outbox is None:
            await self.recover_inline_resolver(namespace)
        return self.stats()

    async def _flush_final_durable(self, namespace: str | None) -> dict[str, Any]:
        """Close one finite discovery prefix and its resulting finite window prefix.

        D is captured once after draft/staged acceptance, before any drain lock or
        worker wait. W is captured once after D's observer and the final close
        persist their work. Later arrivals remain for a later caller.
        """
        outbox = self._outbox
        assert outbox is not None
        await self.recover_inline_resolver(namespace)
        recovery = self._recover_task
        if recovery is not None and not recovery.done():
            return {**self.stats(), "frontier_pending": "recovery"}
        if recovery is not None:
            recovery.result()
        self._recovered = True
        if namespace is not None:
            await self._restore_draft(namespace)
        await self._persist_staged(force=True, namespace=namespace)
        names = (
            [namespace]
            if namespace is not None
            else list(
                dict.fromkeys(
                    [
                        *self._stores,
                        *(scope.owner for scope in outbox.staged_scopes(WINDOW_STAGE)),
                        *(scope.owner for scope in outbox.store.item_scopes(DISCOVERY_STAGE)),
                        *(scope.owner for scope in outbox.store.item_scopes(WINDOW_STAGE)),
                        *(scope.owner for scope in outbox.store.hole_scopes(DISCOVERY_STAGE)),
                        *(scope.owner for scope in outbox.store.hole_scopes(WINDOW_STAGE)),
                        *(scope.owner for scope, _ in outbox.store.live_scopes()),
                    ]
                )
            )
        )
        discovery = {ns: outbox.store.last_offset(self._scope(ns), DISCOVERY_STAGE) for ns in names}
        for ns, through in discovery.items():
            await outbox.drain_through(self._scope(ns), DISCOVERY_STAGE, through)
            if not self._frontier_settled(ns, DISCOVERY_STAGE, through):
                return {**self.stats(), "frontier_pending": "discovery"}
        for ns in names:
            store = self._store(ns)
            for win in store.windows.values():
                if win.idle is not None:
                    win.idle.cancel()
                    win.idle = None
            for win in list(store.windows.values()):
                window = win.segmenter.close("flush")
                if window is not None:
                    self._enqueue(ns, store, window, win)
                self._prune(store, win)
            for session in list(store.open_sessions):
                self._enqueue_closed(ns, store, session)
            store.open_sessions.clear()
            store.last_session = None
            await self._persist_staged(force=True, namespace=ns)
            await self._persist_draft(ns, store)
            await self._flush_marks()
        window_targets = {
            ns: outbox.store.last_offset(self._scope(ns), WINDOW_STAGE) for ns in names
        }
        for ns, through in window_targets.items():
            await outbox.drain_through(self._scope(ns), WINDOW_STAGE, through)
            if not self._frontier_settled(ns, WINDOW_STAGE, through):
                return {**self.stats(), "frontier_pending": "window"}
        return self.stats()

    async def _flush_final_durable_bounded(
        self, namespace: str | None, timeout_s: float
    ) -> dict[str, Any]:
        """Finish a fixed discovery prefix D, then capture and finish one window prefix W.

        N and D are captured before the first await. The selected namespaces are
        closed and persisted after D settles, so turns and staged window items
        admitted there before that handoff can be included. W is captured once
        after the handoff; later W offsets never extend this caller's target.
        """
        outbox = self._outbox
        assert outbox is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        # Freeze the selected namespace set N and discovery cut D before an awaited
        # helper can admit work. This is not a source-at-entry cut within N: the
        # later close/persist handoff may include intervening turns and W items.
        names = (
            [namespace]
            if namespace is not None
            else list(
                dict.fromkeys(
                    [
                        *self._stores,
                        *(ns for ns, _ in self._staged),
                        *(ns for ns, _ in self._unmarked.values()),
                        *(scope.owner for scope in outbox.staged_scopes(WINDOW_STAGE)),
                        *(scope.owner for scope in outbox.store.item_scopes(DISCOVERY_STAGE)),
                        *(scope.owner for scope in outbox.store.item_scopes(WINDOW_STAGE)),
                        *(scope.owner for scope in outbox.store.hole_scopes(DISCOVERY_STAGE)),
                        *(scope.owner for scope in outbox.store.hole_scopes(WINDOW_STAGE)),
                        *(scope.owner for scope, _ in outbox.store.live_scopes()),
                    ]
                )
            )
        )
        accepted_namespaces = frozenset(names)
        discovery = {ns: outbox.store.last_offset(self._scope(ns), DISCOVERY_STAGE) for ns in names}
        phase = "recovery"
        scope_token = self._bounded_flush_names.set(accepted_namespaces)
        try:
            async with asyncio.timeout_at(deadline):
                for ns in names:
                    await self.recover_inline_resolver(ns)
                    await self._restore_draft(ns)
                    await self._persist_staged(
                        force=True, namespace=ns, accepted_namespaces=accepted_namespaces
                    )
                recovery = self._recover_task
                if recovery is not None:
                    try:
                        await asyncio.shield(recovery)
                    except asyncio.CancelledError:
                        if recovery.cancelled():
                            return {**self.stats(), "frontier_pending": "recovery"}
                        raise
                    except Exception:
                        return {**self.stats(), "frontier_pending": "recovery"}
                self._recovered = True
                phase = "discovery"
                for ns, through in discovery.items():
                    await outbox.wait_targets(
                        self._scope(ns),
                        {DISCOVERY_STAGE: through},
                        max(0.0, deadline - loop.time()),
                    )
                    if not self._frontier_settled(ns, DISCOVERY_STAGE, through):
                        return {**self.stats(), "frontier_pending": phase}
                phase = "window"
                for ns in names:
                    store = self._store(ns)
                    for win in store.windows.values():
                        if win.idle is not None:
                            win.idle.cancel()
                            win.idle = None
                    for win in list(store.windows.values()):
                        window = win.segmenter.close("flush")
                        if window is not None:
                            self._enqueue(ns, store, window, win)
                        self._prune(store, win)
                    for session in list(store.open_sessions):
                        self._enqueue_closed(ns, store, session)
                    store.open_sessions.clear()
                    store.last_session = None
                    await self._persist_staged(
                        force=True, namespace=ns, accepted_namespaces=accepted_namespaces
                    )
                    await self._persist_draft(ns, store)
                    await self._flush_marks(accepted_namespaces)
                # Capture W only after D observation and the selected close/persist
                # handoff. Work admitted above W remains for a later caller.
                window_targets = {
                    ns: outbox.store.last_offset(self._scope(ns), WINDOW_STAGE) for ns in names
                }
                for ns, through in window_targets.items():
                    await outbox.wait_targets(
                        self._scope(ns),
                        {WINDOW_STAGE: through},
                        max(0.0, deadline - loop.time()),
                    )
                    if not self._frontier_settled(ns, WINDOW_STAGE, through):
                        return {**self.stats(), "frontier_pending": phase}
                return self.stats()
        except TimeoutError:
            return {**self.stats(), "frontier_pending": phase}
        finally:
            self._bounded_flush_names.reset(scope_token)

    def _frontier_settled(self, namespace: str, stage: str, through: int) -> bool:
        outbox = self._outbox
        assert outbox is not None
        if through < 0:
            return True
        progress = outbox.book.progress(self._scope(namespace), stage)
        return progress.watermark >= through and not any(
            hole.offset <= through and not hole.waived for hole in progress.holes
        )

    @staticmethod
    def _receipt_exclusion_reason(record: MemoryRecord) -> str | None:
        if record.memory_type != "episodic":
            return None
        if record.status is RecordStatus.QUARANTINED and record.quarantined:
            return "quarantined"
        if record.status is RecordStatus.ACTIVATED and record.instruction_flag:
            return "instruction"
        return None

    @classmethod
    def _exclusion_snapshot(
        cls, record: MemoryRecord, policy_revision: str, reason: str
    ) -> dict[str, Any]:
        return {
            **cls._source_of(record),
            # The discovery-source row seals the raw snapshot and its policy disposition.
            "content_hash": fingerprint_payload(
                {
                    "binding": source_binding(record).binding_hash,
                    "source_seq": record.fingerprint.source_seq,
                    "status": record.status.value,
                    "quarantined": record.quarantined,
                    "instruction_flag": record.instruction_flag,
                    "policy_revision": policy_revision,
                    "reason": reason,
                }
            ),
        }

    async def mark_receipt_exclusions(
        self, namespace: str, records: Sequence[MemoryRecord], policy_revision: str
    ) -> None:
        """Seal policy-skipped raw sources at intake, before their discovery job is published."""
        outbox = self._outbox
        assert outbox is not None
        scope = self._scope(namespace)
        sources = [
            self._exclusion_snapshot(record, policy_revision, reason)
            for record in records
            if record.namespace == namespace
            and (reason := self._receipt_exclusion_reason(record)) is not None
            and not outbox.has_source(scope, DISCOVERY_STAGE, record.record_id)
            and not outbox.store.erased_sources(scope, WINDOW_STAGE, [record.record_id])
        ]
        if sources:
            await outbox.mark_sources(scope, DISCOVERY_STAGE, sources)

    async def receipt_coverage(
        self,
        namespace: str,
        record_ids: Sequence[str],
        discovery_offset: int,
        layers: Sequence[str],
        policy_revision: str,
        *,
        prior: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Bind a receipt's current sources to fixed targets and their durable dispositions.

        Membership alone is not completion: it is published after durable handoff,
        but a source can still be open, staged, pending, failed, or changed.
        Historical completed effects survive item pruning and remain valid under
        their unchanged source fence. A policy-excluded raw source needs an accepted
        discovery seal and settled discovery, with no window work for that source.
        """
        outbox = self._outbox
        if (
            outbox is None
            or not record_ids
            or len(set(record_ids)) != len(record_ids)
            or not policy_revision
        ):
            return None
        if type(discovery_offset) is not int or discovery_offset < 0:
            return None
        ids = set(record_ids)
        scope = self._scope(namespace)
        needed = {"facts": "facts", "graph": "graph_mentions", "summaries": "summaries"}
        if any(capability not in needed for capability in layers):
            return None
        expected: dict[str, dict[str, dict[str, Any]]] = {WINDOW_STAGE: {}, DISCOVERY_STAGE: {}}
        exclusions: dict[str, str] = {}
        for record_id in record_ids:
            record = await self._get(record_id)
            if record is None or record.namespace != namespace or record.record_id != record_id:
                return None
            reason = self._receipt_exclusion_reason(record)
            if reason is not None:
                exclusions[record_id] = reason
                expected[DISCOVERY_STAGE][record_id] = self._exclusion_snapshot(
                    record, policy_revision, reason
                )
            elif record.status is RecordStatus.ACTIVATED:
                expected[WINDOW_STAGE][record_id] = self._source_of(record)
            else:
                return None
        if exclusions and (
            outbox.store.erased_sources(scope, WINDOW_STAGE, list(exclusions))
            or any(outbox.has_source(scope, WINDOW_STAGE, record_id) for record_id in exclusions)
        ):
            return None
        snapshots: dict[str, tuple[str, str, int, str, int]] = {}
        for stage, sources in expected.items():
            if not sources:
                continue
            rows = outbox.source_snapshots(scope, stage, list(sources))
            if len(rows) != len(sources):
                return None
            for (record_id, source), row in zip(sources.items(), rows, strict=True):
                if (
                    row.get("namespace") != namespace
                    or any(row.get(key) != value for key, value in source.items())
                    or type(row.get("erasure_generation")) is not int
                ):
                    return None
                snapshots[record_id] = (
                    record_id,
                    str(row["source_id"]),
                    row["source_version"],
                    str(row["content_hash"]),
                    row["erasure_generation"],
                )
        store = self._stores.get(namespace)
        if store is not None and any(turn.record_id in ids for turn in store.segmenter.open_turns):
            return None
        if ids & (self._observing | set(self._unmarked) | set(self._marking)):
            return None
        if any(
            staged_ns == namespace and ids.intersection(payload.get("record_ids", ()))
            for staged_ns, payload in self._staged
        ):
            return None
        if any(
            ids.intersection(payload.get("record_ids", ()))
            for _, payload in outbox.staged_items(scope, WINDOW_STAGE)
        ):
            return None
        if any(outbox.store.draft_has_record(scope, WINDOW_STAGE, rid) for rid in ids):
            return None
        discovery_pending = [
            offset
            for offset, payload in outbox.pending_items(scope, DISCOVERY_STAGE)
            if isinstance(payload.get("manifest"), dict)
            and ids.intersection(payload["manifest"].get("source_record_ids", ()))
        ]
        window_pending: list[int] = []
        for offset, payload in outbox.pending_items(scope, WINDOW_STAGE):
            pending_ids = ids.intersection(payload.get("record_ids", ()))
            if pending_ids.intersection(exclusions):
                return None
            if pending_ids:
                window_pending.append(offset)
        d_progress = outbox.book.progress(scope, DISCOVERY_STAGE).watermark
        if discovery_offset > max(outbox.store.last_offset(scope, DISCOVERY_STAGE), d_progress):
            return None
        targets = {DISCOVERY_STAGE: max([discovery_offset, *discovery_pending])}
        prior_targets = prior.get("targets") if prior is not None else None
        if prior is not None and not isinstance(prior_targets, Mapping):
            return None
        if expected[WINDOW_STAGE]:
            w_base = (
                prior_targets.get(WINDOW_STAGE, -1)
                if isinstance(prior_targets, Mapping)
                else outbox.book.progress(scope, WINDOW_STAGE).watermark
            )
            w_target = max([w_base, *window_pending])
            if w_target < 0:
                return None  # another receipt's empty namespace barrier is not source coverage
            targets[WINDOW_STAGE] = w_target
        signature = tuple(snapshots[record_id] for record_id in record_ids)
        if prior is not None:
            assert isinstance(prior_targets, Mapping)
            if (
                signature != prior.get("snapshots")
                or exclusions != prior.get("exclusions")
                or policy_revision != prior.get("accepted_policy_revision")
                or targets.keys() != prior_targets.keys()
            ):
                return None
            if any(
                target > prior_targets[stage]
                or not self._frontier_settled(namespace, stage, prior_targets[stage])
                for stage, target in targets.items()
            ):
                return None
            targets = dict(prior_targets)
            effects = outbox.effect_status(scope) if expected[WINDOW_STAGE] else ()
            for record_id, source_id, version, content_hash, generation in signature:
                if record_id in exclusions:
                    continue
                for capability in layers:
                    layer = needed[capability]
                    if not any(
                        effect.get("stage") == WINDOW_STAGE
                        and effect.get("state") == "complete"
                        and effect.get("layer") == layer
                        and type(effect.get("offset")) is int
                        and effect["offset"] <= targets[WINDOW_STAGE]
                        and any(
                            source.get("namespace") == namespace
                            and source.get("record_id") == record_id
                            and source.get("source_id") == source_id
                            and source.get("source_version") == version
                            and source.get("content_hash") == content_hash
                            and source.get("erasure_generation") == generation
                            for source in effect.get("identity", {}).get("sources", ())
                            if isinstance(source, dict)
                        )
                        for effect in effects
                    ):
                        return None
        return {
            "targets": targets,
            "snapshots": signature,
            "accepted_policy_revision": policy_revision,
            "exclusions": exclusions,
        }

    async def close_session(self, namespace: str, session_id: str | None = None) -> dict[str, Any]:
        """The session-closed hook: cut the open window of ``session_id`` (default: the
        namespace's current session), process the namespace's queue in order, fire the call-2
        interface once. Returns what the hook returned."""
        await self._restore_draft(namespace)
        store = self._stores.get(namespace)
        if store is None:
            return {"status": "skipped", "reason": "no window state for this namespace"}
        session = session_id if session_id is not None else store.last_session
        if session is None:
            return {"status": "skipped", "reason": "no open session"}
        # Only the windows of this session are cut; every other window stays open.
        for win in list(store.windows.values()):
            open_turns = win.segmenter.open_turns
            if open_turns and open_turns[-1].session == session:
                window = win.segmenter.close("session_end")
                if window is not None:
                    self._enqueue(namespace, store, window, win)
                self._prune(store, win)
        store.open_sessions.pop(session, None)
        if store.last_session == session:
            store.last_session = next(reversed(store.open_sessions), None)
        before = self._counts["sessions_closed"]
        self._enqueue_closed(namespace, store, session)
        await self._persist_staged(force=True, namespace=namespace)
        await self._persist_draft(namespace, store)
        await self._flush_marks()
        if store.worker is not None and not store.worker.done():
            await asyncio.shield(store.worker)
        await self._drain(namespace, store, final=True)
        return {
            "status": "ok",
            "session_id": session,
            "closed": self._counts["sessions_closed"] - before,
            "hook": self.closed_results.get((namespace, session)),
        }

    async def _session_closed(
        self, ns: str, store: _Store, session: str, windows: int | None = None
    ) -> None:
        info = SessionClosed(
            namespace=ns,
            session_id=session,
            windows=store.session_windows.pop(session, 0) if windows is None else windows,
        )
        self._counts["sessions_closed"] += 1
        if self._on_closed is not None:
            self.closed_results[(ns, session)] = await self._on_closed(info)
            while len(self.closed_results) > 100:  # the last few, for close_session's reply
                self.closed_results.pop(next(iter(self.closed_results)))

    async def stop(self) -> None:
        """Settle owned native work before returning, including when callers cancel."""
        self._stopped = True
        if self._outbox is not None:
            self._outbox.request_stop()
        task = self._stop_task
        if task is not None and task.done():
            try:
                task.result()
            except BaseException:
                # A failed cleanup kept its providers open; a later stop may retry.
                task = None
        if task is None:
            task = asyncio.create_task(self._stop_inner(), context=background_admission_context())
            self._stop_task = task
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
            except BaseException:
                break
        # A native failure takes precedence over caller cancellation. The task
        # has settled all resources it could before either error is returned.
        task.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _stop_inner(self) -> None:
        """Cancel timers and workers. Windows still queued are abandoned (counted)."""
        if self._outbox is not None:
            if self._readiness_stages:
                await asyncio.gather(
                    *tuple(self._readiness_stages.values()), return_exceptions=True
                )
                self._readiness_stages.clear()
            stop_error: BaseException | None = None
            try:
                await self._persist_staged()
            except BaseException as exc:
                stop_error = exc
            # ER-10: stop admission before waiting, then join recovery through
            # its native claim result and lease bookkeeping before store close.
            # A failed stop or recovery keeps the outbox open for retry.
            try:
                await self._outbox.stop(_STOP_GRACE_S)
            except BaseException as exc:
                if stop_error is None:
                    stop_error = exc
            if self._recover_task is not None:
                try:
                    await asyncio.shield(self._recover_task)
                except BaseException as exc:
                    if stop_error is None:
                        stop_error = exc
            if stop_error is not None:
                raise stop_error
            if self._wake_tasks:
                await asyncio.gather(*tuple(self._wake_tasks), return_exceptions=True)
        self._prefetched.clear()
        for store in self._stores.values():
            for win in store.windows.values():
                if win.idle is not None:
                    win.idle.cancel()
            if store.batch_timer is not None:
                store.batch_timer.cancel()
                store.batch_timer = None
            if store.worker is not None and not store.worker.done():
                # let the job in hand finish its writes (the drain loop stops after it), but
                # never wait on a stuck model call for long
                await asyncio.wait({store.worker}, timeout=_STOP_GRACE_S)
                if not store.worker.done():
                    store.worker.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await store.worker
            self._counts["jobs_abandoned"] += sum(1 for j in store.queue if j.window is not None)
            store.queue.clear()
        if self._outbox is not None:
            self._counts["jobs_persisted"] += self._outbox.depth()
            self._outbox.close()
        if self._env is not None:
            self._env.ledger.close()

    # -- outbox (F-04) ----------------------------------------------------------------------

    def _recover_in_background(self) -> None:
        """First write of a process: resume leftovers of the last run (async mode only; in batch
        mode ``flush`` drains everything, as for a fresh queue)."""
        if self._recovered or self._outbox is None or self._stopped:
            return
        self._recovered = True
        if self._async:
            outbox = self._outbox

            async def recover() -> Any:
                # Scheduling can precede stop while first execution follows it.
                # Do not let outbox.start reset the synchronous stop request.
                if self._stopped:
                    return None
                return await outbox.start()

            self._recover_task = asyncio.get_running_loop().create_task(
                recover(), context=background_admission_context()
            )

    async def _await_recovery(self) -> None:
        self._recovered = True
        task = self._recover_task
        if task is not None:
            await asyncio.shield(task)

    async def readiness(
        self,
        namespace: str,
        capabilities: Sequence[str] = (WINDOW_STAGE,),
        timeout: float = 0.0,  # noqa: ASYNC109 - the barrier budget
        *,
        targets: Mapping[str, int] | None = None,
    ) -> Any:
        """Read barrier over the outbox (see ``InlineRunner.wait``); None when it is off."""
        if self._outbox is None:
            return None
        outbox = self._outbox
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(timeout, 0.0)
        requested = tuple(capabilities)

        def pending_result(outcome: Any | None = None) -> Any:
            if outcome is None:
                return _PendingReadinessOutcome(requested)
            if WINDOW_STAGE not in requested:
                return outcome
            return replace(
                outcome,
                status="partial",
                ready=tuple(cap for cap in outcome.ready if cap != WINDOW_STAGE),
                pending=tuple(dict.fromkeys((*outcome.pending, WINDOW_STAGE))),
            )

        if getattr(self, "_stopped", False):
            return pending_result()

        async def snapshot() -> Any:
            if targets is not None:
                return await outbox.wait_targets(self._scope(namespace), targets, 0.0)
            return await outbox.wait(self._scope(namespace), list(requested), 0.0)

        if timeout <= 0:
            # A zero budget cannot certify the current durable watermark: even
            # the outbox's snapshot can block on native storage. Its registered
            # stages are local configuration, so unavailable capabilities can
            # still be reported without touching storage or starting a task.
            if not requested:
                return _PendingReadinessOutcome((), status="ready")
            stages = getattr(outbox, "stages", None)
            available = set(stages) if stages is not None else set(requested)
            return _PendingReadinessOutcome(
                pending=tuple(cap for cap in requested if cap in available),
                unavailable=tuple(cap for cap in requested if cap not in available),
            )

        try:
            observed = await asyncio.wait_for(snapshot(), timeout=max(0.0, deadline - loop.time()))
        except Exception:
            return pending_result()
        recovery = self._recover_task
        if recovery is not None:
            try:
                await asyncio.wait_for(
                    asyncio.shield(recovery), timeout=max(0.0, deadline - loop.time())
                )
            except Exception as exc:
                # A pinned read can hold the old provider while a detached
                # recovery waits for mutation admission during DRAIN. A failed
                # recovery is also pending, never an all-ready checkpoint.
                # The worker continues after a timed-out read releases its holder.
                if not isinstance(exc, TimeoutError):
                    _log.warning("window.recovery_pending", error=type(exc).__name__)
                return pending_result(observed)
        self._recovered = True
        if getattr(self, "_stopped", False):
            return _PendingReadinessOutcome(requested)
        stages = getattr(self, "_readiness_stages", None)
        if stages is None:
            stages = self._readiness_stages = {}
        staged = stages.get(namespace)
        if staged is None or staged.done():
            if staged is not None:
                with contextlib.suppress(Exception):
                    staged.result()
            staged = loop.create_task(
                self._persist_staged(namespace=namespace),
                context=background_admission_context(),
            )
            stages[namespace] = staged
        try:
            await asyncio.wait_for(asyncio.shield(staged), timeout=max(0.0, deadline - loop.time()))
        except Exception as exc:
            if not isinstance(exc, TimeoutError):
                _log.warning("window.staging_pending", error=type(exc).__name__)
            return pending_result(observed)
        if getattr(self, "_stopped", False):
            return _PendingReadinessOutcome(requested)
        try:
            remaining = max(0.0, deadline - loop.time())
            observe = (
                outbox.wait_targets(self._scope(namespace), targets, remaining)
                if targets is not None
                else outbox.wait(self._scope(namespace), list(requested), remaining)
            )
            outcome = await asyncio.wait_for(observe, timeout=remaining)
        except Exception:
            return pending_result(observed)
        if WINDOW_STAGE in capabilities and outbox.staged_items(
            self._scope(namespace), WINDOW_STAGE
        ):
            return replace(
                outcome,
                status="partial",
                ready=tuple(cap for cap in outcome.ready if cap != WINDOW_STAGE),
                pending=tuple(dict.fromkeys((*outcome.pending, WINDOW_STAGE))),
            )
        return outcome

    def derivation_effect_status(self, namespace: str) -> list[dict[str, Any]]:
        """Durable layer counts/failures; empty when the outbox is disabled."""
        if self._outbox is None or not hasattr(self._outbox, "effect_status"):
            return []
        status = self._outbox.effect_status(self._scope(namespace))
        return status if isinstance(status, list) else []

    def _forget_in_item(self, payload: dict[str, Any], record_id: str) -> dict[str, Any] | None:
        """A queued item loses a forgotten turn; an item left with no turn becomes a no-op."""
        if payload.get("kind") == "required_derivation":
            manifest = payload.get("manifest")
            if not isinstance(manifest, dict) or record_id not in manifest.get(
                "source_record_ids", []
            ):
                return None
            kept = [rid for rid in manifest["source_record_ids"] if rid != record_id]
            return {
                **payload,
                "manifest": {**manifest, "source_record_ids": kept},
                "erased": not kept,
            }
        ids = payload.get("record_ids")
        sources = payload.get("survivor_sources")
        source_ids = (
            [source.get("record_id") for source in sources if isinstance(source, dict)]
            if isinstance(sources, list)
            else []
        )
        if (
            payload.get("kind") not in ("window", "window_context_missing")
            or not isinstance(ids, list)
            or (record_id not in ids and record_id not in source_ids)
        ):
            return None
        self._counts["turns_dropped_forget"] += 1
        kept = [r for r in ids if r != record_id]
        if not kept:
            self._counts["windows_cancelled_forget"] += 1
            return {
                key: value
                for key, value in {
                    **payload,
                    "kind": "empty",
                    "record_ids": [],
                    "source_snapshots": [],
                }.items()
                if key != "survivor_sources"
            }
        updated = {**payload, "record_ids": kept}
        if isinstance(payload.get("source_snapshots"), list):
            updated["source_snapshots"] = [
                source
                for source in payload["source_snapshots"]
                if isinstance(source, dict) and source.get("record_id") != record_id
            ]
        if isinstance(payload.get("survivor_sources"), list):
            updated["survivor_sources"] = [
                source
                for source in payload["survivor_sources"]
                if isinstance(source, dict) and source.get("record_id") != record_id
            ]
        return updated

    async def _outbox_prepare(self, scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        """Outbox handler, phase 1 (no lock held): the window's model calls, or the session
        hook (call 2, a model call in waiting)."""
        ns = scope.owner
        store = self._store(ns)
        kind = payload.get("kind")
        if kind == "closed":
            return ("closed", payload)
        if kind == "window_context_missing":
            raise RuntimeError("survivor re-derive is blocked: completed window context is missing")
        if kind != "window":
            return None
        ledger = _costs.installed()
        if ledger is not None and ledger.budget is not None and ledger.budget_exhausted(ns):
            # W2-12 (W-26 D): the namespace's budget is spent. No model call; the commit phase
            # parks the item underived in the outbox, and ``resume_deferred`` derives it later.
            ledger.budget.note_paused(ns)
            self._counts["windows_deferred_budget"] += 1
            return ("deferred", payload)
        record_ids = self._survivor_rederive_ids(ns, payload)
        window_context = self._window_context(payload)
        window = Window(
            turns=[WindowTurn(record_id=r, text="", tokens=1) for r in record_ids],
            reason=str(payload.get("reason", "")),
            session=payload.get("session"),
        )
        if self._batcher is not None:  # W2-05: a batched call may have prepared this offset already
            if (ns, offset) in self._prefetched:
                ready = self._prefetched.pop((ns, offset))
                if (
                    ready is not None
                    and not ready.job.cancelled
                    and ready.job.members == frozenset(record_ids)
                ):
                    store.inflight = ready.job
                    annotated = await self._with_model_annotations(ns, ready)
                    if isinstance(annotated, _Prepared):
                        annotated = replace(annotated, window_context=window_context)
                    return ("window", annotated)
                store.inflight = (
                    None  # stale batch result: rebuild from this item's current sources
                )
            batched = await self._outbox_prepare_batch(ns, store, offset)
            if batched is not _MISSING:
                return ("window", await self._with_model_annotations(ns, batched))
        job = _Job(
            ns,
            window=window,
            members=frozenset(window.record_ids),
            conversation_id=payload.get("conversation_id"),
        )
        store.inflight = job  # a forget during the call cancels it
        try:
            prepared = await self._prepare_job(ns, job, strict=True)
            if prepared is None:
                return ("context_only", window_context)
            prepared = await self._with_model_annotations(ns, prepared)
            if isinstance(prepared, _Prepared):
                prepared = replace(prepared, window_context=window_context)
        except BaseException:
            store.inflight = None
            raise
        return ("window", prepared)

    def _rule_annotations(
        self, record: MemoryRecord, source: IngestionSourceSnapshot, result: Any
    ) -> AnnotationBatch:
        """The rules-only batch of one source: its bound mentions plus the exact mentions a
        configured extractor found (DS-18), bound to the source here; the batch is recorded
        even when they do not bind (the source changed): never a fact either way."""
        mentions: list[Any] = list(record.fingerprint.entity_mentions)
        found = tuple(getattr(result, "mentions", ()) or ())
        if found:
            try:
                bound = bind_gliner_mentions(record, found)
            except GlinerMentionError:
                self._counts["annotations_source_changed"] += 1
                bound = ()
            held = {(m.start, m.end, m.label) for m in mentions}
            mentions.extend(m for m in bound if (m.start, m.end, m.label) not in held)
        return AnnotationBatch(
            source=source, mentions=tuple(mentions), producer_revision=self._rules_revision()
        )

    def _rules_revision(self) -> str:
        """RM-154: the rules path's producer revision, from configuration only: the configured
        extractor's identity whenever one is configured, whatever it found (an empty result is
        still that extractor's), the same for every batch of an item, excluded sources too."""
        if self._non_generative_extractor is None:
            return "personal-rules:1"
        identity = str(getattr(self._non_generative_extractor, "identity", "configured"))
        return f"personal-rules:1+{identity}"

    async def _with_model_annotations(self, ns: str, prepared: Any) -> Any:
        """DS-04 (ADR-090 item 6): the model path's per-source annotation batches.

        Like the rules-only path, every source of the window item gets one batch whatever the
        fact yield: zero facts, rejected facts or an uncited source still record their exact
        source mentions (an explicit empty batch for a source that is not a live input). The
        mentions are the pre-pass GLiNER hints when the pre-pass runs GLiNER, else the source
        record's own bound mentions. They are unasserted annotations (ADR-076), never facts."""
        if (
            self._rule_only
            or not isinstance(prepared, _Prepared)
            or prepared.annotation_batches
            or prepared.job.window is None
        ):
            return prepared
        window = prepared.job.window
        snapshots = self._membership(ns, window.record_ids)
        records = [
            r
            for r in prepared.records
            if snapshots is None or _snapshot_matches(snapshots.get(r.record_id), r)
        ]
        live_ids = {r.record_id for r in records}
        excluded = [rid for rid in window.record_ids if rid not in live_ids]
        by_record: dict[str, list[Any]] = {}
        pre = self._prepass if self._prepass is not None and self._prepass.uses_gliner else None
        # RM-154: the revision comes from configuration, never from what was found or read.
        revision = f"prepass:{pre.producer_id}" if pre is not None else "window-extraction:base"
        if pre is not None and records:
            # RM-154: only the live snapshot inputs reach the model (a stale or erased source's
            # text is never run, and so never cached as hints either).
            hints = await pre.ahints(records, namespace=ns)
            for line, mention in hints.gliner_mentions:
                if 1 <= line <= len(records):
                    rid = records[line - 1].record_id
                    by_record.setdefault(rid, []).append(mention)
        batches: list[AnnotationBatch] = []
        for record in records:
            mentions: tuple[Any, ...] = record.fingerprint.entity_mentions
            found = by_record.get(record.record_id)
            if found:
                try:
                    mentions = bind_gliner_mentions(record, found)
                except GlinerMentionError:
                    self._counts["annotations_source_changed"] += 1
                    mentions = ()
            batches.append(
                AnnotationBatch(
                    source=_source_snapshot(record, snapshots),
                    mentions=mentions,
                    producer_revision=revision,
                )
            )
        batches.extend(_excluded_batches(excluded, snapshots, revision))
        if excluded:
            self._counts["annotation_sources_excluded"] += len(excluded)
        if not batches:
            return prepared
        self._counts["annotation_batches"] += len(batches)
        return replace(prepared, annotation_batches=tuple(batches))

    async def _discovery_prepare(
        self, scope: OwnerScope, offset: int, payload: dict[str, Any]
    ) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
        """Resolve a discovery manifest to ``(namespace, replay, repair)``: the sources missing
        from durable window state (replayed through ``observe``), and the sources that are in a
        durable item or draft but have no active membership (RM-143 (a): a crash after the
        work was persisted and before the membership was published; only the membership is
        written again)."""
        if payload.get("kind") != "required_derivation":
            raise ValueError("window discovery item has an unknown kind")
        manifest = payload.get("manifest")
        if not isinstance(manifest, dict):
            raise ValueError("window discovery item has no manifest")
        ids = tuple(str(record_id) for record_id in manifest.get("source_record_ids", []))
        if not ids:
            raise ValueError("window discovery manifest has no source records")
        namespace = manifest.get("namespace")
        if not isinstance(namespace, str) or not namespace:
            raise ValueError("window discovery manifest has no namespace")
        window_scope = self._scope(namespace)
        assert self._outbox is not None
        replay: list[str] = []
        repair: list[str] = []
        for record_id in ids:
            if (
                record_id in self._observing
                or record_id in self._unmarked
                or record_id in self._marking
            ):
                continue  # this process is accepting it right now: never observe it twice
            if not self._outbox.contains_record(window_scope, WINDOW_STAGE, record_id):
                replay.append(record_id)
            elif not self._outbox.has_source(window_scope, WINDOW_STAGE, record_id):
                repair.append(record_id)
        return namespace, tuple(replay), tuple(repair)

    async def _discovery_commit(
        self, scope: OwnerScope, offset: int, prepared: tuple[str, tuple[str, ...], tuple[str, ...]]
    ) -> None:
        """Replay missing raw records through the one canonical window observer, and publish
        the missing membership of records already in durable work."""
        namespace, replay, repair = prepared
        sources: list[dict[str, Any]] = []
        for record_id in repair:
            record = await self._get(record_id)
            if record is None or record.status is not RecordStatus.ACTIVATED:
                continue  # forgotten meanwhile: its membership stays absent (the fence holds)
            sources.append(self._source_of(record))
        if sources:
            assert self._outbox is not None
            # An erased (inactive) row is never reactivated: ``mark_sources`` refuses it.
            await self._outbox.mark_sources(self._scope(namespace), WINDOW_STAGE, sources)
            self._counts["membership_repaired"] += len(sources)
        for record_id in replay:
            record = await self._get(record_id)
            if record is None or record.status is RecordStatus.DELETED:
                continue
            message = record.source.message or {}
            session = message.get("session_id") if isinstance(message, dict) else None
            await self.observe(record, session if isinstance(session, str) else None)

    # -- batching (W2-05) ---------------------------------------------------------------------

    def _outbox_items(self, ns: str, start: int | None) -> tuple[list[BatchItem], bool]:
        """The leading run of queued window items (from offset ``start``) and whether a
        non-window item (a session close) follows them, which makes the run final."""
        assert self._outbox is not None
        scope = self._scope(ns)
        items: list[BatchItem] = []
        sentinel = False
        for offset, payload in self._outbox.pending_items(scope, WINDOW_STAGE):
            if start is not None and offset < start:
                continue
            if payload.get("kind") != "window":
                sentinel = True
                break
            items.append(
                BatchItem(
                    (scope.tenant, scope.owner, payload.get("conversation_id")),
                    (offset, payload),
                    max(int(payload.get("tokens", 1)), 1),
                    float(payload.get("staged_at", 0.0)),  # no stamp (old row): old enough
                )
            )
        return items, sentinel

    async def _outbox_prepare_batch(self, ns: str, store: _Store, offset: int) -> Any:
        """Outbox mode: if ``offset`` opens a batch of 2+ queued windows, make ONE call for all of
        them, keep the other windows' results for their own offsets and return this one's.
        ``_MISSING`` when the window is to run alone. A crash loses nothing: every window is
        still its own durable row, the stash is only a cache."""
        assert self._batcher is not None
        items, _ = self._outbox_items(ns, offset)
        if not items or items[0].ref[0] != offset:  # type: ignore[index]
            return _MISSING
        plans = self._batcher.plan(items, self._clock(), final=True)
        batch = plans[0].items if plans else ()
        if len(batch) < 2:
            return _MISSING
        jobs: list[_Job] = []
        for item in batch:
            payload = item.ref[1]  # type: ignore[index]
            record_ids = self._survivor_rederive_ids(ns, payload)
            window = Window(
                turns=[WindowTurn(record_id=r, text="", tokens=1) for r in record_ids],
                reason=str(payload.get("reason", "")),
                session=payload.get("session"),
            )
            jobs.append(
                _Job(
                    ns,
                    window=window,
                    members=frozenset(window.record_ids),
                    conversation_id=payload.get("conversation_id"),
                )
            )
        store.inflight_batch = jobs
        try:
            prepared = await self._prepare_batch(ns, jobs, strict=True, reason=plans[0].reason)
        finally:
            store.inflight_batch = []
        for item, ready in zip(batch[1:], prepared[1:], strict=True):
            payload = item.ref[1]  # type: ignore[index]
            if isinstance(ready, _Prepared):
                ready = replace(ready, window_context=self._window_context(payload))
            self._prefetched[(ns, item.ref[0])] = ready  # type: ignore[index]
        first = prepared[0]
        first_payload = batch[0].ref[1]  # type: ignore[index]
        if isinstance(first, _Prepared):
            first = replace(first, window_context=self._window_context(first_payload))
        store.inflight = first.job if first is not None else None
        return first

    @staticmethod
    def _window_context(payload: Mapping[str, Any]) -> dict[str, Any]:
        """The non-content fields needed to replay the original window grouping and rules."""
        return {
            "window_key": payload.get("window_key"),
            "reason": payload.get("reason"),
            "session": payload.get("session"),
            "conversation_id": payload.get("conversation_id"),
        }

    def _survivor_rederive_ids(self, namespace: str, payload: Mapping[str, Any]) -> list[str]:
        """Honor the source snapshots captured atomically with survivor intent creation."""
        ids = [str(value) for value in payload.get("record_ids", ()) if value]
        expected = payload.get("survivor_sources")
        if not isinstance(expected, list):
            return ids
        by_id = {
            str(source.get("record_id")): source
            for source in expected
            if isinstance(source, Mapping) and source.get("record_id")
        }
        if not ids or len(by_id) != len(ids) or self._outbox is None:
            return []
        snapshots = self._membership(namespace, ids)
        if snapshots is None:
            return []
        current = {str(source.get("record_id")): source for source in snapshots.values()}
        fields = ("source_id", "source_version", "content_hash", "erasure_generation")
        return [
            record_id
            for record_id in ids
            if record_id in current
            and all(current[record_id].get(key) == by_id[record_id].get(key) for key in fields)
        ]

    def _outbox_batch_ready(self, ns: str, store: _Store) -> bool:
        """Background drain gate (outbox mode): False holds the queued windows for company."""
        assert self._batcher is not None
        items, sentinel = self._outbox_items(ns, None)
        if not items:
            return True
        now = self._clock()
        if self._batcher.plan(items, now, final=sentinel):
            return True
        self._hold(ns, store, items, now)
        return False

    def _take_batch(self, ns: str, store: _Store, final: bool) -> list[_Job] | None:
        """In-memory mode: the next jobs to run (one job, a session-closed sentinel, or a batch of
        windows), or None when the queued windows are held for company."""
        assert self._batcher is not None
        head = store.queue[0]
        if head.closed_session is not None:
            return [head]
        items: list[BatchItem] = []
        sentinel = False
        for job in store.queue:
            if job.closed_session is not None:
                sentinel = True
                break
            items.append(
                BatchItem((ns, job.conversation_id), job, max(job.tokens, 1), job.queued_at)
            )
        now = self._clock()
        plans = self._batcher.plan(items, now, final=final or sentinel)
        if plans:
            self._batch_reason = plans[0].reason
            return [i.ref for i in plans[0].items]  # type: ignore[misc]
        self._hold(ns, store, items, now)
        return None

    def _hold(self, ns: str, store: _Store, items: list[BatchItem], now: float) -> None:
        assert self._batcher is not None
        wait = self._batcher.next_wake(items, now) or 0.0
        self._counts["batch_held"] += 1
        tap.event(
            "write.batch.held",
            windows=len(items),
            tokens=sum(i.tokens for i in items),
            wait_s=round(wait, 3),
        )
        if not self._async or self._stopped:
            return
        if store.batch_timer is not None:
            store.batch_timer.cancel()
        loop = asyncio.get_running_loop()

        def wake() -> None:
            store.batch_timer = None
            if not self._stopped:
                self._ensure_worker(ns, store)

        store.batch_timer = loop.call_later(
            max(wait, 0.01), wake, context=background_admission_context()
        )

    async def _drain_batch(self, ns: str, store: _Store, jobs: list[_Job]) -> None:
        for job in jobs:
            store.queue.remove(job)
        store.inflight_batch = list(jobs)
        try:
            with tap.request("job", stage="window_extract"), _ops.stage("write", "window_extract"):
                prepared = await self._prepare_batch(
                    ns, jobs, strict=False, reason=self._batch_reason
                )
                for ready in prepared:
                    if ready is not None:
                        await self._commit_job(ns, store, ready)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # one bad batch never stops the queue
            self._counts["jobs_failed"] += 1
            tap.event("write.window.job_failed", error=type(exc).__name__)
            _log.warning("window.job_failed", namespace=ns, error=str(exc), exc_info=True)
        finally:
            store.inflight_batch = []

    async def _prepare_batch(
        self, ns: str, jobs: list[_Job], *, strict: bool, reason: str = ""
    ) -> list[_Prepared | None]:
        """ONE extraction call for several windows of one namespace. The windows keep their own
        numbered blocks (line numbers run on across the blocks, so a cited line names one window),
        and each window's items are mapped back to its own turns and validated against its own
        lines. Episodes stay one call per window. Result aligned with ``jobs``."""
        out: list[_Prepared | None] = [None] * len(jobs)
        live: list[tuple[int, _Job, list[MemoryRecord]]] = []
        for i, job in enumerate(jobs):
            if job.cancelled or job.window is None:
                continue
            records = await self._live_turns(job.window)
            if not records:
                self._counts["windows_empty"] += 1
                tap.event(
                    "write.window.skipped", reason="no_live_turns", turns=len(job.window.turns)
                )
                if insp.inspect_enabled():
                    self._members_event(
                        ns,
                        job.window,
                        [t.record_id for t in job.window.turns],
                        "skipped",
                        reason="no_live_turns",
                    )
                continue
            if not self._rule_only:
                records = self._snapshot_live(ns, job.window, records)
                if not records:
                    out[i] = self._stale_only(job, ns)
                    continue
            verdict = await self._prepass_verdict(records, namespace=ns)
            if verdict == "skip":
                out[i] = self._skipped(job, records, ns)
                continue
            if verdict == "episode_only":  # FU-GAPS: a quiet window still gets its episode
                out[i] = await self._prepare_records(
                    ns, job, records, strict=strict, episode_only=True
                )
                continue
            live.append((i, job, records))
        if len(live) == 1:
            i, job, records = live[0]
            out[i] = await self._prepare_records(ns, job, records, strict=strict)
            return out
        if not live:
            return out
        lines: list[str] = []
        spans: list[tuple[int, int]] = []
        texts_by_window: list[list[str]] = []
        people: list[str] = []
        base = 0
        for w, (_i, _job, records) in enumerate(live):
            _, texts, who = build_transcript(records)
            people.extend(p for p in who if p not in people)
            lines.append(f"=== window {w + 1} of {len(live)} ===")
            lines.extend(
                f"[{base + n}] [{rec.valid_from:%Y-%m-%d}] {text}"
                for n, (rec, text) in enumerate(zip(records, texts, strict=True), 1)
            )
            spans.append((base, len(records)))
            texts_by_window.append(texts)
            base += len(records)
        transcript = "\n".join(lines)
        all_ids = [r.record_id for _, _, records in live for r in records]
        batch_id = fingerprint_payload({"ns": ns, "turns": all_ids})[:12]
        variables: dict[str, Any] = {
            "content": transcript,
            "participants": ", ".join(people),
            "turn_count": base,
        }
        if self._ctx is not None:
            known_seq, horizon_limited = _known_batch_horizon([records for _, _, records in live])
            variables = await self._with_prompt_context(
                ns,
                variables,
                [t for texts in texts_by_window for t in texts],
                len(live),
                live[0][1].conversation_id,
                known_seq=known_seq,
                horizon_limited=horizon_limited,
            )
        self._counts["windows_processed"] += len(live)
        self._counts["batches"] += 1
        self._counts["batched_windows"] += len(live)
        tap.event(
            "write.batch.planned",
            id=batch_id,
            windows=len(live),
            turns=base,
            tokens=estimate_tokens(transcript),
            reason=reason,
            sections=list(self._batch_sections),
        )
        merged_all, failed = await self._run_groups(
            ns, [self._batch_sections], variables, transcript, all_ids, batch_id
        )
        if strict and failed and not merged_all:
            tap.event("write.batch.failed", id=batch_id, windows=len(live))
            if insp.inspect_enabled():
                for _i, failed_job, failed_records in live:
                    self._members_event(
                        ns,
                        failed_job.window,
                        [r.record_id for r in failed_records],
                        "failed",
                        batch=batch_id,
                        reason="batch_call_failed",
                    )
            raise WindowCallFailed("the batched window call failed")
        per_window: list[dict[str, Any]] = [{} for _ in live]
        for section, raw in merged_all.items():
            if raw is _MISSING:
                for merged in per_window:
                    merged[section] = _MISSING
                continue
            if section == "episode":
                for merged, part in zip(per_window, split_batch_episodes(raw, spans), strict=True):
                    merged[section] = part
                continue
            parts, cross = split_batch_section(section, raw, spans)
            for merged, part in zip(per_window, parts, strict=True):
                merged[section] = part
            if cross:
                self._counts["batch_cross_window"] += cross
                if section == "facts":  # an item that cites two windows is grounded in neither
                    self._counts["facts_returned"] += cross
                    self._counts["facts_ungrounded"] += cross
                tap.event("write.batch.cross_window", section=section, dropped=cross, id=batch_id)
        for w, (i, job, records) in enumerate(live):
            member_ids = [r.record_id for r in records]
            window_id = fingerprint_payload({"ns": ns, "turns": member_ids})[:12]
            window_failed = failed
            if "episode" in self.sections and self._ctx is None:
                ep_transcript, _, who = build_transcript(records)
                ep_vars = {
                    "content": ep_transcript,
                    "participants": ", ".join(who),
                    "turn_count": len(records),
                }
                got, ep_failed = await self._run_groups(
                    ns, [("episode",)], ep_vars, ep_transcript, member_ids, window_id
                )
                per_window[w].update(got)
                window_failed = window_failed or ep_failed
            tap.event(
                "write.batch.window",
                id=window_id,
                batch=batch_id,
                first_line=spans[w][0] + 1,
                turns=len(records),
            )
            if insp.inspect_enabled():
                self._members_event(
                    ns,
                    job.window,
                    member_ids,
                    "failed" if window_failed else "planned",
                    window_id=window_id,
                    batch=batch_id,
                    reason="batch_call_failed" if window_failed else None,
                    prepass="full" if self._prepass else None,
                    excluded=_excluded(job.window, member_ids),
                )
            with insp.inspect_scope(window_id=window_id):
                await self._compile_items(ns, job, records, per_window[w], window_id)
            if job.cancelled:
                self._counts["windows_cancelled_forget"] += 1
                await self._purge_window_cache(member_ids)
                continue
            out[i] = _Prepared(
                job,
                records,
                per_window[w],
                texts_by_window[w],
                window_id,
                2 if "episode" in self.sections and self._ctx is None else 1,
                window_failed,
            )
        return out

    async def _outbox_commit(self, scope: OwnerScope, offset: int, prepared: Any) -> None:
        """Outbox handler, phase 2: the deposits (each locks the namespace itself)."""
        if prepared is None:
            return
        ns = scope.owner
        store = self._store(ns)
        kind, body = prepared
        try:
            if kind == "closed":
                await self._session_closed(ns, store, body["session"], int(body.get("windows", 0)))
            elif kind == "context_only":
                return
            elif kind == "deferred":
                assert self._outbox is not None
                await self._outbox.park(scope, WINDOW_STAGE, body)
            elif body is not None:
                await self._commit_job(ns, store, body)
        finally:
            store.inflight = None

    def _outbox_finalization_artifacts(self, prepared: Any, effects: list[dict[str, Any]]) -> None:
        """Bind the facts effect to the canonical records actually deposited."""
        from memspine.store.resolver_projection import ResolverProjectionManifest

        if not isinstance(prepared, tuple) or prepared[0] != "window":
            return
        body = prepared[1]
        if not isinstance(body, _Prepared) or not self._resolver_enabled:
            return
        manifest = ResolverProjectionManifest.model_validate(
            {"claims": body.rule_deposits}
        ).model_dump(mode="json")
        for effect in effects:
            if effect.get("layer") == "facts":
                artifact = effect.get("artifact")
                if artifact is not None and not isinstance(artifact, dict):
                    raise ValueError("facts effect artifact is malformed")
                effect["artifact"] = {**(artifact or {}), "resolver_projection": manifest}
                return
        if manifest["claims"]:
            raise ValueError("deposited resolver claims have no facts effect")

    async def _outbox_project_finalized(
        self, scope: OwnerScope, offset: int, effects: Sequence[dict[str, Any]]
    ) -> None:
        """Recover or project only the persisted, complete facts receipt."""
        if self._resolver is None:
            return
        facts = [effect for effect in effects if effect.get("layer") == "facts"]
        if len(facts) != 1:
            raise ValueError("completed window has no unique facts receipt")
        await self._resolver.project_finalized_receipt(scope.owner, facts[0], offset=offset)

    def _outbox_effect_results(self, prepared: Any) -> dict[str, Any]:
        """Summarise committed window outputs for the durable readiness ledger."""
        layers: dict[str, int] = {}
        if "facts" in self.sections:
            layers["facts"] = 0
        if "edges" in self.sections:
            layers["graph_mentions"] = 0
        if "episode" in self.sections:
            layers["summaries"] = 0
        if self._rule_only:  # RM-42: the unresolved candidates of every rules window
            layers["unresolved"] = 0
        if prepared is None:
            return layers
        kind, body = prepared
        if kind == "context_only":
            results = {
                layer: {
                    "count": 0,
                    "producer_revision": "window-extraction:base",
                    "policy_revision": self._policy_revision,
                }
                for layer in layers
            }
            if results:
                layer = "facts" if "facts" in results else next(iter(results))
                results[layer]["artifact"] = {"window_context": dict(body)}
            return results
        if kind != "window" or body is None:
            return layers
        merged = body.merged
        if "facts" in layers and isinstance(merged.get("facts"), list):
            layers["facts"] = len(merged["facts"])
        if "facts" in layers and body.rule_facts:
            layers["facts"] = len(body.rule_facts)
        if body.annotation_batches:
            layers["annotations"] = sum(len(batch.mentions) for batch in body.annotation_batches)
        if "unresolved" in layers:
            layers["unresolved"] = len(body.unresolved)
        if "graph_mentions" in layers and isinstance(merged.get("edges"), list):
            layers["graph_mentions"] = len(merged["edges"])
        if "summaries" in layers and merged.get("episode") not in (None, "", [], {}):
            layers["summaries"] = 1
        results = {
            layer: {
                "count": count,
                "producer_revision": "window-extraction:base",
                "policy_revision": self._policy_revision,
            }
            for layer, count in layers.items()
        }
        if body.annotation_batches:
            results["annotations"] = {
                "count": layers["annotations"],
                "artifact": {
                    "annotation_batches": [
                        batch.model_dump(mode="json") for batch in body.annotation_batches
                    ]
                },
                "producer_revision": "+".join(
                    sorted({batch.producer_revision for batch in body.annotation_batches})
                ),
                "policy_revision": self._policy_revision,
            }
        if "unresolved" in layers:
            # Always written for a rules window (an empty list too): the latest effect over a
            # source states its current unresolved set, so a re-resolution can empty it.
            results["unresolved"] = {
                "count": layers["unresolved"],
                "artifact": {
                    "unresolved_annotations": [a.model_dump(mode="json") for a in body.unresolved]
                },
                "producer_revision": "+".join(
                    sorted({a.producer_revision for a in body.unresolved})
                )
                or "personal-rules:1",
                "policy_revision": self._policy_revision,
            }
        if isinstance(prepared, tuple) and prepared[0] == "window":
            body = prepared[1]
            if isinstance(body, _Prepared) and body.window_context is not None:
                unresolved = results.get("unresolved")
                if isinstance(unresolved, dict):
                    artifact = unresolved.get("artifact")
                    artifact = dict(artifact) if isinstance(artifact, dict) else {}
                    artifact["window_context"] = dict(body.window_context)
                    unresolved["artifact"] = artifact
                # This quote-free artifact survives item compaction with the effect. The erasure
                # transaction deletes it together with every source-bound effect row.
                for layer in ("facts", "unresolved", *results.keys()):
                    result = results.get(layer)
                    if not isinstance(result, dict) or layer == "annotations":
                        continue
                    artifact = result.get("artifact")
                    artifact = dict(artifact) if isinstance(artifact, dict) else {}
                    artifact["window_context"] = dict(body.window_context)
                    result["artifact"] = artifact
                    break
        return results

    def unresolved_annotations(self, namespace: str) -> list[dict[str, Any]]:
        """RM-42: the current unresolved annotations of ``namespace`` (inspection; never facts).

        For every source, the latest window effect over it states its set (a later rules run,
        e.g. after a policy or registry activation, replaces an earlier one). An erased source
        has none: the erasure deleted every effect bound to it."""
        latest: dict[str, tuple[int, list[dict[str, Any]]]] = {}
        for row in self.derivation_effect_status(namespace):
            if row.get("layer") != "unresolved" or row.get("state") != "complete":
                continue
            offset = row.get("offset")
            artifact = row.get("artifact")
            identity = row.get("identity")
            if not isinstance(offset, int) or not isinstance(identity, dict):
                continue
            items = artifact.get("unresolved_annotations") if isinstance(artifact, dict) else None
            sources = identity.get("sources")
            if not isinstance(sources, list):
                continue
            items = items if isinstance(items, list) else []
            for source in sources:
                if not isinstance(source, dict) or not isinstance(source.get("record_id"), str):
                    continue
                record_id = source["record_id"]
                if record_id in latest and latest[record_id][0] > offset:
                    continue
                mine = [
                    item
                    for item in items
                    if isinstance(item, dict)
                    and isinstance(item.get("source"), dict)
                    and item["source"].get("record_id") == record_id
                ]
                latest[record_id] = (offset, mine)
        return [item for _, items in latest.values() for item in items]

    async def drain_activation(self, namespace: str) -> None:
        """Wake the durable window obligation after its activation transaction commits."""
        if self._outbox is not None:
            await self._outbox.drain(self._scope(namespace))

    async def _outbox_compensate(
        self,
        scope: OwnerScope,
        offset: int,
        prepared: Any,
        effects: Sequence[Mapping[str, Any]],
    ) -> None:
        """RM-141 compensation: the fence refused a projection after the commit (a source was
        erased or changed while the deposits ran). Remove everything this window projected:

        * facts and summaries: the derived records tagged ``window:<id>`` (``remove_derived``);
        * edges: the window's pending call-1 edge batch;
        * annotations: they exist only as the effect row's artifact, which the erasure (or the
          source change) already deleted with the effect.

        The offset is not checkpointed, so a later drain derives the item again from its
        rewritten sources."""
        if prepared is None:
            return
        kind, body = prepared
        if kind != "window" or body is None:
            return
        ns = scope.owner
        body.job.cancelled = True
        store = self._store(ns)
        before = len(store.pending)
        store.pending = [b for b in store.pending if b.window_id != body.window_id]
        removed = before - len(store.pending)
        if self._remove_derived is not None:
            removed += await self._remove_derived(ns, body.window_id)
        await self._purge_window_cache([r.record_id for r in body.records])
        self._counts["windows_compensated"] += 1
        self._counts["derived_compensated"] += removed
        tap.event(
            "write.window.compensated",
            id=body.window_id,
            layers=sorted({str(e.get("layer")) for e in effects}),
            removed=removed,
        )

    async def resume_deferred(self, namespace: str) -> int:
        """Derive the windows a spent budget parked (W2-12). Does nothing while the namespace's
        budget is still spent. Returns the number of windows put back and drained."""
        if self._outbox is None:
            return 0
        ledger = _costs.installed()
        if ledger is not None and ledger.budget is not None and not ledger.budget.resume(namespace):
            return 0
        scope = self._scope(namespace)
        n = await self._outbox.resume_parked(scope, WINDOW_STAGE)
        if n:
            await self._outbox.drain(scope)
        return n  # type: ignore[no-any-return]  # CI-GREEN: pre-existing typing debt

    def deferred_count(self, namespace: str) -> int:
        if self._outbox is None:
            return 0
        return int(self._outbox.parked(self._scope(namespace), WINDOW_STAGE))

    # -- forget -----------------------------------------------------------------------------

    async def on_forget(self, namespace: str, record_id: str) -> None:
        """A turn was forgotten (any forget, hard or soft): it leaves the open window and every
        queued window (a window left with no turn is dropped), so no call ever sees its text; a
        window whose call is running is cancelled (its reply may restate the turn); pending
        call-1 edges that cite or cover it are dropped; cached replies for windows that held it
        are deleted."""
        self._unmarked.pop(record_id, None)  # never publish the membership of a forgotten turn
        if record_id in self._marking:
            self._marking[record_id] = True  # being published right now: fenced after the write
        if self._outbox is not None:
            pending = self._outbox.pending_items(self._scope(namespace), WINDOW_STAGE)
            self._counts["turns_dropped_forget"] += sum(
                1
                for _, payload in pending
                if payload.get("kind") == "window" and record_id in payload.get("record_ids", ())
            )
            # Advance the fence before touching queues or in-flight flags.  A
            # worker returning from inference can no longer authorize effects.
            await self._outbox.erase_source(self._scope(namespace), WINDOW_STAGE, record_id)
            if self._outbox.has_source(self._scope(namespace), DISCOVERY_STAGE, record_id):
                await self._outbox.erase_source(self._scope(namespace), DISCOVERY_STAGE, record_id)
            self._staged = [
                (ns, self._forget_in_item(payload, record_id) or payload)
                if ns == namespace
                else (ns, payload)
                for ns, payload in self._staged
            ]
            await self._persist_staged()  # an item still staged is as queued as one stored
            await self._outbox.rewrite_pending(
                self._scope(namespace), WINDOW_STAGE, lambda p: self._forget_in_item(p, record_id)
            )
            await self._outbox.rewrite_all_items(
                self._scope(namespace),
                WINDOW_STAGE,
                lambda p: self._forget_in_item(p, record_id),
            )
            await self._outbox.rewrite_all_stage_items(
                DISCOVERY_STAGE, lambda p: self._forget_in_item(p, record_id)
            )
        store = self._stores.get(namespace)
        if store is not None:
            for win in list(store.windows.values()):
                if win.segmenter.discard(record_id):
                    self._counts["turns_dropped_forget"] += 1
                    self._draft_delete(namespace, (win.key, record_id))
                    win.sources.pop(record_id, None)
                    self._prune(store, win)
            for job in list(store.queue):
                if job.window is None or record_id not in job.members:
                    continue
                job.window.turns = [t for t in job.window.turns if t.record_id != record_id]
                job.members = frozenset(job.window.record_ids)
                self._counts["turns_dropped_forget"] += 1
                if not job.window.turns:
                    store.queue.remove(job)
                    self._counts["windows_cancelled_forget"] += 1
            if store.inflight is not None and record_id in store.inflight.members:
                store.inflight.cancelled = True
            for job in store.inflight_batch:
                if record_id in job.members:
                    job.cancelled = True
            for batch in list(store.pending):
                batch.edges = [(ids, e) for ids, e in batch.edges if record_id not in ids]
                if record_id in batch.covered:
                    batch.covered.remove(record_id)
                if not batch.covered and not batch.edges:
                    store.pending.remove(batch)
            await self._persist_draft(namespace, store)
        await self._forget_in_stored_draft(namespace, record_id)
        for ready in self._prefetched.values():  # W2-05: a batched call's results, not committed
            if ready is not None and record_id in ready.job.members:
                ready.job.cancelled = True
        if self._prepass is not None:  # RM-154: hints cached from the forgotten source go too
            self._prepass.forget_records(namespace, [record_id])
        keys = self._keys_by_record.pop(record_id, set())
        if self._cache is not None:
            for key in keys:
                try:
                    await self._cache.delete(key)
                except Exception as exc:  # best effort; the entry is only a cached reply
                    _log.warning("window.cache_purge_failed", error=str(exc))
        if self._async and self._outbox is not None:
            # The survivor intent is durable already; wake reconciliation after the forget hook
            # returns so it can become a job without holding the namespace write lock.
            if self._startup_forget_wakes_deferred:
                self._deferred_forget_wake_namespaces.add(namespace)
            else:
                self._wake_after_forget(namespace)

    def begin_startup_forget_cleanup(self) -> None:
        """Keep survivor reconciliation asleep until accepted cap cleanup is complete."""
        if self._startup_forget_wakes_deferred:
            raise RuntimeError("window startup forget cleanup is already active")
        self._startup_forget_wakes_deferred = True

    def end_startup_forget_cleanup(self, *, completed: bool) -> None:
        """Release durable survivor work only after the startup cleanup barrier."""
        self._startup_forget_wakes_deferred = False
        namespaces = tuple(sorted(self._deferred_forget_wake_namespaces))
        self._deferred_forget_wake_namespaces.clear()
        if completed:
            for namespace in namespaces:
                self._wake_after_forget(namespace)

    def _wake_after_forget(self, namespace: str) -> None:
        assert self._outbox is not None
        task = asyncio.get_running_loop().create_task(
            self._outbox.drain(self._scope(namespace)),
            context=background_admission_context(),
        )
        self._wake_tasks.add(task)
        task.add_done_callback(self._wake_tasks.discard)

    async def _forget_in_stored_draft(self, namespace: str, record_id: str) -> None:
        """ADR-095 (window drafts): delete every stored draft row of the turn (its id, content
        hash and window metadata), restored or not: a namespace whose draft was not restored
        yet (a forget is the first thing a restarted engine does there) keeps the turn only in
        the stored rows. Under the restore lock, so a concurrent first write restores the
        purged draft, never the old one."""
        if self._outbox is None or not hasattr(self._outbox, "delete_draft_record"):
            return
        async with self._restore_lock, self._draft_lock:
            deleted = await self._outbox.delete_draft_record(
                self._scope(namespace), WINDOW_STAGE, record_id
            )
            known = self._draft_rows.get(namespace)
            if known is not None:
                for key in self._draft_keys_by_record.get(namespace, {}).get(record_id, ()):
                    known.pop(key, None)
            pending = self._draft_pending.get(namespace)
            if pending is not None:
                for key in self._draft_keys_by_record.get(namespace, {}).get(record_id, ()):
                    pending.pop(key, None)
            self._draft_keys_by_record.get(namespace, {}).pop(record_id, None)
        if deleted and namespace not in self._draft_restored:
            self._counts["turns_dropped_forget"] += 1

    def take_edges(self, namespace: str) -> list[WindowEdgeBatch]:
        """Hand the pending call-1 edge batches of ``namespace`` to the sleep stage."""
        store = self._stores.get(namespace)
        if store is None or not store.pending:
            return []
        out, store.pending = store.pending, []
        if insp.inspect_enabled():
            insp.edges_consumed([(b.window_id, len(b.edges)) for b in out])
        return out

    # -- one window -------------------------------------------------------------------------

    def _groups(self) -> list[tuple[str, ...]]:
        """The base extraction prompt requests every selected section together."""
        return [self.sections]

    async def _call(
        self,
        group: tuple[str, ...],
        variables: Mapping[str, object],
        transcript: str,
        member_ids: Sequence[str],
        window_id: str = "",
    ) -> Mapping[str, Any]:
        key = ""
        if self._cache is not None:
            key = "window:" + fingerprint_payload(
                {
                    "id": self._extract.identity,
                    "sections": list(group),
                    "content": transcript,
                    "participants": variables.get("participants"),
                    **(
                        {"ctx": [variables.get("context"), variables.get("known")]}
                        if self._ctx is not None
                        else {}
                    ),
                }
            )
            try:
                hit = await self._cache.get(key)
            except Exception:
                hit = None
            if hit is not None:
                for rid in member_ids:
                    self._keys_by_record.setdefault(rid, set()).add(key)
                self._counts["cache_hits"] += 1
                tap.event("write.extract.call", sections=list(group), cached=True, outcome="ok")
                cached: Mapping[str, Any] = json.loads(hit)
                if insp.inspect_enabled():  # TI-1: a cache hit has no prompt or reply to show
                    insp.extract_io(
                        window_id=window_id,
                        sections=group,
                        cached=True,
                        prompt_id=self._extract.identity,
                        transcript=transcript,
                        member_ids=member_ids,
                        captured={},
                        parsed=cached,
                    )
                return cached
        self._counts["calls"] += 1
        if len(group) < len(self.sections):
            self._counts["split_calls"] += 1
        for section in group:
            self._calls_by_layer[section] += 1
        if insp.inspect_enabled():  # TI-1: capture the rendered prompt and the raw reply
            captured: dict[str, Any]
            started = time.perf_counter()
            with (
                insp.io_capture() as captured,
                tap.span("write.extract.call", sections=list(group), cached=False),
            ):
                try:
                    raw = await self._extract(group, variables)
                except BaseException as exc:
                    insp.extract_io(
                        window_id=window_id,
                        sections=group,
                        cached=False,
                        prompt_id=self._extract.identity,
                        transcript=transcript,
                        member_ids=member_ids,
                        captured=captured,
                        parsed=None,
                        failed=type(exc).__name__,
                    )
                    raise
            insp.extract_io(
                window_id=window_id,
                sections=group,
                cached=False,
                prompt_id=self._extract.identity,
                transcript=transcript,
                member_ids=member_ids,
                captured=captured,
                parsed=raw,
                ms=round((time.perf_counter() - started) * 1000.0, 1),
            )
        else:
            with tap.span("write.extract.call", sections=list(group), cached=False):
                raw = await self._extract(group, variables)
        if self._cache is not None and key:
            try:
                await self._cache.set(key, json.dumps(dict(raw), default=str).encode())
                for rid in member_ids:
                    self._keys_by_record.setdefault(rid, set()).add(key)
            except Exception as exc:
                _log.warning("window.cache_write_failed", error=str(exc))
        return raw

    def source_exclusion_reason(self, record: MemoryRecord) -> str | None:
        """The current source policy shared by window preparation and unresolved inspection."""
        if record.status is not RecordStatus.ACTIVATED:
            return "inactive"
        if record.quarantined:
            return "quarantined"
        if record.instruction_flag:
            return "instruction"
        if self._role_policy:
            reason = role_filter.block_reason(record.tags)
            if reason is not None:
                return reason
        if role_filter.derive_use_of(record.tags) == "excluded":
            return "excluded"
        return None

    async def _live_turns(self, window: Window) -> list[MemoryRecord]:
        live: list[MemoryRecord] = []
        for turn in window.turns:
            record = await self._get(turn.record_id)
            if record is None:
                self._counts["turns_excluded"] += 1
                continue
            reason = self.source_exclusion_reason(record)
            if reason in ("inactive", "quarantined", "instruction"):
                self._counts["turns_excluded"] += 1
                continue
            if reason is not None:  # W2-03: system turns and echoes are raw only
                self._counts[f"turns_excluded_{reason}"] += 1
                tap.event("write.role.derive_skip", reason=reason, id=record.record_id)
                continue
            live.append(record)
        return live

    async def _run_job(self, ns: str, store: _Store, job: _Job) -> None:
        prepared = await self._prepare_job(ns, job)
        if prepared is not None:
            await self._commit_job(ns, store, prepared)

    def _members_event(
        self,
        ns: str,
        window: Window | None,
        member_ids: Sequence[str],
        status: str,
        *,
        window_id: str | None = None,
        reason: str | None = None,
        prepass: str | None = None,
        excluded: Sequence[str] = (),
        batch: str | None = None,
    ) -> None:
        """TI-1 (write.window.members): who is in this window and what became of it."""
        insp.window_members(
            window_id=window_id or fingerprint_payload({"ns": ns, "turns": list(member_ids)})[:12],
            member_ids=member_ids,
            status=status,
            reason=reason,
            cut_reason=window.reason if window is not None else None,
            prepass=prepass,
            excluded=excluded,
            batch=batch,
            session=window.session if window is not None else None,
        )

    async def _prepare_job(self, ns: str, job: _Job, *, strict: bool = False) -> _Prepared | None:
        """The lock-free half of one window: live turns, then the model calls. ``strict`` (outbox
        mode) raises :class:`WindowCallFailed` when every call failed, so the offset is a hole."""
        window = job.window
        assert window is not None
        if job.cancelled:
            return None
        records = await self._live_turns(window)
        if not records:
            self._counts["windows_empty"] += 1
            tap.event("write.window.skipped", reason="no_live_turns", turns=len(window.turns))
            if insp.inspect_enabled():
                self._members_event(
                    ns,
                    window,
                    [t.record_id for t in window.turns],
                    "skipped",
                    reason="no_live_turns",
                )
            return None
        return await self._prepare_records(ns, job, records, strict=strict)

    async def _prepare_records(
        self,
        ns: str,
        job: _Job,
        records: list[MemoryRecord],
        *,
        strict: bool,
        episode_only: bool = False,
    ) -> _Prepared | None:
        """The model calls of one window whose live turns are known (``_prepare_job`` and the
        single-window case of a batch)."""
        window = job.window
        assert window is not None
        if self._rule_only:
            from memspine.derive.information.extract.non_generative_facts import (
                FactStageResult,
                UnresolvedAnnotation,
                UnresolvedFactCandidate,
                compile_grounded_facts,
                mine_grounded_facts,
            )

            scope = OwnerScope(tenant=_TENANT, owner=ns)
            facts: list[Any] = []
            unresolved: list[Any] = []
            annotations: list[Any] = []
            targets: dict[str, Any] = {}
            # RM-143 (c): the effect identity is fenced on every source of the window item, so
            # the annotation batches cover exactly that set. A source that is not a live input
            # (role-blocked, quarantined, deleted, or changed since its membership snapshot)
            # gets an explicit empty batch and yields nothing.
            snapshots = self._membership(ns, window.record_ids)
            live_ids = {
                r.record_id
                for r in records
                if snapshots is None or _snapshot_matches(snapshots.get(r.record_id), r)
            }
            excluded = [rid for rid in window.record_ids if rid not in live_ids]
            records = [r for r in records if r.record_id in live_ids]
            for record in records:
                if self._non_generative_extractor is None:
                    result = mine_grounded_facts(record, scope)
                else:
                    try:
                        result = await self._non_generative_extractor.extract(record, scope)
                        if not isinstance(result, FactStageResult) or result.generative_calls != 0:
                            raise TypeError("non-generative extractor returned an invalid result")
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        result = FactStageResult(
                            unresolved=(
                                UnresolvedFactCandidate(
                                    source_id=record.record_id,
                                    source_version=record.version,
                                    reason="extractor_failed",
                                ),
                            )
                        )
                result, cited = await self._resolve_pending(ns, record, result)
                if self._non_generative_extractor is None:
                    bound, parent = await self._reply_move_origin(ns, record, scope)
                    if bound is not None and parent is not None:
                        result = result.model_copy(update={"facts": (*result.facts, bound)})
                        cited.append(parent)
                result = await self._resolve_moves(ns, records, result, facts)
                compiled = compile_grounded_facts(result, [*records, *cited], scope)
                for index, target in compiled.targets.items():
                    targets[compiled.envelopes[index].write_id] = target
                facts.extend(compiled.envelopes)
                source = _source_snapshot(record, snapshots)
                annotations.append(self._rule_annotations(record, source, result))
                # RM-42 (ADR-090 item 5): every unresolved candidate is kept, bound to the
                # exact source version it was read from; one that names no source is counted.
                for candidate in compiled.unresolved:
                    if candidate.source_id != record.record_id:
                        self._counts["rule_facts_unresolved_unbound"] += 1
                        continue
                    unresolved.append(UnresolvedAnnotation.of(candidate, source))
                # The built-in miner alone can certify that it attempted this eligible
                # source and found no supported rule. Resolve pending changes and reply
                # bindings first; a successful or rejected candidate takes precedence.
                if (
                    self._non_generative_extractor is None
                    and result.extraction_assessment == "no_supported_rule"
                    and not compiled.envelopes
                    and not compiled.unresolved
                ):
                    unresolved.append(
                        UnresolvedAnnotation.no_supported_rule(
                            source,
                            content_length=len(record.content),
                            policy_revision=self._policy_revision,
                        )
                    )
            annotations.extend(_excluded_batches(excluded, snapshots, self._rules_revision()))
            if excluded:
                self._counts["annotation_sources_excluded"] += len(excluded)
            # RM-143 (d): report only the facts that will be deposited (see _storable_facts).
            facts = self._storable_facts(facts, records)
            member_ids = [record.record_id for record in records]
            window_id = fingerprint_payload({"ns": ns, "turns": member_ids})[:12]
            self._counts["windows_processed"] += 1
            self._counts["rule_facts_returned"] += len(facts)
            self._counts["rule_facts_unresolved"] += len(unresolved)
            tap.event(
                "write.extract.non_generative",
                id=window_id,
                facts=len(facts),
                unresolved=len(unresolved),
                generative_calls=0,
            )
            return _Prepared(
                job,
                records,
                {},
                [record.content for record in records],
                window_id,
                0,
                False,
                tuple(facts),
                tuple(unresolved),
                tuple(annotations),
                {env.write_id: targets[env.write_id] for env in facts if env.write_id in targets},
            )
        # RM-154: the model path reads only the live snapshot inputs, like the rules path: a
        # stale or erased source's text reaches no model (window call, KNOWN pre-pass, GLiNER
        # hints, envelope stages), so nothing is computed or cached from it.
        records = self._snapshot_live(ns, window, records)
        if not records:
            return self._stale_only(job, ns)
        if not episode_only:
            verdict = await self._prepass_verdict(records, namespace=ns)
            if verdict == "skip":
                return self._skipped(job, records, ns)
            episode_only = verdict == "episode_only"
        member_ids = [r.record_id for r in records]
        window_id = fingerprint_payload({"ns": ns, "turns": member_ids})[:12]
        transcript, line_texts, people = build_transcript(records)
        variables = {
            "content": transcript,
            "participants": ", ".join(people),
            "turn_count": len(records),
        }
        if self._ctx is not None:
            source_horizon = _known_horizon(records)
            variables = await self._with_prompt_context(
                ns,
                variables,
                line_texts,
                conversation_id=_conversation_id(records[0]),
                known_seq=source_horizon or 0,
                horizon_limited=source_horizon is None,
            )
        self._counts["windows_processed"] += 1
        tap.event(
            "write.window.planned",
            id=window_id,
            reason=window.reason,
            turns=len(records),
            excluded=len(window.turns) - len(records),
            tokens=window.tokens,
            groups=len(self._groups()),
        )
        groups = [("episode",)] if episode_only else self._groups()
        inspecting = insp.inspect_enabled()
        if inspecting:
            self._members_event(
                ns,
                window,
                member_ids,
                "planned",
                window_id=window_id,
                prepass="episode_only" if episode_only else ("full" if self._prepass else None),
                excluded=_excluded(window, member_ids),
            )
        with insp.inspect_scope(window_id=window_id):
            merged, failed = await self._run_groups(
                ns, groups, variables, transcript, member_ids, window_id
            )
            if job.cancelled:
                self._counts["windows_cancelled_forget"] += 1
                await self._purge_window_cache(member_ids)
                if inspecting:
                    self._members_event(
                        ns, window, member_ids, "cancelled", window_id=window_id, reason="forget"
                    )
                return None
            if inspecting and failed:
                self._members_event(
                    ns,
                    window,
                    member_ids,
                    "failed",
                    window_id=window_id,
                    reason="some_calls_failed" if merged else "all_calls_failed",
                )
            if strict and failed and not merged:
                raise WindowCallFailed(f"all {len(groups)} window call(s) failed")
            await self._compile_items(ns, job, records, merged, window_id)
            if job.cancelled:
                self._counts["windows_cancelled_forget"] += 1
                await self._purge_window_cache(member_ids)
                return None
        return _Prepared(job, records, merged, line_texts, window_id, len(groups), failed)

    async def _reply_move_origin(
        self, ns: str, reply: MemoryRecord, scope: OwnerScope
    ) -> tuple[Any | None, MemoryRecord | None]:
        """Load only the canonical parent of a live explicit reply for the F5 rule."""
        from memspine.derive.information.extract.discourse_rules import reply_move_origin
        from memspine.derive.information.extract.non_generative_facts import (
            assertion_owner,
            document_owner,
        )

        message = reply.source.message
        if not isinstance(message, dict) or reply.namespace != ns:
            return None, None
        reply_id = message.get("reply_to")
        if not isinstance(reply_id, str) or not reply_id:
            return None, None
        parent_tags = [
            tag[len(constants.REPLY_TO_PREFIX) :]
            for tag in reply.tags
            if tag.startswith(constants.REPLY_TO_PREFIX)
        ]
        if len(parent_tags) != 1:
            return None, None
        parent = await self._get(parent_tags[0])
        if (
            parent is None
            or parent.namespace != ns
            or parent.status is not RecordStatus.ACTIVATED
            or parent.quarantined
            or parent.instruction_flag
            or parent.source.role != "user"
            or reply.source.role != "user"
            or document_owner(parent) is not None
            or document_owner(reply) is not None
            or role_filter.block_reason(parent.tags) is not None
            or parent.recorded_at > reply.recorded_at
            or (
                parent.source_at is not None
                and reply.source_at is not None
                and parent.source_at.utcoffset() is not None
                and reply.source_at.utcoffset() is not None
                and parent.source_at > reply.source_at
            )
        ):
            return None, None
        old_message = parent.source.message
        if not isinstance(old_message, dict) or old_message.get("message_id") != reply_id:
            return None, None
        owner = assertion_owner(reply)
        if owner is None or owner != assertion_owner(parent):
            return None, None
        return reply_move_origin(reply, parent, scope, owner), parent

    async def _resolve_moves(
        self, ns: str, records: Sequence[MemoryRecord], result: Any, window: Sequence[Any]
    ) -> Any:
        """RM-167: give each stated move of ``result`` the known home of the same sender it
        ends, among the stored claims and the claims of this window's earlier turns."""
        if not any(fact.predicate == "move_destination" for fact in result.facts):
            return result
        from memspine.derive.information.extract.discourse_rules import resolve_move

        claims = await self._list_claims(ns) if self._list_claims is not None else []
        sources = {record.record_id: record for record in records}
        for source_id in {sid for claim in claims for sid in claim.source.parents} - set(sources):
            found = await self._get(source_id)
            if found is not None:
                sources[source_id] = found
        facts, unresolved = resolve_move(result.facts, claims, window=window, records=sources)
        self._counts["rule_moves_resolved"] += sum(
            fact.target is not None and fact.target.action == "end" for fact in facts
        )
        return result.model_copy(
            update={"facts": tuple(facts), "unresolved": (*result.unresolved, *unresolved)}
        )

    async def _resolve_pending(
        self, ns: str, record: MemoryRecord, result: Any
    ) -> tuple[Any, list[MemoryRecord]]:
        """RM-22 / RM-54: bind each pending correction or cancellation of ``result`` to the one
        live prior claim of the same sender it names (a grounded candidate with its target), or
        keep it as an unresolved annotation. Returns the result without pending changes and the
        stored sources the resolved candidates cite besides ``record``."""
        pending = tuple(getattr(result, "pending", ()) or ())
        if not pending:
            return result, []
        from memspine.derive.information.extract.discourse_rules import resolve_pending
        from memspine.derive.information.extract.non_generative_facts import UnresolvedFactCandidate

        claims = await self._list_claims(ns) if self._list_claims is not None else []
        sources: dict[str, MemoryRecord | None] = {record.record_id: record}

        async def load(source_id: str) -> MemoryRecord | None:
            if source_id not in sources:
                sources[source_id] = await self._get(source_id)
            return sources[source_id]

        for claim in claims:
            for parent in claim.source.parents:
                await load(parent)

        def message_of(source_id: str) -> str | None:
            found = sources.get(source_id)
            message = found.source.message if found is not None else None
            value = message.get("message_id") if isinstance(message, dict) else None
            return value if isinstance(value, str) else None

        facts = list(result.facts)
        unresolved = list(result.unresolved)
        cited: dict[str, MemoryRecord] = {}
        live = {k: v for k, v in sources.items() if v is not None}
        for change in pending:
            candidate, note, extra = resolve_pending(
                change, claims, message_of=message_of, records=live
            )
            if candidate is None:
                unresolved.append(
                    note
                    or UnresolvedFactCandidate(
                        source_id=record.record_id,
                        source_version=record.version,
                        reason="correction_requires_resolution",
                    )
                )
                continue
            missing = [sid for sid in extra if live.get(sid) is None]
            if missing:
                unresolved.append(
                    UnresolvedFactCandidate(
                        source_id=record.record_id,
                        source_version=record.version,
                        reason="cancellation_target_not_found",
                        attribute=change.kind,
                        value=change.old_value,
                        span=change.evidence.span,
                    )
                )
                continue
            cited.update({sid: live[sid] for sid in extra if sid != record.record_id})
            facts.append(candidate)
            self._counts[f"rule_{change.kind}s_resolved"] += 1
        resolved = result.model_copy(
            update={"facts": tuple(facts), "unresolved": tuple(unresolved), "pending": ()}
        )
        return resolved, list(cited.values())

    async def _with_prompt_context(
        self,
        ns: str,
        variables: dict[str, Any],
        texts: Sequence[str],
        windows: int = 0,
        conversation_id: str | None = None,
        *,
        known_seq: int | None = None,
        horizon_limited: bool = False,
    ) -> dict[str, Any]:
        """W2-06b: add CONTEXT (the previous window's tail) and KNOWN to the prompt variables."""
        assert self._ctx is not None
        store = self._store(ns)
        tail = store.tails.get(conversation_id, [])
        built = await self._ctx.build(ns, "\n".join(texts), tail, known_seq=known_seq)
        if horizon_limited:
            built = replace(built, deferred=tuple(dict.fromkeys((*built.deferred, "horizon"))))
        store.tails[conversation_id] = self._ctx.tail(texts)
        if built.deferred:  # DS-12: KNOWN was capped or partly read (a hint, never complete)
            self._counts["known_deferred"] += 1
        out = {
            **variables,
            "context": built.context,
            "known": built.known,
            "known_count": built.known_count,
        }
        if windows:
            out["windows"] = windows
        return out

    async def _prepass_verdict(self, records: list[MemoryRecord], *, namespace: str) -> str | None:
        """W2-13: ``"skip"`` when the pre-pass found nothing extractable (filler) in this window.
        With the ``episode`` section on the episode of a quiet window is still wanted, so the
        verdict is ``"episode_only"`` (FU-GAPS): the facts and edges part is dropped from the
        call and only the episode is asked for. None when the window goes through in full."""
        pre = self._prepass
        if pre is None:
            return None
        if self._env is not None and self._env.learned is not None:
            await self._env.learned.load()  # the logged aliases feed the hints
        self._counts["prepass_checked"] += 1
        hints = await pre.ahints(records, namespace=namespace)
        if tap.enabled():
            tap.event(
                "write.prepass.window",
                turns=len(records),
                entities=len(hints.entities),
                dates=len(hints.dates),
                numbers=len(hints.numbers),
                skipped=hints.nothing_extractable,
            )
        if not hints.nothing_extractable:
            return None
        if "episode" in self.sections:
            if len(self.sections) == 1:  # nothing to trim
                return None
            self._counts["windows_prepass_episode_only"] += 1
            return "episode_only"
        return "skip"

    def _snapshot_live(
        self, ns: str, window: Window, records: list[MemoryRecord]
    ) -> list[MemoryRecord]:
        """RM-154: the records still exactly the version their membership snapshot pinned (every
        record without a durable outbox)."""
        snapshots = self._membership(ns, window.record_ids)
        if snapshots is None:
            return records
        live = [r for r in records if _snapshot_matches(snapshots.get(r.record_id), r)]
        if len(live) < len(records):
            self._counts["turns_excluded_stale"] += len(records) - len(live)
        return live

    def _stale_only(self, job: _Job, ns: str) -> _Prepared:
        """RM-154: a window none of whose live turns matches its snapshot: no model call; the
        annotation step still records an explicit empty batch per source."""
        window_id = fingerprint_payload({"ns": ns, "turns": []})[:12]
        tap.event("write.window.skipped", reason="stale_sources", id=window_id)
        return _Prepared(job, [], {}, [], window_id, 0, False)

    def _skipped(self, job: _Job, records: list[MemoryRecord], ns: str) -> _Prepared:
        """A window whose extraction call was skipped: nothing to deposit, no call, no cache."""
        self._counts["windows_prepass_skipped"] += 1
        self._counts["turns_prepass_skipped"] += len(records)
        member_ids = [r.record_id for r in records]
        window_id = fingerprint_payload({"ns": ns, "turns": member_ids})[:12]
        tap.event(
            "write.window.skipped",
            reason="prepass_nothing_extractable",
            id=window_id,
            turns=len(records),
        )
        if insp.inspect_enabled():
            self._members_event(
                ns,
                job.window,
                member_ids,
                "skipped",
                window_id=window_id,
                reason="prepass_nothing_extractable",
                prepass="skip",
                excluded=_excluded(job.window, member_ids),
            )
        return _Prepared(job, records, {}, [], window_id, 0, False)

    async def _compile_items(
        self,
        ns: str,
        job: _Job,
        records: list[MemoryRecord],
        merged: dict[str, Any],
        window_id: str,
    ) -> None:
        """the base extraction envelope: validate each ``facts`` item alone, repair the invalid with at
        most one re-ask, dead-letter what is still invalid and compile the rest into envelopes. The
        result replaces the raw list in ``merged``. Lock-free (it makes the repair model call). A
        section that is not a list is left alone: it fails closed like any malformed section."""
        env = self._env
        raw = merged.get("facts", _MISSING)
        if env is None or raw is _MISSING or not isinstance(raw, list) or job.cancelled:
            return
        if env.learned is not None:
            await env.learned.load()
        transcript, _texts, people = build_transcript(records)
        lines = {
            n: WindowLine(
                turn_id=rec.record_id,
                source_id=rec.record_id,  # evidence names the turn record: parents come from it
                source_version=rec.version,
                seg_index=int(fingerprint_payload({"r": rec.record_id})[:6], 16),
                role=rec.source.role or "user",
                speaker=rec.axes.speaker or _speaker_label(rec),
                source_at=rec.source_at or rec.valid_from,
                tz=rec.source_tz,
                # Evidence spans are persisted against the original source record. The model sees
                # the normalized/prefixed transcript above, but those presentation-only prefix
                # characters must never shift durable source offsets.
                content=rec.content,
                binding_hash=source_binding(rec).binding_hash,  # ADR-088: claims carry it
            )
            for n, rec in enumerate(records, 1)
        }
        ctx = env.compiler.context(
            Scope.from_namespace(ns).to_owner_scope(),
            window_id,
            lines,
            session_id=job.window.session if job.window is not None else None,
            source_time=records[0].valid_from,
        )
        base = extraction_messages(transcript, ", ".join(people), len(records))
        with _cost_scope(ns, "facts"):
            outcome = await process_items(
                raw,
                ctx,
                validator=env.validator,
                repair=env.repair,
                ledger=env.ledger,
                base_messages=base,
                ns=ns,
                window_id=window_id,
            )
        if insp.inspect_enabled():  # TI-1: every compiled envelope enters the lifecycle here
            insp.envelope_stage_trace("compile", window_id, {}, outcome.envelopes)
        if env.stages:
            stage_ctx = EnvelopeStageContext(
                namespace=ns, window_id=window_id, lines=lines, records=records, compile_ctx=ctx
            )
            outcome.envelopes = await run_envelope_stages(env.stages, outcome.envelopes, stage_ctx)
            outcome.notes.update(stage_ctx.notes)
            self._stage_notes.update(stage_ctx.notes)  # W2-06c: reach the window stats
        merged["facts"] = outcome
        if env.learned is not None:
            await env.learned.flush(ns)

    async def _run_groups(
        self,
        ns: str,
        groups: Sequence[tuple[str, ...]],
        variables: Mapping[str, object],
        transcript: str,
        member_ids: Sequence[str],
        window_id: str,
    ) -> tuple[dict[str, Any], bool]:
        """Run the model call of each section group; a failed group is counted and dropped alone."""
        merged: dict[str, Any] = {}
        failed = False
        for group in groups:
            try:
                with _cost_scope(ns, "+".join(group)):
                    raw = await self._call(group, variables, transcript, member_ids, window_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failed = True
                kind = "parse_failures" if "failed validation" in str(exc) else "call_errors"
                self._counts[kind] += 1
                for section in group:
                    self._dropped_by_layer[section] += 1
                    self._counts["sections_dropped"] += 1
                if self._env is not None and "facts" in group:
                    self._env.ledger.record(
                        ns,
                        window_id,
                        -1,
                        kind,
                        detail="facts call",
                        retry_allowed=True,
                        kind="window",
                    )
                _log.warning("window.call_failed", namespace=ns, kind=kind, error=str(exc)[:200])
                tap.event(
                    "write.extract.rejected"
                    if kind == "parse_failures"
                    else "write.extract.failed",
                    reason=kind,
                    sections=list(group),
                    error=type(exc).__name__,
                    id=window_id,
                )
                continue
            for section in group:
                merged[section] = raw.get(section, _MISSING)
        return merged, failed

    async def _commit_job(self, ns: str, store: _Store, prepared: _Prepared) -> None:
        """The deposit half: each deposit takes the namespace lock itself (``_write_locked``)."""
        with insp.inspect_scope(window_id=prepared.window_id):  # TI-1: keys on every deposit event
            await self._deposit_sections(
                ns,
                store,
                prepared.job,
                prepared.records,
                prepared.merged,
                prepared.line_texts,
                prepared.window_id,
                prepared.rule_deposits,
            )
            if prepared.rule_facts:
                await self._store_rule_facts(ns, prepared)
            if prepared.unresolved and insp.inspect_enabled():  # RM-42: visible, never facts
                for annotation in prepared.unresolved:
                    insp.unresolved_annotation(prepared.window_id, annotation)

    def _membership(self, ns: str, record_ids: Sequence[str]) -> dict[str, dict[str, Any]] | None:
        """The membership snapshots of ``record_ids`` (what the effect identity is built from);
        None without a durable outbox."""
        if self._outbox is None or not hasattr(self._outbox, "source_snapshots"):
            return None
        rows = self._outbox.source_snapshots(self._scope(ns), WINDOW_STAGE, list(record_ids))
        return {str(row["record_id"]): dict(row) for row in rows}

    def _storable_facts(
        self, envelopes: Sequence[Any], records: Sequence[MemoryRecord]
    ) -> list[Any]:
        """The rule envelopes ``_store_rule_facts`` deposits: a deposit door exists and at least
        one evidence source is a live input of the window. The effect count is planned before
        the deposits, so it is taken from this same filter (RM-143 (d))."""
        if self._deposit_fact is None:
            return []
        live = {record.record_id for record in records}
        return [env for env in envelopes if any(sid in live for sid in _evidence_sources(env))]

    async def _store_rule_facts(self, ns: str, prepared: _Prepared) -> None:
        """Deposit canonical envelopes compiled from deterministic candidates."""
        if self._deposit_fact is None:
            return
        by_id = {record.record_id: record for record in prepared.records}
        deposited: dict[str, str] = {}  # write id -> record id, for same-window targets
        for envelope in prepared.rule_facts:
            source_ids = _evidence_sources(envelope)
            sources = [by_id[source_id] for source_id in source_ids if source_id in by_id]
            if not sources or prepared.job.cancelled:
                continue
            raw_proofs: list[dict[str, Any]] = []
            if self._resolver_enabled:
                cited = sorted(
                    {
                        (item.turn.source_id, item.turn.source_version)
                        for item in envelope.evidence
                        if item.turn is not None
                    }
                )
                memberships = self._membership(ns, [rid for rid, _ in cited])
                for rid, version in cited:
                    raw = await self._get(rid)
                    if raw is None or raw.version != version or raw.namespace != ns:
                        raise ValueError("resolver claim raw source changed before deposit")
                    raw_proofs.append(
                        {
                            "namespace": ns,
                            "record_id": rid,
                            "version": version,
                            "content_hash": raw.content_fingerprint,
                            "erasure_generation": _generation(memberships, rid),
                        }
                    )
            when = envelope.time.source_time or sources[0].source_at or sources[0].valid_from
            entity = envelope.subject.surface if envelope.subject is not None else envelope.speaker
            typing = envelope.registry
            predicate = typing.predicate if typing is not None else envelope.attribute
            target = prepared.rule_targets.get(envelope.write_id)
            change: dict[str, str] = {}
            if target is not None:
                prior = target.record_id or deposited.get(target.window_write_id)
                if prior is not None:
                    change = {"ends" if target.action == "end" else "supersedes": prior}
            stored_envelope = envelope
            if (
                self._resolver_enabled
                and self._outbox is None
                and not self._resolver.volatile_projection
            ):
                from memspine.store.resolver_projection import RawSourceProof, inline_source_rows

                selectors = ["subject"] if envelope.subject is not None else []
                if envelope.object is not None and (
                    typing is None or typing.object_kind == "entity"
                ):
                    selectors.append("object")
                stored_envelope = envelope.model_copy(
                    update={
                        "extras": {
                            **envelope.extras,
                            "resolver_projection_inline": {
                                "schema_version": 1,
                                "resolver_revision": "rm51-v1",
                                "selectors": selectors,
                                "raw_sources": inline_source_rows(
                                    tuple(RawSourceProof.model_validate(p) for p in raw_proofs)
                                ),
                            },
                        }
                    }
                )
            stored = await self._deposit_fact(
                ns,
                envelope.text,
                entity,
                str(predicate) if predicate is not None else integration_attribute(envelope),
                source_ids,
                when,
                f"rule:{prepared.window_id}",
                kind=storage_kind(envelope.kind),
                said=when.date().isoformat(),
                extra_tags=[
                    "window_fact",
                    f"window:{prepared.window_id}",
                    "non_generative",
                    f"predicate:{predicate}",
                    *_claim_object_tags(envelope),
                ],
                require_live=source_ids,
                trust_cap=envelope.assessment.source_trust,
                envelope=stored_envelope.model_dump(mode="json"),
                **change,
            )
            if stored is None:
                prepared.job.cancelled = True
                return
            if isinstance(stored, MemoryRecord):
                deposited[envelope.write_id] = stored.record_id
            if self._resolver_enabled:
                if not isinstance(stored, MemoryRecord) or not isinstance(
                    stored.fingerprint.envelope, dict
                ):
                    raise ValueError("resolver claim deposit has no canonical record envelope")
                receipt = {
                    "record_id": stored.record_id,
                    "version": stored.version,
                    "envelope_digest": fingerprint_payload(stored.fingerprint.envelope),
                    "raw_sources": raw_proofs,
                }
                prepared.rule_deposits.append(receipt)
            self._counts["facts_deposited"] += 1
            if self._resolver_enabled and self._outbox is None:
                if self._resolver.volatile_projection:
                    await self._resolver.project_volatile_claim(ns, stored, raw_proofs)
                else:
                    await self._resolver.project_inline_claim(ns, stored)

    async def _purge_window_cache(self, member_ids: Sequence[str]) -> None:
        if self._cache is None:
            return
        for rid in member_ids:
            for key in self._keys_by_record.pop(rid, set()):
                with contextlib.suppress(Exception):
                    await self._cache.delete(key)

    def _drop(self, section: str) -> None:
        tap.event("write.extract.rejected", reason="section_malformed", section=section)
        self._dropped_by_layer[section] += 1
        self._counts["sections_dropped"] += 1

    async def _deposit_sections(
        self,
        ns: str,
        store: _Store,
        job: _Job,
        records: list[MemoryRecord],
        merged: Mapping[str, Any],
        line_texts: list[str],
        window_id: str,
        resolver_deposits: list[dict[str, Any]],
    ) -> bool:
        """Validate and deposit each section on its own. True when a section was malformed."""
        broken = False
        member_ids = [r.record_id for r in records]
        count = len(records)
        for section in self.sections:
            if section not in merged:
                continue  # its call failed; already counted
            raw = merged[section]
            if raw is _MISSING:
                self._drop(section)
                broken = True
                continue
            if job.cancelled:
                break
            if section == "facts" and isinstance(raw, ItemsOutcome):
                self._counts["facts_returned"] += raw.returned
                self._counts["items_valid"] += raw.valid
                self._counts["items_repaired"] += raw.repaired
                self._counts["items_dead"] += raw.dead
                self._counts["items_duplicate"] += raw.duplicates
                self._counts["repair_calls"] += raw.repair_calls
                self._counts["facts_invalid"] += raw.dead
                for code, n in raw.dead_by_code.items():
                    self._dead_by_code[code] += n
                tap.event(
                    "write.extract.facts",
                    returned=raw.returned,
                    accepted=len(raw.envelopes),
                    invalid=raw.dead,
                    repaired=raw.repaired,
                    envelope=True,
                )
                await self._store_envelopes(
                    ns, job, records, raw, window_id, member_ids, resolver_deposits
                )
            elif section == "facts":
                self._drop(section)
                broken = True
            elif section == "edges":
                edge_out = validate_edges(raw, count)
                if edge_out is None:
                    self._drop(section)
                    broken = True
                    continue
                self._counts["edges_returned"] += edge_out.returned
                self._counts["edges_invalid"] += edge_out.invalid
                self._counts["edges_ungrounded"] += edge_out.ungrounded
                tap.event(
                    "write.extract.edges",
                    returned=edge_out.returned,
                    accepted=len(edge_out.edges),
                    invalid=edge_out.invalid,
                    ungrounded=edge_out.ungrounded,
                )
                batch = WindowEdgeBatch(
                    window_id=window_id,
                    covered=list(member_ids),
                    edges=[
                        ([records[n - 1].record_id for n in lines], edge)
                        for edge, lines in edge_out.edges
                    ],
                )
                store.pending.append(batch)
                self._counts["edges_pending"] += len(batch.edges)
                evicted: str | None = None
                while len(store.pending) > constants.WINDOW_PENDING_EDGES_MAX:
                    gone = store.pending.pop(0)
                    evicted = gone.window_id
                    self._counts["edge_batches_dropped"] += 1
                if insp.inspect_enabled():
                    insp.edges_pending(
                        window_id=window_id,
                        edges=len(batch.edges),
                        covered=member_ids,
                        queued_batches=len(store.pending),
                        evicted=evicted,
                    )
            elif section == "episode":
                ep_out = validate_episode(raw, count)
                if ep_out is None:
                    self._drop(section)
                    broken = True
                    continue
                self._counts["episodes_invalid"] += ep_out.invalid
                self._counts["episodes_uncited"] += ep_out.uncited
                self._counts["episodes_truncated"] += ep_out.truncated
                tap.event(
                    "write.extract.episode",
                    invalid=ep_out.invalid,
                    uncited=ep_out.uncited,
                    truncated=ep_out.truncated,
                    present=ep_out.episode is not None,
                )
                if ep_out.episode is not None and self._deposit_episode is not None:
                    await self._store_episode(ns, job, records, ep_out, window_id, member_ids)
        if job.cancelled:
            self._counts["windows_cancelled_forget"] += 1
            await self._purge_window_cache(member_ids)
        return broken

    async def _store_envelopes(
        self,
        ns: str,
        job: _Job,
        records: list[MemoryRecord],
        outcome: ItemsOutcome,
        window_id: str,
        member_ids: list[str],
        resolver_deposits: list[dict[str, Any]],
    ) -> None:
        """Deposit the compiled envelopes through the mined-fact door (the firewall, the trust cap
        and the liveness check all apply). Parents are the records the evidence names."""
        if self._deposit_fact is None:
            return
        by_id = {r.record_id: r for r in records}
        latest = records[-1].valid_from
        for env in outcome.envelopes:
            if job.cancelled:
                return
            parents = list(dict.fromkeys(e.turn.source_id for e in env.evidence))  # type: ignore[union-attr]  # CI-GREEN: pre-existing typing debt
            parents = [p for p in parents if p in by_id]
            raw_proofs: list[dict[str, Any]] = []
            stored_env = env
            if self._resolver_enabled:
                from memspine.store.resolver_projection import RawSourceProof, inline_source_rows

                memberships = self._membership(ns, parents)
                for parent in parents:
                    source = await self._get(parent)
                    expected = by_id[parent]
                    if (
                        source is None
                        or source.namespace != ns
                        or source.version != expected.version
                    ):
                        raise ValueError("resolver model fact source changed before deposit")
                    raw_proofs.append(
                        {
                            "namespace": ns,
                            "record_id": parent,
                            "version": expected.version,
                            "content_hash": source.content_fingerprint,
                            "erasure_generation": _generation(memberships, parent),
                        }
                    )
                if self._outbox is None and raw_proofs and not self._resolver.volatile_projection:
                    selectors = ["subject"] if env.subject is not None else []
                    if env.object is not None and (
                        env.registry is None or env.registry.object_kind == "entity"
                    ):
                        selectors.append("object")
                    stored_env = env.model_copy(
                        update={
                            "extras": {
                                **env.extras,
                                "resolver_projection_inline": {
                                    "schema_version": 1,
                                    "resolver_revision": "rm51-v1",
                                    "selectors": selectors,
                                    "raw_sources": inline_source_rows(
                                        tuple(RawSourceProof.model_validate(p) for p in raw_proofs)
                                    ),
                                },
                            }
                        }
                    )
            speakers = {
                t for p in parents for t in by_id[p].tags if t.startswith("spk:") and t != "spk:"
            }
            tags = ["window_fact", f"window:{window_id}", "envelope", f"src:{env.src_class}"]
            if self._role_policy:
                basis = role_filter.basis_of(by_id[p].tags for p in parents)
                if basis in ("evidence", "proposal"):
                    tags.append(f"{constants.ROLE_USE_TAG_PREFIX}{basis}")
                    tap.event("write.role.fact_basis", basis=basis, parents=len(parents))
            tags.extend(t for t in integration_deposit_tags(env) if t not in tags)  # W2-10
            if len(speakers) == 1:
                tags.append(next(iter(speakers)))
            start = env.time.event.start if env.time.event is not None else None
            happened = _fact_date(start.text, latest) if start is not None and start.text else None
            happened_label: str | None = None
            if start is not None and start.at is not None:
                # W2-14: the stage anchored the time; the label carries the written precision
                label = happened_label_for(start, env.time.event.end if env.time.event else None)
                happened = _fact_date(label.partition("..")[0], latest) if label else None
                happened_label = label if happened is not None else None
            elif happened is not None:
                happened_label = happened.date().isoformat()
            said = env.time.source_time
            when = happened or said or records[0].valid_from
            entity = env.subject.surface if env.subject is not None else env.speaker
            try:
                stored = await self._deposit_fact(
                    ns,
                    env.text,
                    entity or None,
                    integration_attribute(env),
                    parents,
                    when,
                    f"win:{window_id}",
                    kind=storage_kind(env.kind),
                    happened=happened_label,
                    said=said.date().isoformat() if happened is not None and said else None,
                    extra_tags=tags,
                    require_live=member_ids,
                    trust_cap=env.assessment.source_trust,
                    envelope=stored_env.model_dump(mode="json"),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # one bad fact must not lose the rest
                self._counts["facts_deposit_errors"] += 1
                tap.event(
                    "write.extract.rejected", reason="fact_deposit_error", error=type(exc).__name__
                )
                if insp.inspect_enabled():
                    insp.envelope_deposit(
                        window_id, env, rid=None, status="dropped", reason="deposit_error"
                    )
                _log.warning("window.fact_deposit_failed", error=str(exc)[:200])
                continue
            if stored is None:
                self._counts["facts_skipped_parent_gone"] += 1
                tap.event("write.extract.rejected", reason="parent_gone", layer="facts")
                if insp.inspect_enabled():
                    insp.envelope_deposit(
                        window_id, env, rid=None, status="dropped", reason="parent_gone"
                    )
                job.cancelled = True
                return
            if self._resolver_enabled:
                if not isinstance(stored, MemoryRecord) or not isinstance(
                    stored.fingerprint.envelope, dict
                ):
                    raise ValueError("resolver model claim deposit has no canonical envelope")
                resolver_deposits.append(
                    {
                        "record_id": stored.record_id,
                        "version": stored.version,
                        "envelope_digest": fingerprint_payload(stored.fingerprint.envelope),
                        "raw_sources": raw_proofs,
                    }
                )
                if self._outbox is None:
                    if self._resolver.volatile_projection:
                        await self._resolver.project_volatile_claim(ns, stored, raw_proofs)
                    else:
                        await self._resolver.project_inline_claim(ns, stored)
            self._counts["facts_deposited"] += 1
            tap.event(
                "write.extract.deposit",
                id=getattr(stored, "record_id", None),
                layer="facts",
                parents=len(parents),
            )
            if insp.inspect_enabled():  # TI-1: occ -> rid; sets env.record_id in memory
                insp.envelope_deposit(
                    window_id, env, rid=getattr(stored, "record_id", None), status="kept"
                )
            await self._dispute_peers(ns, env, getattr(stored, "record_id", None))

    async def _dispute_peers(self, ns: str, env: SemanticEnvelope, new_id: str | None) -> None:
        """FU-GAPS: a contest keeps both values live, so the older peer carries ``disputed`` too
        (the new record got the tag at deposit). Only with ``write.integration``."""
        if self._mark_disputed is None or env.verdict is None or env.verdict.op != "contest":
            return
        peers = env.extras.get("integrate_affected") or []
        for peer in dict.fromkeys(str(p) for p in peers):
            if peer == new_id:
                continue
            try:
                done = await self._mark_disputed(ns, peer)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # the new record is stored; a peer mark must not lose the rest
                _log.warning("window.dispute_peer_failed", error=str(exc)[:200])
                continue
            if done:
                self._counts["contest_peers_marked"] += 1
                tap.event("write.integrate.peer_disputed", id=peer, new=new_id)

    async def _store_episode(
        self,
        ns: str,
        job: _Job,
        records: list[MemoryRecord],
        outcome: EpisodeOutcome,
        window_id: str,
        member_ids: list[str],
    ) -> None:
        assert outcome.episode is not None and self._deposit_episode is not None
        episode = outcome.episode
        text = f"{episode.title}: {episode.narrative}" if episode.title else episode.narrative
        parents = [records[n - 1].record_id for n in outcome.lines]
        try:
            stored = await self._deposit_episode(
                ns, text, parents, records[0].valid_from, window_id, require_live=member_ids
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._counts["episodes_deposit_errors"] += 1
            tap.event(
                "write.extract.rejected", reason="episode_deposit_error", error=type(exc).__name__
            )
            _log.warning("window.episode_deposit_failed", error=str(exc)[:200])
            return
        if stored is None:
            self._counts["episodes_skipped_parent_gone"] += 1
            tap.event("write.extract.rejected", reason="parent_gone", layer="episode")
            job.cancelled = True
            return
        self._counts["episodes_deposited"] += 1
        tap.event("write.extract.deposit", id=getattr(stored, "record_id", None), layer="episode")

    # -- counters (G-W13) ----------------------------------------------------------------------

    def stats(self, *, reset: bool = False) -> dict[str, Any]:
        """The write-quality counters: windows, boundaries, calls per layer, cache hits, parse
        failures, sections dropped, items dropped as ungrounded, deposits, cancellations."""
        c = self._counts
        sessions = sum(len(s.session_windows) for s in self._stores.values()) + c["sessions_closed"]
        out: dict[str, Any] = {
            "mode": "+".join(self.sections),
            "turns": c["turns"],
            "windows": c["windows"],
            "windows_by_reason": dict(self._reasons),
            "windows_processed": c["windows_processed"],
            "windows_per_session": round(c["windows"] / sessions, 3) if sessions else None,
            "turns_per_window": round(c["turns"] / c["windows"], 3) if c["windows"] else None,
            "calls": c["calls"],
            "calls_by_layer": dict(self._calls_by_layer),
            "calls_per_turn": round(c["calls"] / c["turns"], 4) if c["turns"] else None,
            "cache_hits": c["cache_hits"],
            "parse_failures": c["parse_failures"],
            "call_errors": c["call_errors"],
            "sections_dropped": c["sections_dropped"],
            "sections_dropped_by_layer": dict(self._dropped_by_layer),
            "facts_returned": c["facts_returned"],
            "facts_invalid": c["facts_invalid"],
            "facts_ungrounded": c["facts_ungrounded"],
            "facts_uncited": c["facts_uncited"],
            "facts_deposited": c["facts_deposited"],
            "facts_skipped_parent_gone": c["facts_skipped_parent_gone"],
            "facts_deposit_errors": c["facts_deposit_errors"],
            "rule_facts_returned": c["rule_facts_returned"],
            "rule_facts_unresolved": c["rule_facts_unresolved"],
            "edges_returned": c["edges_returned"],
            "edges_invalid": c["edges_invalid"],
            "edges_ungrounded": c["edges_ungrounded"],
            "edges_pending": sum(len(b.edges) for s in self._stores.values() for b in s.pending),
            "episodes_deposited": c["episodes_deposited"],
            "episodes_invalid": c["episodes_invalid"],
            "episodes_uncited": c["episodes_uncited"],
            "episodes_truncated": c["episodes_truncated"],
            "windows_cancelled_forget": c["windows_cancelled_forget"],
            "turns_dropped_forget": c["turns_dropped_forget"],
            "windows_empty": c["windows_empty"],
            "turns_excluded": c["turns_excluded"],
            "jobs_failed": c["jobs_failed"],
            "jobs_abandoned": c["jobs_abandoned"],
            "sessions_closed": c["sessions_closed"],
            "queued": sum(len(s.queue) for s in self._stores.values()),
        }
        if self._seg is not None:  # W2-05: only present with write.segmentation
            out["segmentation"] = True
            out["batches"] = c["batches"]
            out["batched_windows"] = c["batched_windows"]
            out["batch_held"] = c["batch_held"]
            out["batch_cross_window"] = c["batch_cross_window"]
            out["windows_per_call"] = (
                round(c["windows_processed"] / c["calls"], 3) if c["calls"] else None
            )
        if self._env is not None:  # W2-06a: present for fact extraction
            out["envelope"] = True
            out["items_valid"] = c["items_valid"]
            out["items_repaired"] = c["items_repaired"]
            out["items_dead"] = c["items_dead"]
            out["items_dropped"] = c["items_dead"] + c["items_duplicate"]
            out["items_duplicate"] = c["items_duplicate"]
            out["repair_calls"] = c["repair_calls"]
            out["items_dead_by_code"] = dict(self._dead_by_code)
            out["dead_letters"] = self._env.ledger.count()
            out["kinds"] = len(self._env.compiler.kinds)
            out["kinds_capped"] = self._env.compiler.kinds.capped
            if self._env.report_stages:  # W2-06c: only present with write.online_extractor
                out["online_extractor"] = {
                    "stages": [s.name for s in sorted(self._env.stages, key=lambda s: s.order)]
                }
                out["envelope_stages"] = dict(self._stage_notes)
        if self._prepass is not None:  # W2-13: only present with write.prepass
            out["prepass"] = self._prepass.mode
            out["windows_prepass_checked"] = c["prepass_checked"]
            out["windows_prepass_skipped"] = c["windows_prepass_skipped"]
            out["turns_prepass_skipped"] = c["turns_prepass_skipped"]
            if c["windows_prepass_episode_only"]:
                out["windows_prepass_episode_only"] = c["windows_prepass_episode_only"]
        if c["windows_deferred_backpressure"]:  # RT-02: only present once backpressure bit
            out["deferred_backpressure"] = c["windows_deferred_backpressure"]
        if c["windows_deferred_budget"]:  # W2-12: only present once a budget paused work
            out["deferred_budget"] = c["windows_deferred_budget"]
        if self._outbox is not None:
            out["queued"] += self._outbox.depth()
            out["outbox"] = True
            out["jobs_persisted"] = c["jobs_persisted"]
            # RM-163: the draft delta written so far, and what is open now
            out["draft_rows_written"] = c["draft_rows_written"]
            out["draft_rows_deleted"] = c["draft_rows_deleted"]
            out["draft_bytes_written"] = c["draft_bytes_written"]
            out["open_windows"] = sum(len(s.windows) for s in self._stores.values())
            out["open_turns"] = sum(
                len(w.segmenter.open_turns)
                for s in self._stores.values()
                for w in s.windows.values()
            )
        topic = {
            ns: {"pairs": s.topic.pairs, "level": s.topic.topic_level}
            for ns, s in self._stores.items()
        }
        out["topic_level"] = topic
        if reset:
            self._counts.clear()
            self._reasons.clear()
            self._calls_by_layer.clear()
            self._dropped_by_layer.clear()
            self._dead_by_code.clear()
            self._stage_notes.clear()
        return out


_MISSING: Any = object()
