"""The dependency-injection container (F-08; RESTRUCTURE section 1, ARCHITECTURE section 8).

The engine used to wire its own services in ``Engine._start_inner``. The builders now live here
as :mod:`dishka` providers, in three scopes:

``APP``      long-lived services, built once per engine start and finalised at ``stop``: the
             resolved config, secrets, storage, the KV cache, the embedder, the vector / lexical /
             graph stores, the LLM router, the prompt registry, the task runner.
``JOB``      one background job: a fresh :class:`PipelineContext` (the derivation context a
             pipeline run receives).
``REQUEST``  one read or write call: a fresh :class:`RequestState` for the call's scope / viewer.

Infrastructure services resolve through central provider descriptors. Each descriptor validates
strict settings, declares dependencies and capabilities, and constructs a typed service with a
category-specific context. :class:`Wiring` owns SQL access, lifecycle resources and build results;
engine callbacks arrive through :class:`WiringHooks`. The engine requests services in dependency
order, and optional providers are acquired only when their features are enabled.

``make_container`` passes ``lock_factory=None``: the container takes no lock of its own (a
resolution never runs a model call, and RESTRUCTURE section 4 keeps model calls out of locks).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast

from dishka import AsyncContainer, Provider, make_async_container

from memspine.clients.postgres.sync import open_dbapi_connection
from memspine.clients.sqlite.files import file_connection, open_file_connection
from memspine.clients.sqlite.sync import memory_sync_engine, sqlite_sync_engine
from memspine.config.loader import ResolvedConfig, default_template, load_config
from memspine.config.schema import MemspineConfig
from memspine.config.schema.base import ConfigInputError
from memspine.config.schema.root import freeze_effective_config
from memspine.core.registry import SERVICE_EXTRAS, dependency_closure, missing_services
from memspine.exceptions import ConfigError, MissingServiceError
from memspine.ingest import windows as _ingest_windows
from memspine.memories.semantic.write_pipeline import (
    GraphWritePipeline,
    cardinality_map,
    extraction_rounds,
)
from memspine.observability.logging import get_logger
from memspine.observability.tap_report import configure_sqlite_reader
from memspine.observability.tap_sinks import configure_sqlite_opener
from memspine.plugins import enable as enable_plugins
from memspine.prompts.registry import PromptRegistry
from memspine.providers.contexts import ExtractionBuildContext
from memspine.providers.lifecycle import ProviderLifecycleManager
from memspine.providers.locality import validate_deployment_locality
from memspine.providers.records_features import validate_records_features
from memspine.providers.registry import EXTRACTORS as PROVIDER_EXTRACTORS
from memspine.providers.shared import ResourceRegistry, RetentionPolicy, shared_registry
from memspine.providers.validation import validate_providers
from memspine.runtime.builders.models import (
    build_extractor,
    build_llm_router,
    check_decision_provider,
    gliner_consumers,
)
from memspine.runtime.builders.outbox import build_outbox, build_runner, make_outbox_runner
from memspine.runtime.builders.providers import (
    _build_provider,
    _descriptor,
    _settings,
    client_is_memory,
    derived_base,
    memory_policy,
    prewarm_provider_imports,
    shared_build_context,
)
from memspine.runtime.builders.stores import (
    build_cache,
    build_documents,
    build_graph_store,
    build_lexical_store,
    build_storage,
    build_vector_store,
    index_text_of,
    lexical_projector_name,
    lexical_variant,
    preflight_projection_bindings,
    provide_embedder,
    resolve_graph_pin,
)
from memspine.runtime.builders.types import (
    Capabilities,
    DecisionState,
    EngineSpec,
    JobInfo,
    JobState,
    MemScope,
    OutboxHandle,
    RequestInfo,
    RequestState,
    SemanticExtractor,
    SemanticWritePipeline,
    Wiring,
    WiringHooks,
)
from memspine.runtime.memory_policies import check_memory_policies
from memspine.runtime.runner import InlineRunner as OutboxRunner
from memspine.services.cache.base import KVCache
from memspine.services.documents.base import DocumentStore
from memspine.services.embedding.base import EmbeddingService
from memspine.services.extraction.base import ExtractionModels
from memspine.services.graph.base import GraphStore
from memspine.services.lexical.base import LexicalStore
from memspine.services.llm.base import LLMRouter
from memspine.services.secrets.base import SecretsService
from memspine.services.secrets.chained import ChainedSecrets
from memspine.services.secrets.env import EnvSecrets
from memspine.services.storage.records_port import RecordsStore
from memspine.services.vector.base import VectorStore
from memspine.store.leases import configure_connection_factories
from memspine.store.side_tables import configure_local_engine_factory
from memspine.workers.runner import TaskRunner

__all__ = [
    "Capabilities",
    "DecisionState",
    "EngineSpec",
    "JobInfo",
    "JobState",
    "MemScope",
    "OutboxHandle",
    "RequestInfo",
    "RequestState",
    "SemanticExtractor",
    "SemanticWritePipeline",
    "Wiring",
    "WiringHooks",
    "client_is_memory",
    "derived_base",
    "index_text_of",
    "job_scope",
    "lexical_projector_name",
    "lexical_variant",
    "make_container",
    "make_outbox_runner",
    "memory_policy",
    "preflight_projection_bindings",
    "prewarm_provider_imports",
    "request_scope",
    "resolve_graph_pin",
]

_log = get_logger(__name__)


def _standalone_sqlite_engine(path: str) -> Any:
    return (
        memory_sync_engine()
        if path == ":memory:"
        else sqlite_sync_engine(path, busy_timeout_s=10.0)
    )


# RM-113: the composition root lends client-owned construction callables to lower layers.
configure_connection_factories(sqlite=open_file_connection, postgres=open_dbapi_connection)


configure_local_engine_factory(_standalone_sqlite_engine)


configure_sqlite_opener(open_file_connection)


configure_sqlite_reader(file_connection)


def _as_options_dict(raw: Any) -> dict[str, object] | None:
    """Policy sub-blocks arrive as plain config dicts; anything else is a typo
    the policy's own extra='forbid' validation will surface."""
    return dict(raw) if isinstance(raw, dict) else None


