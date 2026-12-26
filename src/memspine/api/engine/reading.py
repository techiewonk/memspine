"""Read memory: search, plan, deep read and answers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, ClassVar

from memspine.api.engine.state import EngineState
from memspine.api.engine.support import _graph_read_pinned
from memspine.compose.answer import final_answer
from memspine.compose.pack import AssembledContext
from memspine.compose.pipeline import answer as compose_answer
from memspine.compose.pipeline.state import AnswerVerification
from memspine.config import constants
from memspine.core.read_filters import DateBound
from memspine.economy.slo import timed_read
from memspine.ingest import asset_describer
from memspine.ingest import windows as ingest_windows
from memspine.memories.episodic.sessions import Session
from memspine.models.encoders.query.temporal_query import LegHit
from memspine.observability import tap
from memspine.ops import ledger as _ops
from memspine.prompts.models import ReadPlan
from memspine.read.contract import QueryContract
from memspine.read.pipeline import deep as read_deep
from memspine.read.pipeline import request as read_request
from memspine.read.pipeline import router as read_router
from memspine.read.pipeline import scope_guard
from memspine.read.pipeline import timeview as read_timeview
from memspine.read.pipeline.state import ReadResult
from memspine.read.pipeline.timeview import _passive_scoped, _snapshot_scoped
from memspine.services.graph.qualifiers import QualifierFilter
from memspine.store.records import MemoryRecord


class ReadingPart(EngineState):
    """Read memory: search, plan, deep read and answers."""

    @staticmethod
    def _ledger_key(ns: str, session_id: str | None) -> tuple[str, str]:
        return read_router._ledger_key(ns, session_id)

    def _record_reads(
        self,
        ns: str,
        session_id: str | None,
        results: Sequence[tuple[MemoryRecord, float]],
    ) -> None:
        return read_router._record_reads(self, ns, session_id, results)

    def _consume_reads(self, ns: str, session_id: str | None) -> dict[str, float]:
        return read_router._consume_reads(self, ns, session_id)

    @staticmethod
    def _by_time(
        lines: Mapping[str, tuple[MemoryRecord, str]],
    ) -> list[tuple[MemoryRecord, str]]:
        return read_timeview._by_time(lines)

    @_graph_read_pinned
    @scope_guard.viewer_guarded("retrieve")
    @_passive_scoped
    @tap.traced("read")
    @_ops.staged("read")  # T5-06
    @timed_read  # RT-02: read p95 into the SLO ledger (a pass-through when it is off)
    async def retrieve(
        self,
        namespace: str = "default",
        memory_type: str | None = None,
        group_id: str | None = None,
        tags: list[str] | None = None,
        include_held: bool = False,
        purpose: str | None = None,
        include_passive: bool = False,
    ) -> list[MemoryRecord]:
        """P0 read path: relational listing. ``group_id``/``tags`` (D2) narrow to
        a sub-scope within the namespace; tags match records carrying ALL of the
        given tags.

        #11: records the firewall holds (quarantined) are left out unless
        ``include_held=True``, the operator's audit view; :meth:`list_quarantined`
        is the review queue.

        ``purpose`` (#50): the read's purpose, checked under ``consent.enabled``.
        #53: records of PASSIVE sessions are left out unless ``include_passive=True``
        or ``group_id`` names their group."""
        return await read_router.retrieve(
            self,
            namespace,
            memory_type,
            group_id,
            tags,
            include_held,
            purpose,
            include_passive,
        )

    @_graph_read_pinned
    @scope_guard.viewer_guarded("search", native=True)
    @_passive_scoped
    @_snapshot_scoped
    @tap.traced("read")
    @_ops.staged("read")  # T5-06
    @timed_read  # RT-02: read p95 into the SLO ledger (a pass-through when it is off)
    async def search(
        self,
        query: str,
        namespace: str = "default",
        top_k: int = constants.SEARCH_TOP_K,
        group_id: str | None = None,
        tags: list[str] | None = None,
        session_id: str | None = None,
        ledger_id: str | None = None,
        sessions: Sequence[str] | None = None,
        roles: Sequence[str] | None = None,
        memory_types: Sequence[str] | None = None,
        tags_any: Sequence[str] | None = None,
        focal_entity: str | None = None,
        purpose: str | None = None,
        include_passive: bool = False,
        *,
        valid_from_after: DateBound | None = None,
        valid_from_before: DateBound | None = None,
        valid_to_after: DateBound | None = None,
        valid_to_before: DateBound | None = None,
        recorded_after: DateBound | None = None,
        recorded_before: DateBound | None = None,
        date_filter_mode: str = "and",
        viewer: str | None = None,
        graph_filter: QualifierFilter | None = None,
    ) -> list[tuple[MemoryRecord, float]]:
        """Semantic retrieval (P1 + E8 opt-in stages, D-51):
        ``[static_prefilter?] → vector/hybrid → [rerank?] → score`` (MMR and
        assembly follow in :meth:`assemble`).

        The retrieval leg is **vector-only by default**; with ``read.hybrid: true``
        (D-25) a lexical BM25 leg (``services/lexical``) is fused into the
        candidate ranking via reciprocal-rank fusion (``rrf_fuse``), so a record
        that only lexical search would surface can enter the results. Hybrid is
        opt-in; off, results are bit-identical to the vector-only pipeline. The E1
        status/quarantine gate below runs on the FUSED candidates, so held
        content never surfaces through the lexical leg either.
        ``static_prefilter`` is a cheap lexical-overlap gate applied POST-fusion,
        not a true pre-vector prefilter.

        The gates run before the cut to ``top_k``: when archived, quarantined or
        filtered-out records fill the first window, the legs are queried again
        with a wider window (up to 64x) until ``top_k`` live candidates are found
        or the index is exhausted.

        Returns ``(record, score)`` pairs sorted by the M1 composite score
        (recency/relevance/importance + utility), not raw cosine — a stale
        near-duplicate loses to a fresher, proven-useful memory. Each search
        appends one RETRIEVE event so access stats (reinforcement, M1) update
        through the write door like every other mutation. Both E8 stages are
        off by default: results are bit-identical to the plain pipeline.

        ``purpose`` (#50): the read's purpose, checked under ``consent.enabled``.
        #53: records of PASSIVE sessions (session lifecycle) are left out unless
        ``include_passive=True``, ``session_id`` names their session, or ``group_id``
        names their group. With the lifecycle off no record is passive.

        Date filters (#37, :class:`~memspine.core.read_filters.DateFilter`): bounds on
        ``valid_from`` / ``valid_to`` / ``recorded_at`` (``*_after`` inclusive,
        ``*_before`` exclusive; datetimes, dates or ISO text; an open ``valid_to`` is
        later than any date), combined by ``date_filter_mode`` (``and``: every bound,
        ``or``: any). They restrict every leg to the matching records BEFORE fusion and
        the ``top_k`` cut (each leg looks over the whole namespace), so a filter never
        costs recall. No bound: unchanged.

        ``graph_filter`` (RM-93, :class:`~memspine.services.graph.qualifiers.QualifierFilter`):
        graph evidence comes only from compiled claim edges whose typed qualifiers pass
        the filter (unknown never passes; erased edges never). Graph paths that walk
        unqualified association or mention links are skipped for that read, so no graph
        result bypasses the filter. Non-graph legs are unaffected. None: unchanged.
        """
        wait_s = self._config().read.wait_for_pending_s
        if wait_s > 0:  # W2-06c: bounded wait for pending outbox extraction (partial on timeout)
            await ingest_windows.wait_for_pending(self, namespace, wait_s)
        hits = await read_router.search(
            self,
            query,
            namespace,
            top_k,
            group_id,
            tags,
            session_id,
            ledger_id,
            sessions,
            roles,
            memory_types,
            tags_any,
            focal_entity,
            purpose,
            include_passive,
            valid_from_after=valid_from_after,
            valid_from_before=valid_from_before,
            valid_to_after=valid_to_after,
            valid_to_before=valid_to_before,
            recorded_after=recorded_after,
            recorded_before=recorded_before,
            date_filter_mode=date_filter_mode,
            viewer=viewer,
            graph_filter=graph_filter,
        )
        return hits

    async def _after_read(self, verb: str, namespace: str, result: Any) -> Any:
        """FU-ASSET: the single post-read hook, called by ``scope_guard.viewer_guarded`` once per
        outermost read verb, after the viewer filter. W2-11 ``write.asset_describer: on_read``
        describes the asset records the caller is about to get. Off: returns ``result`` as is."""
        if self._config().write.asset_describer == "on_read":
            return await asset_describer.after_read(self, namespace, result)
        return result

    async def _date_allowed(self, ns: str) -> tuple[set[str], int] | None:
        return await read_timeview._date_allowed(self, ns)

    async def _search(
        self,
        query: str,
        namespace: str,
        top_k: int,
        *,
        group_id: str | None = None,
        tags: list[str] | None = None,
        session_id: str | None = None,
        keep_k: int,
        memory_type: str | None = None,
        hide: Callable[[MemoryRecord], bool] | None = None,
        probes: Sequence[str] = (),
        fused_legs: Sequence[list[LegHit]] = (),
        search_pool: int = 0,
    ) -> list[tuple[MemoryRecord, float]]:
        return await read_router._search(
            self,
            query,
            namespace,
            top_k,
            group_id=group_id,
            tags=tags,
            session_id=session_id,
            keep_k=keep_k,
            memory_type=memory_type,
            hide=hide,
            probes=probes,
            fused_legs=fused_legs,
            search_pool=search_pool,
        )

    @staticmethod
    def final_answer(reply: str) -> str:
        """#34: the short answer of a reply to a reasoning chat prompt (``chat@dated3``):
        the text after its last ``Answer:`` line, ``<think>`` blocks dropped; a reply
        without the marker comes back whole (stripped)."""
        return final_answer(reply)

    async def verify_answer(
        self,
        question: str,
        answer: str,
        context: AssembledContext | Sequence[MemoryRecord] | str,
    ) -> AnswerVerification:
        """#39: is ``answer`` supported by ``context``? One ``verify_answer`` role call
        (the ``chat`` role when that one is not bound), prompt ``verify_answer``.

        ``context`` is a read's :class:`AssembledContext`, its records, or plain text;
        the prompt sees it as numbered lines (one per record, whitespace collapsed, or
        one per non-empty text line). Returns ``supported``, the ``evidence_ids`` of the
        supporting lines (record ids, or ``L<n>`` for a text context) and, when the
        answer is not supported but the context supports another, ``revised_answer``
        (else None). Raises :class:`MissingServiceError` when neither role is bound and
        :class:`~memspine.exceptions.LLMError` when the reply is unusable. Nothing is
        read or written; no read path calls it."""
        return await compose_answer.verify_answer(self, question, answer, context)

    @_graph_read_pinned
    @scope_guard.viewer_guarded("read", native=True)
    @_passive_scoped
    @_snapshot_scoped
    @tap.traced("read")
    @_ops.staged("read")  # T5-06
    @timed_read  # RT-02: read p95 into the SLO ledger (a pass-through when it is off)
    async def read(
        self,
        query: str,
        namespace: str = "default",
        mode: str | None = None,
        budget_tokens: int = constants.ASSEMBLE_BUDGET_TOKENS,
        top_k: int = constants.ASSEMBLE_TOP_K,
        replay_window: int = 2,
        compose_pool: int = 3,
        session_id: str | None = None,
        ledger_id: str | None = None,
        sessions: Sequence[str] | None = None,
        roles: Sequence[str] | None = None,
        memory_types: Sequence[str] | None = None,
        tags_any: Sequence[str] | None = None,
        focal_entity: str | None = None,
        purpose: str | None = None,
        include_passive: bool = False,
        *,
        valid_from_after: DateBound | None = None,
        valid_from_before: DateBound | None = None,
        valid_to_after: DateBound | None = None,
        valid_to_before: DateBound | None = None,
        recorded_after: DateBound | None = None,
        recorded_before: DateBound | None = None,
        date_filter_mode: str = "and",
        as_of: DateBound | None = None,
        viewer: str | None = None,
        graph_filter: QualifierFilter | None = None,
    ) -> ReadResult:
        """C7': mode-routed read. Rules decide; no model on the read path.

        ``mode=None`` uses ``read.default_mode`` (``auto`` unless a template pins one).

        - ``full``: every live, admitted record in the namespace, chronological,
          when it fits ``budget_tokens`` (else falls back to ``retrieve``);
        - ``replay``: :meth:`assemble`, then each retrieved episodic turn is
          expanded to ``replay_window`` neighbouring raw turns of its session
          (the hit first, then neighbours nearest first, skipping any that do
          not fit);
        - ``retrieve``: exactly :meth:`assemble`;
        - ``compose`` (H3): for aggregation questions. Pools ``compose_pool x top_k``
          candidates from the query and its core-terms probe (rank-fused with
          ``read.rrf_k``), then picks them session-diversely (the best hit of each
          session in turn) up to ``2 x top_k`` records and the budget,
          chronological. It abstains, applies the relative floor and drops near
          duplicates like assembly;
        - ``auto``: ``full`` if it fits; else ``compose`` for aggregation questions;
          else ``replay`` when episodic memory is on and a hit is episodic; else
          ``retrieve``.

        Every mode keeps ``read.reply_reserve_tokens`` free and gets the same
        presentation: relative-date annotation, the current-state view, the
        wrappers, dated render and gap markers.

        Full and replay honour the same gates as search: erased (DELETED),
        superseded, quarantined, grant and cue records never enter, and under
        ``integrity.enabled`` nothing below the admission threshold does (with
        live re-evaluation, judged on the effective trust); the instruction-flag
        and untrusted-note wrappers apply as in assembly.

        ``session_id`` keys the B0 read ledger (as in :meth:`assemble`), for the read
        headers and the routed read alike.

        ``purpose`` (#50): the read's purpose, checked under ``consent.enabled``.
        #53: PASSIVE-session records enter only with ``include_passive=True`` or when
        ``session_id`` names their session (see :meth:`search`).

        Date filters (#37): as in :meth:`search`, for every search of the read (the
        headers' included), the records a ``full`` read lists and the neighbours a
        replay or compose read adds. The pinned persona and the lead section are not
        dated evidence and are not filtered. No bound: unchanged.

        ``as_of`` (W7, plan v3.2): read the world as memory says it stood at that time
        (valid time): only records begun by then (unless the caller's own
        ``valid_from_before`` says otherwise), a fact superseded after it counts as the
        current one, and relative phrases in the question resolve against it. For
        "what did memory know then" add ``recorded_before``. None: unchanged.

        ``graph_filter`` (RM-93): as in :meth:`search`, for every search of the read.
        """
        return await read_router.read(
            self,
            query,
            namespace,
            mode,
            budget_tokens,
            top_k,
            replay_window,
            compose_pool,
            session_id,
            ledger_id,
            sessions,
            roles,
            memory_types,
            tags_any,
            focal_entity,
            purpose,
            include_passive,
            valid_from_after=valid_from_after,
            valid_from_before=valid_from_before,
            valid_to_after=valid_to_after,
            valid_to_before=valid_to_before,
            recorded_after=recorded_after,
            recorded_before=recorded_before,
            date_filter_mode=date_filter_mode,
            as_of=as_of,
            viewer=viewer,
            graph_filter=graph_filter,
        )

    async def _read(
        self,
        query: str,
        namespace: str,
        mode: str | None,
        budget_tokens: int,
        top_k: int,
        replay_window: int,
        compose_pool: int,
        session_id: str | None,
    ) -> ReadResult:
        return await read_router._read(
            self,
            query,
            namespace,
            mode,
            budget_tokens,
            top_k,
            replay_window,
            compose_pool,
            session_id,
        )

    async def _agentic_fires(self, query: str, read: Any, records: Sequence[MemoryRecord]) -> bool:
        return await read_deep._agentic_fires(self, query, read, records)

    async def _agentic_extend(
        self,
        query: str,
        ns: str,
        result: ReadResult,
        budget_tokens: int,
        *,
        hide: Callable[[MemoryRecord], bool] | None,
        session_id: str | None,
    ) -> ReadResult:
        return await read_deep._agentic_extend(
            self,
            query,
            ns,
            result,
            budget_tokens,
            hide=hide,
            session_id=session_id,
        )

    async def _deep_extend(
        self,
        query: str,
        ns: str,
        result: ReadResult,
        budget_tokens: int,
        *,
        hide: Callable[[MemoryRecord], bool] | None,
        session_id: str | None,
    ) -> ReadResult:
        return await read_deep._deep_extend(
            self,
            query,
            ns,
            result,
            budget_tokens,
            hide=hide,
            session_id=session_id,
        )

    def _agentic_assemble(
        self,
        query: str,
        result: ReadResult,
        added: Sequence[MemoryRecord],
        displaced: Sequence[MemoryRecord],
        info: dict[str, Any],
        notes: Sequence[MemoryRecord] = (),
    ) -> ReadResult:
        return read_deep._agentic_assemble(self, query, result, added, displaced, info, notes)

    async def _event_ledger_extend(
        self, query: str, ns: str, result: ReadResult, budget_tokens: int
    ) -> ReadResult:
        return await read_deep._event_ledger_extend(self, query, ns, result, budget_tokens)

    async def _read_routed(
        self,
        query: str,
        ns: str,
        mode: str,
        budget_tokens: int,
        top_k: int,
        replay_window: int,
        compose_pool: int,
        *,
        hide: Callable[[MemoryRecord], bool] | None = None,
        full_hide: Callable[[MemoryRecord], bool] | None = None,
        session_id: str | None = None,
    ) -> ReadResult:
        return await read_router._read_routed(
            self,
            query,
            ns,
            mode,
            budget_tokens,
            top_k,
            replay_window,
            compose_pool,
            hide=hide,
            full_hide=full_hide,
            session_id=session_id,
        )

    async def _attach_antecedents(
        self,
        ns: str,
        hits: Sequence[MemoryRecord],
        chosen: list[MemoryRecord],
        seen: set[str],
        best_window: set[str],
        used: int,
        budget_tokens: int,
        read_cfg: Any,
    ) -> int:
        return await read_deep._attach_antecedents(
            self,
            ns,
            hits,
            chosen,
            seen,
            best_window,
            used,
            budget_tokens,
            read_cfg,
        )

    def _list_mode_fires(self, query: str) -> bool:
        return read_request._list_mode_fires(self, query)

    async def _decided(self, task: str, question: str, context: str | None, heuristic: str) -> str:
        return await read_request._decided(self, task, question, context, heuristic)

    async def _list_fires(self, query: str, namespace: str = "default") -> bool:
        return await read_request._list_fires(self, namespace, query)

    async def _bridge_fires(
        self,
        query: str,
        read: Any,
        scored: Sequence[tuple[MemoryRecord, float]],
    ) -> bool:
        return await read_request._bridge_fires(self, query, read, scored)

    async def _missing_info_queries(self, query: str, context: AssembledContext) -> list[str]:
        return await read_deep._missing_info_queries(self, query, context)

    @scope_guard.viewer_guarded("timeline")
    @_graph_read_pinned
    async def timeline(
        self,
        namespace: str = "default",
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[MemoryRecord]:
        """Chronological episodic timeline (M13.2), optionally windowed."""
        return await read_timeview.timeline(self, namespace, start, end)

    @scope_guard.viewer_guarded("sessions", native=True)
    @_graph_read_pinned
    async def sessions(
        self,
        namespace: str = "default",
        gap_minutes: int = constants.SESSION_GAP_MINUTES,
        *,
        viewer: str | None = None,
    ) -> list[Session]:
        """Derived session boundaries over the episodic timeline (M13.2)."""
        return await read_timeview.sessions(self, namespace, gap_minutes, viewer)

    #: G24: the decision planner's options, label -> (read mode, description). Plain
    #: labels with cue-word descriptions; tuned offline on a frozen LoCoMo set
    #: (``evals/prereg/G24_gliner2_planner*.md``, ADR-052).
    _READ_OPTIONS: ClassVar[dict[str, tuple[str, str]]] = {
        "count or list": (
            "compose",
            "how many times, how often, how many things; what things, which items, all of the",
        ),
        "reason or feeling": (
            "replay",
            "why, what motivated or inspired, how someone felt or reacted, what someone said",
        ),
        "single fact": ("retrieve", "what, where, who, when: one specific thing"),
    }

    async def _plan_read_mode(self, query: str) -> str | None:
        return await read_request._plan_read_mode(self, query)

    async def _query_contract(self, query: str) -> QueryContract:
        return await read_request._query_contract(self, query)

    async def _llm_query_contract(self, query: str, rules: QueryContract) -> QueryContract | None:
        return await read_request._llm_query_contract(self, query, rules)

    async def _llm_read_plan(self, query: str) -> ReadPlan | None:
        return await read_request._llm_read_plan(self, query)

    async def _query_rewrite_probes(self, query: str) -> list[str]:
        return await read_request._query_rewrite_probes(self, query)

    def _consolidation_option(self, name: str, default: Any) -> Any:
        """One ``memories.episodic.policies.consolidation`` option as configured."""
        options = self._memory_policy(self._config(), "episodic").get("consolidation")
        return options.get(name, default) if isinstance(options, dict) else default
