"""The tracked job that removes erased ids from the indexes and the cache."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from memspine.observability import tap
from memspine.trust.erasure_plan import ErasurePlan, PlannedAction, PurgeProgress, purge_steps
from memspine.trust.pipeline.erasure_state.markers import (
    MARKER_PURGE,
    PURGE_BATCH,
    PURGE_STORES,
    _marker,
    state,
)


def _purge_plan(entry: dict[str, Any]) -> ErasurePlan:
    return ErasurePlan(
        erased=frozenset(entry["erased"]),
        generation=int(entry["generation"]),
        actions=tuple(PlannedAction(rid, "hide_and_rederive", (), ()) for rid in entry["hidden"]),
        edges_to_remove=(),
    )


async def _purge_step(eng: Any, ns: str, step: Any, texts: Sequence[str]) -> None:
    if step.store == "vector":
        for rid in step.ids:
            await eng._vector.delete(rid)
    elif step.store == "lexical":
        if eng._lexical is not None:
            for rid in step.ids:
                await eng._lexical.delete(rid)
    elif step.store == "graph":
        if eng._graph is not None:
            for rid in step.ids:
                await eng._graph.delete_node(rid)
            # RM-130: the purged records' entity links go from the name index too.
            index = getattr(eng, "_entity_index", None)
            if index is not None:
                await index.purge_records(ns, step.ids)
        if eng._graph is not None and eng._config().graph.edge_compiler:
            await eng._retract_compiled_edges(ns, list(step.ids))  # F-02c: edges sourced from them
    elif step.kind == "bump_generation":
        d = eng.__dict__
        d["_erasure_generation"] = max(d.get("_erasure_generation", 0), step.generation)
        d["_store_generation"] = d.get("_store_generation", 0) + 1
        d.pop("_read_result_cache", None)
        await eng._purge_caches(list(texts))
        hidden = [i for i in state(eng).hidden]
        for memory in (
            eng._working,
            eng._semantic,
            eng._episodic,
            eng._resource,
            eng._procedural,
            eng._reflective,
            eng._associative,
            eng._prospective,
            eng._shared,
        ):
            if memory is not None:
                for rid in hidden:
                    await memory.on_forget(ns, rid)
        if eng._windows is not None:
            for rid in hidden:
                await eng._windows.on_forget(ns, rid)


async def _run_purge(eng: Any, manifest_id: str, texts: Sequence[str] = ()) -> PurgeProgress:
    """Run (or resume) the purge job of one manifest, one task at a time, recording progress."""
    purges: dict[str, dict[str, Any]] = eng.__dict__.setdefault("_erasure_purges", {})
    entry = purges[manifest_id]
    ns = str(entry["namespace"])
    progress = purge_steps(_purge_plan(entry), PURGE_STORES, batch_size=PURGE_BATCH)
    entry.update(state="running", total=len(progress.steps), done=0)
    failed: str | None = None
    for step in progress.steps:
        try:
            await _purge_step(eng, ns, step, texts)
        except Exception as exc:  # a failed task stops the job; resume_purges retries it
            failed = type(exc).__name__
            if tap.enabled():
                tap.event(
                    "trust.erasure.purge",
                    manifest=manifest_id,
                    step=step.step_id,
                    store=step.store,
                    outcome="failed",
                    error=failed,
                )
            break
        progress = progress.mark_done(step.step_id)
        entry["done"] = progress.done_count
        if tap.enabled():
            tap.event(
                "trust.erasure.purge",
                manifest=manifest_id,
                step=step.step_id,
                store=step.store,
                outcome="ok",
                done=progress.done_count,
                pending=progress.pending_count,
            )
    if failed is None:
        purge = getattr(eng._vector, "purge_deleted", None)
        if callable(purge):
            await purge()  # drop the deleted rows' bytes and the older table versions
        from memspine.trust.pipeline.erasure import compact_cache, compact_graph

        await compact_graph(eng)  # the hidden ids' graph nodes the graph step deleted
        await compact_cache(eng)  # the dependants' cache keys left after the bump step
        if eng._sql is not None:
            await eng._sql.checkpoint()
    entry["state"] = "failed" if failed else "done"
    await _marker(
        eng,
        ns,
        {
            "marker": MARKER_PURGE,
            "manifest_id": manifest_id,
            "state": entry["state"],
            "done": progress.done_count,
            "total": len(progress.steps),
        },
    )
    if failed is None and eng._sql is not None:
        await eng._sql.checkpoint()
    if tap.enabled():
        tap.event(
            "trust.erasure.done",
            manifest=manifest_id,
            state=entry["state"],
            erased=len(entry["erased"]),
            hidden=len(entry["hidden"]),
            generation=entry["generation"],
            done=progress.done_count,
            total=len(progress.steps),
        )
    return progress
