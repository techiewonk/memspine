"""Wires the window pipeline: extractor, stages and the durable outbox."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, cast

from memspine.config.schema import MemspineConfig
from memspine.core.window import WindowSettings
from memspine.derive.information.check.grounding_stage import build_grounding_stage
from memspine.derive.information.envelope.envelope_compiler import EnvelopeCompiler
from memspine.derive.information.envelope.items import ItemValidator, RepairAsk
from memspine.derive.information.extract.known_sources import prepass_known, resolver_known
from memspine.derive.information.extract.prepass import Prepass, prepass_stage
from memspine.derive.information.extract.prompt_context import PromptContextBuilder
from memspine.derive.knowledge.resolve_stage import ResolveSettings, build_resolve_stage
from memspine.derive.run.failure_ledger import FailureLedger, FailureLedgerPort
from memspine.derive.run.segmenter import SegmentationSettings
from memspine.exceptions import ConfigError
from memspine.ingest.windows.compensation import _mark_disputed, _remove_window_derived
from memspine.ingest.windows.sources import (
    _decide_change,
    _known_from_store,
    _live_claims,
    _load_source_record,
    _resolver_claims,
)
from memspine.observability.logging import get_logger
from memspine.prompts.structured import STRUCTURED_PROMPT_ID, STRUCTURED_VERSION
from memspine.schemas.durable.common import OwnerScope
from memspine.store.records import MemoryRecord
from memspine.workers.windows import (
    SECTION_MODES,
    EnvelopeWrite,
    PromptWindowExtractor,
    WindowPipeline,
)

_log = get_logger(__name__)

#: F-04: builds the durable outbox runner for ``workers.outbox``. ``ingest`` sits below ``runtime``,
#: so it cannot import the builder; ``memspine.runtime.container`` registers it when it is imported.
OutboxFactory = Callable[[Any, MemspineConfig], Any]


_outbox_factory: OutboxFactory | None = None


def register_outbox_factory(factory: OutboxFactory | None) -> None:
    global _outbox_factory
    _outbox_factory = factory


def _build_windows(eng: Any, config: MemspineConfig) -> WindowPipeline | None:
    """``write.window_extract``: the window manager, or None when off. Hard-fails at start
    (D-10) when the layers it needs are missing, never silently at the first write."""
    mode = config.write.window_extract
    if mode == "off":
        return None
    no_model = eng._llm is None or eng._prompts is None or "window_extract" not in eng._llm.roles
    rule_only = bool(no_model and config.write.online_extractor)
    if no_model and not rule_only:
        raise ConfigError(
            f"write.window_extract={mode!r} needs an LLM role: set model.llm.window_extract"
        )
    if rule_only and mode != "facts":
        raise ConfigError(
            "the non-generative online extractor supports write.window_extract='facts'; "
            "graph mentions require the GLiNER annotation stage and summaries are separate"
        )
    if eng._semantic is None or eng._episodic is None:
        raise ConfigError(
            f"write.window_extract={mode!r} needs memories.episodic and memories.semantic "
            "enabled (turns are episodic, facts land in the semantic layer)"
        )
    sections = SECTION_MODES[mode]
    role = config.model.llm.get("window_extract")
    storage = eng._storage
    assert storage is not None  # built in start() before the memory types
    asynchronous = config.write.window_async
    # runtime.container.client_is_memory, inlined: ingest sits below runtime
    if asynchronous and eng._sql is not None and eng._sql.is_memory:
        # Like the sleep scheduler: one shared connection, no WAL, so a background call
        # would collide with foreground writes ("table is locked"). Batch mode instead.
        _log.warning(
            "window.async_disabled_on_memory_db",
            detail="write.window_async ignored for in-memory SQL storage; "
            "call flush_windows() (sleep() and close_session() do)",
        )
        asynchronous = False
    outbox = None
    if config.workers.outbox:
        if _outbox_factory is None:
            raise ConfigError("workers.outbox=true but no outbox factory is registered")
        outbox = _outbox_factory(eng, config)
    envelope = _envelope_write(eng, config) if "facts" in sections and not rule_only else None
    # Keep recovery of previously accepted receipts available after the flag
    # turns off. Preparation in either extraction mode must not run the mutating
    # resolver stage; accepted canonical writes carry the projection contract.
    _resolve_stage(eng, config)
    pre = _prepass(eng, config)
    resolve = getattr(eng, "_entity_resolve_stage", None)
    context_builder = PromptContextBuilder(
        _known_from_store(eng, config.write.prompt_known_cap),
        cap=config.write.prompt_known_cap,
        context_turns=config.write.prompt_context_turns,
        prepass=prepass_known(pre) if pre is not None else None,
        resolver=resolver_known(resolve) if config.write.resolver and resolve else None,
    )

    async def source_record(record_id: str) -> MemoryRecord | None:
        """Load retained source text in its canonical, usable representation.

        Cold-tier compression is lossless storage encoding. Background work may
        resume after the source became cold, so grounding must never interpret
        the materialized row's empty compressed placeholder as source text.
        """
        return await _load_source_record(storage, eng._inflate, record_id)

    class _RuleOnlyExtractor:
        identity = "personal-rules:1"

        async def __call__(self, sections: Any, variables: Any) -> dict[str, Any]:
            raise AssertionError("rule-only extraction never calls a model adapter")

    extractor = (
        _RuleOnlyExtractor()
        if rule_only
        else PromptWindowExtractor(
            eng._llm.for_role("window_extract"),
            eng._prompts.for_role("window_extract"),
            str(role.settings.get("model", "")) if role is not None else "",
            partial=eng._prompts.partial,
            use_schema=config.write.prompt_schema == "auto",
        )
    )

    # BI-06: a configured local extractor may opt into grounded fact candidates.
    # The ordinary semantic LLM extractor intentionally does not implement this
    # method, so rule-only mode can never fall back to generation.
    configured_fact_extractor = None
    semantic_store = getattr(eng, "_semantic", None)
    configured_semantic = getattr(semantic_store, "_extractor", None)
    extract_grounded = getattr(configured_semantic, "extract_grounded_facts", None)
    if callable(extract_grounded) and getattr(configured_semantic, "generative", None) is False:
        grounded_method = cast(
            Callable[[MemoryRecord, OwnerScope], Awaitable[Any]], extract_grounded
        )

        class _ConfiguredNonGenerativeExtractor:
            identity = str(
                getattr(configured_semantic, "model_id", type(configured_semantic).__name__)
            )

            async def extract(self, record: MemoryRecord, scope: OwnerScope) -> Any:
                return await grounded_method(record, scope)

        configured_fact_extractor = _ConfiguredNonGenerativeExtractor()

    return WindowPipeline(
        settings=WindowSettings(
            max_turns=config.write.window_max_turns,
            max_tokens=config.write.window_max_tokens,
            topic_k=config.write.window_topic_k,
            idle_s=config.write.window_idle_s,
        ),
        sections=sections,
        extractor=extractor,
        get_record=source_record,
        deposit_fact=eng._deposit_mined_fact,
        deposit_episode=eng._deposit_window_episode if "episode" in sections else None,
        embed=eng._embedder.embed if eng._embedder is not None else None,
        lock=eng._namespace_lock,
        cache=eng._cache,
        use_cache=config.write.window_cache,
        asynchronous=asynchronous,
        on_session_closed=eng._window_session_closed,
        outbox=outbox,
        segmentation=_segmentation(config, model_batching=not rule_only),
        role_policy=config.write.role_policy,
        envelope=envelope,
        context_builder=context_builder,
        prepass=_prepass(eng, config),
        mark_disputed=_mark_disputed(eng) if config.write.integration else None,
        rule_only=rule_only,
        non_generative_extractor=configured_fact_extractor,
        remove_derived=_remove_window_derived(eng),
        list_claims=_live_claims(eng) if rule_only else None,
        list_session=storage.list_session_records,
        decide_change=_decide_change(eng),
        resolver=getattr(eng, "_entity_resolve_stage", None),
        resolver_enabled=config.write.resolver,
        list_resolver_claims=_resolver_claims(eng),
        list_namespaces=storage.list_namespaces,
    )


def _envelope_write(eng: Any, config: MemspineConfig) -> EnvelopeWrite:
    """W2-06a (the base extraction envelope): compiler, validator, one-shot repair, dead-letter list.
    The repair call uses the router-bound LLM of the extraction, so the cost ledger counts it."""
    llm = eng._llm.for_role("window_extract")
    # RM-111 WP5: the dead letters live in the storage database (encrypted with it on SQLite,
    # shared on Postgres); a ``:memory:`` store keeps them in memory.
    sql, resources = getattr(eng, "_sql", None), getattr(eng, "_provider_resources", None)
    if (
        sql is not None
        and resources is not None
        and not sql.is_memory
        and "sync_sql" in sql.capabilities
    ):
        ledger = FailureLedger(sql.sync_lease(resources, "dead_letters").engine)
    else:
        storage = eng._storage
        mongo_ledger = getattr(storage, "failure_ledger", None)
        if callable(mongo_ledger):
            ledger = mongo_ledger()
            if not isinstance(ledger, FailureLedgerPort):
                raise ConfigError("records failure_ledger does not implement the durable port")
        elif sql is not None and sql.is_memory:
            ledger = FailureLedger(":memory:")
        else:
            raise ConfigError("window extraction requires a durable records failure ledger")
    compiler = EnvelopeCompiler(prompt_hash=f"{STRUCTURED_PROMPT_ID}@{STRUCTURED_VERSION}")
    learned = None
    if config.write.learned_persist:  # FU-GAPS: the kind set and the aliases survive a restart
        from memspine.derive.information.extract.learned_state import LearnedState

        learned = LearnedState(
            lambda: eng._storage, kinds=compiler.kinds, prepass=_prepass(eng, config)
        )
    return EnvelopeWrite(
        compiler=compiler,
        validator=ItemValidator(compiler),
        repair=RepairAsk(llm, max_tokens=4096),
        ledger=ledger,
        stages=_envelope_stages(eng, config),
        report_stages=config.write.online_extractor,
        learned=learned,
    )


def _envelope_stages(eng: Any, config: MemspineConfig) -> tuple[Any, ...]:
    """W2-06c: the post-compile stage list. Each W2 package appends ONE builder line here, gated
    on its own flag (see ``derive/information/envelope/envelope_stages.py`` for the order)."""
    stages: list[Any] = []
    if config.write.temporal:  # W2-14, order 100
        from memspine.derive.information.check.temporal_stage import build_stage

        stages.append(build_stage(trust_valid_from=not config.write.stamping))
    if config.write.integration:  # W2-10 (order 400)
        stages.append(_integration_stage(eng, config))
    if config.write.grounding:
        stages.append(build_grounding_stage(eng, config))
    if config.write.coverage:  # W2-15, order 250
        stages.append(_coverage_stage(eng, config, tuple(stages)))
    pre = _prepass(eng, config)
    if pre is not None:  # W2-13: cross-check only, order 500
        stages.append(prepass_stage(pre))
    # Resolution is projected from accepted canonical writes. Running its stage
    # here would flush durable markers before the fact write is authorized.
    return tuple(stages)


def _coverage_stage(eng: Any, config: MemspineConfig, earlier: tuple[Any, ...]) -> Any:
    """W2-15: coverage check + one targeted re-extraction on the router-bound window LLM,
    inside a W2-12 cost scope (stage ``coverage_reextract``) so the ledger counts the call."""
    from contextlib import nullcontext

    from memspine.derive.information.check.coverage_stage import (
        COVERAGE_COST_STAGE,
        make_coverage_stage,
    )
    from memspine.economy import ledger as costs

    w = config.write

    def scope(namespace: str) -> Any:
        if costs.installed() is None:
            return nullcontext()
        return costs.cost_scope(namespace=namespace, layer="facts", stage=COVERAGE_COST_STAGE)

    stage = make_coverage_stage(
        eng._llm.for_role("window_extract"),
        earlier=earlier,
        threshold=w.coverage_threshold,
        max_targets=w.coverage_max_targets,
        context_lines=w.coverage_context_lines,
        known=_known_from_store(eng, w.prompt_known_cap),
        known_cap=w.prompt_known_cap,
        scope=scope,
        partial=getattr(eng._prompts, "partial", None),
    )
    eng._coverage_stage = stage  # per-window numbers for screens (``stage.stats``)
    return stage.stage()


def _integration_stage(eng: Any, config: MemspineConfig) -> Any:
    """W2-10: the integration ladder stage over the namespace's live semantic facts."""
    from memspine.derive.knowledge.integration_stage import DefaultVerdict, integration_stage

    async def list_live(namespace: str) -> Any:
        return await eng._storage.list_records(namespace, "semantic")

    return integration_stage(
        list_live,
        cardinality=config.write.integration_cardinality,
        default=DefaultVerdict(defer_without_hints=not config.write.integration_decide_unhinted),
    )


