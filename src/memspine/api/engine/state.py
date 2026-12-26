"""State shared by every part of the Engine."""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Self

from dishka import AsyncContainer

from memspine.api.engine.support import _AdmittedNamespaceLocks
from memspine.compose.compression import CompressionPolicy
from memspine.compose.pack import AssemblyPolicy
from memspine.config.loader import ResolvedConfig
from memspine.config.schema import MemspineConfig
from memspine.core.owner_check import InjectionLog
from memspine.core.policies.scoring import ScoringPolicy
from memspine.derive.pipeline.stages.context import FindEntities, PipelineContext, Summarize
from memspine.derive.run.scheduler import DerivationScheduler
from memspine.economy import ledger as _economy_ledger
from memspine.exceptions import MemspineError
from memspine.ingest.write import _NeighbourBatch
from memspine.memories.associative.entities import EntityPolicy
from memspine.memories.associative.entity_index import EntityIndexProjector
from memspine.memories.associative.store import AssociativeMemory
from memspine.memories.episodic.store import EpisodicMemory
from memspine.memories.procedural.skills import ProceduralMemory
from memspine.memories.prospective.watches import ProspectiveMemory
from memspine.memories.reflective.reflections import ReflectiveMemory
from memspine.memories.resource.store import ResourceMemory
from memspine.memories.semantic.store import SemanticMemory
from memspine.memories.semantic.write_pipeline import ExtractEdges
from memspine.memories.shared.grants import SharedMemory
from memspine.memories.working.manager import WorkingMemory
from memspine.models.encoders.query import QueryEncoder
from memspine.observability import bindings as _bindings
from memspine.observability import tap
from memspine.observability.timers import StepTimers
from memspine.ops import ledger as _ops
from memspine.ops.otel import OtelExporter
from memspine.prompts.registry import PromptRegistry
from memspine.providers.contracts import SqlAccess
from memspine.providers.control import EngineProviderChanges, ProviderChangeRuntime
from memspine.providers.lifecycle import ProviderLifecycleManager
from memspine.providers.rerank import RerankSettings
from memspine.providers.shared import Lease, ResourceRegistry, shared_registry
from memspine.read.freshness import SourceSeqTracker
from memspine.runtime import scheduler as _scheduler_rt
from memspine.runtime.container import Wiring, memory_policy
from memspine.runtime.warmup import WarmState, WarmupController
from memspine.services.cache.base import KVCache
from memspine.services.cache.semantic import CachedExtractor
from memspine.services.decider.decider import Decider
from memspine.services.documents.base import DocumentStore
from memspine.services.embedding.base import EmbeddingService
from memspine.services.graph.base import GraphStore
from memspine.services.lexical.base import LexicalStore
from memspine.services.llm.base import LLMRouter
from memspine.services.rerank.base import Reranker
from memspine.services.storage.graph_admission import GraphAdmissionGate
from memspine.services.storage.graph_rebuild_port import (
    GraphRebuildQuiescenceGuard,
    GraphRebuildRecoveryReceipt,
    GraphRebuildRecoveryRequest,
    GraphRouteCertificate,
    GraphRoutePort,
)
from memspine.services.storage.maintenance_admission import MaintenanceAdmissionGate
from memspine.services.storage.records_port import RecordsStore
from memspine.services.vector.base import VectorStore
from memspine.store.events import MemoryEvent
from memspine.store.projections.projector import Projector
from memspine.store.records import MemoryRecord, PiiTier, SourceInfo
from memspine.trust.firewall import Firewall, QueryHistory
from memspine.workers.runner import TaskRunner
from memspine.workers.scheduler import SleepScheduler
from memspine.workers.windows import WindowPipeline


