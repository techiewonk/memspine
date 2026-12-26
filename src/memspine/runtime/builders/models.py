"""Builders of the language models, the decision model check and the extractor."""

from __future__ import annotations

from typing import Any, cast

from memspine.config.schema import MemspineConfig
from memspine.config.schema.model import (
    LLMSlot,
    decider_slot,
    extraction_slot,
    gliner_settings,
    llm_slots,
)
from memspine.exceptions import ConfigError, MissingServiceError
from memspine.memories.semantic.entities import LLMEntityExtractor
from memspine.observability.logging import get_logger
from memspine.prompts.registry import PromptRegistry
from memspine.providers.contexts import LLMBuildContext
from memspine.providers.contracts import BuildResult
from memspine.providers.registry import LLM_PROVIDERS as PROVIDER_LLM_PROVIDERS
from memspine.providers.registry import ProviderDescriptor
from memspine.providers.validation import llm_slot_settings
from memspine.runtime.builders.providers import (
    _build_provider,
    _descriptor,
    memory_policy,
    shared_build_context,
)
from memspine.runtime.builders.types import DecisionState, SemanticExtractor, Wiring, WiringHooks
from memspine.services.cache.base import KVCache
from memspine.services.cache.semantic import CachedExtractor
from memspine.services.llm import structured as _structured
from memspine.services.llm.base import LLMRouter, LLMService
from memspine.services.llm.escalation import EscalatingLLM, ProfiledLLM, profiled_provider_identity
from memspine.services.llm.tier_gate import TierGatedLLM, is_local_binding

_log = get_logger(__name__)


def gliner_consumers(config: MemspineConfig) -> tuple[str, ...]:
    """ADR-082: the active consumers whose slot selects ``gliner2`` (they share one pool).

    ``semantic`` / ``prepass`` are switched by ``memories.semantic.policies.entity_extraction``
    / ``write.prepass`` and need their slot; ``topic`` / ``sensitivity`` (RM-106 / RM-99) are
    on when their slot is set; ``route`` is the H24 decider."""
    active: list[str] = []
    semantic = memory_policy(config, "semantic").get("entity_extraction", "off") == "gliner"
    switched = {"semantic": semantic, "prepass": config.write.prepass == "gliner"}
    for consumer in ("semantic", "prepass", "topic", "sensitivity"):
        slot = extraction_slot(config, consumer)
        if slot is None or slot.provider != "gliner2":
            continue
        if switched.get(consumer, True):
            active.append(consumer)
    route = decider_slot(config, "route")
    if route is not None and route.provider == "gliner2":
        active.append("route")
    return tuple(active)


def llm_settings(descriptor: ProviderDescriptor, slot: Any) -> Any:
    """ADR-082: a ``model.llm.<role>`` slot's native settings plus its typed ``timeout_s``
    (the adapters' ``timeout_seconds``), validated by the selected descriptor."""
    return llm_slot_settings(descriptor, slot)


def _slot_key(slot: Any) -> tuple[Any, ...]:
    """The identity of an LLM slot's built service: provider, native settings and timeout."""
    import orjson

    return (
        slot.provider,
        orjson.dumps(dict(slot.settings), option=orjson.OPT_SORT_KEYS),
        slot.timeout_s,
    )


def _native_token_cap(slot: Any) -> int | None:
    value = slot.settings.get("max_tokens")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _thinking_capped(role: str, slot: LLMSlot, provider: LLMService) -> LLMService:
    """P-15: a slot's ``thinking`` budget (judge / reflect only, validated by the schema)."""
    if not slot.thinking:
        return provider
    from memspine.models.tiers import ROLE_CATALOGUE
    from memspine.prompts.roles import CATALOGUE_ROLE
    from memspine.services.llm.base import ThinkingCapped

    spec_tokens = {r.name: r.max_tokens for r in ROLE_CATALOGUE}
    answer = spec_tokens.get(CATALOGUE_ROLE.get(role, ""), _native_token_cap(slot) or 2048)
    return ThinkingCapped(provider, cap_tokens=slot.thinking, max_tokens=answer)