def build_secrets(spec: EngineSpec) -> SecretsService:
    """Bootstrap-phase secrets resolver (D-22). Selected by the env var
    ``MEMSPINE_SECRETS_BACKEND`` — NOT config, because secrets resolve
    *before* ``MemspineConfig`` exists (the chicken-and-egg the two-phase
    bootstrap avoids). ``env`` (default) is the zero-cloud ``EnvSecrets``;
    ``aws`` chains env/.env first, then AWS Secrets Manager, so local dev
    never needs credentials and a locally-set value always wins."""
    backend = os.environ.get("MEMSPINE_SECRETS_BACKEND", "env").strip().lower()
    env_secrets = EnvSecrets(dotenv_path=spec.dotenv_path)
    if backend == "env":
        return env_secrets
    if backend == "aws":
        from memspine.clients.aws import AwsConnector
        from memspine.services.secrets.aws import AwsSecrets, secrets_manager_spec

        # Bootstrap phase 1 (no event loop yet): open synchronously. Creating the client
        # opens no connection; it lives as long as the resolver (the process).
        connector = AwsConnector(secrets_manager_spec())
        connector.open_blocking()
        return ChainedSecrets(env_secrets, AwsSecrets(client=connector.handle))
    raise ConfigError(f"unknown MEMSPINE_SECRETS_BACKEND {backend!r} (valid: env, aws)")


def resolve_config(spec: EngineSpec, secrets: SecretsService) -> ResolvedConfig:
    if spec.config is not None:
        try:
            config = freeze_effective_config(spec.config)
        except ConfigInputError as exc:
            raise ConfigError(f"invalid configuration: {exc}") from None
        # RM-155: load_config validates the selected providers; a prebuilt config is checked here.
        check_memory_policies(config)
        validate_providers(config)
        return ResolvedConfig(config=config)
    resolved = load_config(
        template=default_template(spec.template, spec.user_config, spec.overrides),
        user_config=spec.user_config,
        env=os.environ,
        overrides=spec.overrides,
        secret_resolver=secrets.get,
    )
    try:
        config = freeze_effective_config(resolved.config)
    except ConfigInputError as exc:
        raise ConfigError(f"invalid configuration: {exc}") from None
    return ResolvedConfig(config=config, sources=dict(resolved.sources))


def config_of(resolved: ResolvedConfig) -> MemspineConfig:
    return resolved.config


#: Services the Phase-0 engine always constructs (core install, D-03).
_CORE_SERVICES = frozenset({"storage", "secrets"})


