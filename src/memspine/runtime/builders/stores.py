"""Builders of the stores: records, cache, documents, vector, lexical, graph and the embedder."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any, cast

from memspine.config.schema import MemspineConfig
from memspine.exceptions import ConfigError
from memspine.observability.logging import get_logger
from memspine.providers.contexts import (
    CacheBuildContext,
    DocumentsBuildContext,
    GraphBuildContext,
    LexicalBuildContext,
    StorageBuildContext,
    VectorBuildContext,
)
from memspine.providers.contracts import StorageBuildResult
from memspine.providers.placement import generation_component
from memspine.providers.registry import CACHE_BACKENDS as PROVIDER_CACHE_BACKENDS
from memspine.providers.registry import DOCUMENT_STORES as PROVIDER_DOCUMENT_STORES
from memspine.providers.registry import EMBEDDERS as PROVIDER_EMBEDDERS
from memspine.providers.registry import LEXICAL_INDEXES as PROVIDER_LEXICAL_INDEXES
from memspine.providers.registry import STORAGE_BACKENDS as PROVIDER_STORAGE_BACKENDS
from memspine.providers.registry import VECTOR_STORES as PROVIDER_VECTOR_STORES
from memspine.providers.registry import ProviderDescriptor
from memspine.providers.selection import ProviderSelectionError, select_provider
from memspine.runtime.builders.providers import (
    _build_provider,
    _descriptor,
    _settings,
    _storage_placement,
    client_is_memory,
    derived_base,
    memory_policy,
    shared_build_context,
)
from memspine.runtime.builders.types import Capabilities, Wiring
from memspine.services.cache.base import KVCache
from memspine.services.cache.semantic import CachedEmbedding
from memspine.services.documents.base import DocumentStore
from memspine.services.embedding.base import EmbeddingService
from memspine.services.graph.base import GraphStore
from memspine.services.lexical.base import LexicalStore
from memspine.services.storage.records_port import RecordsStore
from memspine.services.vector.base import VectorStore
from memspine.store.projections.projector import Projector, TextOf
from memspine.store.source_binding import said_by

_log = get_logger(__name__)


def lexical_variant(config: MemspineConfig) -> str:
    """N58 / N30: the lexical index variant ("" = the default index): the analyzer
    when not ``default``, and ``dates`` with ``read.lexical_dates``."""
    settings = _settings(
        _descriptor(
            PROVIDER_LEXICAL_INDEXES, config.storage.lexical.provider, "storage.lexical.provider"
        ),
        config.storage.lexical.settings,
    )
    analyzer = getattr(settings, "analyzer", "default")
    date_tokens = getattr(settings, "date_tokens", False)
    parts: list[str] = [] if analyzer == "default" else [analyzer]
    if date_tokens:
        parts.append("dates")
    return "+".join(parts)


def graph_projector(
    store: GraphStore,
    config: MemspineConfig | None = None,
    embedder: EmbeddingService | None = None,
) -> Projector:
    """The canonical graph projector (entity policy and entity embeddings from ``config``;
    none without it). RM-113 item 18: built in the composition layer, so the provider
    factories never import the associative memory type."""
    from memspine.memories.associative.entities import EntityPolicy
    from memspine.memories.associative.projector import GraphProjector

    if config is None:
        return GraphProjector(store)
    entities = EntityPolicy.from_policy(memory_policy(config, "associative").get("entity_nodes"))
    embed = embedder.embed if config.graph.entity_embeddings and embedder else None
    return GraphProjector(store, entities, embed=embed)


def index_text_of(config: MemspineConfig) -> TextOf | None:
    """ADR-109: what the search indexes read in place of a record's content (None: the content)."""
    return said_by if config.write.index_sender else None


def lexical_projector_name(config: MemspineConfig) -> str:
    """N58: ``lexical`` for the default analyzer, ``lexical:<analyzer>`` otherwise,
    so a new analyzer's index starts from offset 0 and is rebuilt from the log."""
    variant = lexical_variant(config)
    return f"lexical:{variant}" if variant else "lexical"


