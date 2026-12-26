"""Graph legs: which edges a caller may see, and the walks over them."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from memspine.config import constants
from memspine.core.read_filters import active_record_scope
from memspine.memories.associative.entities import MENTIONS_REL, canonical_entity, is_entity_node
from memspine.memories.associative.entity_index import record_entity_ids
from memspine.memories.associative.store import match_key
from memspine.models.encoders.query.temporal_query import LegHit, NamedLeg
from memspine.observability import tap
from memspine.observability.logging import get_logger
from memspine.read.pipeline.state import (
    _FOCAL_ENTITY,
    _GRAPH_VIEW_HITS,
    _TAINT_ARCHIVED_TAG,
    CUE_TAG,
    _passive_hidden,
)
from memspine.scope import Scope
from memspine.services.graph.base import GraphEdge
from memspine.services.graph.qualifiers import (
    CallerVisibility,
    EdgeQualifiers,
    QualifierFilter,
    active_graph_filter,
    edge_qualifiers,
)
from memspine.services.storage.records_port import RecordsStore
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.trust.restatement import valid_proof
from memspine.trust.visibility import visible_to

_log = get_logger(__name__)


def _unqualified_graph_blocked() -> bool:
    """RM-93: while a graph qualifier filter is active, graph paths over links that carry no
    claim qualifiers (association, mention, causal and community walks) contribute nothing,
    so no graph evidence bypasses the filter. Only the compiled-edge leg is filtered."""
    return active_graph_filter() is not None


async def _caller_visibility(eng: Any, ns: str) -> CallerVisibility:
    """RM-88: the reading namespace plus the scopes it holds an active grant on.

    Grants are resolved fresh for every filtered read, so a revoked grant hides its
    edges at once. A grant counts when it covers semantic records (compiled edges
    are projected from semantic facts)."""
    granted: set[str] = set()
    shared = getattr(eng, "_shared", None)
    if shared is not None:
        for grantor, types in (await shared.grants_to(ns)).items():
            if types is None or "semantic" in types:
                granted.add(grantor)
    return CallerVisibility(
        namespace=ns,
        own_scopes=frozenset({Scope.from_namespace(ns).namespace}),
        granted_scopes=frozenset(granted),
    )


async def _caller_visible_edges(
    eng: Any,
    ns: str,
    edges: Sequence[tuple[GraphEdge, EdgeQualifiers | None]],
    by_id: Mapping[str, MemoryRecord],
) -> list[GraphEdge]:
    """RM-88: the edges the caller may see. Both layers must pass: the edge's scope is
    the caller's own or one it holds an active grant on, AND its source record (the
    ``record_id`` property) exists and passes the read's record viewer check (I53
    ``visible_to`` with the read's ``viewer``). A missing source record fails.

    ``edges`` pairs each edge with its already parsed qualifiers (RM-104: parsed once).
    Source records the read has not loaded are fetched in one batch (RM-115,
    ``get_records``) instead of one ``get_record`` per edge."""
    caller = await _caller_visibility(eng, ns)
    record_scope = active_record_scope()
    viewer = record_scope.viewer if record_scope is not None else None
    in_scope = [
        (edge, str(edge.properties.get("record_id") or ""), quals)
        for edge, quals in edges
        if caller.admits_scope(quals)
    ]
    records: dict[str, MemoryRecord] = dict(by_id)
    evidence_by_edge = {
        id(edge): tuple(e for e in raw if isinstance(e, str))
        for edge, _, _ in in_scope
        if isinstance(raw := edge.properties.get("evidence_ids"), list | tuple)
    }
    all_ids = [rid for _, rid, _ in in_scope if rid]
    all_ids.extend(e for ids in evidence_by_edge.values() for e in ids)
    missing = list(dict.fromkeys(rid for rid in all_ids if rid not in records))
    if missing:
        records.update(await _fetch_records(eng._storage, missing))
    seen: dict[str, bool] = {}
    out: list[GraphEdge] = []

    async def record_visible(rid: str) -> bool:
        if rid not in seen:
            record = records.get(rid) if rid else None
            seen[rid] = (
                record is not None
                and record.status is RecordStatus.ACTIVATED
                and not record.quarantined
                and eng._consent_ok(record)
                and await eng._live_view(record) is not None
                and (viewer is None or visible_to(record, viewer))
            )
        return seen[rid]

    for edge, rid, quals in in_scope:
        if not await record_visible(rid):
            continue
        if edge.properties.get("edge_kind") == "projection" and records[rid].namespace != (
            quals.scope if quals is not None else None
        ):
            continue
        if edge.properties.get("evidence_erased") and not valid_proof(records[rid]):
            continue
        for eid in evidence_by_edge.get(id(edge), ()):
            if not await record_visible(eid):
                break
        else:
            out.append(edge)
    return out


async def _fetch_records(storage: Any, record_ids: Sequence[str]) -> Mapping[str, MemoryRecord]:
    """RM-115: the existing records among ``record_ids`` in one ``get_records`` call; a
    storage without the batch method (a partial test fake) is read one id at a time."""
    batch = getattr(storage, "get_records", None)
    if callable(batch):
        result: Mapping[str, MemoryRecord] = await batch(record_ids)
        return result
    found: dict[str, MemoryRecord] = {}
    for rid in record_ids:
        record = await storage.get_record(rid)
        if record is not None:
            found[rid] = record
    return found


def _compiled_edges(edges: Sequence[GraphEdge]) -> list[GraphEdge]:
    """R3-05b: the edges the graph leg may use (compiled, live, with a source record)."""
    return [
        e
        for e in edges
        if e.properties.get("compiled") == "edge_compiler"
        and e.weight > 0
        and e.properties.get("record_id")
    ]


@dataclass(frozen=True)
class _LegEdges:
    """The graph leg's edges after selection, filter and caller visibility."""

    edges: list[GraphEdge]
    compiled: int  # compiled live edges fetched (the namespace, or the seeds' edges)
    hidden: int  # admitted by the filter, hidden from the caller (RM-88)
    scope: str  # "namespace" (edge_list) or "seeds" (frontier_edges, RM-104)


