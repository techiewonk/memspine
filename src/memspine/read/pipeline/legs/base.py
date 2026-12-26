"""Base legs: vector, word, metadata, encoder and entity search, and their weights."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from memspine.config import constants
from memspine.core.read_filters import active_as_of, person_time_leg, time_expr_span
from memspine.core.ties import settle_ties
from memspine.memories.associative.entities import canonical_entity
from memspine.models.encoders.query import CueQueryEncoder, NoopQueryEncoder, QueryEncoder
from memspine.models.encoders.query.shape import content_words, core_terms, question_shape
from memspine.models.encoders.query.temporal_query import (
    LegHit,
    NamedLeg,
    assistant_leg,
    metadata_leg,
    sentence_leg,
    sentences,
    speaker_leg,
    speaker_of,
    view_tag_leg,
)
from memspine.observability import tap
from memspine.observability.logging import get_logger
from memspine.prompts.models import ReadPlan
from memspine.read.entity_leg import DampingConfig, EntityIndex, EntityMention, entity_leg_explained
from memspine.read.pipeline import request as read_request
from memspine.read.pipeline.fusion import _unit
from memspine.read.pipeline.legs.graph import _graph_hop_leg, _unqualified_graph_blocked
from memspine.read.pipeline.state import CUE_TAG
from memspine.services.embedding.base import embed_queries
from memspine.services.lexical.base import LexicalHit
from memspine.services.vector.base import VectorHit
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import MemoryRecord, RecordStatus, chrono_key

_log = get_logger(__name__)


async def _probe_legs(
    eng: Any, ns: str, text: str, vector: list[float], fetch_k: int, lexical: bool
) -> list[list[LegHit]]:
    """#35: one probe's legs: its vector leg, plus its BM25 leg under hybrid."""
    legs = [[LegHit(h.record_id, h.score) for h in await eng._vector_leg(ns, vector, fetch_k)]]
    if lexical and eng._lexical is not None:
        try:
            hits = await eng._lexical_leg(ns, text, fetch_k)
            legs.append([LegHit(h.record_id, 1.0) for h in hits])
        except Exception as exc:  # an enhancer, never a gate
            _log.warning("read.probe_leg_failed", namespace=ns, error=str(exc))
    return [leg for leg in legs if leg]


def _encoder(eng: Any) -> QueryEncoder:
    """#61: the configured query encoder (``read.query_encoder``), built once."""
    if eng._query_encoder is None:
        if eng._config().read.query_encoder == "cues":
            storage = eng._require_started()

            async def load(ns: str) -> list[MemoryRecord]:
                return [
                    r
                    for r in await storage.list_records(ns, "semantic")
                    if CUE_TAG in r.tags and eng._consent_ok(r)
                ]

            eng._query_encoder = CueQueryEncoder(load)
        else:
            eng._query_encoder = NoopQueryEncoder()
    return eng._query_encoder  # type: ignore[no-any-return]  # CI-GREEN: pre-existing typing debt


async def _encoder_legs(eng: Any, ns: str, query: str) -> list[list[LegHit]]:
    """#61: the query encoder's proposals as one fused leg (none: no leg).

    Each match is re-checked here: the cue must be live, unquarantined, in this
    namespace and at or above ``read.cue_min_trust``; its target then passes the
    same read gates as any other hit. An encoder failure degrades to no leg."""
    try:
        encoded = await eng._encoder().encode(ns, query)
    except Exception as exc:  # an enhancer, never a gate
        _log.warning("read.query_encoder_failed", namespace=ns, error=str(exc))
        return []
    storage = eng._require_started()
    floor = eng._config().read.cue_min_trust
    leg: list[LegHit] = []
    for match in encoded.matches:
        cue = await storage.get_record(match.cue_id)
        if (
            cue is None
            or cue.namespace != ns
            or cue.status is not RecordStatus.ACTIVATED
            or cue.quarantined
            or not eng._consent_ok(cue)
            or cue.trust < floor
            or CUE_TAG not in cue.tags
            or match.target_id not in cue.source.parents
        ):
            continue
        leg.append(LegHit(match.target_id, match.score))
    return [leg] if leg else []


