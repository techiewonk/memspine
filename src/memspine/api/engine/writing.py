"""Write memory: messages, records, windows, assets and corrections."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from memspine.api.engine.state import EngineState
from memspine.api.engine.support import _graph_mutation_pinned, _graph_read_pinned
from memspine.config.schema import FirewallConfig, MemspineConfig
from memspine.core.correction import Correction
from memspine.derive.information.extract.non_generative_facts import UnresolvedAnnotation
from memspine.derive.pipeline.stages.context import SessionClosed
from memspine.ingest import assets as ingest_assets
from memspine.ingest import gateway as ingest_gateway
from memspine.ingest import windows as ingest_windows
from memspine.ingest import write as ingest_write
from memspine.ingest.write import WriteOutcome, _NeighbourBatch
from memspine.observability import tap
from memspine.ops import ledger as _ops
from memspine.read.pipeline import scope_guard
from memspine.services.concurrency import Priority, prioritised
from memspine.services.storage.records_port import RecordsStore
from memspine.store.records import MemoryRecord, PiiTier, SourceInfo
from memspine.store.scope import validate_namespace
from memspine.trust.firewall import FirewallVerdict
from memspine.trust.pipeline import sharing
from memspine.workers.windows import WindowPipeline

if TYPE_CHECKING:
    from memspine.schemas.public.receipt import WaitResult
    from memspine.schemas.steps.shared import IntentStatus


class WritingPart(EngineState):
    """Write memory: messages, records, windows, assets and corrections."""

    # ── public verbs (P0: write / retrieve / rebuild / describe) ─────────────

    @_graph_mutation_pinned
    @tap.traced("write")
    @_ops.staged("write")  # T5-06: per-stage ops ledger (a pass-through when it is off)
    @prioritised(Priority.WRITE)  # RT-02: foreground write class (a no-op without the gate)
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
    ) -> MemoryRecord:
        """Append a WRITE event through the single door; projection materializes it.

        ``entity``/``attribute`` key a semantic fact directly (M13.3) so the M4
        conflict ladder engages without requiring an extractor — callers that
        know the fact key should always pass it. ``group_id``/``tags`` (D2) are a
        sub-scoping facet within the namespace (a conversation, a document, a
        project) — a retrieval filter, never an isolation boundary.

        ``derived_from`` names the records the writer had in context when it
        produced ``content`` (own or granted). They are always recorded as
        ``source.parents``; with ``integrity.enabled`` they also cap the new
        record's trust at the least-trusted parent's view trust (MTI-D), which
        is what stops a paraphrase from laundering foreign content.

        ``valid_from`` sets the record's EVENT time (when the content was true or
        said), distinct from ``recorded_at`` (when the engine learned it). Default
        is "now". It must be timezone-aware: a naive value raises ``ValueError``
        (ADR-090, no zone is guessed).

        An episodic write with a SQL records store goes through the intake gateway's
        durable path (ADR-090): the intent and its derivation manifest commit before the
        record, so a crash or a failed window observe is recovered on restart.

        ``purposes`` (#50) are the read purposes the record may serve, stored as its
        ``consent_tags`` (``*`` = any); enforced only under ``consent.enabled``.

        ``reply_to`` (G27, ADR-061) names the record this one answers, in the same
        namespace (a missing, foreign or erased one is refused like a missing
        record). It is stored as a ``reply_to:<id>`` tag, so ``read.reply_links``
        can show the answered message beside a replayed reply; with associative
        memory on, a ``reply_to`` LINK (reply -> answered) is written too, unless
        either end is held or at its link budget (logged, the write stands).

        ``participants`` / ``visibility`` (I53): the speakers present (the first is the
        speaker of this record) and who may see it (``private`` | ``participants`` |
        ``owner_shared``), stored as ``participant:<name>`` / ``visibility:<v>`` tags. They
        matter only to a read with ``viewer=``; the namespace stays the isolation boundary.
        """
        return await ingest_write.write(
            self,
            content,
            namespace,
            memory_type,
            source,
            pii_tier,
            actor,
            entity,
            attribute,
            group_id,
            tags,
            derived_from,
            valid_from,
            session_id,
            ledger_id,
            extraction_hint,
            parent_weights,
            purposes,
            reply_to,
            participants,
            visibility,
        )

    async def _link_reply(self, ns: str, written: MemoryRecord, reply_to: str) -> None:
        return await ingest_write._link_reply(self, ns, written, reply_to)

    async def _reopen_session(self, storage: RecordsStore, ns: str, session: str | None) -> None:
        return await ingest_windows._reopen_session(self, storage, ns, session)

    async def write_ex(self, content: str, **kwargs: Any) -> WriteOutcome:
        """``write`` that also reports what happened (G8).

        ``action`` is ``added`` | ``merged`` | ``updated`` | ``rejected`` |
        ``quarantined``. On ``merged`` the returned record is the KEPT record
        (its id predates this call) — a caller tracking lineage must alias its
        occurrence to that id instead of assuming a fresh record.
        ``occurrence_id`` is fresh per call, so two identical deposits remain
        distinguishable in the caller's own bookkeeping.
        """
        return await ingest_write.write_ex(self, content, **kwargs)

    def end_session(self, namespace: str = "default", session_id: str | None = None) -> None:
        """B0: forget a session's read ledger (``session_id=None``: the namespace's
        anonymous ledger, which no read or write ever clears on its own)."""
        return ingest_windows.end_session(self, namespace, session_id)

    def _asset_adapter(self) -> Any:
        return ingest_assets._asset_adapter(self)

    def _attachment_refs(
        self, turn: Mapping[str, Any], index: int, session_id: str | None
    ) -> list[tuple[Any, str]]:
        return ingest_assets._attachment_refs(self, turn, index, session_id)

    async def _register_assets(
        self,
        refs: list[tuple[Any, str]],
        turn: Mapping[str, Any],
        index: int,
        session_id: str | None,
        namespace: str,
        record_id: str,
    ) -> None:
        await ingest_assets._register_assets(
            self, refs, turn, index, session_id, namespace, record_id
        )

    def _asset_registry(self) -> Any:
        return ingest_assets._asset_registry(self)

    async def _erase_assets(self, namespace: str, record_ids: Sequence[str] | None) -> int:
        return await ingest_assets._erase_assets(self, namespace, record_ids)

    @_graph_mutation_pinned
    @tap.traced("write")
    @_ops.staged("write")  # T5-06: per-stage ops ledger (a pass-through when it is off)
    @prioritised(Priority.WRITE)  # RT-02: foreground write class (a no-op without the gate)
    async def ingest_messages(
        self,
        messages: Sequence[Mapping[str, Any]],
        namespace: str = "default",
        actor: str = "user",
        session_id: str | None = None,
        channel: str = "messages",
        group_id: str | None = None,
        tags: list[str] | None = None,
        valid_from: datetime | None = None,
        conversation_id: str | None = None,
    ) -> list[MemoryRecord]:
        """Accept source messages through the canonical durable ingestion path.

        Preserve supplied ``message_id``, ``session_id``, ``conversation_id`` and
        ``created_at``; generate missing identities and creation times. One missing
        session is generated per call. Each root without an explicit conversation
        starts its own conversation; replies inherit their parent's session and
        conversation when neither is supplied. An explicit different session
        starts a new conversation while retaining the cross-session reply link.
        ``reply_to`` names a live, visible source message ID in this namespace,
        stored already or earlier in the batch. For a stored parent, ``actor`` is
        the caller principal used by the record visibility policy; the caller is
        responsible for supplying that principal. Message ``sender`` is source
        data and cannot authorize access to a parent.

        Nested ``sender`` records identity independently of conversational ``role``.
        Returned records expose resolved source metadata in ``record.source.message``.
        Identical supplied-ID retries return existing results; changed data raises
        until an explicit revision API is provided. Excluded turns produce no record.

        The envelope is strict (ADR-090): ``message_id``, ``conversation_id``,
        ``session_id``, ``reply_to``, ``sender`` (``id``/``kind``/``name``), ``role``,
        ``content``, ``created_at``, ``updated_at``, ``tz``, ``addressee``,
        ``participants``, ``visibility``, ``caption``, ``attachments``, ``memory_type``,
        ``entity``, ``attribute``, ``value`` and ``metadata``. Any other field raises a
        ``ValueError`` naming it (``timestamp``, ``speaker``, ``name``, ``timezone`` and
        ``turn_id`` name their canonical field). ``metadata`` is stored verbatim and never
        interpreted. ``created_at`` accepts ISO text or datetime: an aware value resolves;
        a naive or date-only one is read in the declared ``tz``, else as +00:00 (ADR-102;
        ``source_clock.timezone_origin`` is then ``default``).
        A batch ``valid_from`` (aware) fills a missing ``created_at``; absent source time
        uses the engine clock and retains its generated provenance. Write policies, firewall and
        trust still apply; optional extraction respects conversation boundaries.
        Acceptance is durable before application, so interrupted writes can resume
        with their original identities. Projection/embedding batching remains an
        internal optimization, not a separate ingestion mode.
        """
        from memspine.ingest.message_ingestion import ingest_messages as ingest_batch

        return await ingest_batch(
            self,
            messages,
            namespace,
            actor,
            session_id,
            channel,
            group_id,
            tags,
            valid_from,
            conversation_id=conversation_id,
        )

    async def ingestion_status(
        self,
        message_ids: Sequence[str],
        namespace: str = "default",
    ) -> dict[str, IntentStatus]:
        """Return durable derivation status for each requested source message.

        Message identities are namespace-scoped and resolved through the canonical
        intake index; record scans and the mutable ``last_receipt`` convenience
        value are deliberately not used. Several messages accepted together may
        share one intent, but each requested message still receives an entry.

        An unknown or erased message is reported as unknown. This prevents stale
        status from becoming an oracle for a source whose identity was removed.
        """
        from memspine.ingest.message_store import lookup_messages

        ns = validate_namespace(namespace)
        wanted = list(dict.fromkeys(message_ids))
        if not wanted:
            return {}
        gw = ingest_gateway.gateway_of(self)
        rows = await lookup_messages(await gw._ledger(), ns, wanted)
        missing = [message_id for message_id in wanted if message_id not in rows]
        erased = [
            message_id
            for message_id in wanted
            if message_id in rows and not rows[message_id].get("intent_id")
        ]
        unavailable = missing + erased
        if unavailable:
            raise KeyError(f"unknown message IDs in namespace {ns!r}: {unavailable!r}")
        by_intent = {
            intent_id: await gw.status(intent_id)
            for intent_id in dict.fromkeys(str(rows[mid]["intent_id"]) for mid in wanted)
        }
        return {
            message_id: by_intent[str(rows[message_id]["intent_id"])].status()
            for message_id in wanted
        }

    async def wait_for_derivation(
        self,
        message_ids: Sequence[str],
        namespace: str = "default",
        *,
        capabilities: Sequence[str] = ("facts", "graph", "summaries"),
        timeout_s: float = 0.0,
    ) -> dict[str, WaitResult]:
        """Wait at most ``timeout_s`` for requested derivation capabilities.

        Shared intents are waited once and fanned back out to their messages. The
        timeout is a single wall-clock budget: independent intents wait in
        parallel, so a batch cannot multiply the caller's deadline. A timeout is
        returned as ``WaitResult.timed_out``; it does not cancel durable work.
        """
        from memspine.ingest.message_store import lookup_messages

        ns = validate_namespace(namespace)
        wanted = list(dict.fromkeys(message_ids))
        if not wanted:
            return {}
        gw = ingest_gateway.gateway_of(self)
        rows = await lookup_messages(await gw._ledger(), ns, wanted)
        missing = [message_id for message_id in wanted if message_id not in rows]
        erased = [
            message_id
            for message_id in wanted
            if message_id in rows and not rows[message_id].get("intent_id")
        ]
        unavailable = missing + erased
        if unavailable:
            raise KeyError(f"unknown message IDs in namespace {ns!r}: {unavailable!r}")
        intent_ids = list(dict.fromkeys(str(rows[mid]["intent_id"]) for mid in wanted))
        waited = await asyncio.gather(
            *(gw.wait(intent_id, capabilities, timeout_s) for intent_id in intent_ids)
        )
        by_intent = dict(zip(intent_ids, waited, strict=True))
        return {message_id: by_intent[str(rows[message_id]["intent_id"])] for message_id in wanted}

    async def _prefetch_neighbours(
        self, ns: str, contents: Sequence[str]
    ) -> _NeighbourBatch | None:
        return await ingest_write._prefetch_neighbours(self, ns, contents)

    async def _write_turns(
        self,
        messages: Sequence[Mapping[str, str]],
        namespace: str,
        actor: str,
        session_id: str | None,
        channel: str,
        group_id: str | None,
        tags: list[str] | None,
        valid_from: datetime | None,
    ) -> list[MemoryRecord]:
        return await ingest_write._write_turns(
            self, messages, namespace, actor, session_id, channel, group_id, tags, valid_from
        )

    def _localize(self, value: datetime) -> datetime:
        return ingest_write._localize(self, value)

    def _event_time(self, value: object) -> datetime | None:
        return ingest_write._event_time(self, value)

    def _sequenced(self, namespace: str, session_id: str, stamp: datetime) -> datetime:
        return ingest_write._sequenced(self, namespace, session_id, stamp)

    def _depositable_contents(self, messages: Sequence[Mapping[str, str]]) -> list[str]:
        return ingest_write._depositable_contents(self, messages)

    async def _prewarm_embeddings(self, texts: Sequence[str]) -> None:
        return await ingest_write._prewarm_embeddings(self, texts)

    @_graph_mutation_pinned
    @tap.traced("write")
    @_ops.staged("write")  # T5-06: per-stage ops ledger (a pass-through when it is off)
    @prioritised(Priority.WRITE)  # RT-02: foreground write class (a no-op without the gate)
    async def write_episode(
        self,
        messages: Sequence[Mapping[str, str]],
        namespace: str = "default",
        actor: str = "user",
        channel: str = "messages",
        tags: list[str] | None = None,
    ) -> list[MemoryRecord]:
        """C4: ingest a transcript as ONE conversation. Like
        :meth:`ingest_messages`, but stamps every turn with a shared,
        content-derived session id (``message_id``) AND the same ``group_id``
        (D2), so the turns are retrievable and consolidatable as a single
        episode — the M13.2 session detector then treats them as one session at
        consolidation time."""
        return await ingest_write.write_episode(self, messages, namespace, actor, channel, tags)

    async def _write_locked(
        self,
        storage: RecordsStore,
        ns: str,
        record: MemoryRecord,
        memory_type: str,
        actor: str,
        trust_cap: list[float] | None = None,
    ) -> MemoryRecord:
        return await ingest_write._write_locked(
            self, storage, ns, record, memory_type, actor, trust_cap
        )

    async def _write_locked_ex(
        self,
        storage: RecordsStore,
        ns: str,
        record: MemoryRecord,
        memory_type: str,
        actor: str,
        trust_cap: list[float] | None = None,
    ) -> tuple[MemoryRecord, str]:
        return await ingest_write._write_locked_ex(
            self, storage, ns, record, memory_type, actor, trust_cap
        )

    async def _screen_derived(
        self, record: MemoryRecord, trust_cap: list[float]
    ) -> tuple[MemoryRecord, list[str]]:
        return await ingest_write._screen_derived(self, record, trust_cap)

    async def _screen_write(
        self, record: MemoryRecord, trust_cap: list[float] | None
    ) -> tuple[MemoryRecord, FirewallVerdict]:
        return await ingest_write._screen_write(self, record, trust_cap)

    def _redact_fields(self, record: MemoryRecord, fw: FirewallConfig) -> MemoryRecord:
        return ingest_write._redact_fields(self, record, fw)

    # -- I48 / I52 / I53: governance labels (tags only; the text is never copied out) --

    async def _grade_sensitivity(self, content: str, mode: str) -> tuple[str, tuple[str, ...]]:
        return await ingest_write._grade_sensitivity(self, content, mode)

    async def _govern_write(self, record: MemoryRecord) -> MemoryRecord:
        return await ingest_write._govern_write(self, record)

    @staticmethod
    def _mark_inferred(
        record: MemoryRecord, parents: Sequence[MemoryRecord], wc: Any
    ) -> list[str] | None:
        return ingest_write._mark_inferred(record, parents, wc)

    @_graph_read_pinned
    async def review_inferred(
        self, namespace: str = "default", *, include_supported: bool = False
    ) -> list[MemoryRecord]:
        """I48: the review list. Live records tagged ``src:inferred`` that have fewer than
        ``read.inferred_min_support`` distinct supporting user turns (all inferred records
        with ``include_supported``), lowest support first."""
        return await ingest_write.review_inferred(
            self, namespace, include_supported=include_supported
        )

    async def _sensitivity_scope_open(self, query: str) -> bool:
        return await ingest_write._sensitivity_scope_open(self, query)

    async def _scope_check(self, query: str) -> Callable[[MemoryRecord], bool] | None:
        return await ingest_write._scope_check(self, query)

    async def _write_screened(
        self,
        storage: RecordsStore,
        ns: str,
        record: MemoryRecord,
        memory_type: str,
        actor: str,
    ) -> tuple[MemoryRecord, str]:
        return await ingest_write._write_screened(self, storage, ns, record, memory_type, actor)

    @_graph_mutation_pinned
    async def share(
        self,
        record_id: str,
        namespace: str = "default",
        *,
        shared: bool = True,
        actor: str = "user",
        viewer: str | None = None,
    ) -> MemoryRecord:
        """ADR-106: show one memory to everybody who reads ``namespace``; ``shared=False`` takes
        that back. Facts made from it follow. With ``viewer``, only a memory that person may see
        can be shared. Returns the record as it is now."""
        return await sharing.set_shared(
            self, record_id, shared, namespace, actor=actor, viewer=viewer
        )

    @_graph_mutation_pinned
    async def edit_message(
        self,
        message_id: str,
        new_text: str,
        *,
        namespace: str = "default",
        edited_at: datetime | None = None,
        actor: str = "user",
    ) -> MemoryRecord:
        """ADR-107: a stored message got a new text. The new text wins and is read again; a fact
        only the old text stated was wrong, and what the old text closed comes back. The old
        text stays in history until the message is forgotten. Returns the new record."""
        return await ingest_write.edit_message(
            self, message_id, new_text, namespace=namespace, edited_at=edited_at, actor=actor
        )

    @_graph_mutation_pinned
    async def correct(
        self,
        target: str | tuple[str, str],
        new_value: str,
        *,
        actor: str = "user",
        reason: str = "",
        namespace: str = "default",
        source: SourceInfo | None = None,
        tags: Sequence[str] | None = None,
    ) -> MemoryRecord:
        """#47 user-direct correction (rectification): supersede a live record.

        ``target`` is a record id or an ``(entity, attribute)`` fact key (its current
        fact). The old record is archived with ``evolve_to`` pointing at the new one,
        and the new record's WRITE event carries ``correction: {supersedes, actor,
        reason}``. Unlike :meth:`write`, the conflict ladder does not run: an
        explicit correction is never CONTESTed or rejected as lower-trust
        (``contest_lower_trust``). The firewall still screens the new value
        (redaction, instruction flags); a quarantined correction supersedes nothing.
        Disputes on the key are cleared. Returns the new record.

        ``tags`` (I65) are added to the new record; a ``src:*`` tag among them replaces
        the old record's ``src:*`` tags (``memory_confirm`` flips ``src:assistant-proposed``
        to ``src:user-confirmed``). Engine-reserved tags are dropped.
        """
        return await ingest_write.correct(
            self,
            target,
            new_value,
            actor=actor,
            reason=reason,
            namespace=namespace,
            source=source,
            tags=tags,
        )

    async def ingest_asset(
        self,
        path_or_uri: str | Path,
        namespace: str = "default",
        *,
        mime: str | None = None,
        size: int | None = None,
        content_hash: str | None = None,
        alt_text: str | None = None,
    ) -> MemoryRecord | None:
        """W2-11: store an image/attachment REFERENCE (hash + path/URI, no bytes) and, per
        ``write.asset_describer``, describe it at ingest or on first read. Refused while ``off``."""
        return await ingest_gateway.ingest_asset(
            self,
            path_or_uri,
            namespace,
            mime=mime,
            size=size,
            content_hash=content_hash,
            alt_text=alt_text,
        )

    async def _apply_correction(
        self,
        ns: str,
        turn: MemoryRecord,
        correction: Correction,
        recent: Sequence[MemoryRecord],
    ) -> MemoryRecord | None:
        return await ingest_write._apply_correction(self, ns, turn, correction, recent)

    # ── W1: adaptive-window write (call 1), session close (call 2 hook) ───────────

    def _build_windows(self, config: MemspineConfig) -> WindowPipeline | None:
        return ingest_windows._build_windows(self, config)

    async def _window_session_closed(self, info: SessionClosed) -> dict[str, object]:
        return await ingest_windows._window_session_closed(self, info)

    async def _forget_learned_aliases(self, namespace: str) -> None:
        """RM-18: drop the W2-13 aliases ``namespace`` learned (namespace erasure)."""
        await ingest_windows.forget_learned_aliases(self, namespace)

    async def flush_windows(
        self, namespace: str | None = None, *, final: bool = True, timeout_s: float = 0.0
    ) -> dict[str, Any]:
        """W1: run every closed window's call now (all namespaces, or one) and return the
        write-quality counters. ``final=True`` also closes the open windows and fires the
        session-closed hook for the sessions still open: the end of a stream or a batch (the
        eval harness calls it before reads and before the sleep cycle). A no-op returning
        ``{}`` when ``write.window_extract`` is off."""
        return await ingest_windows.flush_windows(self, namespace, final=final, timeout_s=timeout_s)

    @_graph_read_pinned
    @scope_guard.viewer_guarded("unresolved_annotations", native=True)
    async def unresolved_annotations(
        self, namespace: str = "default", *, viewer: str | None = None
    ) -> list[UnresolvedAnnotation]:
        """Inspect current source-bound unresolved candidates in one namespace.

        These durable annotations are unasserted, never facts or search hits. The read
        validates their artifact schema and pinned source and does not run extraction.
        An engine without the window pipeline returns an empty list.
        """
        if viewer is not None:
            viewer = viewer.strip() or None
        return await ingest_windows.inspect_unresolved_annotations(self, namespace, viewer=viewer)

    async def activate_derivation_policy(
        self,
        namespace: str = "default",
        *,
        policy_revision: str,
        registry_digest: str | None = None,
        runner_quiesced: bool,
    ) -> int:
        """Activate an effective derivation revision and durably retry eligible work.

        ``runner_quiesced`` is the administrator's declaration that old-policy workers
        have stopped. It is not a distributed quiescence proof. A repeated activation of
        the same revision and registry digest is inert.
        """
        return await ingest_windows.activate_derivation_policy(
            self,
            namespace,
            policy_revision=policy_revision,
            registry_digest=registry_digest,
            runner_quiesced=runner_quiesced,
        )

    async def close_session(
        self, namespace: str = "default", session_id: str | None = None
    ) -> dict[str, Any]:
        """W1: the real session-closed hook. Cuts the session's open window, runs the
        namespace's queued window calls in order, then fires the session-close stage (call 2:
        a stub today, it only records a ``session_closed`` MARKER). ``session_id=None``: the
        namespace's current session. Works without ``write.window_extract`` too (then only the
        stage runs, and a ``session_id`` is required)."""
        return await ingest_windows.close_session(self, namespace, session_id)

    async def resume_deferred(self, namespace: str) -> int:
        """W2-12: derive the windows a spent ``economy.budget`` paused (they were kept in the
        outbox, marked underived). Does nothing while the budget is still spent; returns the
        number of windows derived."""
        self._require_started()
        if self._windows is None:
            return 0
        return await self._windows.resume_deferred(namespace)

    async def _deposit_window_episode(
        self,
        namespace: str,
        text: str,
        parents: list[str],
        valid_from: datetime,
        window_id: str,
        *,
        require_live: Sequence[str] = (),
    ) -> MemoryRecord | None:
        return await ingest_windows._deposit_window_episode(
            self, namespace, text, parents, valid_from, window_id, require_live=require_live
        )
