"""Erasure for a full semantic store: prepare, install, finish and resume."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from memspine.exceptions import MemspineError
from memspine.schemas.durable.common import OwnerScope
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import MemoryRecord
from memspine.store.rule_source_snapshot import rule_input_snapshot
from memspine.store.semantic_cap import (
    SemanticCapAttempt,
    SemanticCapAuditSidecar,
    SemanticCapCompletion,
    SemanticCapPrecondition,
    SemanticCapRecordPin,
    SemanticCapSourcePin,
    namespace_records_digest,
    semantic_cap_days,
    semantic_cap_precondition_current,
)
from memspine.trust.erasure_plan import (
    ErasurePlan,
    ErasureState,
    apply_plan,
    manifest,
    plan_erasure,
)
from memspine.trust.pipeline.erasure_state.markers import (
    DROPPED,
    MARKER_MANIFEST,
    _aware,
    queue,
    state,
)
from memspine.trust.pipeline.erasure_state.planning import build_graph
from memspine.trust.pipeline.erasure_state.purge import _run_purge
from memspine.trust.pipeline.erasure_state.witness import _unmapped_message_claim


@dataclass(frozen=True)
class _PreparedCapErasure:
    """A conditional manifest proposal with no pre-acceptance side effects."""

    precondition: SemanticCapPrecondition
    event: MemoryEvent
    completion: SemanticCapCompletion
    audit: SemanticCapAuditSidecar | None
    plan: ErasurePlan
    prior: ErasureState
    queued: tuple[dict[str, object], ...]
    dropped: tuple[str, ...]
    orphaned: frozenset[str]
    texts: tuple[str, ...]


async def _complete_conditional_cap(
    eng: Any, storage: Any, ns: str, prepared: _PreparedCapErasure
) -> None:
    """Complete a committed manifest's redaction and tracked purge, without new audit."""
    await _replay_conditional_cleanup(eng, storage, ns, prepared.completion)
    await _run_purge(eng, prepared.precondition.manifest_id, prepared.texts)


def _conditional_completion_from_marker(
    payload: dict[str, Any], authority: object
) -> SemanticCapCompletion:
    """Read the ID-only completion recipe from a committed conditional marker."""
    if not isinstance(authority, dict):
        raise ValueError("invalid committed conditional erasure authority")
    manifest = payload.get("manifest")
    ids = manifest.get("ids") if isinstance(manifest, dict) else None
    erased = ids.get("record_ids") if isinstance(ids, dict) else None
    hidden = payload.get("hidden")
    raw_ids = authority.get("intake_record_ids")
    raw_messages = authority.get("unmapped_messages")
    raw_unlinked = authority.get("unlinked_record_ids")
    if (
        not isinstance(erased, list)
        or len(erased) != 1
        or not isinstance(erased[0], str)
        or not isinstance(hidden, list)
        or not isinstance(raw_ids, list)
        or not isinstance(raw_messages, list)
        or not isinstance(raw_unlinked, list)
        or any(not isinstance(item, list) or len(item) != 2 for item in raw_messages)
        or not raw_ids
        or raw_ids[0] != erased[0]
        or len(raw_ids) != len(set(raw_ids))
        or not set(raw_ids[1:]) <= set(hidden)
    ):
        raise ValueError("invalid committed conditional erasure completion")
    return SemanticCapCompletion(
        intake_record_ids=tuple(raw_ids),
        unmapped_messages=tuple((item[0], item[1]) for item in raw_messages),
        unlinked_record_ids=tuple(raw_unlinked),
    )


async def _replay_conditional_cleanup(
    eng: Any, storage: Any, ns: str, completion: SemanticCapCompletion
) -> None:
    """Repeat the existing hard-forget cleanup after native acceptance or restart."""
    record_id, *dropped = completion.intake_record_ids
    await eng._forget_many(storage, ns, [record_id], True)
    if dropped:
        await eng._forget_many(storage, ns, dropped, True)
    if completion.unlinked_record_ids:
        unlinked = completion.unlinked_record_ids
        gone = await storage.lineage_parents(unlinked)
        gone_kids = await storage.lineage_children(unlinked)
        edges = [edge for group in (*gone.values(), *gone_kids.values()) for edge in group]
        if edges:
            await storage.delete_lineage(edges)


