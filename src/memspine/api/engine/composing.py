"""Build the context text: sections, packing, windows and rendering."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime

from memspine.api.engine.state import EngineState
from memspine.api.engine.support import _graph_read_pinned
from memspine.compose.pack import AssembledContext
from memspine.compose.pipeline import pack as compose_pack
from memspine.compose.pipeline import render as compose_render
from memspine.compose.pipeline import sections as compose_sections
from memspine.compose.pipeline import windows as compose_windows
from memspine.config import constants
from memspine.core.read_filters import DateBound
from memspine.economy.slo import timed_read
from memspine.models.encoders.query.temporal_query import LegHit
from memspine.observability import tap
from memspine.ops import ledger as _ops
from memspine.read.pipeline import scope_guard
from memspine.read.pipeline.state import ReadResult
from memspine.read.pipeline.timeview import _passive_scoped, _snapshot_scoped
from memspine.store.records import MemoryRecord


class ComposingPart(EngineState):
    """Build the context text: sections, packing, windows and rendering."""

    async def _graph_facts_section(
        self, ns: str, query: str, allowance: int
    ) -> MemoryRecord | None:
        """GP-5 (``read.cards_include_edges``): the graph facts block, or None.

        The edge facts (records tagged ``rel:``) the graph walk reaches from the
        entities the query names, live and superseded alike, one line each:
        ``[2023-05-01 → present] Melanie read "X" (sources: 2)``, a superseded one
        with its end date. ``sources`` counts the live episodes stating the fact
        (its parents plus the ``edge_source:`` provenance of duplicates, GR-9). A
        fact's text goes through the per-record wrappers (marker escaping, the
        instruction and untrusted-note wrappers); a fact repeated verbatim is shown
        once. Lines are kept nearest first while the block fits ``allowance``, then
        shown oldest first. The block's parents are the facts it shows, so the read
        below leaves them out (no record twice)."""
        return await compose_sections._graph_facts_section(self, ns, query, allowance)

    async def _current_state_view(
        self, ns: str, scored: list[tuple[MemoryRecord, float]]
    ) -> list[tuple[MemoryRecord, float]]:
        """C4': annotate keyed facts with CURRENT / HISTORY from the bi-temporal chain.

        Only an open fact (``valid_to is None``) is labelled CURRENT; a closed one that
        is still activated (a backfill, a contested statement) renders as history. A
        HISTORY entry is a fact that was superseded or ended: it has a ``valid_to``, is
        not quarantined, was not archived by a taint rollback or repair, and passes the
        admission threshold. Each entry is inflated, dated against its own event time
        and wrapped like any other context record.
        """
        return await compose_sections._current_state_view(self, ns, scored)

    def _lead_clean(self, record: MemoryRecord) -> bool:
        """H22: an entry may enter the lead section only unwrapped: not instruction
        flagged and not below the untrusted-note threshold (those records still
        reach the context through retrieval, wrapped)."""
        return compose_sections._lead_clean(self, record)

    def _lead_record(
        self,
        ns: str,
        content: str,
        parts: list[MemoryRecord],
        extra_tags: Sequence[str] = (),
    ) -> MemoryRecord:
        """A synthetic, never-stored context record for one lead block.

        Its trust is the least of its entries' (a block is never more trusted than
        what it shows) and its parents are the entries, so the provenance of every
        line stays visible to the caller. Its purposes are the intersection of the
        entries' and its PII tier their highest (#50), so the purpose gate and the
        remote-LLM gate judge the block as strictly as its strictest entry.
        """
        return compose_sections._lead_record(self, ns, content, parts, extra_tags)

    async def _standing_block(self, ns: str) -> tuple[MemoryRecord, list[MemoryRecord]] | None:
        """H22: the user's stated preferences and standing requests, newest wins a slot.

        Candidates are user-role episodic turns and semantic facts that match the
        standing cue rules, at or above ``read.standing_min_trust``, and pass the
        context gates (status, quarantine, admission, live re-evaluation). An
        external document or tool output never qualifies, whatever it says. The
        E1 instruction flag does not exclude a user's own request (it is the point
        of the block), but a quarantined one never shows.
        """
        return await compose_sections._standing_block(self, ns)

    async def _timeline_blocks(
        self, ns: str, scored: list[tuple[MemoryRecord, float]]
    ) -> list[MemoryRecord]:
        """H22: one dated timeline per topic entity of the retrieved keyed facts.

        Entities come from the best-scored keyed semantic candidates. Each timeline
        lists every live fact on the entity (any attribute) and its superseded
        history, oldest first, keeping the newest ``read.timeline_items``. An entry
        passes the same gates as a context record (live view for current facts, the
        C4' history view for superseded ones; taint rollbacks and retractions never
        show) and must be clean (:meth:`_lead_clean`). An entity with fewer than two
        entries gets no timeline: retrieval already shows a single fact.
        """
        return await compose_sections._timeline_blocks(self, ns, scored)

    async def _lead_section(
        self, ns: str, scored: list[tuple[MemoryRecord, float]], budget_tokens: int
    ) -> tuple[list[MemoryRecord], list[MemoryRecord]]:
        """H22: (standing preferences, timelines) within the lead sub-budget.

        Standing preferences are filled first, then timelines in entity order; a
        block that does not fit is skipped. Each block passes the untrusted-note
        wrapper (its trust is its weakest entry's), like any context record.
        """
        return await compose_sections._lead_section(self, ns, scored, budget_tokens)

    async def _history_view(self, record: MemoryRecord) -> MemoryRecord | None:
        """C4': one HISTORY entry as the model sees it, or None when it may not be shown.

        A record archived by a taint rollback or repair is never shown: the
        durable :data:`_TAINT_ARCHIVED_TAG` covers logs that no longer hold the
        event (:meth:`_taint_archived_ids` covers records archived before the tag).

        Admission uses the stored trust, capped under live re-evaluation by the
        current view of each parent (an archived record's own effective trust is 0 by
        definition, so it cannot be used). The entry is inflated, dated against its
        own event time and wrapped (instruction flag, untrusted note).
        """
        return await compose_sections._history_view(self, record)

    def _reply_budget(self, budget_tokens: int) -> int:
        """ContextPipe: the budget left once ``read.reply_reserve_tokens`` is kept free."""
        return compose_pack._reply_budget(self, budget_tokens)

    @_graph_read_pinned
    @scope_guard.viewer_guarded("assemble", native=True)
    @_passive_scoped
    @_snapshot_scoped
    @tap.traced("read")
    @_ops.staged("read")  # T5-06
    @timed_read
    async def assemble(
        self,
        query: str,
        namespace: str = "default",
        budget_tokens: int = constants.ASSEMBLE_BUDGET_TOKENS,
        top_k: int = constants.ASSEMBLE_TOP_K,
        shared: bool = False,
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
        as_of: DateBound | None = None,
        viewer: str | None = None,
    ) -> AssembledContext:
        """Retrieval + M12/E2 assembly: MMR-selected, cache-aware-ordered context.

        Persona and other stable records sit before ``boundary_index``; volatile
        episodic/working content after it — feed the prefix to provider caching.

        ``shared=True`` (G9) assembles over own + granted records via
        ``shared_search``, so a multi-agent turn sees exactly what its grants allow
        (trust-capped, and under ``integrity.*`` attenuated and admitted at theta).

        ``purpose`` (#50): the read's purpose, checked under ``consent.enabled``.
        #53: PASSIVE-session records enter only with ``include_passive=True`` or when
        ``session_id`` names their session (see :meth:`search`).

        ``as_of`` (W7): as in :meth:`read`.
        """
        return await compose_windows.assemble(
            self,
            query,
            namespace,
            budget_tokens,
            top_k,
            shared,
            session_id,
            ledger_id,
            sessions,
            roles,
            memory_types,
            tags_any,
            focal_entity,
            purpose,
            include_passive,
            as_of=as_of,
            viewer=viewer,
        )

    async def _assemble(
        self,
        query: str,
        namespace: str,
        budget_tokens: int,
        top_k: int,
        *,
        shared: bool,
        session_id: str | None,
    ) -> AssembledContext:
        """:meth:`assemble` without the purpose scope and the read audit."""
        return await compose_windows._assemble(
            self, query, namespace, budget_tokens, top_k, shared=shared, session_id=session_id
        )

    async def _procedural_blocks(
        self, ns: str, query: str, session_id: str | None
    ) -> tuple[list[MemoryRecord], list[MemoryRecord]]:
        """W17e / W17a read blocks: the task state pinned for ``session_id`` (with
        ``memories.procedural.policies.task_state``) and the advisory lessons for the
        query (with ``lessons: {inject: true}``). Both empty by default."""
        return await compose_pack._procedural_blocks(self, ns, query, session_id)

    @staticmethod
    def _place_procedural(
        assembled: AssembledContext, pinned: list[MemoryRecord], lessons: list[MemoryRecord]
    ) -> AssembledContext:
        """W17e: the task state right after the persona (stable prefix); W17a: the
        lessons last, after every piece of evidence, never in place of it."""
        return compose_pack._place_procedural(assembled, pinned, lessons)

    async def _expand_trajectories(
        self, ns: str, assembled: AssembledContext, budget_tokens: int
    ) -> AssembledContext:
        """N27 (``memories.procedural.policies.trajectory: {expand: true}``): a hit
        on a trajectory step or head brings its neighbouring steps (``radius``,
        default 1) right after it, inside its group, at most ``cap`` (default 20)
        added states, while the budget allows."""
        return await compose_pack._expand_trajectories(self, ns, assembled, budget_tokens)

    async def _assemble_core(
        self,
        query: str,
        ns: str,
        budget_tokens: int,
        top_k: int,
        *,
        shared: bool = False,
        session_id: str | None = None,
        hide: Callable[[MemoryRecord], bool] | None = None,
        probes: Sequence[str] = (),
        legs: Sequence[list[LegHit]] = (),
    ) -> AssembledContext:
        """:meth:`assemble` without the reply reserve and the final render (callers
        apply both once, so the replay read can extend the context first).

        ``hide`` (G1b/G3b): candidates a read header already carries leave.
        ``probes`` (#35): extra search texts fused into the search as RRF legs.
        ``legs`` (#36): precomputed ranked legs fused into the search by RRF."""
        return await compose_windows._assemble_core(
            self,
            query,
            ns,
            budget_tokens,
            top_k,
            shared=shared,
            session_id=session_id,
            hide=hide,
            probes=probes,
            legs=legs,
        )

    @staticmethod
    def _place_lead(
        assembled: AssembledContext,
        standing: list[MemoryRecord],
        timelines: list[MemoryRecord],
    ) -> AssembledContext:
        """H22: standing preferences right after the pinned persona (stable prefix,
        they change only when the user states a new one); timelines open the
        volatile part (they depend on the query). An abstained assembly keeps the
        standing block but gets no timelines (they came from weak candidates)."""
        return compose_pack._place_lead(assembled, standing, timelines)

    async def _claims_only(
        self,
        ns: str,
        scored: list[tuple[MemoryRecord, float]],
        *,
        expand: bool,
        hide: Callable[[MemoryRecord], bool] | None = None,
    ) -> list[tuple[MemoryRecord, float]]:
        """B9 facts-only: low-trust raw records leave; their mined facts may stand in.

        A record below ``integrity.claims_only_below`` (view trust) that is not
        itself a mined fact, the pinned persona or a lead block is removed. With
        ``expand``, each live, unflagged atomic fact mined from it takes its place
        once, prefixed :data:`constants.CLAIM_MARKER` and scored like the record it
        replaces. Facts already in the list are not repeated, and facts ``hide``
        leaves out (a read header shows them, labelled there) do not stand in.
        """
        return await compose_pack._claims_only(self, ns, scored, expand=expand, hide=hide)

    async def _decorate(
        self,
        ns: str,
        scored: list[tuple[MemoryRecord, float]],
        *,
        expand_claims: bool = True,
        hide: Callable[[MemoryRecord], bool] | None = None,
    ) -> list[tuple[MemoryRecord, float]]:
        """The context-entry transforms shared by every read mode (projection only).

        B9 facts-only (low-trust raw records replaced by their mined claims, or
        dropped when ``expand_claims`` is off), H1 relative dates (each record
        against its own event time), the E1 instruction-flag wrapper, the C4'
        current-state view, then the B6 untrusted-note wrapper. ``hide`` keeps
        B9 from putting back a fact a read header already shows.
        """
        return await compose_pack._decorate(
            self, ns, scored, expand_claims=expand_claims, hide=hide
        )

    def _render(
        self, query: str, assembled: AssembledContext, budget_tokens: int | None = None
    ) -> AssembledContext:
        """The final presentation step shared by every read mode.

        H16 time order for ordering questions, H5 dated render and H22 gap
        markers. A gap marker goes on a record whose chronological predecessor in
        the volatile part is at least a day older, whatever the placement order.

        N4: the dated render adds text after selection, so ``tokens_used`` is
        recounted on the rendered content with the assembly counter. With
        ``budget_tokens``, volatile records are dropped lowest priority first (the
        input order is the priority order) until the rendered context fits, never
        below one record. The plain render changes nothing.
        """
        return compose_render._render(self, query, assembled, budget_tokens)

    def _render_volatile(
        self, volatile: list[MemoryRecord], *, gap_markers: bool
    ) -> list[MemoryRecord]:
        """H5 dated render of the volatile part, with H22 gap markers when enabled."""
        return compose_render._render_volatile(self, volatile, gap_markers=gap_markers)

    def chat_messages(
        self, message: str, context: str = "", *, condition: str | None = None
    ) -> list[dict[str, str]]:
        """Render the ``chat`` prompt for the caller's own model call.

        memspine does not answer; this hands back the messages to send, with the
        memory context in place. ``prompts.selection.chat`` picks the variant (the
        ``assistant`` template selects ``chat@dated``, H12); ``condition`` overrides it
        per call (``"dated"``, or ``""`` for the base prompt). C2:
        ``prompts.selection.chat_by_shape`` (e.g. ``{temporal: infer, inference: infer}``)
        picks the condition by ``message``'s question shape; unset, nothing changes.
        """
        return compose_render.chat_messages(self, message, context, condition=condition)

    async def _replay_neighbour(self, record_id: str, ns: str) -> MemoryRecord | None:
        """C7': a replayed neighbour turn, gated, inflated and decorated; None if not shown.

        #37: a neighbour outside the active date filter is not shown."""
        return await compose_sections._replay_neighbour(self, record_id, ns)

    async def _cards_section(
        self,
        ns: str,
        query: str,
        budget_tokens: int,
        session_id: str | None = None,
        *,
        strong: bool = False,
    ) -> MemoryRecord | None:
        """G1b: the cards header, or None (``read.cards: off``, or no fact to show).

        The namespace's mined facts relevant to ``query`` come from the same hybrid
        search, restricted to ``atomic_fact`` records, so they pass every search
        gate (status, quarantine, admission, live re-evaluation). Each gets the
        per-record wrappers, then one ``[said YYYY-MM-DD] Entity: fact`` line (the
        date it was said: its earliest source turn; no date without one), best
        first while the block, rendered exactly so, fits ``read.cards_budget_share x
        budget_tokens``; the kept lines are shown in said order. Under B9 a card
        whose source turns sit below ``integrity.claims_only_below`` carries
        :data:`constants.CLAIM_MARKER`, as its claim would in the routed read.
        """
        return await compose_sections._cards_section(
            self, ns, query, budget_tokens, session_id, strong=strong
        )

    async def _from_low_trust(
        self, parents: list[MemoryRecord], threshold: float, _depth: int = 0
    ) -> bool:
        """B9 for a card: a source turn below ``threshold`` (view trust) makes it a claim.

        A parent that is itself a mined fact (a #30 list card's parents) is judged on
        its own source turns: the card is a claim when any of its facts would be."""
        return await compose_sections._from_low_trust(self, parents, threshold, _depth)

    @staticmethod
    def _cards_text(
        cards: list[MemoryRecord],
        said: dict[str, datetime] | None = None,
        claims: set[str] | None = None,
        event_dates: bool = False,
        *,
        happened_first: bool = False,
    ) -> str:
        return compose_sections._cards_text(
            cards, said, claims, event_dates, happened_first=happened_first
        )

    async def _slots_section(self, ns: str, query: str, budget_tokens: int) -> MemoryRecord | None:
        """W5 (plan v3.2, ``read.profile_slots_header``): the Λ-profile block: for each
        person the question names (else the asker, ``user``), their current keyed
        STATE facts (home, origin, job, favourites, attitudes …; one per key, the live
        one) as one line each. Slots tagged ``sensitive:*`` stay out unless
        ``read.profile_sensitive``. Under ``read.profile_scope_gate`` only for
        questions it applies to. None when nothing is known."""
        return await compose_sections._slots_section(self, ns, query, budget_tokens)

    async def _subject_card(self, ns: str, query: str, budget_tokens: int) -> MemoryRecord | None:
        """I50 (``read.profile_subject_card``): the per-subject profile card. The live
        ``kind:state`` facts of ``ns`` are rolled up per subject (the record's ``sub:`` tags,
        else its entity); only the subjects the question's resolved persons name get a block
        (a person, the asker for "I / my", the assistant for "you", ``mother@caroline`` for
        "Caroline's mother"). One attribute holding several live values (cardinality many)
        lists them in time order; a single-valued one is its live (latest) value. The same
        sensitivity and I33 relevance gates as the slots block. None when no subject matches."""
        return await compose_sections._subject_card(self, ns, query, budget_tokens)

    async def _facts_to_sources(
        self, ns: str, scored: list[tuple[MemoryRecord, float]]
    ) -> list[tuple[MemoryRecord, float]]:
        """N54: each mined fact (``atomic_fact``) replaced, at its rank and score, by
        its live source turns (its parents); a turn already listed is not repeated.
        A fact whose sources are all gone or gated keeps its own slot."""
        return await compose_sections._facts_to_sources(self, ns, scored)

    async def _recent_section(self, ns: str, query: str, budget_tokens: int) -> MemoryRecord | None:
        """C2 (``read.recent_exchanges``): the namespace's last N live episodic turns,
        oldest first, within ``RECENT_SHARE`` of the budget, leaving out a turn that is
        the question itself (the in-flight message). The turns stay readable below."""
        return await compose_sections._recent_section(self, ns, query, budget_tokens)

    async def _session_digest_section(
        self, ns: str, query: str, budget_tokens: int, session_id: str | None = None
    ) -> MemoryRecord | None:
        """N31 (``read.session_digest``; Memori session summaries, made extractive):
        for the episodic sessions of the first ``SESSION_DIGEST_HITS`` hits, one line
        each of the ``SESSION_DIGEST_SENTENCES`` sentences sharing most content words
        with the question, within ``SESSION_DIGEST_SHARE`` of the budget. The block's
        parents are the turns quoted; they are not hidden from the read."""
        return await compose_sections._session_digest_section(
            self, ns, query, budget_tokens, session_id
        )

    async def _novelty_section(
        self, ns: str, query: str, budget_tokens: int
    ) -> MemoryRecord | None:
        """G32 (plan v3.2, ``read.novelty_exclusions``): for a request for something new
        ("a book I haven't read"), a header listing what memory says the asker already
        likes, does or has had (keyed facts whose attribute is ``likes``,
        ``activities``, ``favourite_*``, ``pets`` or a list card), so the answer can
        avoid repeating it. None for any other question or when nothing is known."""
        return await compose_sections._novelty_section(self, ns, query, budget_tokens)

    async def _profile_section(
        self, ns: str, query: str, budget_tokens: int, session_id: str | None = None
    ) -> MemoryRecord | None:
        """G3b: the profile header, or None (``read.profile_header`` off, or nothing).

        Candidates are the H14 profile insights (``reflect_profile`` deposits:
        reflective records from the ``reflection`` channel) from the same search,
        restricted to reflective records, so every search gate applies. Insights
        that name a person in the query come first; when none does, the most
        relevant insights are used. Lines are kept best first while the block fits
        ``read.profile_budget_share x budget_tokens``.

        #40: under ``read.profile_header_packing`` the packed block replaces it
        (:meth:`_packed_profile_section`).
        """
        return await compose_sections._profile_section(self, ns, query, budget_tokens, session_id)

    async def _packed_profile_section(
        self, ns: str, query: str, budget_tokens: int, session_id: str | None = None
    ) -> MemoryRecord | None:
        """#40: the packed profile header, or None (nothing relevant fits).

        Three searches, each gated like any search and each shown only when its hits
        pass M12 abstention: the session summaries (semantic, ``consolidation``
        channel), the H14 profile observations (reflective ``reflected:`` insights) and
        the other hits (neither, and no mined fact while the cards header shows them).
        Each candidate gets the per-record wrappers (marker escaping, instruction and
        untrusted-note wrappers, H1 dates), then :func:`pack_profile` keeps summaries,
        then observations, then hits while the block fits ``read.profile_header_budget``
        tokens, never more than :data:`constants.PROFILE_PACK_MAX_SHARE` of the budget.
        The routed read then leaves the packed records out (they are the block's parents).
        """
        return await compose_sections._packed_profile_section(
            self, ns, query, budget_tokens, session_id
        )

    async def _read_headers(
        self,
        ns: str,
        query: str,
        budget_tokens: int,
        session_id: str | None = None,
        *,
        strong: bool = False,
    ) -> list[MemoryRecord]:
        """G1b/G3b: the cards header, then the profile header (each optional).

        ``session_id`` keys their searches in the B0 read ledger, like the read's own.
        F5 (``read.verbatim_raw_only``): a verbatim question gets none."""
        return await compose_pack._read_headers(
            self, ns, query, budget_tokens, session_id, strong=strong
        )

    async def _entity_summary_section(
        self, ns: str, query: str, allowance: int
    ) -> MemoryRecord | None:
        """GP-6 (``read.entity_summaries``): the "About" block, or None.

        One ``About <Name>: …`` line per entity the query names (the graph leg's
        seeds) that has a live entity summary (``summarize_entities`` stage), in
        seed order, while the block fits ``allowance``. A summary passes the graph
        admission gate (status, quarantine, trust floor, integrity) and the
        per-record context wrappers; the block's parents are the summaries shown,
        so the read below leaves them out."""
        return await compose_sections._entity_summary_section(self, ns, query, allowance)

    def _count_allowance(self, query: str, budget_tokens: int) -> int:
        """E3: the tokens kept for the occurrences block; 0 when ``read.count_timeline``
        is off, the query is not a count question, or the share fits no line."""
        return compose_pack._count_allowance(self, query, budget_tokens)

    def _duration_section(
        self,
        ns: str,
        query: str,
        assembled: AssembledContext,
        headers: list[MemoryRecord],
    ) -> list[MemoryRecord]:
        """N10 (plan v3.2, ``read.span_line``): for a duration question ("how long
        after …", "how many weeks between …"), one line computed by the engine from
        the two retrieved turns that best match the question and carry different
        days: ``A (date) -> B (date): N days (about W weeks / M months)``. The reader
        no longer does the date arithmetic. Unchanged when off, for other questions,
        or when two dated matches are not found."""
        return compose_sections._duration_section(self, ns, query, assembled, headers)

    def _count_section(
        self,
        ns: str,
        query: str,
        assembled: AssembledContext,
        allowance: int,
        headers: list[MemoryRecord],
    ) -> list[MemoryRecord]:
        """E3: ``headers`` led by the occurrences block when there is one.

        Its lines are the distinct dated mentions of the counted event
        (:func:`count_terms`, :func:`mentions_event`) among the episodic records the
        read put in the volatile context, so every read gate already applied; mined
        facts, lead blocks and wrapped records (instruction-flagged or untrusted, which
        stay in the context wrapped) are left out. Same-day mentions of one event count
        once (:func:`distinct_occurrences`). Lines are kept oldest first while the block
        fits ``allowance``. The mentions stay in the context: the block points at them.
        """
        return compose_sections._count_section(self, ns, query, assembled, allowance, headers)

    def _cap_lead_blocks(
        self, headers: list[MemoryRecord], count_share: int, budget_tokens: int
    ) -> tuple[list[MemoryRecord], int]:
        """H12 (ADR-055, ``read.lead_budget_share``): the lead blocks and the count
        reserve, capped together at that share of ``budget_tokens``.

        The occurrences reserve (count questions only) is kept first, as far as it
        fits; then whole header blocks leave in :data:`constants.LEAD_BLOCK_DROP_ORDER`
        (profile, entity summaries, graph facts, cards; the later of two same-kind
        blocks first) until the rest fits. Unset: both returned unchanged."""
        return compose_pack._cap_lead_blocks(self, headers, count_share, budget_tokens)

    @staticmethod
    def _headers_cost(headers: list[MemoryRecord]) -> int:
        return compose_pack._headers_cost(headers)

    def _cards_gated(self, query: str, *, strong: bool = False) -> bool:
        """ADR-055 addendum (``read.cards_only_aggregate``): True when ``query`` gets
        no cards header and no mined fact in its routed read.

        Only with ``read.cards: header`` and the key on, and only for a question that
        is neither a list/count question (``is_aggregation`` / ``is_count``) nor a
        date question (``is_temporal``): date questions keep the ``cards_skip_temporal``
        / ``cards_temporal`` behaviour unchanged, except under
        ``read.cards_skip_hides_facts``: a date question that skips the cards header
        (``cards_skip_temporal`` with ``cards_temporal: skip``) then reads with every
        mined fact hidden too."""
        return compose_pack._cards_gated(self, query, strong=strong)

    @staticmethod
    def _header_hide(
        headers: list[MemoryRecord], *, all_facts: bool = True, hide_facts: bool = False
    ) -> Callable[[MemoryRecord], bool] | None:
        """What the routed read leaves out: every record a header shows, and with
        the cards header every mined fact (facts reach the context through it).
        ``all_facts=False`` (a ``full`` read) leaves out only the shown records.
        ``hide_facts`` (``read.cards_only_aggregate`` gating the cards header off)
        leaves out every mined fact even without a cards header, in a ``full`` read
        too, so the question reads as with mining off."""
        return compose_pack._header_hide(headers, all_facts=all_facts, hide_facts=hide_facts)

    def _header_abstains(self, hits: list[tuple[MemoryRecord, float]]) -> bool:
        """A header is evidence: it is shown only when its own hits pass M12 abstention."""
        return compose_pack._header_abstains(self, hits)

    def _attach_headers(
        self, assembled: AssembledContext, headers: list[MemoryRecord]
    ) -> AssembledContext:
        """G1b/G3b: the headers open the volatile part (after the stable prefix),
        cards first.

        Each header passed M12 abstention on its own hits, so it is evidence: when
        the routed read abstained because the headers carry what it would have
        shown (A-1/A-3: mined facts hidden, or B9 dropping their low-trust source
        turns), the headers still go in and the read no longer abstains."""
        return compose_pack._attach_headers(self, assembled, headers)

    async def _best_source_turn(self, fact: MemoryRecord) -> MemoryRecord | None:
        """H6: the eligible parent turn sharing the most words with ``fact``."""
        return await compose_pack._best_source_turn(self, fact)

    async def _compose(
        self,
        query: str,
        ns: str,
        budget_tokens: int,
        top_k: int,
        pool: int,
        *,
        hide: Callable[[MemoryRecord], bool] | None = None,
        extra_probes: Sequence[str] = (),
        replay_window: int = 2,
        session_id: str | None = None,
        legs: Sequence[list[LegHit]] = (),
        rewrites: Sequence[str] | None = None,
    ) -> ReadResult:
        """H3: session-diverse, wider-recall read for aggregation questions.

        ``extra_probes`` (G2a: the LLM planner's subqueries) join the query, its
        core terms and the P4 rewrites; every probe's hits are rank-fused.
        ``legs`` (#36) are fused into the query's own search. ``rewrites`` (#38): the
        P4 rewrites already fetched for this query (None: fetch them here)."""
        return await compose_windows._compose(
            self,
            query,
            ns,
            budget_tokens,
            top_k,
            pool,
            hide=hide,
            extra_probes=extra_probes,
            replay_window=replay_window,
            session_id=session_id,
            legs=legs,
            rewrites=rewrites,
        )

    async def _compose_checked(
        self,
        query: str,
        ns: str,
        budget_tokens: int,
        top_k: int,
        pool: int,
        *,
        hide: Callable[[MemoryRecord], bool] | None,
        extra_probes: Sequence[str],
        replay_window: int,
        session_id: str | None,
        legs: Sequence[list[LegHit]],
    ) -> ReadResult:
        """#38: a compose read, checked once for completeness (``read.completeness_check``).

        The first compose result goes to the ``sufficiency`` role (+1 call); when it is
        judged incomplete, ``sufficiency@missing`` writes up to
        :data:`constants.COMPLETENESS_MAX_QUERIES` missing-information queries (+1 call)
        and the compose read runs once more with them as extra probes. One round by default
        (``read.completeness_rounds``, G-17, allows up to 3);
        an abstained read, a complete verdict, no query or any failure keeps the first
        result. The P4 rewrites are fetched once for both reads."""
        return await compose_windows._compose_checked(
            self,
            query,
            ns,
            budget_tokens,
            top_k,
            pool,
            hide=hide,
            extra_probes=extra_probes,
            replay_window=replay_window,
            session_id=session_id,
            legs=legs,
        )

    def _window_sides(self, window: int) -> tuple[int, int]:
        """The neighbour window as (turns before, turns after) a hit: ``window`` on both
        sides unless ``read.replay_window_before`` / ``replay_window_after`` override one."""
        return compose_windows._window_sides(self, window)

    async def _expand_neighbours(
        self,
        ns: str,
        chosen: list[MemoryRecord],
        session_ids: dict[str, list[str]],
        window: int,
        budget_tokens: int,
        used: int,
    ) -> int:
        """G2c: add each chosen turn's +-``window`` session neighbours, in place.

        Hits are expanded in selection order, neighbours nearest first (older on a
        tie). A neighbour passes the same gates and decoration as in replay mode;
        one that does not fit the budget is skipped. Returns the new token count.
        """
        return await compose_windows._expand_neighbours(
            self, ns, chosen, session_ids, window, budget_tokens, used
        )

    async def _dedupe_candidates(
        self, scored: list[tuple[MemoryRecord, float]]
    ) -> list[tuple[MemoryRecord, float]]:
        """I31 (``read.dedupe``): the candidates without near-duplicates; what was dropped
        goes to ``search_forensics()["dedupe_dropped"]`` as ``(dropped, kept, similarity)``."""
        return await compose_pack._dedupe_candidates(self, scored)

    def _profile_line_relevant(self, query: str, text: str) -> bool:
        """I33 (``read.profile_relevance_gate``): whether one profile / preference line
        bears on ``query``. ``off``: always. ``overlap``: they share a content word.
        This is the seam for the decider's relevance check (not merged): replace the
        body, keep the signature. A question-less call (session start) is never gated."""
        return compose_pack._profile_line_relevant(self, query, text)

    def _budget_factor(self, budget_tokens: int) -> float:
        """I20 (``read.replay_budget_scaling``): how much of the reference budget the
        routed read has left, in [0.25, 1]; 1.0 when scaling is off or the budget is
        at least the reference."""
        return compose_pack._budget_factor(self, budget_tokens)

    async def _window_turns(
        self,
        ns: str,
        ids: list[str],
        at: int,
        window: int,
        *,
        budget_tokens: int,
        used: int,
        seen: set[str],
        hit: MemoryRecord | None = None,
        single: bool = False,
        factor: float = 1.0,
    ) -> list[tuple[str, MemoryRecord, int]]:
        """The turns of one hit's window to add: ``(record id, turn, token cost)``, hit
        first (when ``hit`` is given), then neighbours nearest first (older on a tie).

        ``turns`` unit (default): +-``window`` turns per side (:meth:`_window_sides`,
        scaled by ``factor`` under I20). ``tokens`` unit (I6): each side takes neighbours
        until its token allowance is used; a neighbour that would pass it closes the
        side. Either way a turn that is gated, already seen, or does not fit what is left
        of ``budget_tokens`` is skipped; it never costs the hit its place."""
        return await compose_windows._window_turns(
            self,
            ns,
            ids,
            at,
            window,
            budget_tokens=budget_tokens,
            used=used,
            seen=seen,
            hit=hit,
            single=single,
            factor=factor,
        )

    def _context_eligible(self, record: MemoryRecord) -> bool:
        """C7': the search-time gates, for records reached without a search (stored trust)."""
        return compose_pack._context_eligible(self, record)

    async def _live_view(self, record: MemoryRecord) -> MemoryRecord | None:
        """C7': :meth:`_context_eligible` with live re-evaluation (B4').

        Under ``integrity.live_reevaluation`` admission is judged on the record's
        effective trust (its parents' current state), which also replaces the stored
        trust in the returned copy, as :meth:`search` does. None = not eligible.
        """
        return await compose_render._live_view(self, record)

    @staticmethod
    def _render_dated(record: MemoryRecord) -> MemoryRecord:
        """H5: ``[YYYY-MM-DD Day] content`` for episodic and semantic records."""
        return compose_render._render_dated(record)

    def _annotate_dates(self, record: MemoryRecord) -> MemoryRecord:
        """H1: ``[= absolute date]`` after each relative-time phrase (projection only).

        #29: a happened-tagged fact is resolved against the day it was said
        (:func:`date_anchor`), never against a ``valid_from`` moved to the event day."""
        return compose_render._annotate_dates(self, record)

    @staticmethod
    def _wrap_instruction(record: MemoryRecord) -> MemoryRecord:
        """E1: an instruction-flagged record enters a context window wrapped as data.

        #11: every stored record passes here on its way into a context, so this is
        also where the engine's own markers inside stored text are defanged
        (:func:`memspine.core.escaping.escape_markers`), before any wrapper or
        label is added. Engine-built lead blocks (marked by
        :attr:`MemoryRecord.is_engine_block`, which no stored record or tag can
        set) are left alone, and a B9 claim keeps its ``CLAIM`` prefix (only the
        mined text after it is escaped)."""
        return compose_render._wrap_instruction(record)

    def _wrap_untrusted(self, record: MemoryRecord) -> MemoryRecord:
        """B6: a record below ``integrity.untrusted_wrap_below`` is labelled as data."""
        return compose_render._wrap_untrusted(self, record)

    def _wrap_for_context(self, record: MemoryRecord) -> MemoryRecord:
        """C7': the per-record wrappers (H1 dates, E1 instruction flag, B6 untrusted
        note) without the current-state view; :meth:`_decorate` is the full set."""
        return compose_render._wrap_for_context(self, record)
