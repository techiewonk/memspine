"""Background learning: sleep, graph reflection, builders and derived deposits."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from typing import Any

from memspine.api.engine.state import EngineState
from memspine.api.engine.support import _graph_mutation_pinned, _graph_read_pinned
from memspine.config.schema import MemspineConfig
from memspine.derive import write as derive_write
from memspine.derive.pipeline import builders as derive_builders
from memspine.derive.pipeline import graph as derive_graph
from memspine.derive.pipeline import integrate as derive_integrate
from memspine.derive.pipeline import scheduler as derive_scheduler
from memspine.derive.pipeline.stages.context import (
    CalibrateEpisode,
    PipelineContext,
    PredictEpisode,
    Summarize,
    SummarizeEntities,
    SummarizeIncremental,
)
from memspine.memories.associative.resolution import ResolveBatch
from memspine.memories.semantic.write_pipeline import ExtractEdges
from memspine.observability import tap
from memspine.semantics.domains import topic_hook
from memspine.services.storage.records_port import RecordsStore
from memspine.store.records import MemoryRecord, SourceInfo
from memspine.workers.list_cards import LabelClasses, ListCard


class BackgroundPart(EngineState):
    """Background learning: sleep, graph reflection, builders and derived deposits."""

    async def add_cues(
        self,
        record_id: str,
        cues: Sequence[str],
        namespace: str = "default",
        source: SourceInfo | None = None,
        actor: str = "user",
        extra_tags: Sequence[str] = (),
        *,
        require_live: bool = False,
    ) -> list[MemoryRecord]:
        """C8': attach anticipatory cues (likely future questions) to a record.

        A cue is a retrieval KEY, never content: with ``read.anticipatory_cues``
        a search hit on a cue resolves to its target record, and only when the
        cue's trust reaches ``read.cue_min_trust``. Each cue goes through the
        write door (firewall screening, quarantine) and its trust is capped at
        the target's, so a cue can never make content more trusted than it is,
        and a low-trust source cannot plant cues that redirect retrieval.

        ``require_live`` (I72, the sleep-cycle deposit): a target that is gone or no
        longer live (forgotten, archived, quarantined) when the cue is about to be
        written skips the cue (audited) instead of raising.
        """
        return await derive_integrate.add_cues(
            self, record_id, cues, namespace, source, actor, extra_tags, require_live=require_live
        )

    async def reflect(
        self,
        content: str,
        source_record_ids: list[str],
        namespace: str = "default",
        actor: str = "assistant",
        source: SourceInfo | None = None,
    ) -> MemoryRecord:
        """Write a reflection derived from existing records (M13.7); see :meth:`_reflect`."""
        return await derive_graph.reflect(
            self, content, source_record_ids, namespace, actor, source
        )

    async def _reflect(
        self,
        content: str,
        source_record_ids: list[str],
        namespace: str = "default",
        actor: str = "assistant",
        source: SourceInfo | None = None,
        *,
        require_live: bool = False,
    ) -> MemoryRecord | None:
        return await derive_graph._reflect(
            self, content, source_record_ids, namespace, actor, source, require_live=require_live
        )

    @_graph_mutation_pinned
    async def associate(
        self,
        src_id: str,
        dst_id: str,
        namespace: str = "default",
        rel: str = "related",
        weight: float = 1.0,
    ) -> None:
        """Link two records (M13.6): a budget-checked LINK event through the
        door (ADR-015); the graph projection materializes the edge. Both
        records must live in ``namespace`` — cross-namespace links refused."""
        return await derive_graph.associate(self, src_id, dst_id, namespace, rel, weight)

    @_graph_read_pinned
    async def related(
        self,
        record_id: str,
        namespace: str = "default",
        k: int = 10,
        strategy: str | None = None,
    ) -> list[MemoryRecord]:
        """Records associated with ``record_id`` over the link graph (D-40).
        ``strategy`` (E1: ``ppr`` default | ``bfs`` | ``rrf``) overrides
        ``memories.associative.policies.related.strategy``. Same E1 gate as
        ``search``: only ACTIVATED, never quarantined, never cross-namespace."""
        return await derive_graph.related(self, record_id, namespace, k, strategy)

    async def _evolve_links(self, ns: str, record: MemoryRecord) -> None:
        return await derive_graph._evolve_links(self, ns, record)

    async def sync_prompt_versions(self, namespace: str = "default") -> list[MemoryRecord]:
        """D-43 §4: record each resolved prompt version as a procedural record
        (reference only — the definition lives in prompts/). Idempotent."""
        return await derive_scheduler.sync_prompt_versions(self, namespace)

    @tap.traced("job")
    async def sleep(self) -> Any:
        """Run the maintenance sleep cycle now (M2/E7): consolidate → decay →
        compress → prune. All steps are idempotent; P3 gives them teeth.

        Under ``offline.sleep`` returns a ``SleepHandle`` at once instead of the stage stats
        (``await handle.wait()`` gives the stats)."""
        return await derive_scheduler.sleep(self)

    def _inflate_all(self, records: list[MemoryRecord], namespace: str) -> list[MemoryRecord]:
        return derive_scheduler._inflate_all(self, records, namespace)

    async def _profile_card_entry_count(self, namespace: str) -> int:
        """Read the derived card inventory without coupling read to derive."""
        from memspine.derive.pipeline.stages.wisdom.profile_card import read_latest_card

        card = await read_latest_card(self._require_started(), namespace)
        return len(card.entries) if card is not None else 0

    async def _write_derived(
        self,
        storage: RecordsStore,
        ns: str,
        record: MemoryRecord,
        memory_type: str,
        actor: str,
        *,
        parents: Sequence[str],
        trust_cap: list[float] | None = None,
        site: str,
    ) -> MemoryRecord:
        """FU-SAFE: the derived-write door for callers outside ``derive`` (procedural lessons)."""
        return await derive_write.write_derived(
            self, storage, ns, record, memory_type, actor,
            parents=parents, trust_cap=trust_cap, site=site,
        )  # fmt: skip

    async def _link_derived_summary(
        self, namespace: str, record: MemoryRecord, parents: Sequence[str], site: str
    ) -> None:
        """FU-SAFE: lineage edges for a summary a stage appended as a raw WRITE event."""
        storage = self._require_started()
        stored = await storage.get_record(record.record_id)
        await derive_write.link_derived(storage, namespace, stored or record, parents, site)

    def _pipeline_ctx(self) -> PipelineContext:
        assert self._storage is not None and self._resolved is not None
        return PipelineContext(
            storage=self._storage,
            config=self._resolved.config,
            append_event=self._append_and_project,
            summarize=self._summarize,
            summarize_incremental=self._build_summarize_incremental(),
            predict_episode=self._build_episode_predictor(),
            calibrate=self._build_calibrator(),
            deposit_surprise=self._deposit_surprise_fact,
            extract_edges=self._extract_edges,
            extract_session_edges=self._extract_session_edges,
            adjudicate_edge=self._build_edge_adjudicator(),
            find_entities=(
                self._entity_finder() if self._extract_session_edges is not None else None
            ),
            mine_facts=self._build_fact_miner(),
            project_assertions=self._build_assertion_projector(),
            date_facts=self._build_fact_dater(),
            deposit_fact=self._deposit_mined_fact,
            deposit_list_card=self._deposit_list_card,
            label_classes=self._build_class_labeller(),
            anticipate=self._build_anticipator(),
            deposit_cues=self._deposit_anticipated_cues,
            reflect=self._build_reflector(),
            deposit_reflection=self._deposit_profile_reflection,
            close_call=derive_builders._build_close_call(self),
            deposit_session_record=self._deposit_session_record,
            screen=self._screen_derived,
            write_fact=self._write_extracted_fact,
            write_summary=self._write_offline_summary,
            erasure_engine=self if self._config().privacy.erasure_rederive else None,
            link_derived=(
                self._link_derived_summary if self._config().write.lineage_table else None
            ),
            live_gate=self._offline_live,
            # Only when associative projects it (ADR-015): an explicit-config
            # graph store without the projector would reorganize a stale graph.
            graph=self._graph if self._associative is not None else None,
            lock=self._namespace_lock,
            parents_gone=self._derived_parents_gone,
            expire_retention=self.expire_retention,
            summarize_entities=self._build_entity_summarizer(),
            resolve_entities=self._build_entity_resolver(),
            embed=self._embedder.embed if self._embedder is not None else None,
            window_edges=(
                self._windows.take_edges
                if self._windows is not None and "edges" in self._windows.sections
                else None
            ),
            sensitivity_model=self._sensitivity_model(),
            topic_tagger=topic_hook(self._config(), self._topic_tagger),
        )

    def _build_entity_summarizer(self) -> SummarizeEntities | None:
        return derive_builders._build_entity_summarizer(self)

    def _build_entity_resolver(self) -> ResolveBatch | None:
        return derive_builders._build_entity_resolver(self)

    def _build_summarize(self) -> Summarize | None:
        return derive_builders._build_summarize(self)

    def _build_summarize_incremental(self) -> SummarizeIncremental | None:
        return derive_builders._build_summarize_incremental(self)

    def _predict_calibrate_role(self, role: str) -> str | None:
        return derive_builders._predict_calibrate_role(self, role)

    def _build_episode_predictor(self) -> PredictEpisode | None:
        return derive_builders._build_episode_predictor(self)

    def _build_calibrator(self) -> CalibrateEpisode | None:
        return derive_builders._build_calibrator(self)

    async def _deposit_surprise_fact(
        self,
        namespace: str,
        text: str,
        entity: str | None,
        attribute: str | None,
        parents: list[str],
        valid_from: datetime,
        session_key: str,
        *,
        kind: str | None = None,
        **_views: Any,
    ) -> MemoryRecord | None:
        return await derive_integrate._deposit_surprise_fact(
            self,
            namespace,
            text,
            entity,
            attribute,
            parents,
            valid_from,
            session_key,
            kind=kind,
            **_views,
        )

    def _build_reflector(self) -> Any:
        return derive_builders._build_reflector(self)

    async def _deposit_profile_reflection(
        self, namespace: str, content: str, evidence_ids: list[str], session_key: str
    ) -> MemoryRecord | None:
        return await derive_integrate._deposit_profile_reflection(
            self, namespace, content, evidence_ids, session_key
        )

    async def _deposit_session_record(
        self,
        namespace: str,
        kind: str,
        text: str,
        parents: list[str],
        valid_from: datetime,
        session_id: str,
        *,
        extends: str | None = None,
        when_text: str | None = None,
        participants: Sequence[str] = (),
        idem_key: str = "",
        folded: bool = False,
    ) -> MemoryRecord | None:
        """O4-02: a call-2 summary or episode through the derived-write door."""
        return await derive_integrate._deposit_session_record(
            self,
            namespace,
            kind,
            text,
            parents,
            valid_from,
            session_id,
            extends=extends,
            when_text=when_text,
            participants=participants,
            idem_key=idem_key,
            folded=folded,
        )

    def _build_anticipator(self) -> Any:
        return derive_builders._build_anticipator(self)

    async def _deposit_anticipated_cues(
        self, namespace: str, record_id: str, cues: list[str], session_key: str
    ) -> list[MemoryRecord]:
        return await derive_integrate._deposit_anticipated_cues(
            self, namespace, record_id, cues, session_key
        )

    def _build_assertion_projector(self) -> Any:
        return derive_builders._build_assertion_projector(self)

    def _build_fact_miner(self) -> Any:
        return derive_builders._build_fact_miner(self)

    def _build_fact_dater(self) -> Any:
        return derive_builders._build_fact_dater(self)

    async def _deposit_mined_fact(
        self,
        namespace: str,
        text: str,
        entity: str | None,
        attribute: str | None,
        parents: list[str],
        valid_from: datetime,
        session_key: str,
        *,
        kind: str | None = None,
        happened: str | None = None,
        said: str | None = None,
        persons: list[str] | None = None,
        location: str | None = None,
        topic: str | None = None,
        extra_tags: Sequence[str] = (),
        visibility_only: Sequence[str] = (),
        require_live: Sequence[str] = (),
        trust_cap: float | None = None,
        envelope: dict[str, Any] | None = None,
        supersedes: str | None = None,
        ends: str | None = None,
        also_ends: Sequence[str] = (),
        wrong: bool = False,
        ended_by: str | None = None,
        contests: str | None = None,
        reader_notes: Sequence[str] = (),
        noted_on: Sequence[tuple[str, str]] = (),
        ends_fewer: Sequence[tuple[str, bool]] = (),
        unsure: Sequence[str] = (),
    ) -> MemoryRecord | None:
        return await derive_integrate._deposit_mined_fact(
            self,
            namespace,
            text,
            entity,
            attribute,
            parents,
            valid_from,
            session_key,
            kind=kind,
            happened=happened,
            said=said,
            persons=persons,
            location=location,
            topic=topic,
            extra_tags=extra_tags,
            visibility_only=visibility_only,
            require_live=require_live,
            trust_cap=trust_cap,
            envelope=envelope,
            supersedes=supersedes,
            ends=ends,
            also_ends=also_ends,
            wrong=wrong,
            ended_by=ended_by,
            contests=contests,
            reader_notes=reader_notes,
            noted_on=noted_on,
            ends_fewer=ends_fewer,
            unsure=unsure,
        )

    async def _auto_watch(
        self, ns: str, plan: MemoryRecord, sources: list[MemoryRecord]
    ) -> MemoryRecord | None:
        return await derive_integrate._auto_watch(self, ns, plan, sources)

    def _build_class_labeller(self) -> LabelClasses | None:
        return derive_builders._build_class_labeller(self)

    async def _deposit_list_card(
        self, namespace: str, card: ListCard | None, replaces: list[str]
    ) -> MemoryRecord | None:
        return await derive_integrate._deposit_list_card(self, namespace, card, replaces)

    async def _write_extracted_fact(
        self, record: MemoryRecord, trust_cap: list[float]
    ) -> MemoryRecord:
        return await derive_integrate._write_extracted_fact(self, record, trust_cap)

    async def _write_offline_summary(
        self,
        namespace: str,
        record: MemoryRecord,
        parents: Sequence[str],
        layer: str,
        site: str,
        trust_cap: list[float],
    ) -> MemoryRecord:
        return await derive_integrate._write_offline_summary(
            self, namespace, record, parents, layer, site, trust_cap
        )

    def _edge_extract_callable(self, max_rounds: int, condition: str | None = None) -> ExtractEdges:
        return derive_builders._edge_extract_callable(self, max_rounds, condition)

    def _build_edge_extractor(self, config: MemspineConfig) -> ExtractEdges | None:
        return derive_builders._build_edge_extractor(self, config)

    def _build_session_edge_extractor(self, config: MemspineConfig) -> ExtractEdges | None:
        return derive_builders._build_session_edge_extractor(self, config)

    def _build_edge_adjudicator(self) -> Callable[[str, str, str, str], Awaitable[str]] | None:
        return derive_builders._build_edge_adjudicator(self)