async def _metadata_legs(
    eng: Any, ns: str, query: str, fetch_k: int, *, temporal: Sequence[LegHit] = ()
) -> list[list[LegHit]]:
    """C3': the non-empty temporal / metadata legs for this query (opt-in).

    ``temporal`` (FU-TEMPORAL): under ``read.legs`` the registry's temporal leg ran already;
    its hits take the place the old temporal leg held in this list, so fusion sees the legs in
    the same order with the flag on and off."""
    read = eng._config().read
    legs: list[list[LegHit]] = []
    if read.core_terms_leg and eng._lexical is not None:
        # H13: BM25 over the question without interrogative/function words.
        terms = core_terms(query)
        if terms and terms.lower() != query.lower():
            try:
                hits = await eng._lexical_leg(ns, terms, fetch_k)
                legs.append([LegHit(h.record_id, 1.0) for h in hits])
            except Exception as exc:  # an enhancer, never a gate
                _log.warning("read.core_terms_leg_failed", namespace=ns, error=str(exc))
    if not (
        read.temporal_leg
        or read.metadata_leg
        or read.subject_leg
        or read.role_aware
        or read.sentence_leg
        or read.recency_leg
        or read.entity_leg
        or read.speaker_probe
        or read.view_tag_leg
    ):
        return [leg for leg in legs if leg]
    try:
        live = [
            r
            for r in await eng._records(ns)
            if r.status is RecordStatus.ACTIVATED
            and not r.quarantined
            and r.memory_type != "shared"
        ]
        if read.temporal_leg and temporal:
            legs.append(NamedLeg("temporal", [LegHit(h.record_id, h.score) for h in temporal]))
        if read.metadata_leg:
            legs.append(metadata_leg(query, live, fetch_k))
        if read.subject_leg:
            # W8 (plan v3.2): the named speaker's own turns, best word overlap first.
            legs.append(speaker_leg(query, live, fetch_k))
        if read.role_aware:
            # W11 (plan v3.2): "what did you recommend" reads the assistant's turns.
            legs.append(assistant_leg(query, live, fetch_k))
        if read.sentence_leg:
            # N05 (plan v3.2): the best single sentence of each record, lexically.
            legs.append(sentence_leg(query, live, fetch_k))
        if read.recency_leg:
            # N16 (plan v3.2, LaMP RSPG): a recency-only leg, newest first.
            newest = sorted(live, key=chrono_key, reverse=True)[:fetch_k]
            legs.append([LegHit(r.record_id, 1.0) for r in newest])
        if read.view_tag_leg:
            # G-16 (SimpleMem symbolic leg): location / topic / person view tags.
            legs.append(NamedLeg("view_tags", view_tag_leg(query, live, fetch_k)))
        if read.entity_leg and "entity" not in read_request.legs_off():
            legs += await _entity_leg(eng, ns, query, live, fetch_k)
        if read.speaker_probe:
            speakers = {s for r in live if (s := speaker_of(r.content)) is not None}
            if read.speaker_probe:
                # N40 (MemMachine): the question in stored-turn form, "Name: ...".
                named = sorted(
                    (
                        s
                        for s in speakers
                        if re.search(rf"(?<!\w){re.escape(s)}(?!\w)", query, re.I)
                    ),
                    key=lambda s: query.lower().find(s),  # the first one named
                )
                if named and eng._embedder is not None:
                    text = f"{named[0].title()}: {core_terms(query) or query}"
                    vector = (await embed_queries(eng._embedder, [text]))[0]
                    legs += await eng._probe_legs(ns, text, vector, fetch_k, lexical=False)
    except Exception as exc:  # an enhancer, never a gate: degrade to the base legs
        _log.warning("read.metadata_legs_failed", namespace=ns, error=str(exc))
        return []
    return [leg for leg in legs if leg]


