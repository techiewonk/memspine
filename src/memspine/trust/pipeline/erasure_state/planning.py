"""The lineage graph of an erasure and what happens to each dependant."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from memspine.schemas.durable.lineage import LineageEdge, LineageRole
from memspine.store import lineage as lineage_store
from memspine.store.events import EventKind
from memspine.trust.erasure_plan import InMemoryLineageGraph
from memspine.trust.pipeline.erasure_state.markers import DROPPED, state, visible_id
from memspine.trust.restatement import valid_proof


async def _derivation_roles(storage: Any, ns: str) -> dict[tuple[str, str], str]:
    """(child, parent) -> ``member`` for every pair a consolidation / reflection / CONSOLIDATE
    event names as a member of a summary (one pass over the log)."""
    out: dict[tuple[str, str], str] = {}

    def link(members: object, child: object) -> None:
        if isinstance(members, list) and isinstance(child, str) and child:
            for m in members:
                out[(child, str(m))] = "member"

    after = 0
    while True:
        batch = await storage.read_events(after_seq=after)
        if not batch:
            return out
        for ev in batch:
            if ev.namespace != ns:
                continue
            payload = ev.payload or {}
            if ev.kind is EventKind.WRITE:
                snap = payload.get("record")
                child = snap.get("record_id") if isinstance(snap, dict) else None
                for key in ("consolidation", "reflection"):
                    d = payload.get(key)
                    if isinstance(d, dict):
                        link(d.get("member_record_ids"), child)
            elif ev.kind is EventKind.CONSOLIDATE:
                link(payload.get("member_record_ids"), payload.get("summary_record_id"))
        after = max(e.seq for e in batch if e.seq is not None)


async def build_graph(
    eng: Any,
    storage: Any,
    ns: str,
    root: str,
    *,
    dependants: bool = True,
    descendants: Sequence[str] | None = None,
    lineage_edges: Sequence[LineageEdge] | None = None,
) -> InMemoryLineageGraph:
    """The lineage graph around ``root``: table edges (flag on) plus the edges the records and the
    log name. Edges are unique per (child, parent, role); a pair named as ``member`` keeps that
    role next to ``support`` so a summary is re-run, not kept."""
    graph = InMemoryLineageGraph()
    if not dependants:
        return graph
    desc = (
        list(descendants)
        if descendants is not None
        else await eng._descendants(storage, ns, [root])
    )
    ids = [root, *desc]
    projected: set[tuple[str, str]] = set()
    source_live_cache: dict[str, bool] = {}

    async def source_is_live(source_id: str) -> bool:
        cached = source_live_cache.get(source_id)
        if cached is not None:
            return cached
        if source_id == root:
            # The requested root is lost by this plan even on an idempotent retry where its row
            # was already removed. Keep its edges so descendant traversal can finish cleanup.
            source_live_cache[source_id] = True
            return True
        source = await storage.get_record(source_id)
        live = bool(
            source is not None
            and source.namespace == ns
            and source.status.value not in ("deleted", "quarantined")
            and not source.quarantined
            and visible_id(eng, source_id)
        )
        source_live_cache[source_id] = live
        return live

    proof_cache: dict[str, set[str]] = {}

    async def live_proof_sources(child: Any) -> set[str]:
        cached = proof_cache.get(child.record_id)
        if cached is not None:
            return cached
        proof_sources = set(valid_proof(child))
        live = {parent for parent in proof_sources if await source_is_live(parent)}
        proof_cache[child.record_id] = live
        return live

    if eng._config().write.lineage_table:
        for e in (
            lineage_edges
            if lineage_edges is not None
            else await lineage_store.load_edges(storage, ids)
        ):
            edge = e
            if e.child != e.parent:
                child = await storage.get_record(e.child)
                if child is not None and len(set(child.source.parents)) > 1:
                    if child.fingerprint.envelope is not None and not await source_is_live(
                        e.parent
                    ):
                        projected.add((e.child, e.parent))
                        continue
                    proof_sources = (
                        await live_proof_sources(child)
                        if child.fingerprint.envelope is not None
                        else set()
                    )
                    if e.parent in proof_sources and e.role in ("support", "binding", "context"):
                        # A validated proof establishes that this source alone carries the
                        # complete claim, so its local binding/context labels are not cross-source
                        # dependencies for erasure purposes.
                        edge = e.model_copy(update={"role": "support"})
                    elif e.role == "support" and child.fingerprint.envelope is not None:
                        # The optional lineage projection is rebuildable evidence, not authority.
                        # Multi-source canonical claims need a current RM-22 proof for each support
                        # edge; stale or malformed rows cannot keep an unproven claim visible.
                        edge = e.model_copy(update={"role": "member"})
            graph.add_edge(edge)
            projected.add((e.child, e.parent))
    roles = await _derivation_roles(storage, ns)
    wanted = set(ids)
    for cid in desc:
        rec = await storage.get_record(cid)
        if rec is None:
            continue
        for pid in dict.fromkeys(rec.source.parents):
            if pid != cid and (cid, pid) not in projected:
                if (
                    rec.fingerprint.envelope is not None
                    and len(set(rec.source.parents)) > 1
                    and not await source_is_live(pid)
                ):
                    continue
                # Summary membership is conjunctive: another surviving member cannot
                # justify keeping text that also incorporated an erased member. This
                # holds even when the optional lineage projection is disabled.
                proven_support = await live_proof_sources(rec)
                fallback_role: LineageRole = (
                    "member"
                    if rec.source.channel
                    in {
                        "consolidation",
                        "reflection",
                        "entity_summary",
                        "community_summary",
                        "reorganize",
                        "multires",
                        "window_episode",
                        "session_close",
                    }
                    else "member"
                    if len(set(rec.source.parents)) > 1
                    else "support"
                )
                if pid in proven_support and rec.source.channel not in {
                    "consolidation",
                    "reflection",
                    "entity_summary",
                    "community_summary",
                    "reorganize",
                    "multires",
                    "window_episode",
                    "session_close",
                }:
                    fallback_role = "support"
                graph.add_edge(LineageEdge(child=cid, parent=pid, role=fallback_role))
    for (child, parent), role in sorted(roles.items()):
        if child in wanted and child != parent:
            graph.add_edge(LineageEdge(child=child, parent=parent, role=role))  # type: ignore[arg-type]
    return graph


def _reason_code(actor: str, reason: str | None) -> Any:
    r = (reason or "").lower()
    if r.startswith("retention"):
        return "retention"
    if "legal" in r:
        return "legal"
    return "admin" if actor == "admin" else "user_request"


async def classify_descendants(
    eng: Any, storage: Any, erased_id: str, descendants: Sequence[str]
) -> dict[str, list[str]]:
    """F4: sort the dependants still in the read model after a hard forget of ``erased_id``.

    * ``hidden_pending_rederive``: hidden (invisible to every read) and queued for re-derivation;
    * ``kept``: not hidden and another live parent supports it (the plan said ``keep``);
    * ``leaked``: anything else, i.e. visible with no other live parent, or hidden with no queue
      entry (``unbind_and_hide``) while its row still holds the erased lineage.

    Hidden rows hard-forgotten by ``privacy.erasure_redact_hidden`` are no longer descendants.
    """
    st = state(eng)
    q: dict[str, dict[str, object]] = eng.__dict__.get("_erasure_queue", {})
    out: dict[str, list[str]] = {"hidden_pending_rederive": [], "kept": [], "leaked": []}
    members: dict[str, dict[str, list[str]]] = {}  # ns -> child -> member parents (event log)
    for rid in descendants:
        if rid in st.hidden:
            queued = rid in q and q[rid].get("state") != DROPPED
            out["hidden_pending_rederive" if queued else "leaked"].append(rid)
            continue
        row = await storage.get_record(rid)
        if row is None:
            continue
        parents = list(row.source.parents)
        if eng._config().write.lineage_table:
            edges = await storage.lineage_parents([rid])
            parents.extend(e.parent for e in edges.get(rid, []))
        # FU-ERASE: a summary linked only by the member lists of the event log (consolidation,
        # reflection, CONSOLIDATE) is supported by those members, as build_graph plans it.
        if row.namespace not in members:
            by_child: dict[str, list[str]] = {}
            for child, parent in await _derivation_roles(storage, row.namespace):
                by_child.setdefault(child, []).append(parent)
            members[row.namespace] = by_child
        parents.extend(members[row.namespace].get(rid, []))
        live = []
        for p in dict.fromkeys(parents):
            if p == erased_id or p in st.erased or p in st.hidden:
                continue
            parent = await storage.get_record(p)
            if parent is not None:
                live.append(p)
        out["kept" if live else "leaked"].append(rid)
    return out