def rescore_settings(
    config: MemspineConfig, embedder: EmbeddingService
) -> tuple[str | None, int | None]:
    """E4 (ADR-020): resolve the effective (quantization, matryoshka_dim)
    from the embedder manifest + the ``vector.quantization`` override.

    ``auto`` reads the manifest (default embedders declare none → the exact
    float32 path); ``none`` forces off; ``int8``/``binary`` force a scheme.
    Matryoshka truncation is manifest-only and uses the smallest declared
    prefix dim (max prefilter savings; the rescore restores full precision).
    """
    manifest = embedder.manifest
    override = config.storage.vector.settings.get("quantization", "auto")
    if override == "none":
        quantization = None
    elif override in ("int8", "binary"):
        quantization = override
    elif override == "auto":
        quantization = manifest.quantization
    else:
        raise ConfigError(
            f"unknown vector.quantization {override!r} (valid: auto, none, int8, binary)"
        )
    matryoshka_dim = min(manifest.matryoshka_dims) if manifest.matryoshka_dims else None
    return quantization, matryoshka_dim


async def build_storage(config: MemspineConfig, wiring: Wiring) -> RecordsStore:
    descriptor = _descriptor(
        PROVIDER_STORAGE_BACKENDS, config.storage.records.provider, "storage.records.provider"
    )
    settings = _settings(descriptor, config.storage.records.settings)
    shared = shared_build_context(config, wiring)
    result = await _build_provider(
        wiring,
        descriptor,
        settings,
        StorageBuildContext(shared, config.event_log, data_dir=config.deployment.data_dir),
    )
    if not isinstance(result, StorageBuildResult):
        raise ConfigError(
            f"storage provider {config.storage.records.provider!r} did not expose the storage "
            "build contract"
        )
    # Engine receives only this capability, never the native client; None without SQL (RM-112).
    wiring.sql = result.sql
    wiring.records = cast(RecordsStore, result.service)
    return wiring.records


async def build_cache(config: MemspineConfig, wiring: Wiring) -> KVCache:
    descriptor = _descriptor(
        PROVIDER_CACHE_BACKENDS, config.storage.cache.provider, "storage.cache.provider"
    )
    settings = _settings(descriptor, config.storage.cache.settings)
    placement = _storage_placement(config, wiring)
    shared = shared_build_context(config, wiring)
    result = await _build_provider(
        wiring,
        descriptor,
        settings,
        CacheBuildContext(shared, placement, data_dir=config.deployment.data_dir),
    )
    return cast(KVCache, result.service)


async def build_documents(config: MemspineConfig, wiring: Wiring) -> DocumentStore:
    """ADR-081 ``storage.documents``; requested only when the slot is configured."""
    slot = config.storage.documents
    if slot is None:
        raise ConfigError("storage.documents is not configured")
    descriptor = _descriptor(PROVIDER_DOCUMENT_STORES, slot.provider, "storage.documents.provider")
    settings = _settings(descriptor, slot.settings)
    result = await _build_provider(
        wiring,
        descriptor,
        settings,
        DocumentsBuildContext(
            shared_build_context(config, wiring),
            _storage_placement(config, wiring),
            records=(config.storage.records.provider, config.storage.records.settings),
            data_dir=config.deployment.data_dir,
        ),
        result_key="documents",
    )
    return cast(DocumentStore, result.service)


def resolved_embedding(config: MemspineConfig) -> Any:
    """MD-02: ``model.embedding`` with ``model.embedding.preset`` applied (None: unchanged)."""
    cfg = config.model.embedding
    if cfg.preset is None:
        return cfg
    from memspine.models.embedding_profiles import resolve_profile
    from memspine.observability import tap

    # Provider-native options live in ``settings``.  In particular, a profile
    # can be selected while the configured provider is still the default
    # onnx provider, so read an explicit device from the raw settings map.
    configured_device = cfg.settings.get("device")
    profile = resolve_profile(
        cfg.preset,
        device=configured_device if isinstance(configured_device, str) else None,
    )
    tap.event(
        "embed.profile",
        profile=profile.name,
        model=profile.model_id,
        dim=profile.dim,
        dtype=profile.dtype,
        version_hash=profile.version_hash,
    )
    return profile.apply(cfg)


