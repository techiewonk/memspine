"""Legs that follow a conversation: sessions, speakers, bridges and neighbours."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from datetime import timedelta
from typing import Any

from memspine.config import constants
from memspine.models.encoders.query.perspective import perspective_leg
from memspine.models.encoders.query.shape import core_terms
from memspine.models.encoders.query.temporal_query import (
    LegHit,
    NamedLeg,
    bridge_phrases,
    cohesion_leg,
    comparison_speaker_legs,
    entity_expand_leg,
    has_bridge_cue,
    speaker_of,
    speaker_vector_leg,
    subject_vector_leg,
)
from memspine.observability.logging import get_logger
from memspine.read.pipeline.fusion import _unit
from memspine.read.pipeline.state import _FORENSICS, _RERANK_SUPPORT, CUE_TAG
from memspine.store.records import MemoryRecord, RecordStatus

_log = get_logger(__name__)


async def _session_leg(
    eng: Any, ns: str, query_vector: list[float], fetch_k: int
) -> list[list[LegHit]]:
    """``read.session_leg``: sessions (``group_id``) ranked by the cosine of the query
    with the mean of their records' vectors; the best ``session_leg_per_session``
    records (by cosine) of each of the top ``session_leg_top_sessions`` sessions form
    the leg. Record vectors are embedded once and cached per (record, content)."""
    read = eng._config().read
    if eng._embedder is None:
        return []
    try:
        records = [
            r for r in await eng._records(ns) if not r.quarantined and r.group_id is not None
        ]
        cache = eng._session_vectors
        missing = [r for r in records if (r.record_id, r.content) not in cache]
        if missing:
            if len(cache) + len(missing) > constants.MAXSIM_CACHE_MAX:
                cache.clear()
                missing = records
            for start in range(0, len(missing), 64):
                chunk = missing[start : start + 64]
                vectors = await eng._embedder.embed([r.content for r in chunk])
                for r, v in zip(chunk, vectors, strict=True):
                    cache[(r.record_id, r.content)] = _unit(v)
        q = _unit(query_vector)

        def cos(v: Sequence[float]) -> float:
            return sum(a * b for a, b in zip(q, v, strict=False))

        groups: dict[str, list[tuple[float, str]]] = {}
        sums: dict[str, list[float]] = {}
        for r in records:
            v = cache[(r.record_id, r.content)]
            gid = str(r.group_id)
            groups.setdefault(gid, []).append((cos(v), r.record_id))
            acc = sums.setdefault(gid, [0.0] * len(v))
            for i, x in enumerate(v):
                acc[i] += x
        ranked = sorted(sums, key=lambda g: (-cos(sums[g]), g))[: read.session_leg_top_sessions]
        hits: list[tuple[float, str]] = []
        for gid in ranked:
            best = sorted(groups[gid], key=lambda pair: (-pair[0], pair[1]))
            hits += best[: read.session_leg_per_session]
        hits.sort(key=lambda pair: -pair[0])
        leg = NamedLeg("session", [LegHit(rid, score) for score, rid in hits[:fetch_k]])
        return [leg] if leg else []
    except Exception as exc:  # an enhancer, never a gate
        _log.warning("read.session_leg_failed", namespace=ns, error=str(exc))
        return []


async def _speaker_vote_leg(
    eng: Any,
    ns: str,
    query: str,
    query_vector: list[float],
    vector_hits: Sequence[Any],
    fetch_k: int,
) -> list[list[LegHit]]:
    """``read.list_mode``: the vector leg fetched ``list_vote_depth`` deep, kept to the
    turns of the one speaker the question names (top ``list_vote_top_k``), as the
    ``speaker_vote`` leg. Empty when no or several speakers are named."""
    read = eng._config().read
    try:
        depth = max(read.list_vote_depth, fetch_k)
        deep = vector_hits
        if depth > fetch_k:
            deep = await eng._vector_leg(ns, query_vector, depth)
        records = [r for r in await eng._records(ns) if not r.quarantined]
        vote = subject_vector_leg if read.speaker_vote_mode != "name" else speaker_vector_leg
        hits = vote(query, records, deep, read.list_vote_top_k)
        if read.speaker_vote_mode == "perspective":
            # I39: the subject vote on the resolved question perspective (subsumes "subject")
            qp = await eng._question_perspective(ns, query)
            deep_ids = [h.record_id for h in deep]
            ids = perspective_leg(qp, records, deep_ids, read.list_vote_top_k)
            hits = [LegHit(rid, 1.0) for rid in ids] or hits
        if not hits:
            # R2-2: two named speakers with a comparison cue vote once each.
            pair = comparison_speaker_legs(query, records, deep, read.list_vote_top_k)
            legs = [
                NamedLeg(f"speaker_vote_{tag}", votes)
                for tag, (_, votes) in zip("ab", pair, strict=False)
            ]
            return [leg for leg in legs if leg]
        leg = NamedLeg("speaker_vote", hits)
        return [leg] if leg else []
    except Exception as exc:  # an enhancer, never a gate
        _log.warning("read.speaker_vote_leg_failed", namespace=ns, error=str(exc))
        return []


def _bridge_gate(query: str, read: Any) -> bool:
    """R2-1b (``read.bridge_hop_gate``): whether the bridge hop fires for this read.
    ``always`` (default) fires; ``cue``: the question describes its answer's entity;
    ``weak``: the first pass found one confident anchor without support (the
    second-best raw reranker score is under ``bridge_hop_weak_threshold``);
    ``cue_or_weak``: either. Records ``bridge_gate`` ("always" / "cue" / "weak" /
    "skipped") in the forensics."""
    gate = read.bridge_hop_gate
    why = "always" if gate == "always" else "skipped"
    if gate in ("cue", "cue_or_weak") and has_bridge_cue(query):
        why = "cue"
    elif gate in ("weak", "cue_or_weak"):
        support = _RERANK_SUPPORT.get()
        if support is not None and support < read.bridge_hop_weak_threshold:
            why = "weak"
    if (fx := _FORENSICS.get()) is not None:
        fx["bridge_gate"] = why
    return why != "skipped"


async def _bridge_leg(
    eng: Any,
    query: str,
    ns: str,
    scored: Sequence[tuple[MemoryRecord, float]],
    *,
    session_id: str | None,
    keep_k: int,
    hide: Callable[[MemoryRecord], bool] | None,
    probes: Sequence[str],
) -> NamedLeg | None:
    """``read.bridge_hop``: one extra search for "<subject> <phrase> ..." where the
    phrases are the key noun phrases of the top first-hop hits that the question lacks.
    Fails soft (None). The phrases are recorded as the forensic ``bridge_phrases``."""
    read = eng._config().read
    try:
        phrases = bridge_phrases(
            query, [r.content for r, _ in scored[: constants.SECOND_ROUND_TOP]]
        )
        if (fx := _FORENSICS.get()) is not None:
            fx["bridge_phrases"] = list(phrases)
        if not phrases:
            return None
        names = [w for w in re.findall(r"\b[A-Z][a-z][\w'-]*", query)[1:2]]
        subject = " ".join(names) or core_terms(query)
        extra = await eng._search(
            f"{subject} {' '.join(phrases)}".strip(),
            ns,
            read.bridge_hop_top_k,
            session_id=session_id,
            keep_k=read.bridge_hop_top_k,
            hide=hide,
            probes=[],
        )
        leg = NamedLeg("bridge", [LegHit(r.record_id, float(score)) for r, score in extra])
        return leg if leg else None
    except Exception as exc:  # an enhancer, never a gate
        _log.warning("read.bridge_hop_failed", namespace=ns, error=str(exc))
        return None


async def _anchor_legs(
    eng: Any,
    ns: str,
    vector_hits: Sequence[Any],
    lexical_hits: Sequence[Any],
    fetch_k: int,
) -> list[list[LegHit]]:
    """N43 cohesion and N32 entity-expansion legs, anchored on the first-pass top
    hits (``ANCHOR_TOP`` from the vector leg, then the lexical leg). Only live,
    unquarantined records anchor or join; the search gates still judge every hit."""
    read = eng._config().read
    try:
        live = [
            r
            for r in await eng._records(ns)
            if r.status is RecordStatus.ACTIVATED
            and not r.quarantined
            and r.memory_type != "shared"
            and CUE_TAG not in r.tags
        ]
        by_id = {r.record_id: r for r in live}
        anchor_ids: list[str] = []
        for hit in [
            *vector_hits[: constants.ANCHOR_TOP],
            *lexical_hits[: constants.ANCHOR_TOP],
        ]:
            if hit.record_id in by_id and hit.record_id not in anchor_ids:
                anchor_ids.append(hit.record_id)
        anchors = [by_id[rid] for rid in anchor_ids[: constants.ANCHOR_TOP]]
        if not anchors:
            return []
        legs: list[list[LegHit]] = []
        if read.cohesion_leg:
            window = timedelta(minutes=constants.COHESION_WINDOW_MINUTES)
            legs.append(NamedLeg("cohesion", cohesion_leg(anchors, live, fetch_k, window)))
        if read.entity_expand_leg:
            speakers = {s for r in live if (s := speaker_of(r.content)) is not None}
            legs.append(
                NamedLeg(
                    "entity_expand",
                    entity_expand_leg(
                        anchors,
                        live,
                        fetch_k,
                        speakers,
                        constants.ENTITY_EXPAND_MAX_SHARE,
                    ),
                )
            )
        return [leg for leg in legs if leg]
    except Exception as exc:  # an enhancer, never a gate
        _log.warning("read.anchor_legs_failed", namespace=ns, error=str(exc))
        return []


async def _with_session_neighbours(
    eng: Any,
    ns: str,
    candidates: list[tuple[MemoryRecord, float]],
    documents: list[str],
    width: int,
) -> list[str]:
    """N42: each reranker input with ``width`` neighbouring turns of its session
    on each side (in time order), so a short reply is judged with its question.
    Sessions are the episodic store's (the same ones replay expands). A record in
    no session, a neighbour that is not live, or a failure keeps its own text."""
    if eng._episodic is None:
        return documents
    try:
        session_ids: dict[str, list[str]] = {}
        for s in await eng._episodic.sessions(ns, constants.SESSION_GAP_MINUTES):
            for rid in s.record_ids:
                session_ids.setdefault(rid, s.record_ids)
        text = {
            r.record_id: r.content
            for r in await eng._records(ns)
            if r.status is RecordStatus.ACTIVATED and not r.quarantined
        }
        out: list[str] = []
        for (record, _), doc in zip(candidates, documents, strict=True):
            ids = session_ids.get(record.record_id)
            if not ids:
                out.append(doc)
                continue
            i = ids.index(record.record_id)
            before = [text[x] for x in ids[max(0, i - width) : i] if x in text]
            after = [text[x] for x in ids[i + 1 : i + 1 + width] if x in text]
            out.append("\n".join([*before, doc, *after]))
        return out
    except Exception as exc:  # an enhancer, never a gate
        _log.warning("rerank.context_failed", namespace=ns, error=str(exc))
        return documents