async def _prepare_conditional_cap(
    eng: Any,
    storage: Any,
    ns: str,
    record_id: str,
    attempt: SemanticCapAttempt,
) -> _PreparedCapErasure | None:
    """Build a cap manifest without changing memory, intake, log, or indexes.

    The caller holds the ordinary namespace lock. Native acceptance still has
    to validate the committed event head, certified cursor, rows and policy in
    its own transaction; this preparation is never deletion authority alone.
    """
    if ns != attempt.target.namespace or record_id != attempt.target.record_id:
        return None
    if record_id in state(eng).hidden or any(
        item.get("record_id") == record_id for item in queue(eng)
    ):
        return None
    try:
        target = await eng._forget_target(storage, ns, record_id, True)
    except MemspineError:
        return None
    if target is None or not attempt.target.matches(target) or target.layer == "L0":
        return None
    caps = eng._config().retention.semantic_caps
    rows: dict[str, MemoryRecord] = {
        record.record_id: record for record in await storage.list_records(ns)
    }
    current = rows.get(record_id)
    if current is None or not attempt.target.matches(current):
        return None
    cap = semantic_cap_days(current, rows, caps)
    if cap is None or _aware(current.recorded_at) + timedelta(days=cap) > attempt.planned_at:
        return None
    if not eng._retention(current).may_delete(current):
        return None
    from memspine.providers.graph_rebuild import read_only_cap_graph_fence

    graph_fence = await read_only_cap_graph_fence(eng)
    prior = state(eng)
    descendants = await eng._descendants(storage, ns, [record_id])
    lineage_seed_ids = (
        tuple(sorted({record_id, *descendants})) if eng._config().write.lineage_table else ()
    )
    try:
        lineage_snapshot = (
            await storage.lineage_snapshot(lineage_seed_ids, ns) if lineage_seed_ids else None
        )
    except ValueError:
        return None
    lineage_edges = lineage_snapshot.edges if lineage_snapshot is not None else ()
    lineage_digest = lineage_snapshot.digest if lineage_snapshot is not None else None
    graph = await build_graph(
        eng,
        storage,
        ns,
        record_id,
        descendants=descendants,
        lineage_edges=lineage_edges if lineage_seed_ids else None,
    )
    if namespace_records_digest(
        {r.record_id: r for r in await storage.list_records(ns)}
    ) != namespace_records_digest(rows):
        return None
    if lineage_seed_ids:
        try:
            if (await storage.lineage_snapshot(lineage_seed_ids, ns)).digest != lineage_digest:
                return None
        except ValueError:
            return None
    generation = max(prior.generation, eng.__dict__.get("_erasure_generation", 0)) + 1
    plan = plan_erasure([record_id], graph, generation=generation, already_lost=prior.lost)
    affected_ids = tuple(sorted(plan.hidden))
    affected_rows = tuple(rows[rid] for rid in affected_ids if rid in rows)
    if any(not eng._retention(record).may_delete(record) for record in affected_rows):
        return None
    source_rows: list[MemoryRecord] = []
    for source_id in current.source.parents:
        source = rows.get(source_id)
        if source is None:
            return None
        source_rows.append(source)
    from memspine.trust.pipeline.retention import current_cap_policy_decision

    policy_decision = current_cap_policy_decision(eng, current, rows, attempt.planned_at)
    if not policy_decision.authorizes(_aware(current.recorded_at) + timedelta(days=cap)):
        return None
    source_pins = tuple(
        SemanticCapSourcePin.of(source, rule_input_snapshot(source))
        for source in sorted(source_rows, key=lambda row: row.record_id)
    )
    policy_holds = tuple(
        (
            kind,
            tuple(eng._retention(record)._options().legal_hold_namespaces),
        )
        for kind, record in sorted({row.memory_type: row for row in affected_rows}.items())
    )
    precondition = SemanticCapPrecondition.prepare(
        target=current,
        sources=source_pins,
        affected_ids=affected_ids,
        affected=tuple(SemanticCapRecordPin.of(row) for row in affected_rows),
        namespace_records_digest=namespace_records_digest(rows),
        lineage_seed_ids=lineage_seed_ids,
        lineage_digest=lineage_digest,
        graph_fence=graph_fence,
        event_head_seq=attempt.event_head_seq,
        records_cursor=attempt.records_cursor,
        planned_at=attempt.planned_at,
        cap_days=cap,
        config_caps=tuple(sorted(caps.items())),
        policy_holds=policy_holds,
        policy_decision=policy_decision,
    )
    if not semantic_cap_precondition_current(
        precondition,
        rows,
        event_head_seq=attempt.event_head_seq,
        records_cursor=attempt.records_cursor,
        config_caps=caps,
        policy_holds=policy_holds,
        policy_decision=policy_decision,
        current_namespace_digest=namespace_records_digest(rows),
        current_lineage_digest=lineage_digest,
    ):
        return None
    redact = bool(eng._config().privacy.erasure_redact_hidden)
    dropped: list[str] = []
    orphaned: set[str] = set()
    texts = eng._erasable_texts(current)
    unmapped: list[tuple[str, str]] = []
    seed_claim = _unmapped_message_claim(current)
    if seed_claim is not None:
        unmapped.append(seed_claim)
    for action in plan.actions:
        if not action.hidden:
            continue
        dependant = rows.get(action.record_id)
        if dependant is None:
            continue
        texts.extend(eng._erasable_texts(dependant))
        no_source = action.needs_rederivation and not action.remaining_sources
        if redact or no_source:
            dropped.append(action.record_id)
            claim = _unmapped_message_claim(dependant)
            if claim is not None:
                unmapped.append(claim)
            if no_source and not redact:
                orphaned.add(action.record_id)
    queued: tuple[dict[str, object], ...] = tuple(
        {
            "record_id": action.record_id,
            "action": action.action,
            "remaining_sources": list(action.remaining_sources),
            "manifest_id": precondition.manifest_id,
            **({"state": DROPPED} if action.record_id in dropped else {}),
        }
        for action in plan.actions
        if action.needs_rederivation
    )
    man = manifest(
        plan,
        manifest_id=precondition.manifest_id,
        scope=OwnerScope(tenant=ns, owner=ns),
        erased_at=_aware(eng._clock()),
        requested_by="system",
        reason_code="retention",
    ).model_copy(update={"purge_job_id": f"purge:{precondition.manifest_id}"})
    completion = SemanticCapCompletion(
        intake_record_ids=tuple([record_id, *dropped]),
        unmapped_messages=tuple(unmapped),
        unlinked_record_ids=tuple(rid for rid in dropped if rid not in orphaned),
    )
    from memspine.trust.pipeline.audit_chain import prepare_semantic_cap_sidecar

    audit = await prepare_semantic_cap_sidecar(eng, precondition, sorted(plan.hidden))
    event = MemoryEvent(
        event_id=precondition.operation_id,
        kind=EventKind.MARKER,
        namespace=ns,
        actor="system",
        payload={
            "marker": MARKER_MANIFEST,
            "manifest": man.model_dump(mode="json"),
            "hidden": sorted(plan.hidden - plan.erased),
            "queue": list(queued),
            "conditional_semantic_cap": {
                "operation_id": precondition.operation_id,
                "input_digest": precondition.input_digest,
                "event_head_seq": precondition.event_head_seq,
                "intake_record_ids": list(completion.intake_record_ids),
                "unmapped_messages": [list(item) for item in completion.unmapped_messages],
                "unlinked_record_ids": list(completion.unlinked_record_ids),
                **({"audit_event_id": audit.event.event_id} if audit is not None else {}),
            },
        },
    )
    return _PreparedCapErasure(
        precondition,
        event,
        completion,
        audit,
        plan,
        prior,
        queued,
        tuple(dropped),
        frozenset(orphaned),
        tuple(texts),
    )