async def registry_base_legs(
    eng: Any,
    ns: str,
    query: str,
    query_vector: Any,
    fetch_k: int,
    use_hybrid: bool,
    probe_texts: Sequence[str],
    probe_vectors: Sequence[Any],
) -> tuple[Any, Any, Any]:
    """R3-04 (``read.legs``; R-05, R-06, R-07): base candidates through the leg registry.

    Same return shape as the inline path in ``router._search``: ``(vector_hits, lexical_hits,
    extra_legs)``. ``vector`` (dense), ``lexical`` (language-aware BM25) and ``temporal`` (event
    intervals in the question's window, anchored to the as-of or the read clock) run through
    ``memspine.read.legs``; the lexical leg runs when ``hybrid`` is on and fills the lexical slot,
    the temporal leg joins the extra legs as the named leg ``temporal``. The metadata, encoder and
    probe legs are the current ones.
    """
    from memspine.read import legs as lib

    read = eng._config().read
    live = [
        r
        for r in await eng._records(ns)
        if r.status is RecordStatus.ACTIVATED and not r.quarantined and r.memory_type != "shared"
    ]
    off = read_request.legs_off()  # R3-03: one rule for every registered leg (FU-TEMPORAL)
    as_of = active_as_of()
    # FU-TEMPORAL: the old read.temporal_* keys decide what the temporal leg may resolve
    anchored = read.temporal_relative or as_of is not None
    infer_year = read.temporal_infer_year and bool(live)

    async def search_vector(k: int) -> list[VectorHit]:
        return await eng._vector_leg(ns, query_vector, k)  # type: ignore[no-any-return]  # CI-GREEN: pre-existing typing debt

    ctx = lib.LegContext(
        query=query,
        namespace=ns,
        fetch_k=fetch_k,
        records=live,
        language=read.lexical_language,
        namespace_languages=read.lexical_namespace_languages,
        lexical_scorer=read.lexical_scorer,
        reference_time=(as_of or eng._clock()) if anchored else None,
        year_ref=(
            as_of
            or max(
                (r.valid_from if r.valid_from.tzinfo else r.valid_from.replace(tzinfo=UTC))
                for r in live
            )
        )
        if infer_year
        else None,
        week=read.relative_week,
        precision_aware=read.temporal_precision_aware,
        temporal_rank=read.temporal_rank,
        temporal_soft=read.temporal_soft,
        temporal_mentions=read.temporal_leg_mentions,
        # the precision flag reads the stored event-time field, so it implies the happened date
        temporal_event_dates=read.temporal_leg_event_dates or read.temporal_precision_aware,
        lexical_dates=bool(eng._config().storage.lexical.settings.get("date_tokens", False)),
        vector_search=search_vector if eng._embedder is not None else None,
    )
    if use_hybrid and read.lexical_strip_names:
        ctx.lexical_query = await eng._strip_speaker_names(ns, query)  # read.lexical_strip_names
    temporal_on = read.temporal_leg and "temporal" not in off
    lexical_on = use_hybrid and "lexical" not in off
    names = ["vector", *(["lexical"] if lexical_on else []), *(["temporal"] if temporal_on else [])]
    registry = lib.REGISTRY
    graph_on = read.graph_leg and "graph" not in off
    episode_on = read.episode_leg and "episode" not in off
    if episode_on or graph_on or read.profile_card_header:
        ctx.layer_registry = await read_request.layer_inventory(
            eng,
            ns,
            read,
            selected=[*(["L2"] if episode_on else []), *(["L3"] if graph_on else [])],
        )
    if episode_on:
        # R3-05c: the episode leg (L2) joins
        registry = lib.with_episode_leg(lib.REGISTRY)
        names.append("episode")
    out = await lib.run_legs(registry, names, ctx)
    tap.event(
        "read.legs", names=names, hits={name: len(result.hits) for name, result in out.items()}
    )
    vector_hits = list(out["vector"].hits)
    lexical_hits = (
        [LexicalHit(h.record_id, h.score) for h in out["lexical"].hits] if lexical_on else []
    )
    temporal = [LegHit(h.record_id, h.score) for h in out["temporal"].hits] if temporal_on else []
    extra_legs: list[Any] = list(await eng._metadata_legs(ns, query, fetch_k, temporal=temporal))
    if episode_on and out["episode"].hits:
        from memspine.read.pipeline.lift import lift_episode_hits

        turns = await lift_episode_hits(
            eng,
            ns,
            out["episode"].hits,
            {r.record_id: r for r in live if r.layer == "L2"},
            max_turns=read.episode_lift_max_turns,
            carry=read.episode_lift_carry,
        )
        if turns:
            extra_legs.append(NamedLeg("episode", turns))
    if graph_on:
        extra_legs += await _graph_hop_leg(eng, ns, query, live, vector_hits, fetch_k, ctx)
    if ctx.layer_registry is not None:
        tap.event("read.layers", namespace=ns, layers=ctx.layer_registry.report())
    if read.query_encoder != "none":
        extra_legs += await eng._encoder_legs(ns, query)
    for text, vector in zip(probe_texts, probe_vectors, strict=True):
        extra_legs += await eng._probe_legs(ns, text, vector, fetch_k, use_hybrid)
    return vector_hits, lexical_hits, extra_legs