def _pin_embedding_profile(
    config: MemspineConfig,
    embedder: EmbeddingService,
    *,
    generation_id: str = "active",
) -> Any:
    """MD-02: pin the store's embedding profile at creation; refuse a different one on open."""
    cfg = config.model.embedding
    if not cfg.pin_preset:
        return None
    from memspine.models.embedding_profiles import (
        EmbeddingProfile,
        EmbeddingProfileMismatch,
        check_or_pin,
        resolve_profile,
    )
    from memspine.observability import tap

    if cfg.migrate_preset and not cfg.versioned_spaces:
        raise ConfigError(
            "model.embedding.migrate_preset needs model.embedding.versioned_spaces=true: the new "
            "preset's "
            "vectors go to a new space and the F-03 re-embed moves the old records"
        )
    effective = resolved_embedding(config)
    provider_settings = _settings(
        _descriptor(PROVIDER_EMBEDDERS, effective.provider, "model.embedding.provider"),
        effective.settings,
    )
    if cfg.preset is not None:
        profile = resolve_profile(cfg.preset, device=getattr(provider_settings, "device", None))
    else:
        eff = resolved_embedding(config)
        profile = EmbeddingProfile(
            name="config",
            provider=eff.provider,
            model_id=getattr(provider_settings, "model", embedder.embedder_id),
            dim=embedder.dim,
            dtype=getattr(provider_settings, "dtype", None) or "float32",
            query_instruction=getattr(provider_settings, "query_instruction", None),
        )
    generation_suffix = (
        "" if generation_id == "active" else f".generation-{generation_component(generation_id)}"
    )
    path = (
        None
        if client_is_memory(config)
        else f"{derived_base(config)}.embedding-profile{generation_suffix}.json"
    )
    try:
        status = check_or_pin(
            path,
            profile,
            migrate=cfg.migrate_preset,
        )
    except EmbeddingProfileMismatch:
        tap.event("embed.profile_mismatch", profile=profile.name, version_hash=profile.version_hash)
        raise
    if status == "migrated":
        tap.event("embed.profile_mismatch", profile=profile.name, migrated=True)
    return profile


async def provide_embedder(
    config: MemspineConfig, cache: KVCache, _caps: Capabilities, wiring: Wiring
) -> EmbeddingService:
    """The E3-cached embedder (the cache is the one shared KV cache, Phase 2)."""
    effective = resolved_embedding(config)
    descriptor = _descriptor(PROVIDER_EMBEDDERS, effective.provider, "model.embedding.provider")
    settings = _settings(descriptor, effective.settings)
    shared = shared_build_context(config, wiring)
    result = await _build_provider(wiring, descriptor, settings, shared, result_key="embedding")
    return CachedEmbedding(cast(EmbeddingService, result.service), cache)


async def build_vector_store(
    config: MemspineConfig, embedder: EmbeddingService, wiring: Wiring
) -> VectorStore:
    route = wiring.projection_routes.get("vectors")
    generation_id = getattr(route, "physical_generation_id", "active")
    pinned = _pin_embedding_profile(
        config, embedder, generation_id=generation_id
    )  # MD-02 (flag off: returns at once)
    quantization, matryoshka_dim = rescore_settings(config, embedder)
    wiring.rescore_active = quantization is not None or matryoshka_dim is not None
    descriptor = _descriptor(
        PROVIDER_VECTOR_STORES, config.storage.vector.provider, "storage.vector.provider"
    )
    if route is not None and descriptor.ref.name != route.provider:
        raise ConfigError("storage.vector.provider does not match its verified switch target")
    settings = _settings(descriptor, config.storage.vector.settings)
    placement = _storage_placement(config, wiring)
    effective_embedding = resolved_embedding(config)
    effective_embedding_settings = _settings(
        _descriptor(PROVIDER_EMBEDDERS, effective_embedding.provider, "model.embedding.provider"),
        effective_embedding.settings,
    )
    context = VectorBuildContext(
        shared_build_context(config, wiring),
        placement,
        embedder,
        quantization,
        matryoshka_dim,
        None if pinned is None else pinned.to_dict(),
        config.model.embedding.versioned_spaces,
        getattr(effective_embedding_settings, "query_instruction", None),
        generation_id,
        sql=wiring.sql,
    )
    result = await _build_provider(wiring, descriptor, settings, context, result_key="vector")
    return cast(VectorStore, result.service)


async def build_lexical_store(
    config: MemspineConfig, _caps: Capabilities, wiring: Wiring
) -> LexicalStore:
    descriptor = _descriptor(
        PROVIDER_LEXICAL_INDEXES, config.storage.lexical.provider, "storage.lexical.provider"
    )
    route = wiring.projection_routes.get("lexical")
    if route is not None and descriptor.ref.name != route.provider:
        raise ConfigError("storage.lexical.provider does not match its verified switch target")
    settings = _settings(descriptor, config.storage.lexical.settings)
    context = LexicalBuildContext(
        shared_build_context(config, wiring),
        _storage_placement(config, wiring),
        getattr(route, "physical_generation_id", "active"),
    )
    result = await _build_provider(wiring, descriptor, settings, context, result_key="lexical")
    return cast(LexicalStore, result.service)