async def build_llm_router(config: MemspineConfig, hooks: WiringHooks, wiring: Wiring) -> LLMRouter:
    """Build the ``model.llm.<role>`` slots, the tiered roles and their escalation ladders."""
    providers: dict[str, LLMService] = {}
    role_configs: dict[str, Any] = llm_slots(config)
    target_services: dict[tuple[Any, ...], LLMService] = {}
    primary_builds: dict[tuple[Any, ...], BuildResult[Any]] = {}
    shared = shared_build_context(config, wiring)

    async def build_target(role: str, index: int, target: Any) -> LLMService:
        """An inline escalation target; identical targets share one service (ADR-079)."""
        key = _slot_key(target)
        existing = target_services.get(key)
        if existing is not None:
            return existing
        path = f"model.llm.{role}.escalation.targets[{index}]"
        descriptor = _descriptor(PROVIDER_LLM_PROVIDERS, target.provider, f"{path}.provider")
        typed = llm_settings(descriptor, target)
        label = f"escalation:{role}:{index}"
        built = await _build_provider(
            wiring,
            descriptor,
            typed,
            LLMBuildContext(shared, role, resource_key=f"llm.{label}"),
            result_key=f"llm.{label}",
        )
        raw_service = cast(LLMService, built.service)
        service = ProfiledLLM(
            raw_service,
            profiled_provider_identity(descriptor.ref, typed, raw_service),
        )
        target_services[key] = service
        return service

    for role, slot in role_configs.items():
        key = _slot_key(slot)
        built = primary_builds.get(key)
        if built is None:
            descriptor = _descriptor(
                PROVIDER_LLM_PROVIDERS, slot.provider, f"model.llm.{role}.provider"
            )
            typed = llm_settings(descriptor, slot)
            built = await _build_provider(
                wiring, descriptor, typed, LLMBuildContext(shared, role), result_key=f"llm.{role}"
            )
            primary_builds[key] = built
        else:
            # ADR-082 item 3 / ADR-079: roles whose slots name the same provider, settings and
            # timeout share one built service (as one named profile did); each keeps its row.
            wiring.provider_results[f"llm.{role}"] = built
        providers[role] = _thinking_capped(role, slot, cast(LLMService, built.service))
    explicit = dict(role_configs)
    resolved = None
    if config.model.placement.tiers:
        resolved = await _bind_tiered_roles(config, providers, role_configs, wiring)
    consent = config.consent
    gate_remote = consent.remote_llm_max_tier is not None
    if gate_remote:
        # Gate each candidate independently: a local primary may escalate to a remote target.
        for role, role_config in role_configs.items():
            if not is_local_binding(
                role_config.provider, role_config.settings, consent.local_hosts
            ):
                providers[role] = TierGatedLLM(providers[role], hooks.withheld_texts)
    for role, slot in explicit.items():
        policy = slot.escalation
        if policy is None:
            continue
        targets = policy.targets[: max(0, policy.max_attempts - 1)]
        names = (role, *(f"{role}.escalation.targets[{i}]" for i in range(len(targets))))
        candidates: list[LLMService] = [providers[role]]
        caps = [_native_token_cap(slot)]
        for index, target in enumerate(targets):
            candidate = await build_target(role, index, target)
            if gate_remote and not is_local_binding(
                target.provider, target.settings, consent.local_hosts
            ):
                candidate = TierGatedLLM(candidate, hooks.withheld_texts)
            candidates.append(candidate)
            caps.append(_native_token_cap(target))
        providers[role] = EscalatingLLM(role, names, tuple(candidates), policy, tuple(caps))
    router = LLMRouter(
        providers,
        structured_options={
            role: _structured.StructuredOptions(**slot.structured.model_dump())
            for role, slot in explicit.items()
        },
    )
    if resolved is not None:
        from memspine.models.resolve import report
        from memspine.prompts.roles import CATALOGUE_ROLE

        model_plan = report(resolved)
        by_catalogue: dict[str, dict[str, str]] = {}
        for role, slot in explicit.items():
            catalogue_role = CATALOGUE_ROLE.get(role)
            if catalogue_role is not None:
                model = str(slot.settings.get("model", slot.provider))
                by_catalogue.setdefault(catalogue_role, {})[role] = model
        for role_plan in model_plan["roles"]:
            slots = by_catalogue.get(role_plan["role"])
            if not slots:
                continue
            models = set(slots.values())
            role_plan.update(
                status="explicit_multiple" if len(models) > 1 else "explicit",
                model="multiple slots" if len(models) > 1 else next(iter(models)),
                device="",
                fallback="",
                slot_models=dict(sorted(slots.items())),
            )
        router.model_plan = {
            **model_plan,
            "explicit_roles": sorted(explicit),
        }
    return router