async def _entity_leg(
    eng: Any, ns: str, query: str, live: Sequence[MemoryRecord], fetch_k: int
) -> list[list[LegHit]]:
    """R3-05a (``read.entity_leg``, LIB-34, R-08): the entity leg over resolved ids.

    The entities the question names are today's graph seeds (``_graph_seeds``: n-gram match
    on the entity index, the focal entity, the optional NER hook); the records that mention
    them come from the associative store's live ``mentions`` edges. Scored by the library:
    the Mem0 boost, max over the matched entities, capped, with hub damping by degree. The
    role of an entity in a record is subject (the record's ``entity``), object (its ``dst:``
    tag) or mention. One named leg ``entity`` (family ``structured``)."""
    if eng._associative is None or _unqualified_graph_blocked():
        return []
    seeds = await eng._graph_seeds(ns, query)
    if not seeds:
        if tap.enabled():
            tap.event("read.leg.entity", matched=[], damping={}, hits=0, seeds=0)
        return []
    by_id = {r.record_id: r for r in live}
    mentions = await eng._associative.mentions_of(ns, seeds)  # RM-110: the seeds' edges only
    names = await eng._associative.entity_names(ns, seeds)  # RM-130: names from the index
    index: dict[str, list[EntityMention]] = {}
    for node in seeds:
        name = names.get(node, node)
        for rid in mentions.get(node, ()):
            rec = by_id.get(rid)
            if rec is None:  # not live: quarantined, archived, another type
                continue
            if rec.entity and canonical_entity(rec.entity) == name:
                role = "subject"
            elif any(t.startswith("dst:") and canonical_entity(t[4:]) == name for t in rec.tags):
                role = "object"
            else:
                role = "mention"
            index.setdefault(node, []).append(EntityMention(rid, role, rec.valid_from))  # type: ignore[arg-type]  # CI-GREEN: pre-existing typing debt
    result = entity_leg_explained(
        seeds,
        EntityIndex(index, n_records=len(by_id)),
        k=fetch_k,
        damping=DampingConfig(),
    )
    if tap.enabled():
        damping = {
            ev.entity_id: round(ev.damping, 4) for evs in result.provenance.values() for ev in evs
        }
        tap.event(
            "read.leg.entity",
            seeds=len(seeds),
            matched=list(result.matched_entities),
            unknown=list(result.unknown_entities),
            damping=damping,
            hits=len(result.leg.hits),
        )
    hits = [LegHit(h.record_id, h.score) for h in result.leg.hits]  # type: ignore[arg-type]  # CI-GREEN: pre-existing typing debt
    return [NamedLeg("entity", hits)] if hits else []


