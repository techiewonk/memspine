"""Reordering found records by the graph: support, causes and communities."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

from memspine.config import constants
from memspine.core.rule_edges import BECAUSE_REL
from memspine.models.encoders.query.temporal_query import LegHit
from memspine.observability.logging import get_logger
from memspine.read.pipeline.legs.graph import _unqualified_graph_blocked
from memspine.services.lexical.base import LexicalHit, rrf_fuse
from memspine.services.vector.base import VectorHit
from memspine.store.records import MemoryRecord

_log = get_logger(__name__)


async def _graph_rerank(
    eng: Any, ns: str, query: str, candidates: list[tuple[MemoryRecord, float]]
) -> list[tuple[MemoryRecord, float]]:
    """#22 (``read.graph_rerank``): lift graph-near and often-restated candidates.

    Proximity comes from the graph leg's seeds (the entities the query names,
    else those of the best ``GRAPH_LEG_FALLBACK_HITS`` candidates) through
    :meth:`AssociativeMemory.graph_proximity` (``distance`` or ``ppr``). The
    episode-mentions boost is ``log(1 + n) / log(1 + n_max)`` over the
    candidates' admitted ``edge_source:`` provenance counts ``n`` (GR-9). Each boost
    ``b`` in [0, 1] lifts relevance ``r`` to ``r + w * b * (1 - r)``, so a
    candidate with no boost keeps its score; the stable re-sort keeps ties in
    their fused order. Failures leave the candidates as they were (an
    enhancer, never a gate)."""
    read_cfg = eng._config().read
    weight = read_cfg.graph_rerank_weight
    if weight <= 0.0:
        return candidates
    proximity: dict[str, float] = {}
    if eng._associative is not None and not _unqualified_graph_blocked():
        try:
            fallback = [r.record_id for r, _ in candidates[: constants.GRAPH_LEG_FALLBACK_HITS]]
            seeds = await eng._graph_seeds(ns, query, fallback)
            if seeds:
                proximity = await eng._associative.graph_proximity(
                    ns,
                    seeds,
                    depth=min(read_cfg.graph_depth, constants.GRAPH_LEG_MAX_DEPTH),
                    admit=eng._graph_admit(ns),
                    mode=read_cfg.graph_rerank,
                    max_degree=constants.GRAPH_LEG_MAX_DEGREE,
                )
        except Exception as exc:  # an enhancer, never a gate
            _log.warning("read.graph_rerank_failed", namespace=ns, error=str(exc))
            proximity = {}
    mentions = {
        record.record_id: await eng._admitted_edge_sources(ns, record) for record, _ in candidates
    }
    top = max(mentions.values(), default=0)

    def lift(relevance: float, boost: float) -> float:
        return relevance + weight * boost * (1.0 - relevance) if boost > 0 else relevance

    boosted = []
    for record, relevance in candidates:
        relevance = lift(relevance, proximity.get(record.record_id, 0.0))
        if top > 0:
            relevance = lift(relevance, math.log1p(mentions[record.record_id]) / math.log1p(top))
        boosted.append((record, relevance))
    return sorted(boosted, key=lambda pair: pair[1], reverse=True)


async def _causal_walk(
    eng: Any,
    ns: str,
    candidates: list[tuple[MemoryRecord, float]],
    group_id: str | None,
    tags: list[str] | None,
    memory_type: str | None,
) -> list[tuple[MemoryRecord, float]]:
    """W12/G27 (``read.causal_walk``, ADR-061): a ranked directed walk.

    From the best ``CAUSAL_WALK_SEEDS`` candidates, follow ``because`` (effect
    -> cause) and ``reply_to`` (reply -> answered) LINKs up to
    ``read.causal_walk_hops`` hops (:meth:`AssociativeMemory.rel_walk`, GP-10
    admission). A record reached ``h`` hops from a seed of relevance ``r``
    scores ``r x CAUSAL_WALK_DECAY ** h`` (its best path); it joins the
    candidates, or lifts one already there that scored less, after the same
    search gates as every leg. The stable re-sort keeps ties in fused order.
    Failures leave the candidates as they were (an enhancer, never a gate)."""
    assert eng._associative is not None
    if _unqualified_graph_blocked():
        return candidates
    seeds = candidates[: constants.CAUSAL_WALK_SEEDS]
    seed_score = {record.record_id: relevance for record, relevance in seeds}
    try:
        reached = await eng._associative.rel_walk(
            ns,
            list(seed_score),
            (BECAUSE_REL, constants.REPLY_TO_REL),
            depth=eng._config().read.causal_walk_hops,
            admit=eng._graph_admit(ns),
        )
    except Exception as exc:  # an enhancer, never a gate
        _log.warning("read.causal_walk_failed", namespace=ns, error=str(exc))
        return candidates
    current = {record.record_id: relevance for record, relevance in candidates}
    best: dict[str, float] = {}
    for record, hops, origin in reached:
        score = seed_score[origin] * constants.CAUSAL_WALK_DECAY**hops
        if score > max(best.get(record.record_id, 0.0), current.get(record.record_id, -1.0)):
            best[record.record_id] = score
    if not best:
        return candidates
    gated = await eng._gate_hits(ns, list(best.items()), group_id, tags, memory_type)
    merged = {record.record_id: (record, relevance) for record, relevance in candidates}
    for record, relevance in gated:
        merged[record.record_id] = (record, relevance)
    return sorted(merged.values(), key=lambda pair: pair[1], reverse=True)


async def _community_gate(
    eng: Any,
    ns: str,
    query: str,
    vector_hits: Sequence[VectorHit],
    lexical_hits: Sequence[LexicalHit],
    extra_legs: list[list[LegHit]],
    use_hybrid: bool,
) -> list[str]:
    """GP-9 (``read.graph_communities``): the community summaries this query may read.

    The live ``reorganize`` parents of the communities a seed entity of the graph
    leg belongs to: a community counts when one of the records the entity
    mentions is a member (communities are built over association edges, so
    membership goes through the mentioned records). Seeds as for the graph leg.
    Parents pass the graph admission gate. Failures admit none (the gate
    stays shut)."""
    if eng._associative is None or _unqualified_graph_blocked():
        return []
    try:
        if use_hybrid or extra_legs:
            prelim = [
                rid
                for rid, _ in rrf_fuse(
                    list(vector_hits),
                    list(lexical_hits),
                    extra=extra_legs,
                    limit=constants.GRAPH_LEG_FALLBACK_HITS,
                )
            ]
        else:
            prelim = [hit.record_id for hit in vector_hits]
        seeds = await eng._graph_seeds(ns, query, prelim[: constants.GRAPH_LEG_FALLBACK_HITS])
        if not seeds:
            return []
        storage = eng._require_started()
        admit = eng._graph_admit(ns)
        allowed: list[str] = []
        for parent_id in await eng._associative.entity_communities(ns, seeds):
            parent = await storage.get_record(parent_id)
            if (
                parent is not None
                and parent.source.channel == "community_summary"
                and admit(parent)
            ):
                allowed.append(parent_id)
        return allowed
    except Exception as exc:
        _log.warning("read.graph_communities_failed", namespace=ns, error=str(exc))
        return []
