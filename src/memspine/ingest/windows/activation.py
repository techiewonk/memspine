"""Changes the derivation policy of stored windows."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from memspine.ingest.windows.readiness import inspect_unresolved_annotations
from memspine.store.scope import validate_namespace


async def activate_derivation_policy(
    eng: Any,
    namespace: str,
    *,
    policy_revision: str,
    registry_digest: str | None,
    runner_quiesced: bool,
) -> int:
    """Explicit admin activation: commit the policy and current replay obligations together."""
    from memspine.ingest.discovery import activate_derivation_policy as activate_ledger
    from memspine.services.storage.intake_port import UnresolvedReplay, intake_ledger_of

    storage = eng._require_started()
    ns = validate_namespace(namespace)
    if not policy_revision:
        raise ValueError("policy_revision is required for activation")
    from memspine.ingest.intake import scope_key
    from memspine.schemas.steps.shared import Scope

    tenant, _, owner = ns.partition("/")
    skey = scope_key(Scope(tenant=tenant, user=owner or "~"))
    ledger = intake_ledger_of(storage)
    if ledger is None:
        raise ValueError("policy activation requires the intake ledger capability")
    candidates: list[UnresolvedReplay] = []
    pipeline = eng._windows
    if pipeline is not None:
        current = await inspect_unresolved_annotations(eng, ns)
        latest: dict[str, tuple[int, dict[str, Any] | None]] = {}
        effects = pipeline.derivation_effect_status(ns)
        contexts: dict[int, dict[str, Any]] = {}
        for effect in effects:
            artifact = effect.get("artifact")
            offset = effect.get("offset")
            context = artifact.get("window_context") if isinstance(artifact, dict) else None
            if isinstance(offset, int) and isinstance(context, dict):
                contexts[offset] = context
        for effect in effects:
            if effect.get("layer") != "unresolved" or effect.get("state") != "complete":
                continue
            offset, identity = effect.get("offset"), effect.get("identity")
            if not isinstance(offset, int) or not isinstance(identity, dict):
                continue
            sources = identity.get("sources")
            if not isinstance(sources, list):
                continue
            context = contexts.get(offset)
            for source in sources:
                if not isinstance(source, dict) or not isinstance(source.get("record_id"), str):
                    continue
                rid = source["record_id"]
                if rid not in latest or offset > latest[rid][0]:
                    latest[rid] = (offset, context if isinstance(context, dict) else None)
        seen: set[str] = set()
        for annotation in current:
            source = annotation.source
            if source.record_id in seen:
                continue
            seen.add(source.record_id)
            found = latest.get(source.record_id)
            if found is None or found[1] is None:
                continue
            offset, context = found
            assert context is not None
            candidates.append(
                UnresolvedReplay(
                    namespace=ns,
                    record_id=source.record_id,
                    source_version=source.source_version,
                    content_hash=source.content_hash,
                    effect_offset=offset,
                    window_key=context.get("window_key"),
                    session=context.get("session"),
                    conversation_id=context.get("conversation_id"),
                )
            )
    count = await activate_ledger(
        ledger,
        scope_key=skey,
        stage="window.discovery",
        policy_revision=policy_revision,
        registry_digest=registry_digest,
        activated_at=datetime.now(UTC),
        runner_quiesced=runner_quiesced,
        unresolved_namespace=ns,
        unresolved_replays=candidates,
    )
    if count and pipeline is not None:
        await pipeline.drain_activation(ns)
    return count