async def _person_time_leg(eng: Any, ns: str, plan: ReadPlan) -> list[LegHit]:
    """#36: the ``plan`` structured leg: live records whose ``valid_from`` lies in
    the span the plan's ``time_expr`` names and/or that are about its ``persons``.

    The span comes from the H1 rules (an absolute date first, else a relative phrase
    resolved with ``read.relative_week``) anchored on the namespace's newest record
    (the conversation's "now"; the clock when the namespace is empty). At most
    ``read.person_time_leg_k`` hits; the search gates still judge each one."""
    read_cfg = eng._config().read
    if not plan.persons and not (plan.time_expr or "").strip():
        return []
    try:
        live = [
            r
            for r in await eng._records(ns)
            if r.status is RecordStatus.ACTIVATED
            and not r.quarantined
            and r.memory_type != "shared"
            and CUE_TAG not in r.tags
        ]
    except Exception as exc:  # an enhancer, never a gate
        _log.warning("read.person_time_leg_failed", namespace=ns, error=str(exc))
        return []
    anchor = max((r.valid_from for r in live), default=datetime.now(UTC))
    span = time_expr_span(plan.time_expr, anchor, week=read_cfg.relative_week)
    return person_time_leg(live, plan.persons, span, read_cfg.person_time_leg_k)


async def _maxsim_leg(
    eng: Any,
    ns: str,
    query_vector: list[float],
    vector_hits: Sequence[Any],
    lexical_hits: Sequence[Any],
) -> list[list[LegHit]]:
    """N60 (EverMemOS MaxSim, Dakera sentence sub-memories): the first-pass
    candidates with two or more sentences, ranked by their best sentence's cosine
    with the query, so one matching sentence in a long turn is not diluted. Only
    candidates are embedded (no index); sentence vectors are cached per record."""
    if eng._embedder is None:
        return []
    try:
        storage = eng._require_started()
        ids = list(dict.fromkeys(h.record_id for h in [*vector_hits, *lexical_hits]))
        scored: list[tuple[float, str]] = []
        q = _unit(query_vector)
        for rid in ids:
            record = await storage.get_record(rid)
            if record is None or record.namespace != ns or record.quarantined:
                continue
            key = (rid, record.content)
            vectors = eng._sentence_vectors.get(key)
            if vectors is None:
                parts = sentences(record.content)
                vectors = (
                    [_unit(v) for v in await eng._embedder.embed(parts)] if len(parts) > 1 else []
                )
                if len(eng._sentence_vectors) >= constants.MAXSIM_CACHE_MAX:
                    eng._sentence_vectors.clear()
                eng._sentence_vectors[key] = vectors
            if vectors:
                scored.append(
                    (max(sum(a * b for a, b in zip(q, v, strict=False)) for v in vectors), rid)
                )
        scored.sort(key=lambda pair: -pair[0])
        leg = NamedLeg("maxsim", [LegHit(rid, score) for score, rid in scored])
        return [leg] if leg else []
    except Exception as exc:  # an enhancer, never a gate
        _log.warning("read.maxsim_leg_failed", namespace=ns, error=str(exc))
        return []


def _leg_weights_for(eng: Any, query: str) -> dict[str, float]:
    """N16 leg weights, then N62's for this question's shape, then N33's lexical
    weight for a very short question. Empty = unweighted RRF (unchanged)."""
    read = eng._config().read
    weights = dict(read.leg_weights)
    if read.leg_weights_by_shape:
        weights.update(read.leg_weights_by_shape.get(question_shape(query), {}))
    if (
        read.short_query_lexical_weight is not None
        and len(content_words(query)) <= constants.SHORT_QUERY_WORDS
    ):
        weights["lexical"] = read.short_query_lexical_weight
    return weights