def check_capabilities(config: MemspineConfig) -> Capabilities:
    """Validate the combination (C1b) + required services (D-10), then enable the pinned
    plug-ins (MOD-02; empty ``plugins:`` = nothing happens)."""
    enabled, auto_enabled = dependency_closure(config.enabled_memories())
    gaps = missing_services(enabled, set(_CORE_SERVICES))
    if gaps:
        mem_type, services = next(iter(sorted(gaps.items())))
        service = sorted(services)[0]
        if config.strict_services:
            raise MissingServiceError(service, SERVICE_EXTRAS.get(service))
        _log.warning(
            "service.missing_ignored",
            detail="strict_services=false: engine starts degraded (D-10)",
            gaps={k: sorted(v) for k, v in gaps.items()},
            first_missing=f"{mem_type} needs {service}",
        )
    # ADR-093: cache-only ONNX weights must already be fetched (no download during a request).
    from memspine.runtime.model_weights import check_model_weights

    check_model_weights(config)
    enable_plugins(config.plugins)
    # ADR-081 WP6: deployment.locality and data_dir rules, before any provider opens.
    validate_deployment_locality(config, enabled=enabled)
    # RM-112: features that need a SQL records store, refused for one without SQL (MongoDB).
    validate_records_features(config, enabled=enabled)
    return Capabilities(enabled=enabled, auto_enabled=auto_enabled)


def retention_policy(config: MemspineConfig) -> RetentionPolicy:
    """RM-78: the weight retention this config asks of its resource registry."""
    shared = config.runtime.shared_resources
    return RetentionPolicy(
        keep_warm=shared.keep_warm,
        idle_ttl_s=shared.idle_ttl_s,
        memory_budget_mb=shared.memory_budget_mb,
        max_models_per_category=shared.max_models_per_category,
    )


async def wiring_of(config: MemspineConfig, _caps: Capabilities) -> AsyncIterator[Wiring]:
    timeouts = config.runtime.provider_services
    private = config.runtime.shared_resources.scope == "engine"
    registry = ResourceRegistry() if private else shared_registry()
    wiring = Wiring(
        resources=ProviderLifecycleManager(close_timeout_s=timeouts.close_timeout_s),
        health_timeout_s=timeouts.health_timeout_s,
        startup_timeout_s=timeouts.startup_timeout_s,
        owner_id=config.deployment.id,
        explicit_owner_id=config.deployment.id is not None,
        registry=registry,
        retention_token=registry.add_retention(retention_policy(config)),
        private_registry=private,
    )
    try:
        if gliner_consumers(config):
            # RM-113: the model.extraction descriptor builds the ONE pool every GLiNER consumer
            # leases (ADR-082 item 4: weights keyed without per-consumer fields, so consumers
            # naming one checkpoint share one load) and registers its close.
            descriptor = _descriptor(
                PROVIDER_EXTRACTORS, "gliner2", "model.placement.max_loaded_models"
            )
            settings = _settings(
                descriptor, {"max_models": config.model.placement.max_loaded_models}
            )
            built = await _build_provider(
                wiring,
                descriptor,
                settings,
                ExtractionBuildContext(shared_build_context(config, wiring)),
                result_key="extraction.gliner2",
            )
            wiring.gliner_pool = cast(ExtractionModels, built.service)
        yield wiring
    finally:
        try:
            await wiring.close_clients()
        finally:
            await wiring.release_registry()


async def provide_llm_router(
    config: MemspineConfig, hooks: WiringHooks, _caps: Capabilities, wiring: Wiring
) -> LLMRouter:
    return await build_llm_router(config, hooks, wiring)


def build_prompts(config: MemspineConfig) -> PromptRegistry:
    # Prompt pack resolution (§4 step 2, D-43): defaults + config overrides.
    return PromptRegistry(
        overrides=config.prompts.overrides,
        partials=config.prompts.partials,
        selection=config.prompts.selection,
        layout_partials=config.prompts.layout_partials,
    )


def build_write_pipeline(
    config: MemspineConfig, llm: LLMRouter, hooks: WiringHooks
) -> SemanticWritePipeline:
    """C3 synchronous graphiti write pipeline for the semantic door.

    Active only when ``memories.semantic.policies.write_pipeline == "graph"``
    AND an ``extract_edges`` role is bound — otherwise None (single-pass,
    byte-identical to v0.1). Edges are written through the M4/M5 ladder, so
    edge invalidation reuses the conflict machinery (ADR-026)."""
    sem = memory_policy(config, "semantic")
    if sem.get("write_pipeline", "single") != "graph":
        return SemanticWritePipeline(None)
    if "extract_edges" not in llm.roles:
        return SemanticWritePipeline(None)
    if hooks.edge_extract_callable is None:
        raise ConfigError("the graph write pipeline needs the edge_extract_callable wiring hook")
    return SemanticWritePipeline(
        GraphWritePipeline(
            hooks.edge_extract_callable(extraction_rounds(sem)),
            protected_keys=config.firewall.protected_keys,
            cardinality=cardinality_map(
                (_as_options_dict(sem.get("extract_graph")) or {}).get("cardinality")
            ),
        )
    )


