"""Find candidates: retrieval legs, fusion, lifting and gates."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

from memspine.api.engine.state import EngineState
from memspine.compose.pack import AssembledContext
from memspine.models.encoders.query import QueryEncoder
from memspine.models.encoders.query.perspective import PerspectiveOptions, QuestionPerspective
from memspine.models.encoders.query.temporal_query import LegHit, NamedLeg
from memspine.prompts.models import ReadPlan
from memspine.read.pipeline import fusion as read_fusion
from memspine.read.pipeline import gate as read_gate
from memspine.read.pipeline import legs as read_legs
from memspine.read.pipeline import lift as read_lift
from memspine.read.pipeline import rerank as read_rerank
from memspine.read.pipeline.state import ReadResult
from memspine.services.lexical.base import LexicalHit
from memspine.services.storage.records_port import RecordsStore
from memspine.services.vector.base import VectorHit
from memspine.store.records import MemoryRecord


class RetrievalPart(EngineState):
    """Find candidates: retrieval legs, fusion, lifting and gates."""

    async def _probe_legs(
        self,
        ns: str,
        text: str,
        vector: list[float],
        fetch_k: int,
        lexical: bool,
    ) -> list[list[LegHit]]:
        return await read_legs._probe_legs(self, ns, text, vector, fetch_k, lexical)

    def _encoder(self) -> QueryEncoder:
        return read_legs._encoder(self)

    async def _encoder_legs(self, ns: str, query: str) -> list[list[LegHit]]:
        return await read_legs._encoder_legs(self, ns, query)

    async def _metadata_legs(
        self, ns: str, query: str, fetch_k: int, *, temporal: Sequence[LegHit] = ()
    ) -> list[list[LegHit]]:
        return await read_legs._metadata_legs(self, ns, query, fetch_k, temporal=temporal)

    async def _person_time_leg(self, ns: str, plan: ReadPlan) -> list[LegHit]:
        return await read_legs._person_time_leg(self, ns, plan)

    def _graph_admit(self, ns: str, *, history: bool = False) -> Callable[[MemoryRecord], bool]:
        return read_legs._graph_admit(self, ns, history=history)

    async def _graph_seeds(
        self,
        ns: str,
        query: str,
        fallback_ids: Sequence[str] = (),
    ) -> list[str]:
        return await read_legs._graph_seeds(self, ns, query, fallback_ids)

    async def _graph_walk(
        self,
        ns: str,
        query: str,
        fallback_ids: Sequence[str] = (),
        *,
        history: bool = False,
    ) -> list[tuple[MemoryRecord, int]]:
        return await read_legs._graph_walk(self, ns, query, fallback_ids, history=history)

    async def _graph_node_legs(
        self,
        ns: str,
        query: str,
        query_vector: list[float],
        fetch_k: int,
    ) -> list[list[LegHit]]:
        return await read_legs._graph_node_legs(self, ns, query, query_vector, fetch_k)

    async def _mmr_order(
        self,
        query: str,
        scored: list[tuple[MemoryRecord, float]],
        lam: float,
    ) -> list[tuple[MemoryRecord, float]]:
        return await read_fusion._mmr_order(self, query, scored, lam)

    async def _maxsim_leg(
        self,
        ns: str,
        query_vector: list[float],
        vector_hits: Sequence[Any],
        lexical_hits: Sequence[Any],
    ) -> list[list[LegHit]]:
        return await read_legs._maxsim_leg(self, ns, query_vector, vector_hits, lexical_hits)

    def _perspective_options(self) -> PerspectiveOptions:
        return read_lift._perspective_options(self)

    async def _persp_state_for(self, ns: str) -> dict[str, Any]:
        return await read_lift._persp_state_for(self, ns)

    async def _annotate_perspective(
        self,
        ns: str,
        content: str,
        role: str,
        tags: list[str] | None,
        opts: PerspectiveOptions,
        when: datetime | None = None,
    ) -> list[str]:
        return await read_lift._annotate_perspective(self, ns, content, role, tags, opts, when)

    async def _question_perspective(self, ns: str, query: str) -> QuestionPerspective:
        return await read_lift._question_perspective(self, ns, query)

    def _penalise_reinjected(
        self,
        candidates: list[tuple[MemoryRecord, float]],
        ns: str,
        session_id: str,
    ) -> list[tuple[MemoryRecord, float]]:
        return read_fusion._penalise_reinjected(self, candidates, ns, session_id)

    async def _entity_vocabulary(self, ns: str) -> frozenset[str]:
        return await read_lift._entity_vocabulary(self, ns)

    async def _asset_overlay(
        self,
        query: str,
        ns: str,
        context: AssembledContext,
    ) -> AssembledContext:
        return await read_legs._asset_overlay(self, query, ns, context)

    async def _external_overlay(
        self,
        query: str,
        ns: str,
        context: AssembledContext,
    ) -> AssembledContext:
        return await read_legs._external_overlay(self, query, ns, context)

    async def _read_overlay(
        self,
        query: str,
        ns: str,
        context: AssembledContext,
        session_id: str | None,
        *,
        shared: bool = False,
    ) -> AssembledContext:
        return await read_legs._read_overlay(self, query, ns, context, session_id, shared=shared)

    async def _perspective_leg(
        self, ns: str, qp: QuestionPerspective, vector_hits: Sequence[Any]
    ) -> list[list[LegHit]]:
        return await read_lift._perspective_leg(self, ns, qp, vector_hits)

    def _apply_perspective(
        self,
        candidates: list[tuple[MemoryRecord, float]],
        qp: QuestionPerspective,
    ) -> list[tuple[MemoryRecord, float]]:
        return read_lift._apply_perspective(self, candidates, qp)

    async def _strip_speaker_names(self, ns: str, query: str) -> str:
        return await read_legs._strip_speaker_names(self, ns, query)

    async def _session_leg(
        self,
        ns: str,
        query_vector: list[float],
        fetch_k: int,
    ) -> list[list[LegHit]]:
        return await read_legs._session_leg(self, ns, query_vector, fetch_k)

    async def _speaker_vote_leg(
        self,
        ns: str,
        query: str,
        query_vector: list[float],
        vector_hits: Sequence[Any],
        fetch_k: int,
    ) -> list[list[LegHit]]:
        return await read_legs._speaker_vote_leg(
            self, ns, query, query_vector, vector_hits, fetch_k
        )

    @staticmethod
    def _bridge_gate(query: str, read: Any) -> bool:
        return read_legs._bridge_gate(query, read)

    async def _bridge_leg(
        self,
        query: str,
        ns: str,
        scored: Sequence[tuple[MemoryRecord, float]],
        *,
        session_id: str | None,
        keep_k: int,
        hide: Callable[[MemoryRecord], bool] | None,
        probes: Sequence[str],
    ) -> NamedLeg | None:
        return await read_legs._bridge_leg(
            self,
            query,
            ns,
            scored,
            session_id=session_id,
            keep_k=keep_k,
            hide=hide,
            probes=probes,
        )

    async def _anchor_legs(
        self,
        ns: str,
        vector_hits: Sequence[Any],
        lexical_hits: Sequence[Any],
        fetch_k: int,
    ) -> list[list[LegHit]]:
        return await read_legs._anchor_legs(self, ns, vector_hits, lexical_hits, fetch_k)

    def _leg_weights_for(self, query: str) -> dict[str, float]:
        return read_legs._leg_weights_for(self, query)

    async def _with_session_neighbours(
        self,
        ns: str,
        candidates: list[tuple[MemoryRecord, float]],
        documents: list[str],
        width: int,
    ) -> list[str]:
        return await read_legs._with_session_neighbours(self, ns, candidates, documents, width)

    async def _graph_rerank(
        self,
        ns: str,
        query: str,
        candidates: list[tuple[MemoryRecord, float]],
    ) -> list[tuple[MemoryRecord, float]]:
        return await read_legs._graph_rerank(self, ns, query, candidates)

    async def _causal_walk(
        self,
        ns: str,
        candidates: list[tuple[MemoryRecord, float]],
        group_id: str | None,
        tags: list[str] | None,
        memory_type: str | None,
    ) -> list[tuple[MemoryRecord, float]]:
        return await read_legs._causal_walk(self, ns, candidates, group_id, tags, memory_type)

    async def _community_gate(
        self,
        ns: str,
        query: str,
        vector_hits: Sequence[VectorHit],
        lexical_hits: Sequence[LexicalHit],
        extra_legs: list[list[LegHit]],
        use_hybrid: bool,
    ) -> list[str]:
        return await read_legs._community_gate(
            self,
            ns,
            query,
            vector_hits,
            lexical_hits,
            extra_legs,
            use_hybrid,
        )

    async def _admitted_edge_sources(self, ns: str, fact: MemoryRecord) -> int:
        return await read_legs._admitted_edge_sources(self, ns, fact)

    async def _edge_sources(self, storage: RecordsStore, fact: MemoryRecord) -> int:
        return await read_legs._edge_sources(self, storage, fact)

    async def _vector_leg(
        self,
        ns: str,
        query_vector: list[float],
        fetch_k: int,
    ) -> list[VectorHit]:
        return await read_legs._vector_leg(self, ns, query_vector, fetch_k)

    async def _lexical_leg(self, ns: str, text: str, fetch_k: int) -> list[LexicalHit]:
        return await read_legs._lexical_leg(self, ns, text, fetch_k)

    async def _tie_keys(self, record_ids: list[str]) -> dict[str, Any]:
        return await read_fusion._tie_keys(self, record_ids)

    async def _gate_hits(
        self,
        ns: str,
        ranked: list[tuple[str, float]],
        group_id: str | None,
        tags: list[str] | None,
        memory_type: str | None = None,
    ) -> list[tuple[MemoryRecord, float]]:
        return await read_gate._gate_hits(self, ns, ranked, group_id, tags, memory_type)

    async def _gate_raw_tops(self, ns: str, text: str, legs: Sequence[str]) -> dict[str, float]:
        return await read_gate._gate_raw_tops(self, ns, text, legs)

    async def _relevance_gate(
        self, query: str, result: ReadResult, ns: str | None = None
    ) -> ReadResult:
        return await read_gate._relevance_gate(self, query, result, ns)

    async def _applies_to_person(self, ns: str, query: str) -> bool:
        return await read_lift._applies_to_person(self, ns, query)

    async def _cluster_legs(
        self,
        ns: str,
        scored: list[tuple[MemoryRecord, float]],
        fetch_k: int,
    ) -> list[list[LegHit]]:
        return await read_legs._cluster_legs(self, ns, scored, fetch_k)

    async def _session_capped(
        self,
        query: str,
        ns: str,
        want: int,
        cap: int,
        *,
        session_id: str | None,
        hide: Callable[[MemoryRecord], bool] | None,
        probes: Sequence[str],
        legs: Sequence[list[LegHit]],
    ) -> list[tuple[MemoryRecord, float]]:
        return await read_fusion._session_capped(
            self,
            query,
            ns,
            want,
            cap,
            session_id=session_id,
            hide=hide,
            probes=probes,
            legs=legs,
        )

    async def _raw_evidence_strong(
        self, ns: str, query: str, top_k: int, session_id: str | None
    ) -> bool:
        return await read_gate._raw_evidence_strong(self, ns, query, top_k, session_id)

    async def _static_embedding_prefilter(
        self,
        query: str,
        candidates: list[tuple[MemoryRecord, float]],
        top_k: int,
    ) -> list[tuple[MemoryRecord, float]]:
        return await read_rerank._static_embedding_prefilter(self, query, candidates, top_k)

    async def _relevance_filter(
        self, query: str, candidates: list[tuple[MemoryRecord, float]]
    ) -> list[tuple[MemoryRecord, float]]:
        return await read_gate._relevance_filter(self, query, candidates)
