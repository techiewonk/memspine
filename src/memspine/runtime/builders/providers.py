"""Building one configured provider: descriptor, settings, context and checks."""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import sys
import threading
from collections.abc import Mapping
from typing import Any

from memspine.config.schema import MemspineConfig
from memspine.exceptions import ConfigError, MissingServiceError
from memspine.providers.contexts import SharedBuildContext, VectorBuildContext
from memspine.providers.contracts import BuildResult, ProviderRef, ResourceRef, StorageBuildResult
from memspine.providers.lifecycle import ResourceOwnershipError
from memspine.providers.placement import host_base_path, storage_placement
from memspine.providers.registry import VECTOR_STORES as PROVIDER_VECTOR_STORES
from memspine.providers.registry import ProviderDescriptor, get_registry, validate_settings
from memspine.runtime.builders.types import Wiring
from memspine.services.cache.base import KVCache
from memspine.services.documents.base import DocumentStore
from memspine.services.embedding.base import EmbeddingService
from memspine.services.extraction.base import ExtractionModels
from memspine.services.graph.base import GraphStore
from memspine.services.lexical.base import LexicalStore
from memspine.services.llm.base import LLMService
from memspine.services.rerank.base import Reranker
from memspine.services.storage.records_port import RecordsStore
from memspine.services.vector.base import VectorStore


def _descriptor(registry: Any, name: str, path: str) -> ProviderDescriptor:
    try:
        registry = get_registry(registry.kind)
        descriptor = registry.get(name)
    except Exception as exc:
        raise ConfigError(f"unknown provider at {path}: {name!r}") from exc
    if not isinstance(descriptor, ProviderDescriptor):
        raise ConfigError(f"provider {path}={name!r} is not registered as a typed provider")
    return descriptor


def _settings(descriptor: ProviderDescriptor, raw: Any) -> Any:
    return validate_settings(descriptor, raw if isinstance(raw, Mapping) else {})


def prewarm_provider_imports(config: MemspineConfig) -> threading.Thread | None:
    """PA-046: import the selected providers' declared ``prewarm_modules`` on a daemon
    thread, so a slow third-party import overlaps the rest of startup.

    Best effort only: an unknown provider, a missing package or an import error is left
    for the provider build to report through its normal (Missing)ServiceError path.
    Returns the thread (None when there is nothing to import) for tests.
    """
    selected = (
        (PROVIDER_VECTOR_STORES, config.storage.vector.provider, "storage.vector.provider"),
    )
    modules: list[str] = []
    for registry, name, path in selected:
        try:
            descriptor = _descriptor(registry, name, path)
        except ConfigError:
            continue
        modules.extend(
            module
            for module in descriptor.prewarm_modules
            if module not in sys.modules and importlib.util.find_spec(module) is not None
        )
    if not modules:
        return None

    def _import_all() -> None:
        for module in modules:
            try:
                importlib.import_module(module)
            except Exception:
                # Best effort: the provider build reports the real import error.
                return

    thread = threading.Thread(target=_import_all, name="memspine-prewarm", daemon=True)
    thread.start()
    return thread


def _owner_id(config: MemspineConfig, wiring: Wiring | None = None) -> str:
    return (
        config.deployment.id or (wiring.owner_id if wiring is not None else None) or "pending-owner"
    )


def _storage_placement(config: MemspineConfig, wiring: Wiring | None) -> Any:
    return storage_placement(config, _owner_id(config, wiring))