def _install_conditional_cap(eng: Any, ns: str, prepared: _PreparedCapErasure) -> None:
    """Publish a committed marker's visibility, queue and purge state locally.

    The native store has already folded the marker and permanent erasure fences.
    This function is safe to repeat after an uncertain commit response.
    """
    plan = prepared.plan
    manifest_id = prepared.precondition.manifest_id
    eng.__dict__["_erasure_state"] = apply_plan(state(eng), plan)
    eng.__dict__["_erasure_generation"] = max(
        eng.__dict__.get("_erasure_generation", 0), plan.generation
    )
    q: dict[str, dict[str, object]] = eng.__dict__.setdefault("_erasure_queue", {})
    for item in prepared.queued:
        q[str(item["record_id"])] = dict(item)
    for action in plan.actions:
        if action.action == "unbind_and_hide":
            q.pop(action.record_id, None)
    eng.__dict__.setdefault("_erasure_purges", {}).setdefault(
        manifest_id,
        {
            "state": "pending",
            "namespace": ns,
            "generation": plan.generation,
            "erased": sorted(plan.erased),
            "hidden": sorted(plan.hidden - plan.erased),
            "done": 0,
            "total": 0,
        },
    )
    eng.__dict__.setdefault("_conditional_cap_completions", {})[manifest_id] = prepared.completion


async def resume_conditional_caps(eng: Any, storage: Any) -> list[str]:
    """Finish accepted cap manifests before intake recovery or any public read."""
    purges: dict[str, dict[str, Any]] = eng.__dict__.get("_erasure_purges", {})
    conditional: dict[str, SemanticCapCompletion] = eng.__dict__.get(
        "_conditional_cap_completions", {}
    )
    finished: list[str] = []
    for manifest_id, completion in sorted(conditional.items()):
        if purges[manifest_id]["state"] == "done":
            continue
        await _resume_conditional_cap(eng, storage, manifest_id, completion)
        if purges[manifest_id]["state"] != "done":
            raise RuntimeError("accepted conditional cap purge did not complete")
        finished.append(manifest_id)
    return finished


async def _resume_conditional_cap(
    eng: Any, storage: Any, manifest_id: str, completion: SemanticCapCompletion
) -> None:
    entry = eng.__dict__["_erasure_purges"][manifest_id]
    ns = str(entry["namespace"])
    gate = eng._graph_gate
    if gate is None:
        async with eng._write_locks.setdefault(ns, asyncio.Lock()):
            if entry["state"] == "done":
                return
            await _replay_conditional_cleanup(eng, storage, ns, completion)
            await _run_purge(eng, manifest_id)
    else:
        # Runtime replay must enter graph admission before the namespace lock.
        # Startup already owns the maintenance and graph holds; both are reentrant.
        async with gate.hold("mutation"), eng._write_locks.setdefault(ns, asyncio.Lock()):
            if entry["state"] == "done":
                return
            await _replay_conditional_cleanup(eng, storage, ns, completion)
            await _run_purge(eng, manifest_id)
