"""Optional model providers: reranker, deciders, taggers, assets."""

from __future__ import annotations

import asyncio
from typing import Any

from memspine.api.engine.state import EngineState
from memspine.config.schema import MemspineConfig
from memspine.derive.pipeline.stages.context import FindEntities
from memspine.exceptions import ConfigError, MemspineError, MissingServiceError
from memspine.observability.logging import get_logger
from memspine.providers.decider import (
    build_change_decider,
    build_read_decider,
    read_decider_slot,
)
from memspine.providers.rerank import RerankSettings, build_reranker_result
from memspine.read.pipeline import rerank as read_rerank
from memspine.services.decider.decider import Decider
from memspine.services.rerank.base import Reranker

_log = get_logger(__name__)


class ModelsPart(EngineState):
    """Optional model providers: reranker, deciders, taggers, assets."""

    # ── E04 image assets and E03 public knowledge (both opt-in, default off) ─────────

    def set_asset_adapter(self, adapter: Any) -> None:
        """E04: use ``adapter`` (an ``AssetAdapter``: tests, or a shared instance)."""
        self._assets = adapter

    def set_external_provider(self, provider: Any) -> None:
        """E03: use ``provider`` (an ``ExternalProvider``) instead of ``read.external_provider``."""
        self._external_provider = provider
        self._external = None

    def _http_connector(self) -> Any:
        """RM-113: the Engine's one shared HTTP connector (asset fetch, vision, external
        search). Built on first use; its pool opens lazily on the first request and is closed
        at stop (a restart reopens it)."""
        if self._http is None:
            from memspine.providers.connectors import http_connector

            self._http = http_connector(self._config().runtime.shared_resources.http)
        return self._http

    def _external_broker(self) -> Any:
        if self._external is None:
            from memspine.services.external import (
                EvidenceCache,
                ExternalBroker,
                HttpSearchProvider,
                NoopProvider,
                ProviderUnavailableError,
                WikipediaProvider,
            )

            read = self._config().read
            provider = self._external_provider
            if provider is None:
                if read.external_provider == "http":
                    try:
                        provider = HttpSearchProvider.from_env(self._http_connector())
                    except ProviderUnavailableError:
                        provider = NoopProvider()  # reported per call as provider_unavailable
                elif read.external_provider == "wikipedia":
                    provider = WikipediaProvider(http=self._http_connector())
                else:
                    provider = NoopProvider()
            self._external = ExternalBroker(
                provider,
                EvidenceCache(read.external_cache_dir),
                max_calls=read.external_max_calls,
                max_results=read.external_max_results,
            )
        return self._external

    # -- I28: the optional decider (OpenDecider-nano) at the read path's decision points --

    def _decider_active(self, task: str) -> bool:
        config = self._config()
        slot = read_decider_slot(config)
        if slot is None:
            return False  # no model.decider.read (or heuristic): the heuristic rules (I28)
        if task == "sensitivity_scope":
            return config.read.sensitivity_gate == "decider"
        return task in slot.tasks

    def set_decider(self, decider: Decider | None) -> None:
        """I28: use ``decider`` for the read-path decision points configured by
        ``model.decider.read.tasks`` (tests, or a shared instance). None: build from the
        config."""
        self._decider_override = decider

    def _decider_adapter(self) -> Decider:
        override = getattr(self, "_decider_override", None)
        if override is not None:
            return override  # type: ignore[no-any-return]  # CI-GREEN: pre-existing typing debt
        slot = read_decider_slot(self._config())
        key: Any = (
            None
            if slot is None
            else (slot.provider, tuple(sorted(slot.settings.items())), slot.workers)
        )
        cached = getattr(self, "_decider_cache", None)
        if cached is None or cached[0] != key:
            if cached is not None:
                # A replaced decider keeps its weight lease until teardown releases it
                # (an in-flight decision may still be using it).
                self.__dict__.setdefault("_retired_deciders", []).append(cached[1])
            cached = (
                key,
                # RM-73: weights shared per process; this Engine's teardown releases.
                build_read_decider(slot, registry=self._registry()),
            )
            self._decider_cache = cached
        return cached[1]

    def set_change_decider(self, decider: Decider | None) -> None:
        """ADR-103: use ``decider`` for ``model.decider.change`` (tests, or a shared instance).
        None: build from the config."""
        self._change_decider_override = decider

    def _change_decider(self) -> tuple[Decider, float] | None:
        """The ``model.decider.change`` decider and its confidence floor; None = no model."""
        slot = self._config().model.decider.change
        override = getattr(self, "_change_decider_override", None)
        if override is not None:
            return override, 0.6 if slot is None else slot.min_confidence
        if slot is None:
            return None
        key = (slot.provider, tuple(sorted(slot.settings.items())), slot.workers)
        cached = getattr(self, "_change_decider_cache", None)
        if cached is None or cached[0] != key:
            if cached is not None:
                self.__dict__.setdefault("_retired_deciders", []).append(cached[1])
            cached = (key, build_change_decider(slot, registry=self._registry()))
            self._change_decider_cache = cached
        return cached[1], slot.min_confidence

    async def _release_deciders(self) -> None:
        """Release the decider weight leases this Engine holds (other Engines keep theirs)."""
        held = list(self.__dict__.pop("_retired_deciders", []))
        for name in ("_decider_cache", "_change_decider_cache"):
            cached = self.__dict__.pop(name, None)
            if cached is not None:
                held.append(cached[1])
        for decider in held:
            release = getattr(decider, "aclose", None)
            if callable(release):
                await release()

    async def _build_reranker(self, settings: RerankSettings) -> Reranker | None:
        """Share one lazy provider build across concurrent callers (one per distinct
        resolved chain entry)."""
        mode = settings.mode
        if self._provider_tearing_down:
            raise MemspineError("reranker construction cannot start during provider teardown")
        if settings in self._reranker_build_results:
            result = self._reranker_build_results[settings]
            return None if result is None else result.service
        async with self._reranker_build_lock:
            if self._provider_tearing_down:
                raise MemspineError("reranker construction cannot start during provider teardown")
            if settings in self._reranker_build_results:
                result = self._reranker_build_results[settings]
                return None if result is None else result.service
            task = self._reranker_build_tasks.get(settings)
            if task is None or task.done():
                task = asyncio.create_task(
                    self._perform_reranker_build(settings), name=f"memspine-reranker-build-{mode}"
                )
                self._reranker_build_tasks[settings] = task
        return await asyncio.shield(task)

    async def _perform_reranker_build(self, settings: RerankSettings) -> Reranker | None:
        """Build once through the provider descriptor and record lifecycle ownership."""
        mode = settings.mode
        if self._provider_resources is None:
            raise MemspineError("reranker construction requires a started engine")
        from memspine.providers.contexts import RerankerBuildContext, SharedBuildContext

        cfg = self._config()
        context = RerankerBuildContext(
            shared=SharedBuildContext(
                resources=self._provider_resources,
                owner_id=self._provider_owner_id or "pending-owner",
                health_timeout_s=cfg.runtime.provider_services.health_timeout_s,
                registry=self._registry(),
                sql_pool=cfg.runtime.shared_resources.sql,
                http_pool=cfg.runtime.shared_resources.http,
            ),
            chunk_chars=settings.chunk_chars,
            chunk_overlap=settings.chunk_overlap,
        )
        try:
            built = await build_reranker_result(
                settings,
                context,
                explicit_deployment_id=cfg.deployment.id is not None,
            )
        except (MissingServiceError, ConnectionError, TimeoutError) as exc:
            _log.warning("rerank.provider_unavailable", mode=mode, error=type(exc).__name__)
            built = None
        self._reranker_build_results[settings] = built
        if built is not None:
            logical = f"reranker.{mode}"
            suffix = 1
            while logical in self._provider_results:
                suffix += 1
                logical = f"reranker.{mode}#{suffix}"
            self._provider_results[logical] = built
            return built.service
        return None

    async def _rerank_provider(self) -> Reranker | None:
        """The E8 reranker of ``model.rerank.chain[0]`` (D-51, ADR-082), constructed lazily
        on first use (cross-encoder weights must not load at engine start). The read gates
        use it; the rerank stage falls back through the rest of the chain. An unavailable
        adapter is skip-logged ONCE and stays off — retrieval quality degrades, retrieval
        never fails. None when the chain is empty (reranking off)."""
        rerank_cfg = self._config().model.rerank
        if not rerank_cfg.chain:
            return None
        if self._rerank_unavailable or self._reranker is not None:
            return self._reranker
        # The provider factory owns lazy construction and classifies approved
        # unavailability; configuration and programming failures still propagate.
        self._reranker = await self._build_reranker(
            read_rerank.stage_settings(rerank_cfg.chain[0], rerank_cfg)
        )
        if self._reranker is None:
            self._rerank_unavailable = True
        elif hasattr(self._reranker, "unscored_tail"):
            # R3-07: the Jina window tail is unscored (None), never 0.0.
            self._reranker.unscored_tail = True
        return self._reranker

    def _build_topic_tagger(self, config: MemspineConfig) -> Any | None:
        """RM-106: the opt-in GLiNER topic tagger from ``model.extraction.topic`` (offline,
        ``local_files_only``); None when the slot is absent. Building never loads a model (the
        pool loads lazily); a failure is logged and leaves the topic source off."""
        slot = config.model.extraction.topic
        if slot is None or self._gliner_pool is None:
            return None
        try:
            from memspine.config.schema.model import gliner_settings
            from memspine.derive.information.extract.topics import GlinerTopicTagger

            return GlinerTopicTagger(
                self._gliner_pool,
                gliner_settings(config, "topic"),
                labels=slot.labels,
                min_confidence=slot.min_confidence,
            )
        except Exception as exc:
            _log.warning("topic.tagger_unavailable", error=f"{type(exc).__name__}: {exc}")
            return None

    def _sensitivity_model(self) -> Any | None:
        """RM-99: the opt-in GLiNER sensitivity detector (``model.extraction.sensitivity``),
        built once per Engine so its pool lease is reused; None when the slot is absent."""
        config = self._config()
        if config.model.extraction.sensitivity is None or self._gliner_pool is None:
            return None
        pool = self._gliner_pool
        cached = self.__dict__.get("_sensitivity_detector")
        if cached is None or cached[0] is not pool:  # a restart builds a new pool
            from memspine.config.schema.model import gliner_settings
            from memspine.derive.information.check.sensitivity import GlinerSensitivityDetector

            detector = GlinerSensitivityDetector(pool, gliner_settings(config, "sensitivity"))
            cached = (pool, detector)
            self.__dict__["_sensitivity_detector"] = cached
        return cached[1]

    def _decision_provider(self) -> Any:
        """H24: the ``model.decider.route`` decision provider, built lazily; None when the slot
        is absent (or when gliner2 was missing at start under ``strict_services: false``)."""
        config = self._config()
        if config.model.decider.route is None or getattr(self, "_decision_off", False):
            return None
        if getattr(self, "_decision", None) is None:
            from memspine.config.schema.model import gliner_settings
            from memspine.providers.decider import build_decision_provider

            if self._gliner_pool is None:
                raise ConfigError("decision GLiNER provider needs the engine GLiNER pool")
            settings = gliner_settings(config, "route")
            # RM-113: the model.decider descriptor builds it over the extraction pool.
            self._decision = build_decision_provider(settings, self._gliner_pool)
        return self._decision

    def _entity_finder(self) -> FindEntities | None:
        """#20: the decision provider's ``entities`` hook (GLiNER2), or None."""
        provider = self._decision_provider()
        hook = getattr(provider, "entities", None) if provider is not None else None
        return hook if callable(hook) else None
