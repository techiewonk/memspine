"""Start, warm-up, stop and the sync wrappers."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Awaitable, Callable, Coroutine
from typing import TYPE_CHECKING, Any, Self

from memspine.api.engine.state import EngineState
from memspine.api.engine.support import _T, _build_cost_ledger, _EngineTeardownError, _seam_target
from memspine.compose.compression import CompressionPolicy
from memspine.compose.pack import AssemblyPolicy
from memspine.config.loader import ResolvedConfig
from memspine.config.schema import MemspineConfig
from memspine.core.fact_chain import fact_projection_on
from memspine.core.policies.conflict import ConflictPolicy
from memspine.core.policies.dedup import DedupPolicy
from memspine.core.policies.scoring import ScoringPolicy
from memspine.core.policies.trust import TrustPolicy
from memspine.derive.pipeline import scheduler as derive_scheduler
from memspine.derive.pipeline.stages.table import PIPELINES
from memspine.economy import ledger as _economy_ledger
from memspine.exceptions import ConfigError, MemspineError
from memspine.ingest import asset_describer
from memspine.memories.associative.entities import EntityPolicy
from memspine.memories.associative.entity_index import EntityIndexProjector
from memspine.memories.associative.projector import GraphProjector
from memspine.memories.associative.store import AssociativeMemory
from memspine.memories.episodic.lifecycle import passive_after
from memspine.memories.episodic.store import EpisodicMemory
from memspine.memories.procedural.skills import ProceduralMemory
from memspine.memories.prospective.watches import ProspectiveMemory
from memspine.memories.reflective.reflections import ReflectiveMemory
from memspine.memories.resource.store import ResourceMemory
from memspine.memories.semantic.store import SemanticMemory
from memspine.memories.shared import shared_identity
from memspine.memories.shared.grants import SharedMemory
from memspine.memories.working.manager import DEFAULT_PAGE_SIZE, WorkingMemory
from memspine.observability import bindings as _bindings
from memspine.observability import inspect as inspect_obs
from memspine.observability import tap
from memspine.observability.logging import get_logger
from memspine.observability.timers import StepTimers, timed
from memspine.ops import ledger as _ops
from memspine.ops.otel import OtelExporter
from memspine.prompts.registry import PromptRegistry
from memspine.providers.decider import read_decider_slot
from memspine.providers.identity import resolve_deployment
from memspine.providers.lifecycle import ProviderResourceCleanupError
from memspine.providers.projection_bindings import projection_target_bindings
from memspine.providers.rerank import validate_reranker_settings
from memspine.providers.shared import Lease, path_identity, resource_key
from memspine.providers.switching import (
    graph_route_from_certificate,
    verified_active_projection_routes,
)
from memspine.read.freshness import SourceSeqTracker
from memspine.read.pipeline import freshness as read_freshness
from memspine.read.pipeline.timeview import _snapshot_listings, _snapshot_sessions
from memspine.runtime import scheduler as _scheduler_rt
from memspine.runtime.builders.models import gliner_consumers
from memspine.runtime.container import (
    Capabilities,
    DecisionState,
    EngineSpec,
    SemanticExtractor,
    SemanticWritePipeline,
    Wiring,
    WiringHooks,
    client_is_memory,
    derived_base,
    index_text_of,
    lexical_projector_name,
    make_container,
    preflight_projection_bindings,
    prewarm_provider_imports,
)
from memspine.runtime.warmup import WarmState, WarmTarget, WarmupController, find_warm_hook
from memspine.services.cache.base import KVCache
from memspine.services.documents.base import DocumentStore
from memspine.services.embedding.base import EmbeddingService
from memspine.services.graph.base import GraphStore
from memspine.services.lexical.base import LexicalStore
from memspine.services.lexical.projector import LexicalProjector
from memspine.services.llm.base import LLMRouter
from memspine.services.storage.graph_admission import GraphAdmissionGate
from memspine.services.storage.graph_rebuild_port import GraphRebuildRecoveryReceipt
from memspine.services.storage.maintenance_admission import MaintenanceAdmissionGate
from memspine.services.storage.maintenance_port import MaintenanceProvider
from memspine.services.storage.projector import RecordProjector
from memspine.services.storage.records_port import RecordsStore
from memspine.services.vector.base import VectorStore
from memspine.services.vector.projector import VectorProjector
from memspine.store.events import EventLogMode
from memspine.store.records import MemoryRecord
from memspine.store.replay import catch_up
from memspine.trust.firewall import Firewall, FirewallSignals
from memspine.trust.pipeline import erasure_state as trust_erasure_state
from memspine.trust.pipeline.state import _as_options_dict
from memspine.workers.runner import TaskRunner
from memspine.workers.schedule import run_sleep_cycle
from memspine.workers.scheduler import SleepScheduler

if TYPE_CHECKING:
    from memspine.api.engine import Engine
    from memspine.config.schema.model import GlinerConsumer

_log = get_logger(__name__)


class LifecyclePart(EngineState):
    """Start, warm-up, stop and the sync wrappers."""

    def bound(self) -> contextlib.AbstractContextManager[None]:
        """RM-75: run a block as this Engine, so code that is not an Engine call (a raw thread,
        a direct pipeline call, a host callback) reads this Engine's model gate, ledgers, tap
        and inspect switches. Engine calls bind themselves; with one started Engine in the
        process unbound code already resolves to it."""
        return _bindings.bound(self._binding)

    async def __aenter__(self) -> Self:
        return await self.start()

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()

    async def start(self) -> Self:
        """Start the engine; on any mid-start failure every already-opened
        client/service is torn down before the error propagates (no leaks)."""
        if self._teardown_task is not None:
            # A pending stop (or retryable pre-dependency failure) must settle
            # before the idempotent start path can admit another generation.
            await self._teardown()
            self._teardown_task = None
        if self._started:
            return self
        self._provider_tearing_down = False
        try:
            started = await self._start_inner()
            await self._release_startup_admission()
            return started
        except BaseException as startup_error:
            windows = self._windows
            if windows is not None and windows._startup_forget_wakes_deferred:
                windows.end_startup_forget_cleanup(completed=False)
            try:
                await self._release_startup_admission()
            except BaseException as release_error:
                startup_error.add_note(
                    "Startup admission release was incomplete: "
                    + self._cleanup_error_detail(release_error)
                )
            try:
                await self._teardown()
            except BaseException as cleanup_error:
                startup_error.add_note(
                    "Startup cleanup was incomplete: " + self._cleanup_error_detail(cleanup_error)
                )
            raise

    async def _release_startup_admission(self) -> None:
        admission = self.__dict__.pop("_startup_admission", None)
        if admission is not None:
            await admission.__aexit__(None, None, None)

    async def _start_inner(self) -> Self:
        _bindings.register(self._binding, self)  # RM-75: a live Engine (see observability.bindings)
        # 1. secrets, then config (D-22 two-phase): the container's bootstrap providers.
        # The hooks are the engine callbacks the builders need (read now, as the memories
        # always captured them); everything else is resolved lazily, in the order below.
        container = self._container = make_container(
            EngineSpec(
                template=self._template,
                user_config=self._user_config,
                dotenv_path=self._dotenv_path,
                overrides=self._overrides,
            ),
            hooks=WiringHooks(
                pipeline_ctx=self._pipeline_ctx,
                withheld_texts=self._withheld_texts,
                edge_extract_callable=self._edge_extract_callable,
            ),
        )
        self._resolved = await container.get(ResolvedConfig)
        config = self._resolved.config
        try:  # RM-77: read-cache generations count every Engine of the process on this store
            store_base: str | None = derived_base(config)
        except ConfigError:  # no projection placement: the build reports it below
            store_base = None
        self._store_identity = (
            None if store_base in (None, ":memory:") else path_identity(str(store_base))
        )
        prewarm_provider_imports(config)  # PA-046: overlap slow provider imports with startup
        cleanup_settings = config.runtime.service_switches.projections
        if cleanup_settings.cleanup_interval_s is not None:
            runtime = self._provider_change_runtime
            if runtime is None or not any(
                category in {"graph", "vector", "lexical"}
                for category, _strategy_name in runtime.strategies
            ):
                raise ConfigError(
                    "runtime.service_switches.projections.cleanup_interval_s requires "
                    "provider_change_runtime with an injected projection strategy"
                )
        if config.observability.otel.enabled:  # T5-06: MissingServiceError names memspine[otel]
            self._otel = OtelExporter()

        # 2. validate combination (C1b) + required services (D-10); MOD-02: enable the
        # pinned plug-ins (config ``plugins:``; empty = nothing happens).
        capabilities = await container.get(Capabilities)
        self._enabled, self._auto_enabled = capabilities.enabled, capabilities.auto_enabled
        wiring = await container.get(Wiring)

        # 3./4. construct services + open the write door.
        storage: RecordsStore = await container.get(RecordsStore)
        self._storage = storage
        self._sql, self._provider_resources = wiring.sql, wiring.resources
        self._gliner_pool = wiring.gliner_pool
        self._topic_tagger = self._build_topic_tagger(config)
        self._provider_results = wiring.provider_results
        self._resource_registry = wiring.registry  # RM-78: process or private (scope)
        self._wiring = wiring
        _snapshot_listings(self._storage)  # I2
        await storage.start()
        # RM-112: the identity lives in the records store (a table, or a MongoDB document).
        wiring.owner_id = await resolve_deployment(
            storage, config.deployment.id, config.runtime.environment
        )
        self._provider_owner_id = wiring.owner_id
        self._graph_routes = storage.graph_routes()
        if isinstance(storage, MaintenanceProvider):
            maintenance_port = storage.maintenance_admission()
            await maintenance_port.initialize(wiring.owner_id)
            self._maintenance_gate = MaintenanceAdmissionGate(maintenance_port, wiring.owner_id)
            if await maintenance_port.state(wiring.owner_id) != "open" and not self.__dict__.get(
                "_pending_inplace_recovery"
            ):
                raise ConfigError("in-place rebuild is active or interrupted; recovery is required")
            if not self.__dict__.get("_pending_inplace_recovery"):
                startup_hold = self._startup_admission = self._maintenance_gate.hold("mutation")
                await startup_hold.__aenter__()
        if self._pending_graph_recovery is not None:
            request, guard = self._pending_graph_recovery
            if request.deployment_id != wiring.owner_id:
                raise ConfigError("graph recovery request belongs to another deployment")
            parent = await self._graph_routes.get_rebuild(request.operation_id)
            selected = await self._graph_routes.active_route(wiring.owner_id)
            prior_receipt = (
                parent is not None
                and parent.recovery_proof_id is not None
                and parent.recovery_evidence_reference == request.evidence_reference
                and parent.recovery_expected_revision == request.expected_operation_revision
                and parent.recovery_expected_epoch == request.expected_epoch
                and parent.recovery_actor == request.actor
                and parent.recovered_at is not None
                and parent.state in {"failed", "target_cleaned"}
            )
            if prior_receipt and selected is not None:
                assert parent is not None
                assert parent.recovery_proof_id is not None
                assert parent.recovered_at is not None
                child = (
                    await self._graph_routes.get_rebuild(selected.proof_id)
                    if selected.proof_kind == "rebuild"
                    else None
                )
                child_selected = (
                    child is not None
                    and child.recovery_parent_operation_id == request.operation_id
                    and child.target == selected
                    and child.state in {"active", "cleaned"}
                )
                source_selected = (
                    selected.generation_id == parent.source.generation_id
                    and selected.epoch == parent.source.epoch + 1
                )
                if not (child_selected or source_selected):
                    raise ConfigError("graph recovery result route changed after prior proof")
                self._graph_recovery_receipt = GraphRebuildRecoveryReceipt(
                    request.deployment_id,
                    request.operation_id,
                    parent.revision,
                    request.expected_epoch,
                    selected.epoch,
                    parent.recovery_proof_id,
                    parent.recovered_at,
                    target_already_active=child_selected,
                )
            else:
                proof = await guard.prove_quiescence(request)
                self._graph_recovery_receipt = await self._graph_routes.recover_abandoned(
                    request, proof
                )
            self._pending_graph_recovery = None
        admission = await self._graph_routes.admission_state(wiring.owner_id)
        if admission is not None and admission.state == "draining":
            raise ConfigError(
                "graph rebuild remains fenced; application quiescence proof is required"
            )
        self._graph_route = await self._graph_routes.active_route(wiring.owner_id)
        if self._sql is not None:  # verified switches keep their manifests in SQL tables
            async with self._sql.engine.connect() as connection:
                wiring.projection_routes = await verified_active_projection_routes(
                    connection, wiring.owner_id, self._graph_route
                )
        certificate_route = (
            None if self._graph_route is None else graph_route_from_certificate(self._graph_route)
        )
        proposed = wiring.projection_routes.get("graph")
        if (
            self._graph_route is not None
            and self._graph_route.proof_kind == "provider_switch"
            and (
                proposed is None
                or proposed.operation_id != self._graph_route.proof_id
                or proposed.generation_id != self._graph_route.generation_id
                or proposed.verification_sha256 != self._graph_route.proof_sha256
                or proposed.target_fingerprint != self._graph_route.target_fingerprint
            )
        ):
            raise ConfigError("selected graph switch lacks a verified active operation")
        if proposed is not None and self._graph_route is None:
            raise ConfigError("graph switch proposal has no current route certificate")
        if (
            proposed is not None
            and self._graph_route is not None
            and proposed.generation_id != self._graph_route.generation_id
            and proposed.source_generation_id != self._graph_route.generation_id
        ):
            raise ConfigError("graph switch proposal does not follow the active certificate")
        if certificate_route is not None:
            assert self._graph_route is not None
            if proposed is None or proposed.generation_id == self._graph_route.generation_id:
                wiring.projection_routes = {**wiring.projection_routes, "graph": certificate_route}
        await preflight_projection_bindings(config, wiring, self._enabled)
        if config.event_log.mode is EventLogMode.EPHEMERAL:
            _log.warning(
                "event_log.ephemeral_mode_active",
                detail="events are not persisted: rebuild and audit taint unavailable (D-45)",
            )

        # P1 services: embedding (E3-cached), vector store, LLM router, policies.
        # One shared cache (Phase 2) fronts both the embedding and extraction
        # caches; the emb:/ext: producer key prefixes keep them isolated in it.
        self._cache = await container.get(KVCache)
        # RT-02 (flags runtime.scheduler / runtime.model_concurrency): the scheduler of these
        # settings, shared with Engines that have the same (RM-75); None when both are off, and
        # then nothing below changes.
        seams = self._binding
        self._sched_lease = self._own_lease(
            "seam.model_scheduler",
            await _scheduler_rt.acquire(config.runtime, self._resource_registry),
        )
        if self._sched_lease is not None:
            sched = self._sched = self._sched_lease.value
            seams.scheduler, seams.gate = sched, sched.gate
            seams.slo_ledger = sched.slo_ledger
        if config.economy.ledger:  # W2-12 (W-26, P-22 C): the write-side cost ledger
            cost_lease = self._cost_lease = await self._acquire_cost_ledger(config)
            self._own_lease("seam.cost_ledger", cost_lease)
            self._cost_ledger = seams.cost_ledger = cost_lease.value
        self._embedder = await container.get(EmbeddingService)
        if self._sched is not None:
            self._embedder = self._sched.wrap_embedder(self._embedder)
        self._vector = await container.get(VectorStore)
        self._rescore_active = wiring.rescore_active
        # E4 model2vec prefilter (ADR-020): only the intent is recorded here; the
        # static embedder loads lazily on first search so a heavy model download
        # never blocks start and a missing [static] extra self-disables (skip-log).
        self._static_prefilter_on = config.read.static_embedding_prefilter
        # Lexical BM25 leg (D-25): built when hybrid retrieval is on — the v0.2
        # A3 default (ADR-019). With ``read.hybrid: false`` no lexical index,
        # projector, or write-path cost exists and describe()["projectors"] is
        # unchanged from vector-only. Toggling on later: catch-up/rebuild
        # backfills the index from the persisted log at first construction.
        if config.read.hybrid:
            self._lexical = await container.get(LexicalStore)
        # P6 graph store (D-26): constructed only when associative memory
        # projects it — profile="simple" never constructs one. An explicit
        # ``graph:`` block without associative would be a dead handle (no
        # projector ever writes it), so it is a config error, not a store.
        if "associative" in self._enabled:
            self._graph = await container.get(GraphStore)
        elif "graph" in config.model_fields_set or (
            "graph" in config.storage.model_fields_set
            and (config.storage.graph.provider != "auto" or config.storage.graph.settings)
        ):
            # ADR-081: an explicit (non-auto) storage.graph slot is a graph block too.
            raise ConfigError(
                "graph configured but memories.associative not enabled — "
                "enable it or remove the graph block (graph or storage.graph)"
            )
        if config.storage.documents is not None:  # ADR-081: the optional documents slot
            self._documents = await container.get(DocumentStore)
        self._llm = await container.get(LLMRouter)
        self._decision_off = (await container.get(DecisionState)).off  # H24
        self._scoring = ScoringPolicy.bind(config.read.scoring)
        self._assembly = AssemblyPolicy.bind(config.read.assembly)
        # E5 assembly-stage compression binding (D-51): master switch defaults
        # off inside the options, so profile="simple" behavior never changes.
        self._assembly_compression = CompressionPolicy.bind(
            _as_options_dict(config.read.compression)
        )
        # E8 rerank (D-51, ADR-082): validate every ``model.rerank.chain`` entry now; the
        # models load lazily on first search (a config typo must fail at start, a heavy
        # ONNX download must not).
        for index, stage in enumerate(config.model.rerank.chain):
            if stage.provider == "off":
                raise ConfigError(
                    f"model.rerank.chain[{index}]: 'off' is not a reranker provider; "
                    "use model.rerank.chain: [] to turn reranking off"
                )
            validate_reranker_settings(
                stage.provider,
                stage.settings,
                explicit_deployment_id=config.deployment.id is not None,
                path=f"model.rerank.chain[{index}]",
            )
        self._working = WorkingMemory(
            append_event=self._append_and_project,
            page_size=int(
                self._memory_policy(config, "working").get("page_size", DEFAULT_PAGE_SIZE)
            ),
        )
        # Prompt pack resolution (§4 step 2, D-43): defaults + config overrides.
        self._prompts = await container.get(PromptRegistry)
        if "semantic" in self._enabled:
            semantic_policies = self._memory_policy(config, "semantic")
            self._semantic = SemanticMemory(
                storage=self._storage,
                embedder=self._embedder,  # type: ignore[arg-type]  # CI-GREEN: pre-existing typing debt
                append_event=self._append_and_project,
                conflict=ConflictPolicy.bind(
                    {
                        **(_as_options_dict(semantic_policies.get("conflict")) or {}),
                        **({"integration": True} if config.write.integration else {}),
                    }
                ),
                dedup=DedupPolicy.bind(_as_options_dict(semantic_policies.get("dedup"))),
                extractor=(await container.get(SemanticExtractor)).value,
                write_pipeline=(await container.get(SemanticWritePipeline)).value,
                merge_reinforcement_gate=(
                    config.integrity.enabled and config.integrity.merge_reinforcement_gate
                ),
                screen_derived=self._screen_derived,
                is_visible=lambda record_id: trust_erasure_state.visible_id(self, record_id),
            )
        # Memory Firewall (E1/M17): trust matrix binds from the semantic
        # policy block (D-14 channel); the gate itself covers every type.
        self._firewall = Firewall(
            TrustPolicy.bind(
                _as_options_dict(self._memory_policy(config, "semantic").get("trust"))
            ),
            FirewallSignals(**config.firewall.signals.model_dump()),
        )
        if "episodic" in self._enabled:
            self._episodic = EpisodicMemory(self._storage)
            _snapshot_sessions(self._episodic)  # RM-161: sessions detected once per read
        # #53: validated at start, so a bad duration fails here, not at the first sleep.
        self._sessions_horizon = passive_after(self._memory_policy(config, "episodic"))
        if "resource" in self._enabled:
            self._resource = ResourceMemory(
                self._append_and_project,
                storage=self._storage,
                assess=self._gated_assess,
            )
        if "procedural" in self._enabled:
            self._procedural = ProceduralMemory(self._storage, self._append_and_project)
        if "reflective" in self._enabled:
            self._reflective = ReflectiveMemory(
                self._storage,
                self._append_and_project,
                assess=self._gated_assess,
            )
        if "associative" in self._enabled:
            # The graph store was constructed above (the associative gate).
            assert self._graph is not None
            self._associative = AssociativeMemory(
                self._storage,
                self._graph,
                self._append_and_project,
                policies=self._memory_policy(config, "associative"),
                vector=self._vector,  # E1 rrf strategy: graph-rank ⊕ vector-rank
                embedder=self._embedder,
                namespace_lock=self._namespace_lock,  # identity changes serialize with forget
            )
        if "prospective" in self._enabled:
            self._prospective = ProspectiveMemory(self._storage, self._append_and_project)
        if "shared" in self._enabled:
            self._shared = SharedMemory(self._storage, self._append_and_project)
        self._summarize = self._build_summarize()
        self._query_encoder = None  # #61: rebuilt (and its cue index reloaded) per start
        self._extract_edges = self._build_edge_extractor(config)
        self._extract_session_edges = self._build_session_edge_extractor(config)
        self._windows = self._build_windows(config)
        try:  # E01: a bad ``fact_projection`` fails at start, not mid-sweep
            fact_projection_on(self._memory_policy(config, "semantic"))
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
        self._cached_extractor = wiring.cached_extractor  # #43
        self._entity_index, self._entity_policy = None, None  # RM-130: set below when on
        self._projectors = [
            RecordProjector(self._storage),
            VectorProjector(self._vector, self._embedder, index_text_of(config)),  # type: ignore[arg-type]  # CI-GREEN: pre-existing typing debt
        ]
        if self._lexical is not None:
            # Registered only when hybrid is on, so rebuild() replays it and the
            # index backfills from seq 0 the first time hybrid is enabled.
            self._projectors.append(
                LexicalProjector(
                    self._lexical,
                    name=lexical_projector_name(config),
                    text_of=index_text_of(config),
                )
            )
        if self._associative is not None:
            # Registered only when associative is enabled, so rebuild() replays
            # it and profile="simple" never projects a graph (D0.1/ADR-015).
            assert self._graph is not None
            entities = EntityPolicy.from_policy(
                self._memory_policy(config, "associative").get("entity_nodes")
            )
            if entities is not None:
                # RM-130: the entity name index (ids are minted on the write path).
                self._entity_policy = entities
                self._entity_index = EntityIndexProjector(self._storage)
                self._projectors.append(self._entity_index)
            self._projectors.append(
                GraphProjector(
                    self._graph,
                    entities,
                    identity_storage=self._storage,
                    embed=self._embedder.embed
                    if config.graph.entity_embeddings and self._embedder is not None
                    else None,
                )
            )

        # Pin an empty records cursor before any rolling prune or new projection.
        if not self.__dict__.get("_pending_inplace_recovery"):
            await self._storage.initialize_records_projection()
        if self._entity_index is not None and not self.__dict__.get("_pending_inplace_recovery"):
            # Keep a zero checkpoint even for an empty enabled index: rolling
            # pruning must not discard history before its first ordered fold.
            await self._storage.initialize_entity_index()

        # A durable high-water mark is valid only for the provider target that
        # produced it. Fail closed before catch-up can serve data under a changed
        # graph/vector/lexical target.
        assert self._provider_owner_id is not None
        binding_store = self._storage.projection_bindings()
        for binding in projection_target_bindings(
            config,
            self._provider_results,
            list(self._projectors),
            self._provider_owner_id,
            self._embedder,
            wiring.projection_routes,
        ):
            if binding.projector_name == "graph" and self._graph_route is None:
                from memspine.services.graph.neo4j import Neo4jGraphStore

                if isinstance(self._graph, Neo4jGraphStore) and await self._graph.node_count():
                    # A recreated canonical records DB has no certificate for
                    # this deterministic initial label. Never adopt rows left
                    # by a prior DB incarnation of the same deployment.
                    raise ConfigError(
                        "initial Neo4j generation scope is nonempty before binding; "
                        "use a fresh deployment identity or retire the owned stale scope"
                    )
            await binding_store.ensure(binding)
        if self._graph is not None:
            assert self._graph_routes is not None
            self._graph_route = await self._graph_routes.active_route(self._provider_owner_id)
            if self._graph_route is None:
                raise ConfigError("graph startup has no current route certificate")
            self._graph_gate = GraphAdmissionGate(self._graph_routes, self._graph_route)
            from memspine.services.graph.neo4j import Neo4jGraphStore

            if isinstance(self._graph, Neo4jGraphStore):
                self._graph.bind_admission(self._graph_gate)
                # Qualified/frontier reads may otherwise lazily create an
                # index or backfill qualifier columns after an old read pin
                # crosses a rebuild fence. Complete those writes at startup.
                if getattr(self._graph._ex, "compiles_qualifier_filters", False):
                    async with self._graph_gate.hold("mutation"):
                        await self._graph._ensure_qualifier_columns()

        if self.__dict__.get("_pending_inplace_recovery"):
            # Recovery starts only the storage and projectors. A runner,
            # scheduler, intake recovery or warmup could take a namespace lock
            # and then wait on this exclusive fence before replay completes.
            self._started = True
            await trust_erasure_state.load(self)
            return self

        # Register pipelines before starting remote runners so workflow recovery
        # cannot observe an incomplete registry. Any start failure is covered by
        # Engine.start's startup teardown, including runner.close().
        runner = self._runner = await container.get(TaskRunner)
        assert runner is not None
        for name, pipeline in PIPELINES.items():
            runner.register(name, pipeline)
        # The window pipeline already registered its durable stage handlers. Bind its
        # plain fenced Activity before the remote worker starts and can replay work.
        if config.workers.runner == "temporal" and self._windows is not None:
            from memspine.runtime.temporal_outbox import TemporalOutboxRunner

            outbox = self._windows._outbox
            if isinstance(outbox, TemporalOutboxRunner):
                outbox.bind(runner)
        # 5.(minimal)/6. Catch up before remote workers or typed resolver replay.
        # A native cap manifest may have committed while its process failed before
        # content cleanup. Complete that accepted work under startup admission
        # while public readiness is still false.
        storage = self._storage
        assert storage is not None

        async def complete_accepted_cap_cleanup() -> None:
            await catch_up(storage, list(self._projectors))
            await trust_erasure_state.load(self)
            await trust_erasure_state.resume_conditional_caps(self, storage)
            erasure_state = self.__dict__.get("_erasure_state")
            if self._graph is not None and erasure_state is not None and erasure_state.lost:
                for record_id in erasure_state.lost:
                    await self._graph.delete_node(record_id)
                if self._graph_gate is not None and self._entity_index is not None:
                    for namespace in await storage.list_namespaces():
                        await self._entity_index.purge_records(namespace, erasure_state.lost)

        windows = self._windows
        if windows is not None:
            windows.begin_startup_forget_cleanup()
        try:
            if self._graph_gate is None:
                await complete_accepted_cap_cleanup()
            else:
                async with self._graph_gate.hold("mutation"):
                    await complete_accepted_cap_cleanup()
            await runner.start()
            if windows is not None:
                if self._graph_gate is None:
                    await windows.recover_inline_resolver()
                else:
                    async with self._graph_gate.hold("mutation"):
                        await windows.recover_inline_resolver()
        except BaseException:
            if windows is not None:
                windows.end_startup_forget_cleanup(completed=False)
            raise

        # Rolling mode prunes on boot via the pipeline (continuous scheduling
        # joins the P3 sleep cycle).
        if config.event_log.mode is EventLogMode.ROLLING:
            stats = await self._runner.run("event_log_prune", self._pipeline_ctx())  # type: ignore[union-attr]  # CI-GREEN: pre-existing typing debt
            if stats.get("pruned"):
                _log.info("event_log.pruned", **stats)
        # D1: autonomous maintenance loop (opt-in). Runs the full sleep cycle on
        # a fixed interval so learning dynamics advance without an external cron.
        interval = config.workers.sleep_interval_seconds
        if interval is not None and interval > 0:
            if client_is_memory(config):
                # An in-memory SQLite DB shares one connection and can't use WAL,
                # so a background sleep cycle collides with foreground writes
                # ("table is locked"); and an ephemeral DB has nothing durable to
                # maintain. Skip the loop rather than emit lock-contention noise.
                _log.warning(
                    "scheduler.disabled_on_memory_db",
                    detail="workers.sleep_interval_seconds ignored for storage.path=':memory:' "
                    "(no WAL, nothing to persist) — use a file-backed DB",
                )
            else:

                async def _tick() -> object:
                    assert self._runner is not None  # set above; loop only runs while started
                    stats = await run_sleep_cycle(self._runner, self._pipeline_ctx())
                    self._passive_sessions.clear()  # #53
                    return stats

                self._scheduler = SleepScheduler(interval, _tick)
                self._scheduler.start()
        if config.offline.budget or config.read.freshness:  # O4-01b: source seq, covers_seq
            self._freshness_tracker = SourceSeqTracker()
            if not client_is_memory(config):
                await read_freshness.bootstrap(self, self._freshness_tracker)
        if config.offline.sleep:  # O4-01a: non-blocking sleep, triggers, leases, watermarks
            self._derive_sched = derive_scheduler.build_sleep(self, config)
            if not config.offline.sleep_manual_only:
                await self._derive_sched.on_open()
        self._install_write_timers(config)
        if config.observability.ops_ledger:  # T5-06: per-stage ops ledger, off by default
            ops_lease = self._ops_lease = await self._registry().acquire(
                resource_key(
                    "observability.ops_ledger",
                    _seam_target(config, self._seam_token),
                    {"ops_ledger": True},
                    scope="thread",
                ),
                self._new_ops_ledger,
            )
            self._own_lease("seam.ops_ledger", ops_lease)
            self._ops_ledger = seams.ops_ledger = ops_lease.value
        obs = config.observability
        # TI-1: off unless asked; RM-75: this Engine's switches, never the process default
        seams.inspect = inspect_obs.switches(obs.inspect, obs.inspect_content)
        if obs.tap.enabled or obs.otel.enabled or obs.inspect:
            # WT-01: debugging wiretap, off by default. T5-06: the OTel exporter is a second sink
            # on the tap; without a tap config it runs on a sink-less, content-free tap.
            tap_cfg = obs.tap
            if not tap_cfg.enabled:
                # TI-1: inspect needs a sink of its own (the configured jsonl); OTel alone none
                sink = tap_cfg.sink if obs.inspect else "none"
                tap_cfg = tap_cfg.model_copy(update={"enabled": True, "sink": sink})
            if obs.inspect and obs.inspect_content:  # TI-1: text payloads need the content opt-in
                tap_cfg = tap_cfg.model_copy(
                    update={
                        "content": True,
                        "max_content_chars": max(tap_cfg.max_content_chars, 20000),
                    }
                )
            self._tap_lease = await self._acquire_tap(tap_cfg)
            seams.tap = self._tap_lease.value
            if self._otel is not None:
                seams.tap_sinks.append(self._otel)  # this Engine's exporter only
        self._started = True
        if windows is not None:
            windows.end_startup_forget_cleanup(completed=True)
        # A crash after an owner-source erase but before cross-namespace copy
        # cleanup leaves a typed assertion row. Reconcile it before any read.
        await shared_identity.cleanup_invalid_assertions(self)
        # Finish any accepted intake the last run did not apply.
        from memspine.ingest import gateway as intake_gateway

        # RM-112/RM-137: the intake book and message index are the records store's intake
        # ledger (SQLite/Postgres); a records store without one (MongoDB) has neither.
        if intake_gateway.accepts_writes(self):
            await intake_gateway.recover(self)
            # Rebuild the lightweight source-identity projection for stores imported
            # before it existed. This runs at startup, never on each message call.
            from memspine.ingest.message_store import backfill_from_storage

            await backfill_from_storage(self._require_started())
        if cleanup_settings.cleanup_interval_s is not None:
            runtime = self._provider_change_runtime
            assert runtime is not None
            controller = self._build_provider_changes_controller(runtime)
            self._provider_changes_controller = controller
            await controller.start_cleanup_worker()
        await self._start_warmup(config)
        return self

    def _own_lease[L: Lease[Any]](self, resource_id: str, lease: L | None) -> L | None:
        """RM-75: hand a shared seam lease to this Engine's ``ProviderLifecycleManager``; its
        ordered close (the ``provider resources`` teardown step, after every worker that could
        use the seam has stopped) releases it, and the last holder in the process closes it."""
        if lease is None:
            return None
        resources = self._provider_resources
        if resources is None:  # pragma: no cover - start always wires the manager first
            raise MemspineError("no lifecycle manager to own a shared lease")
        resources.own(resource_id, lease.aclose)
        return lease

    async def _start_warmup(self, config: MemspineConfig) -> None:
        shared = config.runtime.shared_resources
        controller = self._warmup = WarmupController(
            self._warm_targets(config),
            mode=shared.warmup,
            categories=shared.warmup_categories(),
            timeout_s=shared.warmup_timeout_s,
            concurrency=shared.warmup_concurrency,
        )
        if shared.warmup == "blocking":
            await controller.run_blocking()
        elif shared.warmup == "background":
            controller.start_background()

    def _warm_targets(self, config: MemspineConfig) -> list[WarmTarget]:
        """One target per configured resource that has a warm hook; nothing optional is
        imported here (each hook builds or loads only when the warm-up runs it)."""
        targets: list[WarmTarget] = []
        embed_hook = find_warm_hook(self._embedder)
        if embed_hook is not None:
            targets.append(WarmTarget("embedding", "embedding", embed_hook))
        for index, stage in enumerate(config.model.rerank.chain):
            name = f"rerank:{stage.provider}"
            if any(t.name == name for t in targets):
                name = f"{name}#{index}"
            targets.append(WarmTarget(name, "rerank", self._chain_warm_hook(index)))
        if self._gliner_pool is not None:
            # Topic / sensitivity are offline only (RM-99 / RM-106) and are not warmed; the
            # consumers share one pool load (ADR-082 item 4), so any warmed one warms them all.
            for consumer in gliner_consumers(config):
                if consumer in ("topic", "sensitivity"):
                    continue
                category = "decider" if consumer == "route" else "extraction"
                targets.append(
                    WarmTarget(
                        f"{category}:{consumer}",
                        category,
                        self._gliner_warm_hook(config, consumer),  # type: ignore[arg-type]
                    )
                )
        lexical_hook = find_warm_hook(self._lexical)
        if lexical_hook is not None:
            targets.append(WarmTarget("lexical", "lexical", lexical_hook))
        llm_services = getattr(self._llm, "services", None)
        if callable(llm_services):
            for index, service in enumerate(llm_services()):
                hook = find_warm_hook(service)
                if hook is not None:
                    name = getattr(service, "provider_id", f"llm-{index}")
                    targets.append(WarmTarget(f"llm:{name}", "llm", hook))
        read_slot = read_decider_slot(config)
        read_tasks: tuple[str, ...] = () if read_slot is None else tuple(read_slot.tasks)
        if getattr(self, "_decider_override", None) is None and any(
            self._decider_active(task) for task in (*read_tasks, "sensitivity_scope")
        ):

            async def warm_decider() -> None:
                hook = find_warm_hook(self._decider_adapter())
                if hook is not None:
                    await hook()

            targets.append(WarmTarget("decider", "decider", warm_decider))
        unique: dict[str, WarmTarget] = {}
        for target in targets:
            unique.setdefault(target.name, target)
        return list(unique.values())

    def _chain_warm_hook(self, index: int) -> Callable[[], Awaitable[None]]:
        """Warm ``model.rerank.chain[index]`` (entry 0 is the engine's own reranker)."""

        async def warm() -> None:
            from memspine.read.pipeline.rerank import _chain_provider

            rerank_cfg = self._config().model.rerank
            if index == 0:
                reranker = await self._rerank_provider()
            else:
                reranker = await _chain_provider(self, rerank_cfg.chain[index], rerank_cfg, None)
            hook = find_warm_hook(reranker)
            if hook is not None:
                await hook()

        return warm

    def _gliner_warm_hook(
        self, config: MemspineConfig, consumer: GlinerConsumer
    ) -> Callable[[], Awaitable[None]]:
        async def warm() -> None:
            from memspine.config.schema.model import gliner_settings

            pool = self._gliner_pool
            if pool is None:
                return
            lease = await pool.acquire(gliner_settings(config, consumer))
            await lease.aclose()  # the pool keeps the loaded weights resident

        return warm

    def warm_state(self) -> dict[str, WarmState]:
        """RM-74: warm state per resource (``warm`` | ``warming`` | ``failed`` with the error
        type | ``not_requested``); empty before start."""
        return {} if self._warmup is None else self._warmup.states()

    async def wait_until_warm(self, timeout_s: float | None = None) -> dict[str, WarmState]:
        """RM-74: wait for a background warm-up (returns at once in the other modes)."""
        if self._warmup is None:
            return {}
        return dict(await self._warmup.wait(timeout_s))

    async def _acquire_cost_ledger(
        self, config: MemspineConfig
    ) -> Lease[_economy_ledger.WriteCostLedger]:
        """RM-75: the cost ledger for this economy config and store, shared by Engines that agree."""

        sql_engine = None
        sql, resources = self._sql, self._provider_resources
        if (
            config.economy.ledger_persist
            and sql is not None
            and resources is not None
            and not sql.is_memory
            and "sync_sql" in sql.capabilities
        ):
            sql_engine = sql.sync_lease(resources, "cost_ledger").engine

        async def build() -> _economy_ledger.WriteCostLedger:
            return _build_cost_ledger(config, sql_engine)

        async def close(ledger: _economy_ledger.WriteCostLedger) -> None:
            ledger.close()

        key = resource_key(
            "economy.cost_ledger",
            _seam_target(config, self._seam_token),
            {"economy": config.economy.model_dump(mode="json"), "outbox": config.workers.outbox},
            scope="thread",
        )
        return await self._registry().acquire(key, build, close=close)

    @staticmethod
    async def _new_ops_ledger() -> _ops.OpsLedger:
        return _ops.OpsLedger()

    async def _acquire_tap(self, tap_cfg: Any) -> Lease[tap.TapState]:
        """RM-75: the tap state for these effective tap settings, shared by Engines that agree."""

        async def build() -> tap.TapState:
            return tap.open_state(tap_cfg)

        async def close(state: tap.TapState) -> None:
            tap.close_state(state)

        key = resource_key("observability.tap", {}, tap_cfg.model_dump(mode="json"), scope="thread")
        return await self._registry().acquire(key, build, close=close)

    def _install_write_timers(self, config: MemspineConfig) -> None:
        """I73: wrap the write-door steps with monotonic timers, only when
        ``observability.write_timers`` is on (otherwise nothing is touched)."""
        if not config.observability.write_timers:
            return
        timers = self._write_timers = StepTimers()
        self._timed_attrs = []

        def wrap(owner: object, attr: str, step: str, *, engine: bool = False) -> None:
            fn = getattr(owner, attr, None)
            if fn is None:
                return
            setattr(owner, attr, timed(timers, step, fn))
            if engine:
                self._timed_attrs.append(attr)

        wrap(self, "write", "write_total", engine=True)
        wrap(self, "_screen_write", "firewall", engine=True)
        wrap(self, "_redact_fields", "redaction", engine=True)
        wrap(self, "_assess_write", "firewall_assess", engine=True)
        wrap(self, "_govern_write", "sensitivity_tags", engine=True)
        wrap(self, "_grade_sensitivity", "llm_sensitivity", engine=True)
        wrap(self, "_annotate_perspective", "perspective_tags", engine=True)
        wrap(self, "_append_and_project", "append_and_project", engine=True)
        wrap(self._embedder, "embed", "embed")
        for projector in self._projectors:
            wrap(projector, "apply", f"project:{projector.name}")
        semantic = self._semantic
        if semantic is not None:
            wrap(semantic, "_write_primary", "semantic_write")
            wrap(semantic, "_confirm_duplicate", "dedup")
            wrap(semantic, "_resolve_conflict", "conflict_ladder")
            wrap(getattr(semantic, "_extractor", None), "extract", "llm_extract")
            wrap(getattr(semantic, "_write_pipeline", None), "run", "llm_edges")

    def write_timers(self, *, reset: bool = False) -> dict[str, dict[str, float | int]]:
        """I73: per-step write-path timings since ``start()`` or the last reset.

        ``{step: {count, total_ms, mean_ms, p50_ms, p95_ms}}``; steps are inclusive and
        may nest (see :mod:`memspine.observability.timers`). Empty unless
        ``observability.write_timers`` is on."""
        return self._write_timers.snapshot(reset=reset) if self._write_timers else {}

    async def stop(self) -> None:
        await self._teardown()

    async def _teardown(self) -> None:
        task = self._teardown_task
        retryable_failure = False
        if task is not None and task.done():
            try:
                task.result()
            except _EngineTeardownError as exc:
                retryable_failure = exc.retryable
            except BaseException:
                pass
        if task is None or retryable_failure:
            task = asyncio.create_task(self._teardown_inner(), name="memspine-engine-teardown")
            self._teardown_task = task
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is None or current.cancelling() == 0:
                    # The inner task itself reached a cancelled terminal state.
                    break
                # Repeated caller cancellation must not detach the shared
                # teardown task while it still owns provider or native work.
                cancelled = True
            except BaseException:
                break
        if cancelled:
            try:
                task.result()
            except BaseException as cleanup_error:
                _log.error(
                    "engine.teardown_incomplete",
                    failures=[self._cleanup_error_detail(cleanup_error)],
                )
            raise asyncio.CancelledError
        task.result()

    async def _teardown_inner(self) -> None:
        self._provider_tearing_down = True
        if self._warmup is not None:
            # RM-74: a pending background warm-up stops first (before its resources close).
            await self._warmup.cancel()
        try:
            await self._drain_reranker_build()
        except Exception as exc:
            # A lazy builder that ignores cancellation can still be using its
            # provider and SQL dependencies, so leave those resources open.
            raise _EngineTeardownError(
                "engine teardown blocked before dependency cleanup: reranker build drain "
                f"failed ({type(exc).__name__})",
                retryable=True,
            ) from None

        failures: list[str] = []

        async def attempt(label: str, action: Callable[[], Awaitable[Any] | None]) -> None:
            try:
                result = action()
                if result is not None:
                    await result
            except asyncio.CancelledError as exc:
                failures.append(f"{label} ({type(exc).__name__})")
            except Exception as exc:
                failures.append(f"{label} ({self._cleanup_error_detail(exc)})")

        async def stop_provider_cleanup_worker() -> None:
            if self._provider_changes_controller is not None:
                controller, self._provider_changes_controller = (
                    self._provider_changes_controller,
                    None,
                )
                await controller.stop_cleanup_worker()

        # The cleanup worker uses the same SQL and target strategies as serving;
        # drain it before any scheduler, client, or SQL dependency is stopped.
        await attempt("provider cleanup worker", stop_provider_cleanup_worker)

        async def stop_scheduler() -> None:
            if self._scheduler is not None:
                scheduler, self._scheduler = self._scheduler, None
                await scheduler.stop()

        await attempt("sleep scheduler", stop_scheduler)

        async def stop_derive_scheduler() -> None:
            if self._derive_sched is not None:
                derive_sched, self._derive_sched = self._derive_sched, None
                await derive_sched.stop()

        await attempt("derive scheduler", stop_derive_scheduler)

        async def close_runner() -> None:
            if self._runner is not None:
                runner = self._runner
                await runner.close()
                self._runner = None

        # A Temporal Activity uses the window pipeline's handlers, SQL store and
        # model services. Stop its worker before any of those dependencies close.
        temporal_worker = (
            self._resolved is not None and self._resolved.config.workers.runner == "temporal"
        )
        if temporal_worker:
            try:
                await close_runner()
            except BaseException as exc:
                raise _EngineTeardownError(
                    "engine teardown blocked before outbox dependencies close: "
                    f"Temporal worker shutdown failed ({self._cleanup_error_detail(exc)})",
                    retryable=True,
                ) from None

        seams = self._binding
        # RM-75: the ops / cost ledger and model scheduler leases belong to the lifecycle
        # manager (``_own_lease``), which releases them in its ordered close below; here this
        # Engine only stops using them.
        self._ops_ledger = seams.ops_ledger = self._ops_lease = None
        self._otel = None
        self._cost_ledger = seams.cost_ledger = self._cost_lease = None

        async def detach_model_scheduler() -> None:
            seams.scheduler = seams.gate = seams.slo_ledger = None
            sched, self._sched = self._sched, None
            self._sched_lease = None
            if sched is not None:
                await sched.close_embedder(self._embedder)  # this Engine's executors only

        await attempt("model scheduler", detach_model_scheduler)

        await attempt("asset describer", lambda: asset_describer.shutdown(self))

        async def close_http() -> None:
            if self._http is not None:
                await self._http.close()  # the pool reopens on the next request

        await attempt("HTTP connector", close_http)

        async def stop_windows() -> None:
            if self._windows is not None:
                windows, self._windows = self._windows, None
                await windows.stop()

        await attempt("window workers", stop_windows)

        if not temporal_worker:
            await attempt("task runner", close_runner)

        async def stop_storage() -> None:
            if self._storage is not None:
                storage, self._storage = self._storage, None
                await storage.stop()

        await attempt("SQL storage", stop_storage)

        async def close_container() -> None:
            if self._container is not None:
                # Finalisers close owned provider resources in dependency order.
                container, self._container = self._container, None
                try:
                    await container.close()
                except Exception:
                    resources = self._provider_resources
                    if resources is not None:
                        report = await resources.close_all()
                        if report.failures:
                            raise ProviderResourceCleanupError(report) from None
                    raise

        await attempt("decider weights", self._release_deciders)
        await attempt("provider resources", close_container)
        for attr in self._timed_attrs:  # I73: drop the instance wrappers, restore the methods
            self.__dict__.pop(attr, None)
        self._timed_attrs = []
        self._write_timers = None

        async def release_tap() -> None:
            sinks, seams.tap_sinks, seams.tap = seams.tap_sinks, [], None
            for sink in sinks:
                with contextlib.suppress(Exception):
                    sink.close()
            if self._tap_lease is not None:
                lease, self._tap_lease = self._tap_lease, None
                await lease.aclose()

        await attempt("debug tap", release_tap)
        seams.clear()
        _bindings.unregister(seams)

        async def release_registry() -> None:
            # RM-78: withdraw this Engine's retention policy (a private registry also closes
            # what it still retains); idempotent with the container's own release.
            wiring, self._wiring = self._wiring, None
            if wiring is not None:
                await wiring.release_registry()

        await attempt("resource registry", release_registry)
        self._resource_registry = None
        self._started = False
        self._gliner_pool = None
        self._topic_tagger = None
        self._decision = None
        self._window_prepass = None
        if failures:
            _log.error("engine.teardown_incomplete", failures=failures)
            raise _EngineTeardownError("engine teardown incomplete: " + "; ".join(failures))
        self._invalidate_lazy_read_providers()

    def _invalidate_lazy_read_providers(self) -> None:
        """Drop read-provider references after their lifecycle has fully closed."""
        assert not self._reranker_build_tasks
        self._reranker = None
        self._reranker_build_results.clear()
        self._rerank_unavailable = False
        self.__dict__.pop("_rerank_chain_cache", None)
        self.__dict__.pop("_rerank_planned_chain", None)
        self._static_embedder = None
        self._static_unavailable = False

    @staticmethod
    def _cleanup_error_detail(error: BaseException) -> str:
        if isinstance(error, ProviderResourceCleanupError):
            return str(error)
        if isinstance(error, _EngineTeardownError):
            return str(error)
        if isinstance(error, BaseExceptionGroup):
            details = [Engine._cleanup_error_detail(item) for item in error.exceptions]
            return "; ".join(dict.fromkeys(details))
        return type(error).__name__

    async def _drain_reranker_build(self) -> None:
        """Cancel and drain lazy provider construction before closing its dependencies."""
        async with self._reranker_build_lock:
            tasks = list(self._reranker_build_tasks.values())
            for task in tasks:
                if not task.done():
                    task.cancel()
        pending_tasks = [task for task in tasks if not task.done()]
        if not pending_tasks:
            self._reranker_build_tasks.clear()
            for task in tasks:
                try:
                    task.result()
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    _log.warning("rerank.provider_build_stopped", error=type(exc).__name__)
            return
        timeout_s = 5.0
        if self._resolved is not None:
            timeout_s = self._resolved.config.runtime.provider_services.health_timeout_s
        done, pending = await asyncio.wait(pending_tasks, timeout=timeout_s)
        if pending:
            # Keep dependencies open rather than racing a builder that ignored cancellation.
            raise TimeoutError("reranker builder did not stop before provider teardown")
        self._reranker_build_tasks.clear()
        done.update(task for task in tasks if task.done())
        for task in done:
            try:
                task.result()
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                _log.warning("rerank.provider_build_stopped", error=type(exc).__name__)

    # ── thin sync wrappers (D-01) ────────────────────────────────────────────
    #
    # All sync verbs dispatch onto ONE long-lived background loop so aiosqlite
    # connections stay bound to a living loop across calls (a fresh
    # asyncio.run() per verb would strand pooled connections on dead loops).

    def start_sync(self) -> Self:
        return self._run_sync(self.start())

    def write_sync(self, content: str, **kwargs: Any) -> MemoryRecord:
        return self._run_sync(self.write(content, **kwargs))

    def retrieve_sync(self, **kwargs: Any) -> list[MemoryRecord]:
        return self._run_sync(self.retrieve(**kwargs))

    def stop_sync(self) -> None:
        self._run_sync(self.stop())
        self._close_sync_loop()

    def _run_sync(self, coro: Coroutine[Any, Any, _T]) -> _T:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            coro.close()
            raise MemspineError(
                "sync wrapper called from inside a running event loop — "
                "use the async API (await engine.<verb>()) here"
            )
        if self._sync_loop is None or self._sync_loop.is_closed():
            loop = asyncio.new_event_loop()
            thread = threading.Thread(target=loop.run_forever, name="memspine-sync", daemon=True)
            thread.start()
            self._sync_loop, self._sync_thread = loop, thread
        return asyncio.run_coroutine_threadsafe(coro, self._sync_loop).result()

    def _close_sync_loop(self) -> None:
        if self._sync_loop is not None and not self._sync_loop.is_closed():
            self._sync_loop.call_soon_threadsafe(self._sync_loop.stop)
            if self._sync_thread is not None:
                self._sync_thread.join(timeout=5)
            self._sync_loop.close()
        self._sync_loop = None
        self._sync_thread = None