_GRAPH_REQUIRED = frozenset({"graph", "namespace_filter", "erase"})


def _graph_auto_descriptor(config: MemspineConfig, wiring: Wiring) -> ProviderDescriptor:
    """What ``graph.provider`` resolves to right now (``auto``: ladybug when installed,
    else ``sql_adjacency`` on a SQLite or Postgres records store)."""
    available_capabilities = wiring.sql.capabilities if wiring.sql is not None else frozenset()
    eligible_names = frozenset({"ladybug"})
    if {"sql.sqlite", "sql.postgres"} & available_capabilities:
        eligible_names |= {"sql_adjacency"}
    try:
        selection = select_provider(
            "graph",
            config.storage.graph.provider,
            required_capabilities=_GRAPH_REQUIRED,
            preferred_names=("ladybug", "sql_adjacency"),
            eligible_names=eligible_names,
            available_capabilities=available_capabilities,
        )
    except ProviderSelectionError as exc:
        if wiring.sql is not None:
            raise
        # RM-112: never fall back to sql_adjacency on a records store without SQL.
        raise ConfigError(
            "storage.graph.provider 'auto' cannot resolve: storage.records.provider "
            f"{config.storage.records.provider!r} has no SQL, so sql_adjacency is not eligible, "
            "and ladybug is not installed (pip install memspine[graph]); choose "
            "storage.graph.provider ladybug or neo4j"
        ) from exc
    return selection.descriptor


def _graph_descriptor(config: MemspineConfig, wiring: Wiring) -> ProviderDescriptor:
    """The graph provider to build. ``auto`` is resolved once and pinned (ADR-081): with a
    pin (``wiring.graph_pin``, from the graph projector binding) the pinned provider is
    selected explicitly, and a different resolution today is recorded in
    ``wiring.provider_drift`` and logged as a required provider change, never applied."""
    pinned = wiring.graph_pin if config.storage.graph.provider == "auto" else None
    if pinned is None:
        return _graph_auto_descriptor(config, wiring)
    available_capabilities = wiring.sql.capabilities if wiring.sql is not None else frozenset()
    descriptor = select_provider(
        "graph",
        pinned,
        required_capabilities=_GRAPH_REQUIRED,
        available_capabilities=available_capabilities,
    ).descriptor
    try:
        resolved = _graph_auto_descriptor(config, wiring).ref.name
    except ProviderSelectionError:
        resolved = pinned
    if resolved != pinned and wiring.provider_drift.get("graph") != (pinned, resolved):
        wiring.provider_drift["graph"] = (pinned, resolved)
        _log.warning(
            "provider.auto_pin_drift",
            category="graph",
            pinned=pinned,
            resolved=resolved,
            action="storage.graph.provider auto stays pinned; switching needs an explicit provider change",
        )
    return descriptor


async def resolve_graph_pin(config: MemspineConfig, wiring: Wiring) -> str | None:
    """ADR-081: pin ``graph.provider: auto`` to the provider recorded in the graph projector
    binding of this deployment, or to today's resolution when there is no binding yet (the
    binding preflight then records it). Returns the pin (None when not ``auto``)."""
    if config.storage.graph.provider != "auto":
        return None
    if wiring.records is None or wiring.owner_id is None:
        raise ConfigError(
            "graph auto pinning requires a started records store and deployment identity"
        )
    bound = await wiring.records.projection_bindings().bound_provider(wiring.owner_id, "graph")
    if bound is None:
        wiring.graph_pin = _graph_auto_descriptor(config, wiring).ref.name
    else:
        wiring.graph_pin = bound
    return wiring.graph_pin