class EngineState:
    """State shared by every part of the Engine."""

    def __init__(
        self,
        template: str | None = None,
        user_config: str | Path | dict[str, Any] | None = None,
        dotenv_path: str | Path | None = ".env",
        provider_change_runtime: ProviderChangeRuntime | None = None,
        **overrides: Any,
    ) -> None:
        self._template = template
        self._user_config = user_config
        self._dotenv_path = dotenv_path
        self._overrides = overrides
        # Deliberately programmatic and non-serializable: cleanup strategies and
        # revision guards are trusted application dependencies, not YAML config.
        self._provider_change_runtime = provider_change_runtime
        self._provider_changes_controller: EngineProviderChanges | None = None
        self._resolved: ResolvedConfig | None = None
        self._enabled: set[str] = set()
        self._auto_enabled: list[str] = []
        self._sql: SqlAccess | None = None
        self._provider_resources: ProviderLifecycleManager | None = None
        self._gliner_pool: Any | None = None
        #: RM-106: the opt-in GLiNER topic tagger (``model.extraction.topic``), set at
        #: start; None when the slot is absent.
        self._topic_tagger: Any | None = None
        self._decision: Any | None = None
        self._provider_results: dict[str, Any] = {}
        self._provider_owner_id: str | None = None
        self._graph_routes: GraphRoutePort | None = None
        self._graph_route: GraphRouteCertificate | None = None
        self._graph_gate: GraphAdmissionGate | None = None
        self._maintenance_gate: MaintenanceAdmissionGate | None = None
        self._pending_graph_recovery: (
            tuple[GraphRebuildRecoveryRequest, GraphRebuildQuiescenceGuard] | None
        ) = None
        self._graph_recovery_receipt: GraphRebuildRecoveryReceipt | None = None
        self._recovery_parent_operation_id: str | None = None
        self._reranker_build_lock = asyncio.Lock()
        #: Keyed by the resolved :class:`RerankSettings` (one build per distinct chain entry).
        self._reranker_build_results: dict[RerankSettings, Any | None] = {}
        self._reranker_build_tasks: dict[RerankSettings, asyncio.Task[Any | None]] = {}
        self._provider_tearing_down = False
        self._teardown_task: asyncio.Task[None] | None = None
        # Inside a projection batch (ingest_messages): the last seq each
        # projector applied, checkpointed when the batch flushes. None outside.
        self._batch_offsets: dict[str, int] | None = None
        # Phase 2: one shared KV cache + the optional clients backing it.
        self._cache: KVCache | None = None
        #: #43: the extraction cache, kept so erasure can purge an erased text's entry.
        self._cached_extractor: CachedExtractor | None = None
        self._storage: RecordsStore | None = None
        self._projectors: list[Projector] = []
        #: RM-130: the entity name index projector and the entity policy of the write path
        self._entity_index: EntityIndexProjector | None = None
        self._entity_policy: EntityPolicy | None = None
        self._embedder: EmbeddingService | None = None
        self._vector: VectorStore | None = None
        self._lexical: LexicalStore | None = None
        self._graph: GraphStore | None = None
        #: ADR-081 ``storage.documents`` (None when the slot is not configured).
        self._documents: DocumentStore | None = None
        self._llm: LLMRouter | None = None
        self._working: WorkingMemory | None = None
        self._semantic: SemanticMemory | None = None
        self._episodic: EpisodicMemory | None = None
        self._resource: ResourceMemory | None = None
        self._procedural: ProceduralMemory | None = None
        self._reflective: ReflectiveMemory | None = None
        self._associative: AssociativeMemory | None = None
        self._prospective: ProspectiveMemory | None = None
        self._shared: SharedMemory | None = None
        self._prompts: PromptRegistry | None = None
        #: W1: the adaptive-window write (``write.window_extract``), None when off.
        self._windows: WindowPipeline | None = None
        self._scoring: ScoringPolicy | None = None
        self._assembly: AssemblyPolicy | None = None
        self._assembly_compression: CompressionPolicy | None = None
        self._reranker: Reranker | None = None
        self._rerank_unavailable = False
        self._rerank_calls = 0  # E8 attempts / failures, read by rerank_stats()
        self._rerank_failures = 0
        self._rerank_gated = 0  # N41: reranks whose order was not used (low confidence)
        #: N60: sentence vectors per (record id, content) for the MaxSim leg.
        self._sentence_vectors: dict[tuple[str, str], list[list[float]]] = {}
        #: read.lexical_strip_names: speaker names per namespace, keyed by record count
        self._speaker_names: dict[str, tuple[int, frozenset[str]]] = {}
        #: I39 perspective layer: per namespace, the participants seen and the last speaker
        self._persp_state: dict[str, dict[str, Any]] = {}
        #: ADR-106: (namespace, session) -> the people who spoke there (``_conversation_people``).
        self._session_people: dict[tuple[str, str], tuple[str, ...]] = {}
        #: I64: record ids injected in the last replies, per (namespace, session)
        self._injections = InjectionLog()
        #: I60: word set of each namespace's records, keyed by record count
        self._entity_vocab: dict[str, tuple[int, frozenset[str]]] = {}
        #: E04 / E03: the asset adapter and the external-evidence broker, built on first use
        self._assets: Any = None
        #: RM-113 item 18: the asset registry (records database tables), built on first use
        self._asset_rows: Any = None
        self._external: Any = None
        self._external_provider: Any = None
        self._http: Any = None  # RM-113: shared HTTP connector (see _http_connector)
        #: read.session_leg: unit vector per (record id, content)
        self._session_vectors: dict[tuple[str, str], list[float]] = {}
        # E4 (ADR-020): whether the vector leg runs the two-stage quantized
        # rescore (manifest-driven + vector.quantization override). Off => the
        # exact query() path, byte-identical to the pre-E4 pipeline.
        self._rescore_active = False
        # E4 model2vec static-embedding prefilter (opt-in, default off). The
        # embedder loads lazily; a missing [static] extra self-disables the
        # stage once (skip-log), never crashes retrieval.
        self._static_embedder: EmbeddingService | None = None
        self._static_prefilter_on = False
        self._static_unavailable = False
        # SF-1/ADR-018: latch so the "invalidation watches never fire under
        # event_log.mode=ephemeral" warning is logged at most once per engine.
        self._ephemeral_watch_warned = False
        self._session_ticks: dict[tuple[str, str, datetime], int] = {}  # F5: session_sequence
        self._inflate: CompressionPolicy = CompressionPolicy.bind()
        self._firewall: Firewall = Firewall()
        self._query_history = QueryHistory()
        self._summarize: Summarize | None = None
        #: #61: the read-time query encoder (``read.query_encoder``), built on first use.
        self._query_encoder: QueryEncoder | None = None
        self._extract_edges: ExtractEdges | None = None
        self._extract_session_edges: ExtractEdges | None = None
        self._runner: TaskRunner | None = None
        self._sched: _scheduler_rt.Scheduler | None = None  # RT-02
        self._cost_ledger: _economy_ledger.WriteCostLedger | None = None  # W2-12
        self._ops_ledger: _ops.OpsLedger | None = None  # T5-06 (observability.ops_ledger)
        #: RM-75 (ADR-079 decision 5): this Engine's gate, ledgers and tap, bound on every public
        #: call (and inherited by the tasks it spawns); shared leases on the keyed instances.
        self._binding = _bindings.EngineBinding()
        self._seam_token = uuid.uuid4().hex
        self._sched_lease: Lease[_scheduler_rt.Scheduler] | None = None
        self._cost_lease: Lease[_economy_ledger.WriteCostLedger] | None = None
        self._ops_lease: Lease[_ops.OpsLedger] | None = None
        self._tap_lease: Lease[tap.TapState] | None = None
        self._otel: OtelExporter | None = None  # T5-06 (observability.otel)
        self._scheduler: SleepScheduler | None = None  # D1: autonomous sleep loop
        #: O4-01a: namespace jobs, leases, watermarks and triggers (``offline.sleep``).
        self._derive_sched: DerivationScheduler | None = None
        #: O4-01b: latest raw-turn seq per namespace (``offline.budget``, ``read.freshness``).
        self._freshness_tracker: SourceSeqTracker | None = None
        self._started = False
        self._write_locks: dict[str, asyncio.Lock] = _AdmittedNamespaceLocks(self)
        #: #63: open neighbour batches per namespace (they observe every write).
        self._neighbour_batches: dict[str, list[_NeighbourBatch]] = {}
        self._last_write_action: str = "added"  # G8: read by write_ex()
        self._write_timers: StepTimers | None = (
            None  # I73: set only under observability.write_timers
        )
        self._timed_attrs: list[
            str
        ] = []  # engine attributes wrapped by the timers (restored at stop)
        #: B0 read ledger: (namespace, session) -> {record_id: view trust at read}
        self._read_ledger: dict[tuple[str, str], dict[str, float]] = {}
        #: B0 ``turn`` mode: ledgers a write has used since their last read. The
        #: next read on such a key starts a fresh turn (R4-1).
        self._ledger_written: set[tuple[str, str]] = set()
        #: W2-03 (write.role_policy): the session's last read for the echo guard, and its counters
        self._last_read: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
        self._role_metrics: Counter[str] = Counter()
        self._sync_loop: asyncio.AbstractEventLoop | None = None
        self._sync_thread: threading.Thread | None = None
        #: #49: the audit hash chain head (None = not loaded from the log yet).
        self._audit_head: tuple[int, str, datetime | None] | None = None
        self._audit_lock = asyncio.Lock()
        #: #48: the retention clock (tests swap in a fake one).
        self._clock: Callable[[], datetime] = lambda: datetime.now(UTC)
        #: #53: ``episodic.policies.sessions.passive_after`` (None: lifecycle off) and,
        #: per namespace, the PASSIVE session ids (loaded lazily, dropped after a sleep).
        self._sessions_horizon: timedelta | None = None
        self._passive_sessions: dict[str, set[str]] = {}
        #: F-08: the DI container of the current start (None before start and after stop).
        self._container: AsyncContainer | None = None
        #: RM-78: the registry this Engine shares resources through (set at start).
        self._resource_registry: ResourceRegistry | None = None
        #: RM-77: the durable store this Engine shares with others (None: ``:memory:``)
        self._store_identity: str | None = None
        self._wiring: Wiring | None = None
        #: RM-74: this Engine's warm-up (None before start and after stop).
        self._warmup: WarmupController | None = None

    # -- RM-74: warm-up after start (ADR-079 decision 3) ----------------------------------

    def _registry(self) -> ResourceRegistry:
        """The resource registry of this start (``runtime.shared_resources.scope``)."""
        return self._resource_registry or shared_registry()

    # ── data-subject rights + audit (#46-#50) ─────────────────────────────────

    @property
    def is_started(self) -> bool:
        """Whether :meth:`start` has completed (and :meth:`stop` has not run)."""
        return self._started

    @property
    def config(self) -> MemspineConfig:
        """The effective configuration of a started engine (read-only by convention)."""
        self._require_started()
        return self._config()

    @property
    def documents(self) -> DocumentStore | None:
        """ADR-081 ``storage.documents``: the started engine's document store (None when the
        slot is not configured). Documents put with ``record_ids`` are removed by a hard
        forget or erasure of those records once no other record references them."""
        self._require_started()
        return self._documents

    def _config(self) -> MemspineConfig:
        assert self._resolved is not None
        return self._resolved.config

    # ── internals ────────────────────────────────────────────────────────────

    def _require_started(self) -> RecordsStore:
        if not self._started or self._storage is None:
            raise MemspineError("Engine not started — call start() first")
        return self._storage

    async def _records(
        self, namespace: str, memory_type: str | None = None, group_id: str | None = None
    ) -> list[MemoryRecord]:
        """I2: ``list_records`` (snapshot-aware via :func:`_snapshot_listings`)."""
        return await self._require_started().list_records(namespace, memory_type, group_id)

    def _namespace_lock(self, namespace: str) -> asyncio.Lock:
        """The same per-namespace lock every write verb holds — handed to
        pipelines so their read-then-write units serialize with forget (M5)."""
        return self._write_locks.setdefault(namespace, asyncio.Lock())

    @staticmethod
    def _memory_policy(config: MemspineConfig, memory_type: str) -> dict[str, Any]:
        return memory_policy(config, memory_type)

    if TYPE_CHECKING:
        # Provided by the other parts of Engine; declared here for the type checker only.
        async def __aenter__(self) -> Self: ...

        async def __aexit__(self, *exc: object) -> None: ...

        async def start(self) -> Self: ...

        def warm_state(self) -> dict[str, WarmState]: ...

        async def stop(self) -> None: ...

        async def write(
            self,
            content: str,
            namespace: str = "default",
            memory_type: str = "semantic",
            source: SourceInfo | None = None,
            pii_tier: PiiTier = PiiTier.NONE,
            actor: str = "user",
            entity: str | None = None,
            attribute: str | None = None,
            group_id: str | None = None,
            tags: list[str] | None = None,
            derived_from: Sequence[str] | None = None,
            valid_from: datetime | None = None,
            session_id: str | None = None,
            ledger_id: str | None = None,
            extraction_hint: str | None = None,
            parent_weights: Mapping[str, float] | None = None,
            purposes: Sequence[str] | None = None,
            reply_to: str | None = None,
            participants: Sequence[str] | None = None,
            visibility: str | None = None,
        ) -> MemoryRecord: ...

        async def _screen_derived(
            self, record: MemoryRecord, trust_cap: list[float]
        ) -> tuple[MemoryRecord, list[str]]: ...

        async def retrieve(
            self,
            namespace: str = "default",
            memory_type: str | None = None,
            group_id: str | None = None,
            tags: list[str] | None = None,
            include_held: bool = False,
            purpose: str | None = None,
            include_passive: bool = False,
        ) -> list[MemoryRecord]: ...

        def _decider_active(self, task: str) -> bool: ...

        def _decider_adapter(self) -> Decider: ...

        async def _release_deciders(self) -> None: ...

        async def _descendants(
            self, storage: RecordsStore, ns: str, seeds: Sequence[str]
        ) -> list[str]: ...

        async def _audit_read(
            self, verb: str, namespace: str, record_ids: Sequence[str]
        ) -> None: ...

        async def _audit_action(
            self,
            action: str,
            ns: str,
            record_ids: Sequence[str],
            *,
            actor: str,
            reason: str | None,
            **extra: object,
        ) -> None: ...

        async def expire_retention(self, now: datetime | None = None) -> dict[str, object]: ...

        async def _withheld_texts(self) -> list[str]: ...

        async def _gated_assess(self, record: MemoryRecord) -> MemoryRecord: ...

        async def _rerank_provider(self) -> Reranker | None: ...

        def _build_provider_changes_controller(
            self, runtime: ProviderChangeRuntime
        ) -> EngineProviderChanges: ...

        async def _append_and_project(self, event: MemoryEvent) -> None: ...

        async def _inherit_governance(self, event: MemoryEvent) -> MemoryEvent: ...

        @asynccontextmanager
        def _operation_hold(self, kind: Literal["read", "mutation"]) -> AsyncIterator[None]: ...

        async def _derived_parents_gone(
            self, namespace: str, parents: Sequence[str], site: str
        ) -> bool: ...

        async def _offline_live(self, records: list[MemoryRecord]) -> list[MemoryRecord]: ...

        def _pipeline_ctx(self) -> PipelineContext: ...

        def _build_topic_tagger(self, config: MemspineConfig) -> Any | None: ...

        def _sensitivity_model(self) -> Any | None: ...

        def _build_windows(self, config: MemspineConfig) -> WindowPipeline | None: ...

        def _build_summarize(self) -> Summarize | None: ...

        def _edge_extract_callable(
            self, max_rounds: int, condition: str | None = None
        ) -> ExtractEdges: ...

        def _build_edge_extractor(self, config: MemspineConfig) -> ExtractEdges | None: ...

        def _build_session_edge_extractor(self, config: MemspineConfig) -> ExtractEdges | None: ...

        def _entity_finder(self) -> FindEntities | None: ...