async def _vector_leg(
    eng: Any, ns: str, query_vector: list[float], fetch_k: int
) -> list[VectorHit]:
    """The vector leg of :meth:`search` (E4 two-stage rescore when active)."""
    assert eng._embedder is not None and eng._vector is not None
    # E4 (ADR-020): the two-stage quantized rescore replaces the plain cosine
    # query ONLY when active (a quantized/Matryoshka manifest or the
    # vector.quantization override). Off, this is exactly query() — the
    # vector-only pipeline stays byte-identical. Rescore happens here, at the
    # vector leg, BEFORE fusion/gate/rerank compose over the candidates.
    vector_store = eng._vector
    embedder_id = eng._embedder.embedder_id
    if eng._rescore_active:
        try:
            # #87: ANN (quantized) search is approximate by design; its ties
            # are settled like the exact path's, its recall is not (ADR-051).
            return await settle_ties(
                lambda n: vector_store.search_rescore(
                    ns, query_vector, embedder_id=embedder_id, top_k=n
                ),
                fetch_k,
                eng._tie_keys,
            )
        except Exception as exc:
            # Defense in depth (mirrors the lexical leg below): any residual
            # rescore error — e.g. a corrupt code row surviving the scheme/dim
            # guards — degrades to the exact query() path, never crashes search().
            _log.warning("vector.rescore_failed", namespace=ns, error=str(exc))
    return await settle_ties(
        lambda n: vector_store.query(ns, query_vector, embedder_id=embedder_id, top_k=n),
        fetch_k,
        eng._tie_keys,
    )


async def _lexical_leg(eng: Any, ns: str, text: str, fetch_k: int) -> list[LexicalHit]:
    """One BM25 leg, its equal-score runs in content order (#87). Raises what the
    lexical store raises; each caller decides how a failed leg degrades."""
    lexical = eng._lexical
    assert lexical is not None
    return await settle_ties(lambda n: lexical.search(ns, text, top_k=n), fetch_k, eng._tie_keys)


async def _cluster_legs(
    eng: Any, ns: str, scored: list[tuple[MemoryRecord, float]], fetch_k: int
) -> list[list[LegHit]]:
    """N06: one ranked leg per top hit (``CLUSTER_EXPAND_SEEDS`` of them): its
    nearest stored neighbours by embedding. Best-effort, never a gate."""
    if eng._embedder is None or eng._vector is None:
        return []
    seeds = [r for r, _ in scored[: constants.CLUSTER_EXPAND_SEEDS]]
    try:
        vectors = await eng._embedder.embed([r.content for r in seeds])
        legs: list[list[LegHit]] = []
        for vector in vectors:
            hits = await eng._vector_leg(ns, list(vector), fetch_k)
            legs.append([LegHit(h.record_id, 1.0) for h in hits])
        return legs
    except Exception as exc:  # an enhancer, never a gate
        _log.warning("read.cluster_expand_failed", namespace=ns, error=str(exc))
        return []


def _evict_from_encoder(eng: Any, event: MemoryEvent) -> None:
    """#61: a forgotten, quarantined or archived record leaves the query
    encoder's in-process index (its text must not outlive the erasure)."""
    assert eng._query_encoder is not None
    if event.kind is EventKind.MARKER and event.payload.get("marker") == "erasure_manifest":
        manifest = event.payload.get("manifest", {})
        ids = manifest.get("ids", {}) if isinstance(manifest, dict) else {}
        erased = ids.get("record_ids", []) if isinstance(ids, dict) else []
        hidden = event.payload.get("hidden", [])
        for record_id in [*erased, *hidden]:
            if isinstance(record_id, str):
                eng._query_encoder.evict(event.namespace, record_id)
        return
    record_id = event.payload.get("record_id")
    if not isinstance(record_id, str):
        return
    if event.kind is EventKind.FORGET:
        eng._query_encoder.evict(event.namespace, record_id)
    elif event.kind is EventKind.DECAY_TRANSITION:
        changes = event.payload.get("set")
        if isinstance(changes, dict) and (
            changes.get("quarantined") is True
            or changes.get("status", RecordStatus.ACTIVATED.value) != RecordStatus.ACTIVATED.value
        ):
            eng._query_encoder.evict(event.namespace, record_id)
