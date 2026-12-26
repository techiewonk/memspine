"""Scopes and value types the engine's parts are built from."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dishka import BaseScope, new_scope

from memspine.config.schema import MemspineConfig
from memspine.derive.pipeline.stages.context import PipelineContext
from memspine.memories.semantic.entities import EntityExtractor
from memspine.memories.semantic.write_pipeline import ExtractEdges, WritePipeline
from memspine.observability.logging import get_logger
from memspine.providers.contracts import BuildResult, SqlAccess
from memspine.providers.lifecycle import ProviderLifecycleManager, ProviderResourceCleanupError
from memspine.providers.shared import ResourceRegistry, shared_registry
from memspine.runtime.runner import InlineRunner as OutboxRunner
from memspine.services.cache.semantic import CachedExtractor
from memspine.services.extraction.base import ExtractionModels
from memspine.services.storage.records_port import RecordsStore

_log = get_logger(__name__)


class MemScope(BaseScope):
    """App > job > request. ``JOB`` is entered explicitly (``job_scope``); a plain
    ``container()`` from ``APP`` goes straight to ``REQUEST``."""

    RUNTIME = new_scope("RUNTIME", skip=True)
    APP = new_scope("APP")
    JOB = new_scope("JOB", skip=True)
    REQUEST = new_scope("REQUEST")


@dataclass(frozen=True)
class EngineSpec:
    """What the engine was constructed with (the inputs of the two-phase bootstrap, D-22).

    ``config`` short-circuits the bootstrap: a ready :class:`MemspineConfig` is used as is.
    """

    template: str | None = None
    user_config: str | Path | dict[str, Any] | None = None
    dotenv_path: str | Path | None = ".env"
    overrides: dict[str, Any] = field(default_factory=dict)
    config: MemspineConfig | None = None


async def _no_withheld() -> list[str]:
    return []


@dataclass(frozen=True)
class WiringHooks:
    """The engine callbacks the builders need (so ``runtime`` never imports the engine)."""

    #: builds a fresh :class:`PipelineContext` (JOB scope; Temporal activity context factory)
    pipeline_ctx: Callable[[], PipelineContext] | None = None
    #: texts of records above the consent tier, for the tier-gated remote LLM (#50)
    withheld_texts: Callable[[], Awaitable[list[str]]] = _no_withheld
    #: ``max_rounds -> ExtractEdges``, for the graph write pipeline (C3)
    edge_extract_callable: Callable[[int], ExtractEdges] | None = None


@dataclass(frozen=True)
class Capabilities:
    """The validated memory combination (C1b): enabled types and the ones the closure added."""

    enabled: set[str]
    auto_enabled: list[str]


@dataclass
class Wiring:
    """Engine-local generic provider lifecycle and build results."""

    resources: ProviderLifecycleManager
    health_timeout_s: float
    startup_timeout_s: float | None
    owner_id: str | None = None
    explicit_owner_id: bool = False
    projection_routes: Mapping[str, Any] = field(default_factory=dict)
    sql: SqlAccess | None = None
    #: RM-112: the ``storage.records`` store (the records port), set by :func:`build_storage`;
    #: deployment identity and projector bindings are read through it, SQL or not.
    records: RecordsStore | None = None
    provider_results: dict[str, BuildResult[Any]] = field(default_factory=dict)
    #: #43: the extraction cache, kept so erasure can purge an erased text's entry
    cached_extractor: CachedExtractor | None = None
    #: Optional engine-owned local GLiNER model pool. Created only when a GLiNER feature is on.
    gliner_pool: ExtractionModels | None = None
    #: E4: whether the vector leg runs the two-stage quantized rescore
    rescore_active: bool = False
    #: RM-78: the registry this Engine's builders share resources through (the process one,
    #: or a private one under ``runtime.shared_resources.scope: engine``).
    registry: ResourceRegistry = field(default_factory=shared_registry)
    #: RM-78: this Engine's retention policy token on ``registry`` (None when not registered)
    retention_token: int | None = None
    #: RM-78: True when ``registry`` belongs to this Engine alone
    private_registry: bool = False
    #: ADR-081: the provider ``graph.provider: auto`` is pinned to (read from the graph
    #: projector binding, or the first resolution). None before the preflight ran.
    graph_pin: str | None = None
    #: ADR-081: category -> (pinned, now resolved) when ``auto`` would resolve differently
    #: today; reported, never applied (an explicit provider change is required).
    provider_drift: dict[str, tuple[str, str]] = field(default_factory=dict)

    async def release_registry(self) -> None:
        """Withdraw this Engine's retention policy; a private registry also closes the weights
        it still retains (nothing else can reuse them). Idempotent."""
        token, self.retention_token = self.retention_token, None
        if token is not None:
            self.registry.remove_retention(token)
        if self.private_registry:
            await self.registry.evict_idle()

    async def close_clients(self) -> None:
        report = await self.resources.close_all()
        if report.failures:
            _log.error(
                "provider.lifecycle_close_failed",
                resources=[
                    {
                        "resource_id": failure.resource_id,
                        "error_type": failure.error_type,
                        "timed_out": failure.timed_out,
                    }
                    for failure in report.failures
                ],
            )
            raise ProviderResourceCleanupError(report)


@dataclass(frozen=True)
class SemanticExtractor:
    """The entity extraction provider for the semantic door (D-28); ``value`` None when off."""

    value: EntityExtractor | None


@dataclass(frozen=True)
class SemanticWritePipeline:
    """The C3 graph write pipeline for the semantic door; ``value`` None when off."""

    value: WritePipeline | None


@dataclass(frozen=True)
class DecisionState:
    """H24: ``off`` is True when gliner2 was missing under ``strict_services: false``."""

    off: bool


@dataclass(frozen=True)
class RequestInfo:
    """REQUEST-scope context: who is calling and for which namespace."""

    namespace: str = "default"
    viewer: str | None = None
    session_id: str | None = None


@dataclass(frozen=True)
class RequestState:
    """One read or write call's state; a fresh one per REQUEST scope."""

    request_id: str
    info: RequestInfo


@dataclass(frozen=True)
class JobInfo:
    """JOB-scope context: which background job runs."""

    name: str = ""


@dataclass(frozen=True)
class JobState:
    """One background job's state: its derivation context, fresh per JOB scope."""

    info: JobInfo
    context: PipelineContext


@dataclass(frozen=True)
class OutboxHandle:
    """F-04: the durable outbox runner, or None when ``workers.outbox`` is off."""

    runner: OutboxRunner | None