def _prepass(eng: Any, config: MemspineConfig) -> Prepass | None:
    """W2-13 (``write.prepass``): ONE pre-pass per engine, shared by the skip and the stage."""
    if config.write.prepass == "off":
        return None
    shared: Prepass | None = getattr(eng, "_window_prepass", None)
    if shared is None:
        from memspine.config.schema.model import gliner_settings

        settings = gliner_settings(config, "prepass") if config.write.prepass == "gliner" else None
        shared = Prepass(
            config.write.prepass,
            gliner_pool=getattr(eng, "_gliner_pool", None),
            gliner_settings=settings,
        )
        eng._window_prepass = shared
    return shared


async def forget_learned_aliases(eng: Any, namespace: str) -> None:
    """RM-18: forget every pre-pass alias ``namespace`` learned, in memory and, with a
    ``learned.alias.reset`` marker, for the replay at the next start. A no-op without a pre-pass."""
    pre: Prepass | None = getattr(eng, "_window_prepass", None)
    if pre is None:
        return
    from memspine.derive.information.extract.learned_state import alias_reset_event

    pre.forget(namespace)
    await eng._require_started().append_event(alias_reset_event(namespace))


def _resolve_stage(eng: Any, config: MemspineConfig) -> Any:
    """W2-09 (``write.resolver``): the resolve stage; event log and embedder bound lazily."""
    from memspine.trust.pipeline.erasure_state import visible_id

    w = config.write
    stage = build_resolve_stage(
        ResolveSettings(
            high=w.resolve_high,
            grey=w.resolve_grey,
            max_cache=w.resolve_cache,
        ),
        embed=eng._embedder.embed if eng._embedder is not None else None,
        storage=lambda: eng._storage,
        namespace_lock=lambda ns: eng._write_locks.setdefault(ns, asyncio.Lock()),
        source_visible=lambda rid: visible_id(eng, rid),
    )
    eng.__dict__["_entity_resolve_stage"] = stage
    return stage.as_stage()


def _segmentation(config: MemspineConfig, *, model_batching: bool = True) -> SegmentationSettings:
    """W2-05: The base segmenter and optional batching settings."""
    w = config.write
    return SegmentationSettings(
        gap_s=w.segment_gap_s,
        calendar_day_cut=w.segment_calendar_day_cut,
        grow_tokens=w.segment_grow_tokens,
        max_turns_cap=w.segment_max_turns,
        batch_max_tokens=w.batch_max_tokens,
        batch_max_windows=w.batch_max_windows if model_batching else 1,
        batch_max_age_s=w.batch_max_age_s,
    )
