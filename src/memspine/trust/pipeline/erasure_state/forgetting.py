"""The hard forget itself."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from memspine.exceptions import MemspineError
from memspine.observability import tap
from memspine.schemas.durable.common import OwnerScope
from memspine.services.storage.intake_port import intake_ledger_of
from memspine.store.scope import validate_namespace
from memspine.store.semantic_cap import SemanticCapAcceptance, SemanticCapAttempt
from memspine.trust.erasure_plan import apply_plan, manifest, plan_erasure
from memspine.trust.pipeline.erasure_state.cap import (
    _complete_conditional_cap,
    _install_conditional_cap,
    _prepare_conditional_cap,
)
from memspine.trust.pipeline.erasure_state.correction import (
    _restore_erased_correction,
    _resume_restored_correction_edges,
    close_unsupported,
)
from memspine.trust.pipeline.erasure_state.markers import (
    DROPPED,
    MARKER_MANIFEST,
    _aware,
    _marker,
    state,
)
from memspine.trust.pipeline.erasure_state.planning import _reason_code, build_graph
from memspine.trust.pipeline.erasure_state.purge import _run_purge
from memspine.trust.pipeline.erasure_state.witness import (
    _correction_witness,
    _erased_correction_witness,
    _unmapped_message_claim,
)


async def forget(
    eng: Any,
    record_id: str,
    namespace: str,
    cascade: bool | None,
    *,
    actor: str,
    reason: str | None,
    semantic_cap_attempt: SemanticCapAttempt | None = None,
) -> SemanticCapAcceptance | None:
    """The hard forget under ``privacy.erasure`` (see the module docstring)."""
    storage = eng._require_started()
    ns = validate_namespace(namespace)
    async with eng._write_locks.setdefault(ns, asyncio.Lock()):
        if semantic_cap_attempt is not None:
            if actor != "system" or not str(reason or "").startswith("retention:"):
                raise ValueError("semantic cap acceptance requires system retention authority")
            prepared = await _prepare_conditional_cap(
                eng, storage, ns, record_id, semantic_cap_attempt
            )
            if prepared is None:
                return SemanticCapAcceptance("stale")
            rows = {row.record_id: row for row in await storage.list_records(ns)}
            target = rows.get(record_id)
            from memspine.trust.pipeline.retention import current_cap_policy_decision

            decision = (
                current_cap_policy_decision(eng, target, rows, semantic_cap_attempt.planned_at)
                if target is not None
                else prepared.precondition.policy_decision
            )
            kinds = dict(prepared.precondition.policy_holds)
            current_holds = tuple(
                (
                    kind,
                    tuple(eng._retention(row)._options().legal_hold_namespaces),
                )
                for kind in sorted(kinds)
                if (row := next((r for r in rows.values() if r.memory_type == kind), None))
                is not None
            )
            receipt = await storage.accept_semantic_cap_erasure(
                prepared.precondition,
                prepared.event,
                prepared.completion,
                prepared.audit,
                current_caps=eng._config().retention.semantic_caps,
                current_policy_holds=current_holds,
                current_policy_decision=decision,
            )
            if not isinstance(receipt, SemanticCapAcceptance):
                raise TypeError("conditional cap store returned an invalid acceptance")
            if receipt.status == "stale":
                return receipt
            _install_conditional_cap(eng, ns, prepared)
            await eng._project_committed_semantic_cap(receipt)
            if receipt.audit_event is not None:
                async with eng._audit_lock:
                    eng.__dict__.pop("_audit_head", None)
            await _complete_conditional_cap(eng, storage, ns, prepared)
            return receipt
        completion = await _forget_under_lock(
            eng, storage, ns, record_id, cascade, actor=actor, reason=reason
        )
    await _finish_forget(eng, ns, completion, actor=actor, reason=reason)
    return None


async def _forget_under_lock(
    eng: Any,
    storage: Any,
    ns: str,
    record_id: str,
    cascade: bool | None,
    *,
    actor: str,
    reason: str | None,
) -> tuple[str, list[str], list[str], list[str]]:
    """Plan and apply a hard forget while the caller holds the namespace write lock."""
    record = await eng._forget_target(storage, ns, record_id, True)  # scope + legal hold
    # This branch publishes an erasure manifest and hides rows before reaching
    # _forget_many. Refuse retained graph readers before either mutation.
    await eng._prepare_graph_erasure()
    texts = eng._erasable_texts(record) if record is not None else []
    prior = state(eng)
    graph = await build_graph(eng, storage, ns, record_id, dependants=cascade is not False)
    generation = max(prior.generation, eng.__dict__.get("_erasure_generation", 0)) + 1
    plan = plan_erasure([record_id], graph, generation=generation, already_lost=prior.lost)
    redact = bool(eng._config().privacy.erasure_redact_hidden)
    dropped: list[str] = []  # F2: hidden dependants hard-forgotten instead of re-derived
    dropped_claims: list[tuple[str, str]] = []
    orphaned: set[str] = set()  # ADR-095 2026-11-02: no live source left to re-derive from
    for a in plan.actions:
        if a.hidden:
            dep = await storage.get_record(a.record_id)
            if dep is not None and dep.namespace == ns:
                texts.extend(eng._erasable_texts(dep))
                # ADR-095 amendment 2026-11-02 (owner): a dependant whose every source is
                # gone is redacted by default (text and quote removed; its id stays in the
                # manifest's hidden list and the queue as an id-only tombstone). One with a
                # live source stays hidden with its text, pending re-derivation, unless
                # ``erasure_redact_hidden`` redacts every hidden dependant.
                no_source = a.needs_rederivation and not a.remaining_sources
                if redact or no_source:
                    try:
                        await eng._forget_target(storage, ns, a.record_id, True)
                    except MemspineError:  # legal hold: it stays hidden, queued as planned
                        continue
                    dropped.append(a.record_id)
                    claim = _unmapped_message_claim(dep)
                    if claim is not None:
                        dropped_claims.append(claim)
                    if not redact:
                        orphaned.add(a.record_id)
    # Immediate invisibility: before any physical work, under the namespace lock.
    eng.__dict__["_erasure_state"] = apply_plan(prior, plan)
    eng.__dict__["_erasure_generation"] = generation
    q: dict[str, dict[str, object]] = eng.__dict__.setdefault("_erasure_queue", {})
    manifest_id = f"erm-{uuid.uuid4().hex[:16]}"
    queued = [
        {
            "record_id": a.record_id,
            "action": a.action,
            "remaining_sources": list(a.remaining_sources),
            "manifest_id": manifest_id,
            **({"state": DROPPED} if a.record_id in dropped else {}),
        }
        for a in plan.actions
        if a.needs_rederivation
    ]
    for item in queued:
        q[str(item["record_id"])] = item  # type: ignore[assignment]  # CI-GREEN: pre-existing typing debt
    for a in plan.actions:
        if a.action == "unbind_and_hide":
            q.pop(a.record_id, None)
    man = manifest(
        plan,
        manifest_id=manifest_id,
        scope=OwnerScope(tenant=ns, owner=ns),
        erased_at=_aware(eng._clock()),
        requested_by=actor,
        reason_code=_reason_code(actor, reason),
    ).model_copy(update={"purge_job_id": f"purge:{manifest_id}"})
    hidden_ids = sorted(plan.hidden - plan.erased)
    # The manifest's native records fold deletes erased rows immediately. Tombstone
    # any intake identities while their source's immutable write ID is still
    # available; the later hard-forget pass remains idempotent for other callers.
    ledger = intake_ledger_of(storage)
    if ledger is not None:
        seed_claim = _unmapped_message_claim(record)
        await ledger.tombstone_records([record_id, *dropped])
        await ledger.tombstone_unmapped_messages(
            ns, [*([seed_claim] if seed_claim is not None else []), *dropped_claims]
        )
    await _marker(
        eng,
        ns,
        {
            "marker": MARKER_MANIFEST,
            "manifest": man.model_dump(mode="json"),
            "hidden": hidden_ids,
            "queue": queued,
        },
    )
    # The manifest has made the correction invisible. Append any narrowly
    # proven predecessor restoration before hard-forget redacts its proof event.
    witness = (
        _correction_witness(record)
        if record is not None
        else await _erased_correction_witness(storage, ns, record_id)
    )
    await close_unsupported(eng, storage, ns, record_id)
    if witness is not None:
        await _restore_erased_correction(eng, storage, ns, witness)
    await _resume_restored_correction_edges(eng, storage, ns, record_id)
    from memspine.trust.claim_disputes import reconcile_after_removal  # lazy: no import cycle

    # the rival of a flagged fact may be gone (ADR-103); an ending or reader note may be stale too
    await reconcile_after_removal(eng, storage, ns)  # ends with settle_disputes
    by_action: dict[str, int] = {}
    for a in plan.actions:
        by_action[a.action] = by_action.get(a.action, 0) + 1
    if tap.enabled():
        tap.event(
            "trust.erasure.plan",
            manifest=manifest_id,
            erased=len(plan.erased),
            dependants=by_action,
            hidden=len(hidden_ids),
            queued=len(queued),
            generation=generation,
            lineage_table=bool(eng._config().write.lineage_table),
        )
    await eng._forget_many(storage, ns, [record_id], True)
    if dropped:
        await eng._forget_many(storage, ns, dropped, True)
        # The opt-in drops the dropped rows' lineage too; a sourceless dependant redacted
        # by default keeps its id-only lineage edges (the tombstone the owner asked for).
        unlinked = [rid for rid in dropped if rid not in orphaned]
        if unlinked:
            gone = await storage.lineage_parents(unlinked)
            gone_kids = await storage.lineage_children(unlinked)
            edges = [e for es in (*gone.values(), *gone_kids.values()) for e in es]
            if edges:
                await storage.delete_lineage(edges)
        if tap.enabled():
            tap.event(
                "trust.erasure.redact_hidden",
                manifest=manifest_id,
                dropped=len(dropped),
                no_source=len(orphaned),
            )
    keep_lineage = str(reason or "").startswith("retention")  # expiry keeps lineage (ER-27)
    if eng._config().write.lineage_table and plan.edges_to_remove and not keep_lineage:
        await storage.delete_lineage(plan.edges_to_remove)
    purges: dict[str, dict[str, Any]] = eng.__dict__.setdefault("_erasure_purges", {})
    purges[manifest_id] = {
        "state": "pending",
        "namespace": ns,
        "generation": generation,
        "erased": sorted(plan.erased),
        "hidden": hidden_ids,
        "done": 0,
        "total": 0,
    }
    return manifest_id, texts, sorted(plan.erased), hidden_ids


async def _finish_forget(
    eng: Any,
    ns: str,
    completion: tuple[str, list[str], list[str], list[str]],
    *,
    actor: str,
    reason: str | None,
) -> None:
    """Run the existing post-lock audit and projector purge."""
    manifest_id, texts, erased_ids, hidden_ids = completion
    await eng._audit_action(
        "forget",
        ns,
        [*erased_ids, *hidden_ids],
        actor=actor,
        reason=reason,
        hard=True,
    )
    await _run_purge(eng, manifest_id, texts)