def _frontier_capable(graph: Any) -> bool:
    """RM-104: the store can fetch the edges touching given nodes (``frontier_edges``, a
    ``GraphStore`` port method since the 2026-10-23 one-port decision; a partial fake
    without it keeps the namespace scan)."""
    return callable(getattr(graph, "frontier_edges", None))


async def _graph_leg_edges(
    eng: Any,
    ns: str,
    seeds: Sequence[str],
    by_id: Mapping[str, MemoryRecord],
    qualifier_filter: QualifierFilter | None,
    *,
    use_frontier: bool | None = None,
) -> _LegEdges:
    """R3-05b/RM-93/RM-104: the compiled edges the graph one-hop leg walks.

    Without a qualifier filter: every compiled edge of the namespace (``edge_list``), as
    before; the leg's MF-07 readiness reason (``no_edges`` = no compiled edge of the
    namespace has a live record) and the L3 artefact count are namespace-wide, which a
    seed-scoped fetch cannot reproduce, so the unfiltered read keeps that path.

    With a filter, on a store that supports it (``use_frontier`` None = auto): only the
    live edges touching the seeds (``frontier_edges``). ``one_hop`` reads only edges with
    an endpoint in the seed set, so the leg's hits are identical to the namespace scan;
    the diagnostics (``read.graph_filter`` counts, the ``read.graph_hop`` tentative
    count, the L3 artefact count and the empty reason) then describe the seeds' edges
    (``scope="seeds"``). Qualifiers are parsed once per edge for both the filter and the
    caller-scope check."""
    graph = eng._graph
    frontier = (
        qualifier_filter is not None and _frontier_capable(graph)
        if use_frontier is None
        else use_frontier
    )
    raw = (
        await graph.frontier_edges(list(dict.fromkeys(seeds)), namespace=ns)
        if frontier
        else await graph.edge_list(ns)
    )
    compiled = _compiled_edges(raw)
    scope = "seeds" if frontier else "namespace"
    passing: list[tuple[GraphEdge, EdgeQualifiers | None]] = []
    for edge in compiled:
        quals = edge_qualifiers(edge.properties)  # RM-104: one parse per edge
        if qualifier_filter is None or qualifier_filter.matches(quals):
            passing.append((edge, quals))
    visible = await _caller_visible_edges(eng, ns, passing, by_id)  # RM-88: both layers
    return _LegEdges(visible, len(compiled), len(passing) - len(visible), scope)


