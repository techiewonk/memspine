"""Rebuilding the state from the marker events, and applying it after a restore."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from memspine.observability import tap
from memspine.schemas.durable.erasure import ErasureManifest
from memspine.store.events import EventKind, EventLogMode
from memspine.store.records import RecordStatus
from memspine.store.scope import validate_namespace
from memspine.store.semantic_cap import SemanticCapCompletion
from memspine.trust.erasure import retained_fields
from memspine.trust.erasure_plan import ErasureState, reapply_on_restore
from memspine.trust.pipeline.erasure_state.cap import (
    _conditional_completion_from_marker,
    _resume_conditional_cap,
)
from memspine.trust.pipeline.erasure_state.correction import (
    _reactivate_compiled_edges,
    _restore_erased_correction,
    _restore_window_compensation,
)
from memspine.trust.pipeline.erasure_state.markers import (
    DROPPED,
    MARKER_DROP,
    MARKER_MANIFEST,
    MARKER_PURGE,
    MARKER_RELEASE,
    _marker,
    state,
    visible_id,
)
from memspine.trust.pipeline.erasure_state.purge import _run_purge
from memspine.trust.pipeline.erasure_state.witness import (
    _advance_correction_witness,
    _correction_witness,
    _CorrectionWitness,
    _restore_writes_preserve_lifecycle,
)


async def load(eng: Any) -> None:
    """Rebuild the erasure state, the queue and the purge table from the MARKER events."""
    erased: set[str] = set()
    hidden: set[str] = set()
    generation = 0
    q: dict[str, dict[str, object]] = {}
    purges: dict[str, dict[str, Any]] = {}
    conditional_completions: dict[str, SemanticCapCompletion] = {}
    pending_erased: list[tuple[str, str, _CorrectionWitness | None]] = []
    current_witnesses: dict[tuple[str, str], _CorrectionWitness | None] = {}
    pending_window_compensations: list[tuple[str, str, str, str]] = []
    restores: list[tuple[str, str, str, int]] = []
    record_writes: dict[tuple[str, str], list[tuple[int, dict[str, Any]]]] = {}
    storage = eng._storage
    if storage is not None and eng._config().event_log.mode is not EventLogMode.EPHEMERAL:
        after = 0
        while True:
            batch = await storage.read_events(after_seq=after, limit=1000)
            if not batch:
                break
            for ev in batch:
                raw_id: object = None
                if ev.kind is EventKind.WRITE:
                    snapshot = ev.payload.get("record")
                    if (
                        isinstance(snapshot, dict)
                        and isinstance(snapshot.get("record_id"), str)
                        and ev.seq is not None
                    ):
                        raw_id = snapshot["record_id"]
                        record_writes.setdefault(
                            (ev.namespace, str(snapshot["record_id"])), []
                        ).append((ev.seq, snapshot))
                    restore = ev.payload.get("correction_erasure_restore")
                    if (
                        isinstance(restore, dict)
                        and isinstance(restore.get("erased_source"), str)
                        and isinstance(restore.get("prior_id"), str)
                        and ev.seq is not None
                    ):
                        restores.append(
                            (
                                ev.namespace,
                                str(restore["prior_id"]),
                                str(restore["erased_source"]),
                                ev.seq,
                            )
                        )
                elif ev.kind in (EventKind.DECAY_TRANSITION, EventKind.FORGET):
                    raw_id = ev.payload.get("record_id")
                if isinstance(raw_id, str):
                    key = (ev.namespace, raw_id)
                    current_witnesses[key] = _advance_correction_witness(
                        current_witnesses.get(key), ev, ev.namespace, raw_id
                    )
                p = ev.payload if ev.kind is EventKind.MARKER else {}
                kind = p.get("marker")
                if kind == MARKER_MANIFEST:
                    man = p.get("manifest") or {}
                    ids = man.get("ids") or {}
                    conditional = p.get("conditional_semantic_cap")
                    erased.update(ids.get("record_ids") or [])
                    for rid in ids.get("record_ids") or []:
                        key = (ev.namespace, str(rid))
                        pending_erased.append((key[0], key[1], current_witnesses.pop(key, None)))
                    hidden.update(p.get("hidden") or [])
                    generation = max(generation, int(man.get("erasure_generation") or 0))
                    for item in p.get("queue") or []:
                        q[str(item["record_id"])] = dict(item)
                    purges[str(man.get("manifest_id"))] = {
                        "state": "pending",
                        "namespace": ev.namespace,
                        "generation": int(man.get("erasure_generation") or 0),
                        "erased": sorted(ids.get("record_ids") or []),
                        "hidden": sorted(p.get("hidden") or []),
                        "done": 0,
                        "total": 0,
                    }
                    if conditional is not None:
                        conditional_completions[str(man.get("manifest_id"))] = (
                            _conditional_completion_from_marker(p, conditional)
                        )
                elif kind == "window_correction_compensation":
                    if all(
                        isinstance(p.get(key), str)
                        for key in ("successor_id", "prior_id", "source_id")
                    ):
                        pending_window_compensations.append(
                            (
                                ev.namespace,
                                str(p["successor_id"]),
                                str(p["prior_id"]),
                                str(p["source_id"]),
                            )
                        )
                elif kind == MARKER_PURGE and str(p.get("manifest_id")) in purges:
                    purges[str(p["manifest_id"])].update(
                        state=p.get("state"), done=p.get("done", 0), total=p.get("total", 0)
                    )
                elif kind == MARKER_DROP:
                    for rid in p.get("record_ids") or []:
                        if str(rid) in q:
                            q[str(rid)]["state"] = DROPPED
                elif kind == MARKER_RELEASE:
                    for rid in p.get("record_ids") or []:
                        hidden.discard(rid)
                        q.pop(str(rid), None)
            after = max(e.seq for e in batch if e.seq is not None)
    if erased or hidden or generation:
        eng.__dict__["_erasure_state"] = ErasureState(
            frozenset(erased), frozenset(hidden - erased), generation
        )
        eng.__dict__["_erasure_generation"] = max(
            eng.__dict__.get("_erasure_generation", 0), generation
        )
    eng.__dict__["_erasure_queue"] = q
    eng.__dict__["_erasure_purges"] = purges
    eng.__dict__["_conditional_cap_completions"] = conditional_completions
    if storage is not None and eng._config().event_log.mode is not EventLogMode.EPHEMERAL:
        # Complete the narrow correction repair after the manifest has restored the
        # visibility fence. The projector may already have removed the erased source
        # row; its pre-manifest canonical WRITE can supply a transient, content-free
        # identity witness while the exact closure and live support remain authoritative.
        for ns, record_id, pre_manifest_witness in pending_erased:
            record = await storage.get_record(record_id)
            witness = (
                _correction_witness(record)
                if record is not None and record.namespace == ns
                else pre_manifest_witness
            )
            if witness is not None:
                await _restore_erased_correction(eng, storage, ns, witness)
        for ns, successor_id, prior_id, source_id in pending_window_compensations:
            await _restore_window_compensation(eng, storage, ns, successor_id, prior_id, source_id)
        for ns, prior_id, erased_source, seq in restores:
            current = await storage.get_record(prior_id)
            if (
                current is not None
                and current.namespace == ns
                and current.status is RecordStatus.ACTIVATED
                and erased_source in (state(eng).erased | state(eng).hidden)
                and visible_id(eng, prior_id)
                and _restore_writes_preserve_lifecycle(
                    record_writes.get((ns, prior_id), []),
                    seq,
                    current.model_dump(mode="json"),
                )
            ):
                await _reactivate_compiled_edges(eng, storage, ns, current)


async def resume_purges(eng: Any) -> list[str]:
    """Re-run every purge job that is not done (after a restart or a failed task). Returns the
    manifest ids that reached ``done``."""
    purges: dict[str, dict[str, Any]] = eng.__dict__.get("_erasure_purges", {})
    finished: list[str] = []
    conditional: dict[str, SemanticCapCompletion] = eng.__dict__.get(
        "_conditional_cap_completions", {}
    )
    for manifest_id in sorted(purges):
        if purges[manifest_id]["state"] != "done":
            if manifest_id in conditional:
                await _resume_conditional_cap(
                    eng, eng._require_started(), manifest_id, conditional[manifest_id]
                )
            else:
                await _run_purge(eng, manifest_id)
            if purges[manifest_id]["state"] == "done":
                finished.append(manifest_id)
    return finished


async def mark_dropped(eng: Any, record_ids: Sequence[str], namespace: str) -> int:
    """FU-ERASE: these queued hidden ids were hard-forgotten instead of re-derived. Their entries
    stay in the queue as ``dropped_no_rederive`` (hidden, row gone); survives a restart."""
    ns = validate_namespace(namespace)
    q: dict[str, dict[str, object]] = eng.__dict__.setdefault("_erasure_queue", {})
    ids = [r for r in dict.fromkeys(record_ids) if r in q]
    for rid in ids:
        q[rid]["state"] = DROPPED
    if ids:
        await _marker(eng, ns, {"marker": MARKER_DROP, "record_ids": ids})
    return len(ids)


async def release(eng: Any, record_ids: Sequence[str], namespace: str = "default") -> int:
    """The offline runner re-derived (or dropped) these hidden ids: they leave the hidden set and
    the queue. Erased ids never come back. Returns how many ids were released."""
    ns = validate_namespace(namespace)
    st = state(eng)
    ids = [r for r in dict.fromkeys(record_ids) if r in st.hidden]
    if not ids:
        return 0
    eng.__dict__["_erasure_state"] = st.release(ids)
    q: dict[str, dict[str, object]] = eng.__dict__.setdefault("_erasure_queue", {})
    for rid in ids:
        q.pop(rid, None)
    await _marker(eng, ns, {"marker": MARKER_RELEASE, "record_ids": ids})
    if tap.enabled():
        tap.event("trust.erasure.release", released=len(ids), remaining=len(state(eng).hidden))
    return len(ids)


async def manifests(eng: Any) -> list[ErasureManifest]:
    """ADR-095: every erasure manifest in the log, oldest first (ids and generations only, never
    content). An operator keeps these outside the backups, so a restore can re-apply them."""
    storage = eng._require_started()
    found: list[ErasureManifest] = []
    after = 0
    while True:
        batch = await storage.read_events(after_seq=after, limit=1000)
        if not batch:
            return found
        for ev in batch:
            payload = ev.payload if ev.kind is EventKind.MARKER else {}
            if payload.get("marker") == MARKER_MANIFEST and isinstance(
                payload.get("manifest"), dict
            ):
                found.append(ErasureManifest.model_validate(payload["manifest"]))
        after = max(e.seq for e in batch if e.seq is not None)


async def reapply_manifests(eng: Any, applied: Iterable[ErasureManifest]) -> list[str]:
    """ADR-095 (restored backups): re-erase every id the manifests name that a restored backup
    brought back, in the read model or as identifying data in the log. A backup taken before an
    erasure holds the erased record and none of its manifests; this re-runs the hard forget
    (hide, redact, purge) for each such id under the namespace of its manifest's scope, so the
    restored deployment ends where the live one was. Idempotent: an id with no row and nothing
    left in the log is skipped. Returns the re-erased ids."""
    storage = eng._require_started()
    listed = list(applied)
    owner: dict[str, str] = {}
    for m in listed:
        for rid in m.ids.record_ids:
            owner.setdefault(rid, m.scope.tenant)
    if not owner:
        return []
    restored: set[str] = set()
    for rid in owner:
        row = await storage.get_record(rid)
        if row is not None:
            restored.add(rid)
            owner[rid] = row.namespace
    pending = set(owner) - restored
    after = 0
    while pending:
        batch = await storage.read_events(after_seq=after, limit=1000)
        if not batch:
            break
        for ev in batch:
            for rid in [r for r in pending if retained_fields(ev.payload, r)]:
                pending.discard(rid)
                restored.add(rid)
        after = max(e.seq for e in batch if e.seq is not None)
    again = sorted(reapply_on_restore(listed, restored))
    for rid in again:
        await eng.forget(rid, namespace=owner[rid], hard=True, actor="system", reason="restore")
    if again and tap.enabled():
        tap.event("trust.erasure.reapply", reapplied=len(again), manifests=len(listed))
    return again
