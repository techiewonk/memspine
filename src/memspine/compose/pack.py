"""Assembly / ReadPolicy (M12 + E2): abstention, MMR diversity, cache-aware
placement.

E2 placement order (stability-sorted for provider prefix caching): persona →
skills (procedural) → semantic facts → [cache boundary] → retrieved episodic +
working. Volatile content never precedes stable content, so the provider
prefix cache stays warm across turns.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import ClassVar, Literal

from memspine.compose.compression import CompressionPolicy
from memspine.config import constants
from memspine.core import trace_sink
from memspine.core.evidence import EvidenceSignal
from memspine.core.policies.base import BindablePolicy, PolicyOptions
from memspine.observability import tap
from memspine.store.records import MemoryRecord, RecordStatus

__all__ = [
    "AssembledContext",
    "AssemblyPolicy",
    "BudgetStatus",
    "HitManifest",
    "drop_records",
    "enforce_budget",
    "estimate_tokens",
    "truncate_to_fit",
    "truncated_copy",
]

# E2 stability order: lower = more stable = earlier in the prompt prefix.
_PLACEMENT_RANK = {
    "persona": 0,  # source.channel == "persona" (pinned working memory)
    "procedural": 1,
    "semantic": 2,
    # ── cache boundary ──
    "shared": 3,
    "associative": 3,
    "reflective": 3,
    "episodic": 4,
    "working": 5,
}
_STABLE_RANKS = {0, 1, 2}


def ranked(pairs: Iterable[tuple[MemoryRecord, float]]) -> list[tuple[MemoryRecord, float]]:
    """Score descending with a CONTENT-based tie-break (event time, then content
    fingerprint), so equal scores order the same way in every run. Record ids are
    random and set iteration is hash-randomised, which made ties nondeterministic."""
    return sorted(
        pairs,
        key=lambda pair: (-pair[1], pair[0].valid_from, pair[0].content_fingerprint),
    )


def estimate_tokens(text: str) -> int:
    return len(text) // 4 + 1


def _rank(record: MemoryRecord) -> int:
    if record.source.channel == "persona":
        return _PLACEMENT_RANK["persona"]
    return _PLACEMENT_RANK.get(record.memory_type, 4)


class AssemblyOptions(PolicyOptions):
    theta_abstain: float = constants.THETA_ABSTAIN
    mmr_lambda: float = constants.MMR_LAMBDA
    cache_aware_placement: bool = True  # E2
    #: H4: drop candidates scoring below ``relative_floor x best score`` before
    #: MMR fills the budget (precision over recall: distractors cost more than a
    #: missing marginal record). 0.0 = off, byte-identical.
    relative_floor: float = 0.0
    #: H19 (Mem++): guarantee up to this many of the most recent (by event time)
    #: candidates a place in the selection, so "latest" evidence is never crowded
    #: out by older, higher-scoring matches. 0 = off.
    latest_slots: int = 0
    #: H23 (Mnemon): drop a candidate whose word set overlaps an already selected
    #: one at or above this Jaccard ratio (near-duplicates waste budget). 1.0 = off.
    dedupe_jaccard: float = 1.0


#: ADR-092: ``within`` = the context fits its budget as packed; ``trimmed`` = it fits because
#: the final budget guard (:func:`enforce_budget`) removed records or blocks added after the
#: packer; ``oversize`` = it does not fit, or no record fitted even truncated (the context is
#: empty; an unfit record that a later one replaced is only skipped): a documented exception (E5 protected blocks, a stable prefix larger than the
#: budget) can leave the context over it.
BudgetStatus = Literal["within", "trimmed", "oversize"]


@dataclass(frozen=True)
class HitManifest:
    """ADR-092 (DS-13 / DS-15): what one packed hit depends on and what of it was shown.

    ``needed_turns`` are the eligible source turns the hit rests on (a mined fact's live
    episodic parents; none for a record that is its own evidence), ``included_turns`` the ones
    the context shows with it, ``dropped_turns`` the rest. ``truncated`` marks an oversize
    first record cut to the budget; ``original_tokens`` is its cost before the cut, counted
    with the packer's own counter.

    A hit is ``partial`` (the name of docs/ENRICHMENT_SCHEMA_CONTRACTS.md section 6) when a
    needed turn was cut or its own text was truncated, else ``complete``.
    """

    record_id: str
    needed_turns: tuple[str, ...] = ()
    included_turns: tuple[str, ...] = ()
    dropped_turns: tuple[str, ...] = ()
    truncated: bool = False
    original_tokens: int | None = None

    @property
    def status(self) -> Literal["complete", "partial"]:
        return "partial" if self.dropped_turns or self.truncated else "complete"

    def to_dict(self) -> dict[str, object]:
        return {
            "record_id": self.record_id,
            "status": self.status,
            "needed_turns": list(self.needed_turns),
            "included_turns": list(self.included_turns),
            "dropped_turns": list(self.dropped_turns),
            "truncated": self.truncated,
            "original_tokens": self.original_tokens,
        }


@dataclass
class AssembledContext:
    """Ordered context bundle. ``boundary_index`` marks the E2 cache boundary:
    records before it are stable (cacheable prefix), after it volatile.

    ADR-092: ``hits`` maps a packed record id to its :class:`HitManifest` (bundled facts, and
    any truncated record); ``budget_status`` says whether the context fits its budget.
    Truncated excerpts exist only here, as copies of their record under the same
    ``record_id``: they are never persisted, so an id-based erasure or consent check over
    ``records`` covers them as it covers the record itself."""

    records: list[MemoryRecord] = field(default_factory=list)
    boundary_index: int = 0
    abstained: bool = False
    tokens_used: int = 0
    #: W3 (``read.evidence_signal``): how strong the read's evidence is; None when off.
    evidence: EvidenceSignal | None = None
    hits: dict[str, HitManifest] = field(default_factory=dict)
    budget_status: BudgetStatus = "within"

    @property
    def partial_hits(self) -> list[str]:
        """Ids of the packed hits marked ``partial`` (a needed turn cut, or truncated)."""
        return [rid for rid, hit in self.hits.items() if hit.status == "partial"]

    def carry_over(self, records: Iterable[MemoryRecord]) -> dict[str, HitManifest]:
        """The manifests of those of ``records`` this context has one for."""
        return {r.record_id: self.hits[r.record_id] for r in records if r.record_id in self.hits}


def drop_records(
    context: AssembledContext,
    keep: Sequence[bool],
    count: Callable[[str], int],
    *,
    records: Sequence[MemoryRecord] | None = None,
) -> AssembledContext:
    """ADR-092: ``context`` without the records ``keep`` marks False, manifests consistent.

    The ONE step every record-dropping stage of the read path calls (render fit, relevance
    gate, consent filter, final budget guard), so none leaves a stale manifest:

    * a removed record's hit leaves ``hits``;
    * a hit's included turn that was removed (and is not still shown) becomes a dropped turn,
      so the hit is ``partial``;
    * ``boundary_index`` is the number of KEPT records of the stable prefix, so a removal
      inside the prefix never moves volatile records behind the boundary;
    * ``tokens_used`` is recounted with ``count`` (the read path's one counter).

    ``records`` (default ``context.records``) is the list ``keep`` indexes, in context order.
    Abstention, evidence and ``budget_status`` are carried; a new context is returned."""
    listed = list(context.records if records is None else records)
    if len(keep) != len(listed):
        raise ValueError("keep must mark every record")
    boundary = min(context.boundary_index, len(listed))
    present = [r for r, k in zip(listed, keep, strict=True) if k]
    present_ids = {r.record_id for r in present}
    removed = {r.record_id for r, k in zip(listed, keep, strict=True) if not k} - present_ids
    hits: dict[str, HitManifest] = {}
    for rid, hit in context.hits.items():
        if rid not in present_ids:
            continue
        moved = tuple(t for t in hit.included_turns if t in removed)
        if moved:
            hit = replace(
                hit,
                included_turns=tuple(t for t in hit.included_turns if t not in removed),
                dropped_turns=(*hit.dropped_turns, *moved),
            )
        hits[rid] = hit
    return replace(
        context,
        records=present,
        boundary_index=sum(1 for i in range(boundary) if keep[i]),
        tokens_used=sum(count(r.content) for r in present),
        hits=hits,
    )


# --- ADR-092 / DS-15: the hard cap -----------------------------------------------------------

#: Sentence terminators of common scripts: Latin, ellipsis, CJK full-width, Devanagari danda,
#: Arabic question mark. Closing quotes and brackets right after one stay with it.
_TERMINATORS = ".!?\u2026\u3002\uff01\uff1f\u0964\u0965\u061f"
#: Full-width terminators end a sentence without a following space (CJK uses none).
_FULLWIDTH = "\u3002\uff01\uff1f"
_SENTENCE_END = re.compile(
    rf"[{_TERMINATORS}]+[\"'\u201d\u2019\u300d\u300f)\]]*(?=\s|$)|[{_FULLWIDTH}]+"
)
#: Wrappers the engine puts around a record stay whole wherever the render placed them (after
#: an H5 date, an H22 gap marker or an I39 ``[about: ...]`` prefix): the cut lands only inside
#: the wrapped body and every closing marker is kept. B6 untrusted note (closed by its own
#: nonce), E1 instruction flag (no closing marker), T5-02 neutralised quotes with their
#: directive brackets (a cut inside them is closed again: see :func:`_closers`).
_UNTRUSTED_HEAD = re.compile(r"\[UNTRUSTED NOTE, trust [^\]]*\bref ([0-9a-f]+):[^\]]*\] ")
#: Leading render markers (``[2024-05-01 Wed] ``, ``[3 days later] ``, ``[about: X] ``,
#: ``[unverified: ...] ``): kept whole, a cut never lands inside one.
_LEAD_MARKERS = re.compile(r"(?:\[[^\[\]\n]*\] )*")
_QUOTE_OPEN, _QUOTE_CLOSE = "⟪", "⟫"  # the T5-02 directive brackets


def _split_wrappers(text: str) -> tuple[str, str, str]:
    """``(head, body, tail)``: the engine wrappers around ``text`` and what they wrap. The
    head is everything up to the innermost wrapper opening (render prefixes included), the
    tail every closing marker after the body."""
    head, body, tail = "", text, ""
    flag = constants.INSTRUCTION_FLAG_MARKER + "\n"
    while True:
        opened = _UNTRUSTED_HEAD.search(body)
        if opened is not None:
            closing = f" [END UNTRUSTED NOTE {opened.group(1)}]"
            end = body.rfind(closing)
            if end >= opened.end():
                head += body[: opened.end()]
                tail = body[end:] + tail
                body = body[opened.end() : end]
                continue
        at = body.find(flag)
        if at >= 0:
            head += body[: at + len(flag)]
            body = body[at + len(flag) :]
            continue
        return head, body, tail


def _closers(prefix: str) -> tuple[str, str] | None:
    """``(prefix, closers)``: the closing marks a cut ``prefix`` needs so that no T5-02 quote
    (``"``, backslash-escaped inside) and no directive bracket stays open. A dangling escape
    backslash is dropped (it would escape the closing quote). None when nothing is left."""
    in_quote = False
    brackets = 0
    escaped = False
    for char in prefix:
        if escaped:
            escaped = False
        elif in_quote and char == "\\":
            escaped = True
        elif char == '"':
            in_quote = not in_quote
            if not in_quote:
                brackets = 0
        elif char == _QUOTE_OPEN:
            brackets += 1
        elif char == _QUOTE_CLOSE and brackets:
            brackets -= 1
    if escaped:
        prefix = prefix[:-1].rstrip()
    if not prefix:
        return None
    return prefix, _QUOTE_CLOSE * brackets + ('"' if in_quote else "")


def _best_cut(cuts: list[int], fits: Callable[[int], bool]) -> int | None:
    """The largest of the ascending ``cuts`` that ``fits``: a binary search (a count grows with
    the prefix), then a downward walk in case the counter is not monotone."""
    lo, hi, found = 0, len(cuts) - 1, -1
    while lo <= hi:
        mid = (lo + hi) // 2
        if fits(cuts[mid]):
            found, lo = mid, mid + 1
        else:
            hi = mid - 1
    for index in range(found, -1, -1):
        if fits(cuts[index]):
            return cuts[index]
    return None


def truncate_to_fit(text: str, budget: int, count: Callable[[str], int]) -> str | None:
    """ADR-092 (DS-15): the longest prefix of ``text`` that ``count`` puts at or under ``budget``.

    The cut lands at a sentence boundary; when no sentence fits, at a whitespace boundary
    (works for any script that separates words). None when neither fits: the caller reports
    ``oversize``. ``text`` itself when it already fits.

    Engine wrappers stay whole wherever the render put them: the cut lands inside the wrapped
    body only, after any leading render marker, and every closing marker is kept (an untrusted
    note's ``[END UNTRUSTED NOTE <nonce>]``; a neutralised quote's closing ``"`` and directive
    bracket are put back when the cut lands inside them)."""
    if budget <= 0:
        return None
    if count(text) <= budget:
        return text
    head, body, tail = _split_wrappers(text)
    lead = _LEAD_MARKERS.match(body)
    floor = lead.end() if lead is not None else 0

    def candidate(cut: int) -> str | None:
        if not body[floor:cut].strip():
            return None
        closed = _closers(body[:cut].rstrip())
        if closed is None or not closed[0][floor:].strip():
            return None
        return head + closed[0] + closed[1] + tail

    def fits(cut: int) -> bool:
        shown = candidate(cut)
        return shown is not None and count(shown) <= budget

    sentence = sorted(
        {m.end() for m in _SENTENCE_END.finditer(body) if floor < m.end() < len(body)}
    )
    cut = _best_cut(sentence, fits) if sentence else None
    if cut is None:
        spaces = [
            i
            for i in range(floor + 1, len(body))
            if body[i].isspace() and not body[i - 1].isspace()
        ]
        cut = _best_cut(spaces, fits) if spaces else None
    if cut is None:
        return None
    return candidate(cut)


def truncated_copy(
    record: MemoryRecord, budget: int, count: Callable[[str], int]
) -> tuple[MemoryRecord, HitManifest] | None:
    """The record cut to ``budget`` (same ``record_id``, never persisted) with its manifest;
    None when it cannot fit even truncated."""
    original = count(record.content)
    excerpt = truncate_to_fit(record.content, budget, count)
    if excerpt is None:
        return None
    manifest = HitManifest(record.record_id, truncated=True, original_tokens=original)
    return record.model_copy(update={"content": excerpt}), manifest


def _rival_key(record: MemoryRecord) -> tuple[str, str] | None:
    """``(person, predicate)`` of a current home or job fact."""
    from memspine.trust.claim_disputes import claim_key  # lazy: no import cycle

    return claim_key(record) if record.status is RecordStatus.ACTIVATED else None


def _is_persona(record: MemoryRecord) -> bool:
    return record.source.channel == "persona"


def _words(record: MemoryRecord) -> set[str]:
    return set(record.content.lower().split())


def _jaccard_sets(ta: set[str], tb: set[str]) -> float:
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


class AssemblyPolicy(BindablePolicy):
    name: ClassVar[str] = "assembly"
    Options: ClassVar[type[PolicyOptions]] = AssemblyOptions

    def _opts(self) -> AssemblyOptions:
        options = self.options
        assert isinstance(options, AssemblyOptions)
        return options

    def abstains(
        self,
        scored: list[tuple[MemoryRecord, float]],
        raw_scores: Mapping[str, float] | None = None,
    ) -> bool:
        """M12: True when no evidence scores at least ``theta_abstain``.

        The pinned persona is not evidence: it is context for every query, so
        it never keeps an off-topic query from abstaining.

        I30: with ``raw_scores`` (record id -> the reranker's raw score, before min-max) the
        test reads those for every record that has one, so it can fire under rerank.
        """
        if raw_scores:
            raw = [
                raw_scores[r.record_id]
                for r, _ in scored
                if not _is_persona(r) and r.record_id in raw_scores
            ]
            if raw:
                return max(raw) < self._opts().theta_abstain
        evidence = [score for record, score in scored if not _is_persona(record)]
        return not evidence or max(evidence) < self._opts().theta_abstain

    def apply_floor(
        self,
        scored: list[tuple[MemoryRecord, float]],
        raw_scores: Mapping[str, float] | None = None,
    ) -> list[tuple[MemoryRecord, float]]:
        """H4: drop evidence below ``relative_floor x`` the best evidence score.

        The best is taken over non-persona records, and the persona is never dropped.
        I30: with ``raw_scores`` the floor is judged on the raw reranker scores of the
        records that have one (assumes non-negative scores, e.g. probabilities); records
        without a raw score are kept.
        ADR-103: a person's other current home or job stays with the one that is kept, so a
        score never decides which of the two is true.
        """
        kept = self._above_floor(scored, raw_scores)
        if len(kept) == len(scored):
            return kept
        ids = {r.record_id for r, _ in kept}
        keys = {key for r, _ in kept if (key := _rival_key(r)) is not None}
        return [(r, s) for r, s in scored if r.record_id in ids or _rival_key(r) in keys]

    def _above_floor(
        self,
        scored: list[tuple[MemoryRecord, float]],
        raw_scores: Mapping[str, float] | None,
    ) -> list[tuple[MemoryRecord, float]]:
        floor = self._opts().relative_floor
        if raw_scores and floor > 0.0:
            have = [
                raw_scores[r.record_id]
                for r, _ in scored
                if not _is_persona(r) and r.record_id in raw_scores
            ]
            if have and max(have) > 0.0:
                cut = floor * max(have)
                return [
                    (r, s)
                    for r, s in scored
                    if _is_persona(r)
                    or r.record_id not in raw_scores
                    or raw_scores[r.record_id] >= cut
                ]
        evidence = [score for record, score in scored if not _is_persona(record)]
        if floor <= 0.0 or not evidence:
            return scored
        best = max(evidence)
        return [(r, s) for r, s in scored if _is_persona(r) or s >= floor * best]

    def is_near_duplicate(self, candidate: MemoryRecord, chosen: list[MemoryRecord]) -> bool:
        """H23: True when ``candidate`` overlaps a chosen record at ``dedupe_jaccard`` or more."""
        threshold = self._opts().dedupe_jaccard
        if threshold >= 1.0:
            return False
        words = _words(candidate)
        return any(_jaccard_sets(words, _words(other)) >= threshold for other in chosen)

    def assemble(
        self,
        scored: list[tuple[MemoryRecord, float]],
        budget_tokens: int = 2048,
        compression: CompressionPolicy | None = None,
        apply_floor: bool = True,
        raw_scores: Mapping[str, float] | None = None,
        cost: Callable[[str], int] | None = None,
        max_skips: int | None = None,
    ) -> AssembledContext:
        """Select by MMR under a token budget, then place by E2 stability order.

        Abstains (θ_abstain, M12) when the best candidate other than the pinned
        persona scores below the threshold — an honest "I don't know" beats
        confidently stale context.

        With an E5-enabled ``compression`` policy (D-51, config opt-in), MMR
        orders the full candidate set and the compression fallbacks
        (drop-lowest → llmlingua → provider seam) fit it to the budget —
        persona / instruction-flagged / disputed blocks are never touched.

        R3-09a (``read.exact_budget``): ``cost`` counts a record's tokens (default
        :func:`estimate_tokens`); with ``max_skips`` set, a record that does not fit is skipped and
        later, smaller ones are still tried, until ``max_skips`` skips close the budget (the old
        behaviour is to stop at the first overflow).

        ADR-092 (DS-15): without the E5 fit stage the budget is a hard cap, counted with
        ``cost``. A first record larger than the budget is cut at a sentence (else whitespace)
        boundary and marked truncated in ``hits``; one that cannot fit even truncated is
        skipped (traced as ``unfit``) and the next record is tried the same way. Only when
        nothing fits at all does the result say ``budget_status="oversize"``.
        """
        count = cost or estimate_tokens
        skips = 0
        options = self.options
        assert isinstance(options, AssemblyOptions)
        fit_stage = compression is not None and compression.assembly_enabled()
        tracing = trace_sink.FORENSICS.get() is not None
        hits: dict[str, HitManifest] = {}
        unfit: list[str] = []  # opening records that did not fit even truncated (skipped)

        def opening(pair: tuple[MemoryRecord, float]) -> tuple[MemoryRecord, float] | None:
            """The first record, cut to the budget when it is larger (ADR-092). None when not
            even a cut fits: the record is skipped and the next one may open the context."""
            cut = truncated_copy(pair[0], budget_tokens, count)
            if cut is None:
                unfit.append(pair[0].record_id)
                if tracing:
                    trace_sink.cut(
                        "unfit", pair[0].record_id, cost=count(pair[0].content),
                        budget=budget_tokens, note="skipped: does not fit even truncated",
                    )  # fmt: skip
                tap.event(
                    "compose.pack.dropped",
                    ids=[pair[0].record_id],
                    reason="unfit",
                    cost=count(pair[0].content),
                    budget=budget_tokens,
                )
                return None
            hits[pair[0].record_id] = cut[1]
            return cut[0], pair[1]

        if self.abstains(scored, raw_scores):
            if tracing:
                for record, score in scored:
                    if not _is_persona(record):
                        trace_sink.cut(
                            "theta_abstain", record.record_id, score=round(score, 4),
                            theta=options.theta_abstain,
                        )  # fmt: skip
            # No evidence: abstain, but the pinned persona stays (it is the stable
            # prefix of every turn, not an answer to this query), under the same cap.
            personas: list[MemoryRecord] = []
            used = 0
            for record, score in scored:
                if not _is_persona(record):
                    continue
                need = count(record.content)
                if used + need <= budget_tokens:
                    personas.append(record)
                    used += need
                elif not personas and (cut := opening((record, score))) is not None:
                    personas.append(cut[0])
                    used += count(cut[0].content)
            return AssembledContext(
                records=personas,
                boundary_index=len(personas) if options.cache_aware_placement else 0,
                abstained=True,
                tokens_used=used,
                hits=hits,
                budget_status="oversize" if unfit and not personas else "within",
            )
        before_floor = [r.record_id for r, _ in scored] if tracing else []
        if raw_scores:  # I30: the floor reads the raw reranker scores, min-max or not
            scored = self.apply_floor(scored, raw_scores)
        elif apply_floor:  # model.rerank.floor="skip" turns the H4 floor off for reranked reads
            scored = self.apply_floor(scored)
        if tracing:
            kept_ids = {r.record_id for r, _ in scored}
            reason = "rerank_floor_raw" if raw_scores else "relative_floor"
            for rid in before_floor:
                if rid not in kept_ids:
                    trace_sink.cut(reason, rid, floor=options.relative_floor)

        # Greedy MMR selection under the token budget. Token sets are computed
        # once per record — jaccard over pre-split sets, not raw strings.
        token_sets = {id(record): set(record.content.lower().split()) for record, _ in scored}

        def _jaccard(a: MemoryRecord, b: MemoryRecord) -> float:
            # a truncated opening record is a new copy: its words are taken on first use
            ta, tb = token_sets.get(id(a)), token_sets.get(id(b))
            if ta is None:
                ta = token_sets[id(a)] = set(a.content.lower().split())
            if tb is None:
                tb = token_sets[id(b)] = set(b.content.lower().split())
            if not ta or not tb:
                return 0.0
            return len(ta & tb) / len(ta | tb)

        remaining = ranked(scored)
        selected: list[tuple[MemoryRecord, float]] = []
        tokens_used = 0
        if options.latest_slots > 0:
            newest = sorted(
                remaining,
                key=lambda pair: (pair[0].valid_from, pair[0].content_fingerprint),
                reverse=True,
            )
            for pair in newest[: options.latest_slots]:
                if options.dedupe_jaccard < 1.0 and any(
                    _jaccard(pair[0], chosen) >= options.dedupe_jaccard for chosen, _ in selected
                ):
                    remaining.remove(pair)  # H23 applies to the guaranteed slots too
                    if tracing:
                        trace_sink.cut("jaccard_dedupe", pair[0].record_id, slot="latest")
                    continue
                need = count(pair[0].content)
                if tokens_used + need > budget_tokens:
                    if selected:
                        break
                    if not fit_stage:  # ADR-092: the first record, cut to the budget
                        remaining.remove(pair)
                        opened = opening(pair)
                        if opened is None:
                            continue  # skipped: the next slot (or MMR) may open the context
                        selected.append(opened)
                        tokens_used += count(opened[0].content)
                        break
                remaining.remove(pair)
                selected.append(pair)
                tokens_used += need
        while remaining:
            best_index = -1
            best_value = float("-inf")
            for index, (candidate, score) in enumerate(remaining):
                redundancy = max(
                    (_jaccard(candidate, chosen) for chosen, _ in selected),
                    default=0.0,
                )
                value = options.mmr_lambda * score - (1.0 - options.mmr_lambda) * redundancy
                if value > best_value:
                    best_value, best_index = value, index
            candidate, score = remaining.pop(best_index)
            if options.dedupe_jaccard < 1.0 and any(
                _jaccard(candidate, chosen) >= options.dedupe_jaccard for chosen, _ in selected
            ):
                if tracing:
                    trace_sink.cut("jaccard_dedupe", candidate.record_id)
                continue
            need = count(candidate.content)
            # E5 on: admit everything in MMR order — the compression stage
            # fits the selection to the budget afterwards (D-51). Otherwise,
            # over budget: stop — unless nothing is selected yet, in which
            # case this record opens the context, truncated to the budget (ADR-092).
            if not fit_stage and tokens_used + need > budget_tokens and selected:
                if tracing:
                    trace_sink.cut(
                        "budget", candidate.record_id, cost=need, used=tokens_used,
                        budget=budget_tokens,
                    )  # fmt: skip
                if max_skips is not None:
                    # R3-09a: skip this one, try smaller later ones, early break after max_skips.
                    skips += 1
                    tap.event(
                        "compose.pack.dropped",
                        ids=[candidate.record_id],
                        reason="over_budget",
                        cost=need,
                        used=tokens_used,
                    )
                    if skips < max_skips:
                        continue
                    tap.event(
                        "compose.pack.dropped",
                        ids=[r.record_id for r, _ in remaining],
                        reason="early_break",
                    )
                    for rest, _ in remaining:
                        trace_sink.cut(
                            "budget", rest.record_id, used=tokens_used, budget=budget_tokens,
                            note="not reached: the budget closed before it",
                        )  # fmt: skip
                break
            if not fit_stage and tokens_used + need > budget_tokens:
                # ADR-092: nothing selected yet, so this record opens the context, cut to
                # the budget; when not even a cut fits, it is skipped and the next one tries.
                opened = opening((candidate, score))
                if opened is None:
                    continue
                candidate = opened[0]
                need = count(candidate.content)
            selected.append((candidate, score))
            tokens_used += need
            if not fit_stage and tokens_used >= budget_tokens:
                if tracing:
                    for rest, _ in remaining:
                        trace_sink.cut(
                            "budget", rest.record_id, used=tokens_used, budget=budget_tokens,
                            note="not reached: the budget filled before it",
                        )  # fmt: skip
                break

        if fit_stage:
            assert compression is not None
            before_fit = [r.record_id for r, _ in selected] if tracing else []
            selected = compression.fit_assembly(selected, budget_tokens, count)
            if tracing:
                kept_fit = {r.record_id for r, _ in selected}
                for rid in before_fit:
                    if rid not in kept_fit:
                        trace_sink.cut("compression_fit", rid, budget=budget_tokens)
            tokens_used = sum(count(record.content) for record, _ in selected)

        # E2 placement: stability rank first; within a rank, score descending.
        # The stable-prefix promise only holds when placement actually sorted —
        # with placement off, boundary_index is 0 (no cacheable prefix claimed).
        if options.cache_aware_placement:
            selected.sort(
                key=lambda pair: (
                    _rank(pair[0]),
                    -pair[1],
                    pair[0].valid_from,
                    pair[0].content_fingerprint,
                )
            )
            boundary = sum(1 for record, _ in selected if _rank(record) in _STABLE_RANKS)
        else:
            boundary = 0
        records = [record for record, _ in selected]
        kept = {record.record_id for record in records}
        return AssembledContext(
            records=records,
            boundary_index=boundary,
            abstained=False,
            tokens_used=tokens_used,
            hits={rid: hit for rid, hit in hits.items() if rid in kept},
            # Oversize only when NOTHING fitted (every opening record was unfit); E5 protected
            # blocks may stay over the budget (documented): oversize too.
            budget_status=(
                "oversize" if (unfit and not records) or tokens_used > budget_tokens else "within"
            ),
        )


# --- ADR-092: the final budget guard ---------------------------------------------------------


def _is_block(record: MemoryRecord) -> bool:
    """A read-time block the engine built (lead blocks, captions, notes, overlays)."""
    return record.is_engine_block or constants.LEAD_TAG in record.tags


def enforce_budget(
    context: AssembledContext,
    budget: int,
    count: Callable[[str], int],
    *,
    header_order: Iterable[str] = constants.LEAD_BLOCK_DROP_ORDER,
) -> AssembledContext:
    """ADR-092: the context a read returns, cut to ``budget`` tokens counted with ``count``
    (the packer's counter). Deterministic; a context that fits is returned unchanged.

    The packer is budgeted, but blocks added after it (duration and count lines, the C7
    caption, the weak-evidence note, read and asset overlays, the typed contract header) are
    not, so this runs once on the final context. Over budget, it removes in this order, each
    tier only until the context fits:

    1. retrieved records after the stable prefix, from the end (the lowest-ranked last);
       a block whose every parent this guard removed (an asset evidence line, the C7
       caption, a span line) leaves with them;
    2. header blocks in ``header_order`` (:data:`constants.LEAD_BLOCK_DROP_ORDER`), the
       later of two same-kind blocks first;
    3. every other engine block, from the end.

    Never removed: E5 protected records (persona, instruction-flagged, disputed) and the
    retrieved records of the stable prefix, which the packer already charged. When those
    alone exceed the budget the context stays over it and says ``oversize``; otherwise a
    trimmed context says ``trimmed`` (an ``oversize`` from the packer is kept). Manifests stay
    consistent: a removed record's hit leaves ``hits``, and a hit whose included turn was
    removed lists it as dropped, so it is ``partial``.
    """
    budget = max(0, budget)
    records = list(context.records)
    costs = [count(r.content) for r in records]
    total = sum(costs)
    if total <= budget:
        return context
    boundary = min(context.boundary_index, len(records))
    kept = [True] * len(records)
    tracing = trace_sink.FORENSICS.get() is not None
    removed_log: list[tuple[str, str]] = []

    def mandatory(i: int) -> bool:
        record = records[i]
        return CompressionPolicy.protected(record) or (i < boundary and not _is_block(record))

    def drop(i: int, tier: str) -> None:
        nonlocal total
        kept[i] = False
        total -= costs[i]
        removed_log.append((records[i].record_id, tier))
        if tracing:
            trace_sink.cut("budget_guard", records[i].record_id, tier=tier, cost=costs[i])

    def gone() -> set[str]:
        present = {records[i].record_id for i in range(len(records)) if kept[i]}
        return {rid for rid, _ in removed_log} - present

    # 1. retrieved records after the stable prefix, from the end
    for i in range(len(records) - 1, boundary - 1, -1):
        if total <= budget:
            break
        if not kept[i] or mandatory(i) or _is_block(records[i]):
            continue
        drop(i, "retrieved")
        removed = gone()
        for j, block in enumerate(records):
            parents = block.source.parents
            if (
                kept[j]
                and _is_block(block)
                and not mandatory(j)
                and parents
                and all(p in removed for p in parents)
            ):
                drop(j, "orphaned")
    # 2. header blocks in the lead drop order
    for tag in header_order:
        for i in range(len(records) - 1, -1, -1):
            if total <= budget:
                break
            if kept[i] and not mandatory(i) and tag in records[i].tags:
                drop(i, tag)
    # 3. every other engine block, from the end
    for i in range(len(records) - 1, -1, -1):
        if total <= budget:
            break
        if kept[i] and not mandatory(i) and _is_block(records[i]):
            drop(i, "block")

    status: BudgetStatus = (
        "oversize" if total > budget or context.budget_status == "oversize" else "trimmed"
    )
    context = replace(drop_records(context, kept, count), budget_status=status)
    if tap.enabled():
        tap.event(
            "compose.budget.trimmed",
            budget=budget,
            tokens=total,
            removed=[{"id": rid, "tier": tier} for rid, tier in removed_log],
            status=context.budget_status,
        )
    return context