async def _graph_hop_leg(
    eng: Any,
    ns: str,
    query: str,
    live: Sequence[MemoryRecord],
    vector_hits: Sequence[Any],
    fetch_k: int,
    ctx: Any,
) -> list[Any]:
    """R3-05b (``read.graph_leg``, R-09): the graph one-hop leg and its lift to evidence turns.

    Seeds: the entity nodes the query names (``_graph_seeds``) plus the entities of the best
    ``read.graph_leg_seed_hits`` base hits. Edges: the compiled layer of the embedded graph
    (``graph.edge_compiler``; tentative edges are passed on flagged, the leg drops and counts
    them). The leg returns fact records; they are lifted to their evidence turns through lineage and
    re-gated (``lift_episode_hits``: consent, erasure, scope). One named leg ``graph`` (family
    ``structured``)."""
    from memspine.read import legs as lib
    from memspine.read.pipeline.lift import lift_episode_hits

    read = eng._config().read
    by_id = {r.record_id: r for r in live}
    seeds: list[str] = []
    if eng._associative is not None:
        seeds = list(await eng._graph_seeds(ns, query))
    top = [
        rec
        for hit in list(vector_hits)[: read.graph_leg_seed_hits]
        if (rec := by_id.get(hit.record_id)) is not None and rec.entity
    ]
    if top:
        # RM-130: a hit's subject entity is its recorded link (the id carries no name)
        links = await record_entity_ids(eng._storage, ns, [r.record_id for r in top])
        for rec in top:
            node = links.get(rec.record_id, {}).get(canonical_entity(rec.entity or ""))
            if node is not None and node not in seeds:
                seeds.append(node)
    edges: list[Any] = []
    if eng._graph is not None:
        qualifier_filter = active_graph_filter()  # RM-93: typed qualifiers gate each edge
        selected = await _graph_leg_edges(eng, ns, seeds, by_id, qualifier_filter)
        admitted = selected.edges
        if qualifier_filter is not None and tap.enabled():
            tap.event(
                "read.graph_filter",
                namespace=ns,
                edges=selected.compiled,
                admitted=len(admitted),
                caller_hidden=selected.hidden,
                scope=selected.scope,
            )
        edges = [
            lib.HopEdge(
                e.src,
                e.dst,
                str(e.properties.get("record_id") or ""),
                bool(e.properties.get("tentative")),
                bool(e.properties.get("closed")),
            )
            for e in admitted
        ]
    ctx.graph_seeds = seeds
    ctx.graph_edges = edges
    if ctx.layer_registry is not None:  # MF-14: compiled edges are L3's non-record artefacts
        ctx.layer_registry = ctx.layer_registry.with_artifacts("L3", len(edges))
    ctx.graph_min_seeds = read.graph_leg_min_seeds
    out = (await lib.run_legs(lib.with_graph_leg(lib.REGISTRY), ["graph"], ctx))["graph"]
    if not out.hits:
        return []
    captured = _GRAPH_VIEW_HITS.get()
    if captured is not None:
        hit_ids = {hit.record_id for hit in out.hits}
        captured.extend(edge for edge in admitted if edge.properties.get("record_id") in hit_ids)
    lifted = await lift_episode_hits(
        eng,
        ns,
        out.hits,
        {h.record_id: by_id[h.record_id] for h in out.hits if h.record_id in by_id},
        max_turns=read.graph_leg_lift_max_turns,
        carry=read.graph_leg_carry,
        source="graph",
    )
    turns = lifted[: read.graph_leg_k]  # best first
    return [NamedLeg("graph", turns)] if turns else []


def _graph_admit(eng: Any, ns: str, *, history: bool = False) -> Callable[[MemoryRecord], bool]:
    """GP-10: may a graph walk enter (and return) this record?

    Never a record of another namespace, an erased or quarantined one, a cue or
    grant, a taint-rolled-back one, or one below ``read.graph_min_trust``; under
    ``integrity.enabled`` also never one below the admission threshold (stored
    trust; the read gates re-judge the leg's hits on live trust). ``history``
    (the facts block) also admits superseded (ARCHIVED) facts, to show their
    validity range; the read leg admits only live records. A passive-session
    record the read did not ask for, or one the read's purpose may not see
    (#50), is never admitted."""
    floor = eng._config().read.graph_min_trust
    integrity = eng._integrity()
    statuses = (
        (RecordStatus.ACTIVATED, RecordStatus.ARCHIVED) if history else (RecordStatus.ACTIVATED,)
    )

    def admit(record: MemoryRecord) -> bool:
        return (
            record.namespace == ns
            and record.status in statuses
            and not record.quarantined
            and record.memory_type != "shared"
            and CUE_TAG not in record.tags
            and _TAINT_ARCHIVED_TAG not in record.tags
            and record.trust >= floor
            and (not integrity.enabled or integrity.admits(record.trust))
            and not _passive_hidden(record)  # #53, as every other read leg
            and eng._consent_ok(record)  # #50: the read's purpose
        )

    return admit