def _window_outbox(eng: Any, config: MemspineConfig) -> OutboxRunner:
    """The factory ``ingest.windows`` calls for ``workers.outbox`` (it cannot import runtime)."""
    return make_outbox_runner(
        config,
        eng._sql,
        eng._provider_resources,
        eng._namespace_lock,
        storage=eng._storage,
    )


_ingest_windows.register_outbox_factory(_window_outbox)


def build_job_state(info: JobInfo, hooks: WiringHooks) -> JobState:
    if hooks.pipeline_ctx is None:
        raise ConfigError("a job scope needs the pipeline_ctx wiring hook")
    return JobState(info=info, context=hooks.pipeline_ctx())


def build_request_state(info: RequestInfo) -> RequestState:
    return RequestState(request_id=uuid.uuid4().hex, info=info)


def _provider() -> Provider:
    p = Provider(scope=MemScope.APP)
    p.provide(build_secrets, provides=SecretsService)
    p.provide(resolve_config, provides=ResolvedConfig)
    p.provide(config_of, provides=MemspineConfig)
    p.provide(check_capabilities, provides=Capabilities)
    p.provide(wiring_of, provides=Wiring)
    p.provide(build_storage, provides=RecordsStore)
    p.provide(build_cache, provides=KVCache)
    p.provide(provide_embedder, provides=EmbeddingService)
    p.provide(build_vector_store, provides=VectorStore)
    p.provide(build_lexical_store, provides=LexicalStore)
    p.provide(build_graph_store, provides=GraphStore)
    p.provide(build_documents, provides=DocumentStore)
    p.provide(provide_llm_router, provides=LLMRouter)
    p.provide(check_decision_provider, provides=DecisionState)
    p.provide(build_prompts, provides=PromptRegistry)
    p.provide(build_extractor, provides=SemanticExtractor)
    p.provide(build_write_pipeline, provides=SemanticWritePipeline)
    p.provide(build_runner, provides=TaskRunner)
    p.provide(build_outbox, provides=OutboxHandle)
    p.provide(build_job_state, scope=MemScope.JOB, provides=JobState)
    p.provide(build_request_state, scope=MemScope.REQUEST, provides=RequestState)
    return p


def _context_provider() -> Provider:
    p = Provider()
    p.from_context(provides=EngineSpec, scope=MemScope.APP)
    p.from_context(provides=WiringHooks, scope=MemScope.APP)
    p.from_context(provides=JobInfo, scope=MemScope.JOB)
    p.from_context(provides=RequestInfo, scope=MemScope.REQUEST)
    return p


def make_container(
    config: MemspineConfig | EngineSpec | None = None,
    *,
    hooks: WiringHooks | None = None,
) -> AsyncContainer:
    """The async container for one engine start.

    ``config`` is a ready :class:`MemspineConfig`, an :class:`EngineSpec` (template / user config /
    overrides, the two-phase bootstrap) or None (the defaults). Nothing is built until a service is
    asked for; closing the container finalises what was built.
    """
    spec = (
        config
        if isinstance(config, EngineSpec)
        else EngineSpec(config=config)
        if config is not None
        else EngineSpec()
    )
    return make_async_container(
        _provider(),
        _context_provider(),
        scopes=MemScope,
        context={EngineSpec: spec, WiringHooks: hooks or WiringHooks()},
        lock_factory=None,
    )


@asynccontextmanager
async def job_scope(
    container: AsyncContainer, info: JobInfo | None = None
) -> AsyncIterator[AsyncContainer]:
    """Enter the JOB scope: ``JobState`` (a fresh derivation context) is built per entry."""
    async with container(context={JobInfo: info or JobInfo()}, scope=MemScope.JOB) as job:
        yield job


@asynccontextmanager
async def request_scope(
    container: AsyncContainer, info: RequestInfo | None = None
) -> AsyncIterator[AsyncContainer]:
    """Enter the REQUEST scope: ``RequestState`` is built fresh per entry."""
    context = {RequestInfo: info or RequestInfo()}
    async with container(context=context, scope=MemScope.REQUEST) as req:
        yield req