async def _build_provider(
    wiring: Wiring,
    descriptor: ProviderDescriptor,
    settings: Any,
    context: Any,
    *,
    result_key: str | None = None,
) -> BuildResult[Any]:
    """Run a typed builder under the configured startup deadline."""
    if descriptor.requires_deployment_id and not wiring.explicit_owner_id:
        raise ConfigError(
            f"deployment.id is required by shared provider "
            f"{descriptor.ref.category}.{descriptor.ref.name}"
        )
    startup_deadline = None
    try:
        if wiring.startup_timeout_s is None:
            result = await descriptor.builder.build(settings, context)
        else:
            startup_deadline = asyncio.timeout(wiring.startup_timeout_s)
            async with startup_deadline:
                result = await descriptor.builder.build(settings, context)
    except TimeoutError:
        provider = f"{descriptor.ref.category}.{descriptor.ref.name}"
        if startup_deadline is not None and startup_deadline.expired():
            raise ConfigError(
                f"provider {provider} exceeded runtime.provider_services.startup_timeout_s"
            ) from None
        raise ConfigError(f"provider {provider} exceeded a configured operation timeout") from None
    except (ConfigError, MissingServiceError):
        raise
    except Exception as exc:
        raise ConfigError(
            f"provider {descriptor.ref.category}.{descriptor.ref.name} failed during startup "
            f"({type(exc).__name__})"
        ) from None
    if not isinstance(result, BuildResult):
        raise ConfigError(
            f"provider builder {descriptor.ref.category}.{descriptor.ref.name} "
            "did not return a BuildResult"
        )
    if not isinstance(result.provider, ProviderRef):
        raise ConfigError(
            f"provider builder {descriptor.ref.category}.{descriptor.ref.name} "
            "returned an invalid provider identity"
        )
    if result.provider != descriptor.ref:
        raise ConfigError(
            f"provider builder identity mismatch for {descriptor.ref.category}.{descriptor.ref.name}"
        )
    if not isinstance(result.effective_capabilities, frozenset) or not all(
        isinstance(capability, str) and capability for capability in result.effective_capabilities
    ):
        raise ConfigError(
            f"provider builder {descriptor.ref.category}.{descriptor.ref.name} "
            "returned invalid effective capabilities"
        )
    if not isinstance(result.resources, tuple) or not all(
        isinstance(resource, ResourceRef) for resource in result.resources
    ):
        raise ConfigError(
            f"provider builder {descriptor.ref.category}.{descriptor.ref.name} "
            "returned invalid resource ownership references"
        )
    try:
        wiring.resources.validate_references(result.resources)
    except ResourceOwnershipError:
        raise ConfigError(
            f"provider builder {descriptor.ref.category}.{descriptor.ref.name} "
            "returned an unregistered resource reference"
        ) from None
    _validate_provider_result(descriptor, result, context)
    identity = result_key or ".".join(
        (
            descriptor.ref.category,
            descriptor.ref.name,
            *(ref.resource_id for ref in result.resources),
        )
    )
    wiring.provider_results[identity] = result
    return result


_PROVIDER_BASE_CAPABILITIES: dict[str, frozenset[str]] = {
    # RM-112: a records store need not be SQL; the storage branch below checks either the SQL
    # access contract or the records port.
    "storage": frozenset(),
    "cache": frozenset({"kv", "ttl"}),
    "vector": frozenset({"vector", "namespace_filter", "erase"}),
    "graph": frozenset({"graph", "namespace_filter", "erase"}),
    "lexical": frozenset({"lexical", "namespace_filter", "erase"}),
    "documents": frozenset({"documents", "namespace_filter", "erase"}),
    "embedding": frozenset({"embedding"}),
    "llm": frozenset({"llm"}),
    "rerank": frozenset({"rerank"}),
    "extraction": frozenset({"extraction"}),
    "decider": frozenset({"decider"}),
}