async def _graph_seeds(
    eng: Any, ns: str, query: str, fallback_ids: Sequence[str] = ()
) -> list[str]:
    """GP-3: the entity nodes a graph walk starts from.

    The entities the query names: its 1..``GRAPH_SEED_MAX_NGRAM``-word n-grams
    matched against the namespace's entity names (canonical words, punctuation
    dropped), plus the names the decision provider's optional ``entities`` hook
    finds (GLiNER2; never required, failures ignored). When nothing is named,
    the entities mentioned by ``fallback_ids`` (the best non-graph hits).

    RM-110: the names come from the maintained entity index (``entity_lookup``), one
    lookup per candidate key, not from a scan of every edge of the namespace."""
    assert eng._associative is not None
    index = await eng._associative.entity_lookup(ns)
    if not await index.nonempty():
        return []
    words = match_key(query).split()
    seeds: list[str] = []
    focal = _FOCAL_ENTITY.get()
    if focal:
        # G-11: the caller's focal entity seeds the walk first (when it is known).
        for node in await index.get(match_key(focal)):
            if node not in seeds:
                seeds.append(node)
    for size in range(min(constants.GRAPH_SEED_MAX_NGRAM, len(words)), 0, -1):
        for start in range(len(words) - size + 1):
            for node in await index.get(" ".join(words[start : start + size])):
                if node not in seeds:
                    seeds.append(node)
    provider = eng._decision_provider()
    hook = getattr(provider, "entities", None) if provider is not None else None
    if callable(hook):
        try:
            for name in await hook(query):
                for node in await index.get(match_key(str(name))):
                    if node not in seeds:
                        seeds.append(node)
        except Exception as exc:  # an enhancer, never a gate
            _log.warning("read.graph_seed_ner_failed", namespace=ns, error=str(exc))
    if not seeds and fallback_ids:
        seeds = await eng._associative.entities_of(ns, fallback_ids)
    expanded: list[str] = index.expand(seeds)  # RM-130: a cited merge seeds its partners too
    return expanded


async def _graph_walk(
    eng: Any, ns: str, query: str, fallback_ids: Sequence[str] = (), *, history: bool = False
) -> list[tuple[MemoryRecord, int]]:
    """GP-3: the records reached from the query's seed entities (nearest first)."""
    if eng._associative is None or _unqualified_graph_blocked():
        return []
    read_cfg = eng._config().read
    seeds = await eng._graph_seeds(ns, query, fallback_ids)
    if not seeds:
        return []
    return await eng._associative.seed_expand(  # type: ignore[no-any-return]  # CI-GREEN: pre-existing typing debt
        ns,
        seeds,
        depth=min(read_cfg.graph_depth, constants.GRAPH_LEG_MAX_DEPTH),
        admit=eng._graph_admit(ns, history=history),
        max_degree=constants.GRAPH_LEG_MAX_DEGREE,
    )


async def _graph_node_legs(
    eng: Any, ns: str, query: str, query_vector: list[float], fetch_k: int
) -> list[list[LegHit]]:
    """GR-6 (Graphiti node search): the entity nodes best matching the question
    (embedded names by cosine + text match, fused in the graph store), then the
    records that mention them, best entity first. One named leg ("graph_nodes")."""
    search = getattr(eng._graph, "search_entities", None)
    if search is None or eng._graph is None or _unqualified_graph_blocked():
        return []
    try:
        entities = await search(ns, query_vector, query, constants.GRAPH_NODE_SEARCH_TOP)
        leg: list[LegHit] = []
        seen: set[str] = set()
        for node_id, score in entities:
            for node in await eng._graph.neighbors(node_id, MENTIONS_REL, 1, namespace=ns):
                if is_entity_node(node.node_id) or node.node_id in seen:
                    continue
                seen.add(node.node_id)
                leg.append(LegHit(node.node_id, score))
                if len(leg) >= fetch_k:
                    break
        return [NamedLeg("graph_nodes", leg)] if leg else []
    except Exception as exc:  # an enhancer, never a gate
        _log.warning("read.graph_node_search_failed", namespace=ns, error=str(exc))
        return []


async def _admitted_edge_sources(eng: Any, ns: str, fact: MemoryRecord) -> int:
    """#22: the ``edge_source:`` episodes of ``fact`` a graph walk may enter
    (:meth:`_graph_admit`: live, unquarantined, at least
    ``read.graph_min_trust``). A forgotten, quarantined or low-trust source
    lends the rerank's episode-mentions boost nothing."""
    prefix = constants.EDGE_SOURCE_TAG_PREFIX
    ids = [t[len(prefix) :] for t in fact.tags if t.startswith(prefix)]
    if not ids:
        return 0
    storage = eng._require_started()
    admit = eng._graph_admit(ns)
    count = 0
    for record_id in dict.fromkeys(ids):
        source = await storage.get_record(record_id)
        if source is not None and admit(source):
            count += 1
    return count


async def _edge_sources(eng: Any, storage: RecordsStore, fact: MemoryRecord) -> int:
    """GR-9: the live episodes stating ``fact``: its parents and the episodes
    duplicates added (``edge_source:`` tags), erased ones not counted."""
    prefix = constants.EDGE_SOURCE_TAG_PREFIX
    ids = [*fact.source.parents, *(t[len(prefix) :] for t in fact.tags if t.startswith(prefix))]
    count = 0
    for record_id in dict.fromkeys(ids):
        source = await storage.get_record(record_id)
        if source is not None and source.status is not RecordStatus.DELETED:
            count += 1
    return max(count, 1)