async def _bind_tiered_roles(
    config: MemspineConfig,
    providers: dict[str, LLMService],
    role_configs: dict[str, Any],
    wiring: Wiring,
) -> Any:
    """MD-01 (``model.placement.tiers``): bind every engine role no ``model.llm.<role>``
    slot covers through the tier plan. A role the plan cannot serve gets no provider, so its
    feature takes the role's fallback (L1/L3/summaries off, rules, calibrated gate) and makes
    zero model calls. Explicit ``model.llm`` slots win and are left exactly as built above."""
    from memspine.models.resolve import (
        embedder_preference,
        emit_taps,
        resolve_models,
        role_binding,
        role_config,
    )
    from memspine.models.tiers import ROLE_CATALOGUE
    from memspine.observability import tap
    from memspine.prompts.roles import CATALOGUE_ROLE
    from memspine.services.llm.base import ThinkingCapped

    explicit_roles = set(role_configs)
    explicit_catalogue_roles = {
        CATALOGUE_ROLE[role] for role in explicit_roles if role in CATALOGUE_ROLE
    }
    extra = ("extract",) if config.write.window_extract != "off" else ()
    placement = config.model.placement
    placement_config = placement.model_copy(
        update={
            "required_roles": [
                role for role in placement.required_roles if role not in explicit_catalogue_roles
            ]
        }
    )
    resolved = resolve_models(
        placement_config,
        extra_required=tuple(role for role in extra if role not in explicit_catalogue_roles),
        rerank=bool(config.model.rerank.chain),
        embedder_profile=embedder_preference(config.model.embedding.preset),
        # RM-118: plan-picked roles take their capped thinking budget from
        # ``model.placement.thinking``; the schema keeps explicit-slot roles out of it.
        thinking=placement.thinking,
    )
    resolved.check()
    spec_tokens = {r.name: r.max_tokens for r in ROLE_CATALOGUE}
    for role in sorted(CATALOGUE_ROLE):
        if role in explicit_roles:
            tap.event("models.resolve", role=role, status="explicit", source="model.llm")
            continue
        rc = role_config(resolved, role)
        if rc is None:
            continue
        descriptor = _descriptor(
            PROVIDER_LLM_PROVIDERS,
            rc.provider,
            f"model.placement.catalogue[{rc.settings['model']!r}].provider",
        )
        typed = llm_settings(descriptor, rc)
        built = await _build_provider(
            wiring,
            descriptor,
            typed,
            LLMBuildContext(
                shared_build_context(config, wiring),
                role,
            ),
            result_key=f"llm.{role}",
        )
        provider = cast(LLMService, built.service)
        b = role_binding(resolved, role)
        if b is not None and b.thinking.mode == "capped":
            provider = ThinkingCapped(
                provider,
                cap_tokens=b.thinking.cap_tokens,
                max_tokens=spec_tokens[CATALOGUE_ROLE[role]],
            )
        providers[role] = provider
        role_configs[role] = rc
    emit_taps(resolved, tuple(r for r in sorted(CATALOGUE_ROLE) if r not in explicit_roles))
    return resolved


def check_decision_provider(config: MemspineConfig) -> DecisionState:
    """H24, at ``start()``: a ``model.decider.route`` slot must be importable (D-10).

    Missing gliner2 raises ``MissingServiceError(extra="ner")``; with
    ``strict_services: false`` it logs once and the provider stays off. A route provider the
    H24 router does not implement is a config error; so is a read decider provider the I28
    decision points do not implement.
    """
    from memspine.providers.decider import (
        READ_DECIDER_PROVIDERS,
        ROUTE_DECIDER_PROVIDERS,
        check_change_decider,
    )

    read = decider_slot(config, "read")
    if read is not None and read.provider not in READ_DECIDER_PROVIDERS:
        raise ConfigError(
            f"model.decider.read provider {read.provider!r} is not implemented for the read "
            f"path (valid: {', '.join(sorted(READ_DECIDER_PROVIDERS))})"
        )
    change = decider_slot(config, "change")
    if change is not None:
        check_change_decider(change)
    route = decider_slot(config, "route")
    if route is None:
        return DecisionState(off=False)
    if route.provider not in ROUTE_DECIDER_PROVIDERS:
        raise ConfigError(
            f"model.decider.route provider {route.provider!r} is not implemented for H24 mode "
            f"routing (valid: {', '.join(sorted(ROUTE_DECIDER_PROVIDERS))})"
        )
    from memspine.services.decider.gliner2 import auto_extractor_class

    try:
        auto_extractor_class()
    except MissingServiceError:
        if config.strict_services:
            raise
        _log.warning(
            "service.missing_ignored",
            detail="strict_services=false: decision provider off, read planner uses rules",
            service="gliner2 decision provider",
            extra="ner",
        )
        return DecisionState(off=True)
    return DecisionState(off=False)


def build_extractor(
    config: MemspineConfig,
    llm: LLMRouter,
    prompts: PromptRegistry,
    cache: KVCache,
    wiring: Wiring,
) -> SemanticExtractor:
    """Entity extraction provider (D-28): off (default) | llm | gliner."""
    mode = str(memory_policy(config, "semantic").get("entity_extraction", "off"))
    if mode == "off":
        return SemanticExtractor(None)
    if mode == "llm":
        # E3 extraction cache: keyed by (prompt version x content hash), so
        # a prompt upgrade cleanly invalidates (N7).
        wiring.cached_extractor = CachedExtractor(
            LLMEntityExtractor(llm.for_role("extract"), prompts.for_role("extract")),
            cache,
        )
        return SemanticExtractor(wiring.cached_extractor)
    if mode == "gliner":
        from memspine.memories.semantic.entities import (
            GlinerEntityExtractor,
            GlinerFactEntityExtractor,
        )

        if wiring.gliner_pool is None:
            raise ConfigError("semantic GLiNER extraction needs model.extraction.semantic")
        settings = gliner_settings(config, "semantic")
        # DS-18: opt-in grounded fact candidates for the rules-only window path.
        if memory_policy(config, "semantic").get("grounded_facts", "off") == "gliner":
            return SemanticExtractor(GlinerFactEntityExtractor(wiring.gliner_pool, settings))
        return SemanticExtractor(GlinerEntityExtractor(wiring.gliner_pool, settings))
    raise ConfigError(
        f"unknown memories.semantic.policies.entity_extraction {mode!r} (valid: off, llm, gliner)"
    )