def _validate_provider_result(
    descriptor: ProviderDescriptor, result: BuildResult[Any], context: Any
) -> None:
    """Check declared/effective capabilities and service ports before publishing a build.

    These are structural checks only; provider health probes and model calls run later.
    """
    category = descriptor.ref.category
    name = descriptor.ref.name
    identity = f"{category}.{name}"
    mandatory = _PROVIDER_BASE_CAPABILITIES[category]
    if not mandatory <= descriptor.declared_capabilities:
        missing = ", ".join(sorted(mandatory - descriptor.declared_capabilities))
        raise ConfigError(f"provider {identity} descriptor omits required capabilities: {missing}")
    if not mandatory <= result.effective_capabilities:
        missing = ", ".join(sorted(mandatory - result.effective_capabilities))
        raise ConfigError(f"provider {identity} build omits required capabilities: {missing}")
    if not result.effective_capabilities <= descriptor.declared_capabilities:
        extra = ", ".join(sorted(result.effective_capabilities - descriptor.declared_capabilities))
        raise ConfigError(f"provider {identity} build claims undeclared capabilities: {extra}")

    if category == "storage":
        if not isinstance(result, StorageBuildResult):
            raise ConfigError(f"provider {identity} did not expose the storage build contract")
        access = result.sql
        if access is None:
            # RM-112: a records store without SQL (MongoDB) is the whole records port; it must
            # not claim SQL, and the SQL-only features were refused in check_capabilities.
            if "sql" in descriptor.declared_capabilities | result.effective_capabilities:
                raise ConfigError(f"provider {identity} claims sql but exposes no SQL access")
            if "records" not in descriptor.declared_capabilities:
                raise ConfigError(
                    f"provider {identity} descriptor omits required capabilities: records"
                )
            if not isinstance(result.service, RecordsStore):
                raise ConfigError(f"provider {identity} service does not satisfy the records port")
            return
        if "sql" not in descriptor.declared_capabilities:
            raise ConfigError(f"provider {identity} descriptor omits required capabilities: sql")
        if (
            not callable(getattr(access, "checkpoint", None))
            or not callable(getattr(access, "acquire_sync", None))
            or not callable(getattr(access, "sync_lease", None))
            or not isinstance(getattr(access, "capabilities", None), frozenset)
            or "sql" not in access.capabilities
            or not access.capabilities <= result.effective_capabilities
            or not isinstance(getattr(access, "is_memory", None), bool)
        ):
            raise ConfigError(f"provider {identity} exposed an incomplete SQL access contract")
        from sqlalchemy.ext.asyncio import AsyncEngine

        if not isinstance(getattr(access, "engine", None), AsyncEngine):
            raise ConfigError(f"provider {identity} exposed an invalid SQL engine")
        if not isinstance(result.service, RecordsStore):
            raise ConfigError(f"provider {identity} service does not satisfy the records port")
        return

    ports: dict[str, type[Any]] = {
        "cache": KVCache,
        "vector": VectorStore,
        "graph": GraphStore,
        "lexical": LexicalStore,
        "documents": DocumentStore,
        "embedding": EmbeddingService,
        "llm": LLMService,
        "rerank": Reranker,
        "extraction": ExtractionModels,
        "decider": object,
    }
    if not isinstance(result.service, ports[category]):
        raise ConfigError(f"provider {identity} service does not satisfy its port contract")

    if category == "vector" and isinstance(context, VectorBuildContext):
        requested: set[str] = set()
        if context.versioned_spaces:
            requested.add("versioned_spaces")
        if context.quantization is not None:
            requested.add("quantization")
        missing_capabilities = requested - result.effective_capabilities
        if missing_capabilities:
            names = ", ".join(sorted(missing_capabilities))
            raise ConfigError(
                f"provider {identity} does not support requested capabilities: {names}"
            )


def memory_policy(config: MemspineConfig, memory_type: str) -> dict[str, Any]:
    mem = config.memories.get(memory_type)
    return dict(mem.policies) if mem is not None else {}


def client_is_memory(config: MemspineConfig) -> bool:
    return storage_placement(config, _owner_id(config)).in_memory


def derived_base(config: MemspineConfig) -> str:
    """Base path for the file-backed projections that live OUTSIDE the SQL
    database (LanceDB vectors, Tantivy lexical). For ``sqlite`` it is the db
    path (``<path>.lance`` etc.); for ``postgres`` it is ``deployment.data_dir/memspine``
    (ADR-081). ``:memory:`` for an in-memory records store; a ``ConfigError`` naming
    ``deployment.data_dir`` when the records store is not a file and none is set."""
    placement = storage_placement(config, _owner_id(config))
    if placement.in_memory:
        return ":memory:"
    return str(host_base_path(placement, "records", config.storage.records.provider))


def shared_build_context(config: MemspineConfig, wiring: Wiring) -> SharedBuildContext:
    """The build context every provider builder of this Engine receives (RM-78: its resource
    registry and the ``runtime.shared_resources`` pool options)."""
    shared = config.runtime.shared_resources
    return SharedBuildContext(
        wiring.resources,
        _owner_id(config, wiring),
        wiring.health_timeout_s,
        registry=wiring.registry,
        sql_pool=shared.sql,
        http_pool=shared.http,
    )