async def preflight_projection_bindings(
    config: MemspineConfig,
    wiring: Wiring,
    enabled: Collection[str],
) -> None:
    """Reject active projection target drift before constructing its providers."""
    from memspine.providers.projection_bindings import projection_target_fingerprint
    from memspine.services.storage.records_port import ProjectionTargetBinding

    if wiring.records is None or wiring.owner_id is None:
        raise ConfigError(
            "projection target preflight requires a started records store and deployment identity"
        )

    candidates: list[tuple[str, str, ProviderDescriptor, Any]] = []
    vector_descriptor = _descriptor(
        PROVIDER_VECTOR_STORES, config.storage.vector.provider, "storage.vector.provider"
    )
    candidates.append(("vectors", "vector", vector_descriptor, config.storage.vector.settings))
    if config.read.hybrid:
        lexical_descriptor = _descriptor(
            PROVIDER_LEXICAL_INDEXES,
            config.storage.lexical.provider,
            "storage.lexical.provider",
        )
        candidates.append(
            (
                lexical_projector_name(config),
                "lexical",
                lexical_descriptor,
                config.storage.lexical.settings,
            )
        )
    if "associative" in enabled:
        await resolve_graph_pin(config, wiring)  # ADR-081: auto resolves once, then pinned
        graph_descriptor = _graph_descriptor(config, wiring)
        candidates.append(("graph", "graph", graph_descriptor, config.storage.graph.settings))

    bindings: list[Any] = []
    for projector_name, category, descriptor, raw_settings in candidates:
        settings = _settings(descriptor, raw_settings)
        fingerprint = projection_target_fingerprint(
            config,
            category=category,
            provider=descriptor.ref,
            settings=settings,
            deployment_id=wiring.owner_id,
        )
        route = wiring.projection_routes.get(projector_name)
        if route is not None:
            if route.provider != descriptor.ref.name:
                raise ConfigError(
                    f"projector {projector_name!r} selected provider does not match its verified switch target"
                )
            if route.target_fingerprint != fingerprint:
                raise ConfigError(
                    f"projector {projector_name!r} settings do not match the verified switch target fingerprint"
                )
        if projector_name == "graph" and descriptor.ref.name == "neo4j" and route is None:
            # A fresh records DB cannot adopt nodes left in the deterministic
            # initial Neo4j label. The Engine checks that physical scope after
            # provider construction and only then persists its first binding.
            continue
        bindings.append(
            ProjectionTargetBinding(
                deployment_id=wiring.owner_id,
                projector_name=projector_name,
                provider=(
                    f"{descriptor.ref.category}:{descriptor.ref.name}:v{descriptor.ref.contract_version}"
                ),
                target_fingerprint=fingerprint,
                generation_id="active" if route is None else route.generation_id,
                source_provider=None if route is None else route.source_provider,
                source_target_fingerprint=(
                    None if route is None else route.source_target_fingerprint
                ),
                source_generation_id=None if route is None else route.source_generation_id,
                verified_checkpoint_seq=None if route is None else route.target_checkpoint_seq,
            )
        )

    binding_store = wiring.records.projection_bindings()
    for binding in bindings:
        await binding_store.ensure(binding)


async def build_graph_store(config: MemspineConfig, wiring: Wiring) -> GraphStore:
    return await build_graph_store_for_route(config, wiring, expected_target_fingerprint=None)


async def build_graph_store_for_route(
    config: MemspineConfig, wiring: Wiring, *, expected_target_fingerprint: str | None
) -> GraphStore:
    from memspine.providers.projection_bindings import projection_target_fingerprint

    descriptor = _graph_descriptor(config, wiring)
    route = wiring.projection_routes.get("graph")
    if route is not None and descriptor.ref.name != route.provider:
        raise ConfigError("storage.graph.provider does not match its verified switch target")
    if route is not None and descriptor.ref.name == "sql_adjacency":
        raise ConfigError(
            "controlled graph switching is unsupported for sql_adjacency because it shares the authoritative SQL database"
        )
    settings = _settings(descriptor, config.storage.graph.settings)
    if wiring.owner_id is None:
        raise ConfigError("graph generation requires a deployment owner")
    target_fingerprint = projection_target_fingerprint(
        config,
        category="graph",
        provider=descriptor.ref,
        settings=settings,
        deployment_id=wiring.owner_id,
    )
    expected = expected_target_fingerprint or (None if route is None else route.target_fingerprint)
    if expected is not None and target_fingerprint != expected:
        raise ConfigError("resolved graph endpoint differs from the certified route")
    context = GraphBuildContext(
        shared_build_context(config, wiring),
        _storage_placement(config, wiring),
        wiring.sql,
        getattr(route, "physical_generation_id", "active"),
        target_fingerprint=target_fingerprint,
    )
    result = await _build_provider(
        wiring, descriptor, settings, context, result_key="graph.primary"
    )
    return cast(GraphStore, result.service)
