"""Firewall, quarantine, consent, privacy and audit."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

from memspine.api import ops_trust
from memspine.api.engine.state import EngineState
from memspine.api.engine.support import _graph_mutation_pinned, _graph_read_pinned
from memspine.compose.pack import AssembledContext
from memspine.config import constants
from memspine.core.integrity import IntegrityPolicy
from memspine.core.vetting import VetFlag
from memspine.derive.wisdom.feedback import LatencyStats
from memspine.ingest import write as ingest_write
from memspine.read.pipeline import scope_guard
from memspine.store.events import MemoryEvent
from memspine.store.records import MemoryRecord, SourceInfo
from memspine.trust.audit import IntegrityReport, TaintReport
from memspine.trust.firewall import FirewallVerdict
from memspine.trust.pipeline import audit as trust_audit
from memspine.trust.pipeline import audit_chain as trust_audit_chain
from memspine.trust.pipeline import consent as trust_consent
from memspine.trust.pipeline import firewall as trust_firewall
from memspine.trust.pipeline import privacy as trust_privacy
from memspine.trust.pipeline import quarantine as trust_quarantine
from memspine.trust.pipeline.state import AuthorizeDecision
from memspine.trust.retention import ChainReport


class TrustPart(EngineState):
    """Firewall, quarantine, consent, privacy and audit."""

    @_graph_read_pinned
    async def principal_reputation(self, principal: str) -> float:
        """B7: trust multiplier in (0, 1] for ``principal``, from the event log.

        ``bad`` counts the principal's records that are currently quarantined,
        plus those that were the seed of a taint rollback (descendants archived
        by the same rollback are not blamed on their authors). With a uniform
        Beta prior, the mean is ``(1 + good) / (2 + good + bad)``, and the
        multiplier is ``min(1, 2 * mean)``: 1.0 for a new or clean principal.
        """
        return await trust_firewall.principal_reputation(self, principal)

    async def retract(
        self,
        entity: str,
        attribute: str,
        namespace: str = "default",
        reason: str = "",
        source: SourceInfo | None = None,
        valid_from: datetime | None = None,
    ) -> MemoryRecord:
        """C4'/FORK-A6: end a fact with no successor (the user retracts it).

        Writes a ``retract``-tagged semantic record on the key; the conflict
        ladder's deterministic retraction rung turns it into INVALIDATE: the
        current fact is archived with ``valid_to`` set, and the retraction is
        kept as a closed record, so history shows when and why it ended. The
        trust gate still applies: a markedly less trusted source cannot retract.
        """
        return await trust_firewall.retract(
            self, entity, attribute, namespace, reason, source, valid_from
        )

    async def send(
        self,
        content: str,
        from_namespace: str,
        to_namespace: str,
        derived_from: Sequence[str] | None = None,
        session_id: str | None = None,
        ledger_id: str | None = None,
        actor: str = "assistant",
        principal: str | None = None,
    ) -> MemoryRecord:
        """B5: an agent-to-agent message, mediated by memory.

        The message becomes an episodic record in the RECEIVER's namespace
        (``channel="message"``) whose lineage is the sender's declared parents
        plus the sender's recorded reads (B0), and whose trust is capped at
        ``view_trust(min(sender's base trust, parents' views), sender -> receiver)``:
        a message crosses the same attenuated edge a grant read would. The
        receiver must already hold a grant on the sender (the edge must exist),
        so messaging cannot create reachability the grant graph does not have.
        Paper A's complete-mediation assumption (A1) then covers messages too.
        """
        return await trust_firewall.send(
            self,
            content,
            from_namespace,
            to_namespace,
            derived_from,
            session_id,
            ledger_id,
            actor,
            principal,
        )

    async def approve(
        self,
        subject: str,
        field: str,
        value: str,
        namespace: str = "default",
        *,
        valid_until: datetime | None = None,
        actor: str = "user",
    ) -> MemoryRecord:
        """G29 (plan v3.2): record an explicit approval for one change (``subject``'s
        ``field`` set to ``value``), optionally until ``valid_until``. Only operator or
        user approvals count in :meth:`authorize`; a newer approval on the same key
        supersedes the older one through the conflict ladder."""
        return await trust_firewall.approve(
            self, subject, field, value, namespace, valid_until=valid_until, actor=actor
        )

    async def _approved(self, ns: str, subject: str, field: str, value: str) -> bool:
        """G29: a live, exactly matching approval exists for (subject, field, value)."""
        return await trust_firewall._approved(self, ns, subject, field, value)

    @_graph_read_pinned
    async def authorize(
        self,
        evidence_ids: Sequence[str],
        namespace: str = "default",
        threshold: float = 0.5,
        *,
        approval: tuple[str, str, str] | None = None,
    ) -> AuthorizeDecision:
        """B6: may an action justified by ``evidence_ids`` proceed for ``namespace``?

        Allowed iff every evidence record is readable by ``namespace`` and its
        CURRENT effective view trust (its trust re-checked against live parents,
        B4', then attenuated across the grant edge) is at least ``threshold``.
        Unknown, unreadable or quarantined evidence denies (fail closed). The
        weakest link is returned so the caller can explain or escalate.

        G29 (plan v3.2, MEM-INV): ``approval=(subject, field, value)`` also requires an
        explicit approval (:meth:`approve`) for exactly that change: a live record
        tagged ``approval`` on key (subject, field) whose value matches exactly, written
        by an operator or the user, and valid now. Deny by default; a remembered
        instruction or a similar value is never an approval.
        """
        return await trust_firewall.authorize(
            self, evidence_ids, namespace, threshold, approval=approval
        )

    @_graph_read_pinned
    async def effective_trust(self, record_id: str) -> float:
        """B4': a record's trust re-checked against its CURRENT parents.

        ``min(stored trust, min over parents of their effective view trust)``,
        recursively; a parent that is now missing, quarantined, archived or
        deleted contributes 0 (fail closed). Parents recorded before integrity
        was enabled are ignored if unknown to storage only when integrity is off.
        Memoised per call; cycles are impossible (parents predate children).

        N6: under ``integrity.live_reevaluation`` the grant edge is re-checked
        too. A parent the record's writer could only read through a grant that
        is now revoked (or no longer covers the parent's memory type) counts as
        0, and so does a message whose sender grant is gone. Because the walk
        takes the min over every ancestor, revocation drains the whole derived
        chain. With re-evaluation off, grants are not consulted.
        """
        return await ops_trust.effective_trust(self, record_id)

    async def _taint_archived_ids(self) -> set[str]:
        """Records whose latest status change was a taint rollback or repair (from the log).

        Scanned incrementally: the last sequence number seen is kept per storage
        instance, so repeated reads only read new events.
        """
        return await trust_quarantine._taint_archived_ids(self)

    def _integrity(self) -> IntegrityPolicy:
        return trust_firewall._integrity(self)

    async def _parent_trust_cap(self, ns: str, parents: Sequence[str]) -> list[float] | None:
        """View trusts of ``parents`` for a writer in ``ns`` (MTI-D input).

        ``None`` when integrity is off or there are no parents — the write is
        then exactly the pre-MTI write. A parent the writer cannot read (missing,
        not live, or outside every grant) counts as 0.0: a caller must not be
        able to raise trust by naming records it never saw.
        """
        return await trust_firewall._parent_trust_cap(self, ns, parents)

    @_graph_read_pinned
    async def vet(self, draft: str, namespace: str = "default") -> list[VetFlag]:
        """G26 (plan v3.2, TWIST): check a draft reply against the namespace's current
        keyed facts. Each draft sentence that names a fact's entity and attribute but
        not its current value, or negates the current value, is flagged with that
        fact and up to three superseded values (its history). Read-only, no model."""
        return await trust_firewall.vet(self, draft, namespace)

    def _consent_ok(self, record: MemoryRecord) -> bool:
        """#50: whether the current read's purpose may see ``record``."""
        return trust_consent._consent_ok(self, record)

    @_graph_mutation_pinned
    async def consent_grant(
        self, owner: str, purpose: str = "*", *, grantee: str | None = None
    ) -> int:
        """T5-03 (``consent.enabled``): ``owner`` opts in to ``purpose``; returns the generation."""
        return (await trust_consent.grant(self, owner, purpose, grantee=grantee)).generation

    @_graph_mutation_pinned
    async def consent_revoke(
        self, owner: str, purpose: str = "*", *, grantee: str | None = None
    ) -> int:
        """T5-03: ``owner`` withdraws ``purpose``: its records stop being served (not deleted)."""
        return (await trust_consent.revoke(self, owner, purpose, grantee=grantee)).generation

    @_graph_mutation_pinned
    async def consent_do_not_derive(self, owner: str, subject: str, on: bool = True) -> int:
        """T5-03: switch derivation off (or on) for one subject of ``owner``'s memory (G-11)."""
        return (await trust_consent.set_do_not_derive(self, owner, subject, on)).generation

    def _consent_context(self, context: AssembledContext) -> AssembledContext:
        """#50: drop records an assembled context may not carry for this purpose.

        The gates already keep them out of every search leg; this catches the
        records assembly adds from elsewhere (persona, full-mode listing)."""
        return ops_trust._consent_context(self, context)

    @_graph_read_pinned
    async def bulk_read_alerts(
        self,
        namespace: str = "default",
        *,
        window: timedelta = timedelta(hours=1),
        max_records: int = constants.BULK_READ_MAX_RECORDS,
    ) -> list[dict[str, object]]:
        """G31 (plan v3.2): principals whose reads in the last ``window`` touched more
        than ``max_records`` distinct records of ``namespace`` (an extraction pattern:
        membership inference or scraping by repeated queries). Built from the
        ``READ_AUDIT`` events, so it needs ``audit.reads``; read-only."""
        return await trust_audit.bulk_read_alerts(
            self, namespace, window=window, max_records=max_records
        )

    async def _audit_read(self, verb: str, namespace: str, record_ids: Sequence[str]) -> None:
        """#49: a READ_AUDIT event for one read verb (``audit.reads`` only)."""
        return await trust_audit._audit_read(self, verb, namespace, record_ids)

    async def _audit_action(
        self,
        action: str,
        ns: str,
        record_ids: Sequence[str],
        *,
        actor: str,
        reason: str | None,
        **extra: object,
    ) -> None:
        """#49: an AUDIT event for a governance action (``audit.actions`` only)."""
        return await trust_audit._audit_action(
            self, action, ns, record_ids, actor=actor, reason=reason, **extra
        )

    @_graph_read_pinned
    async def audit_chain_ok(self) -> bool:
        """#49: True when the audit hash chain verifies (see :meth:`verify_audit_chain`);
        using the current LIB-41 chain."""
        return await trust_audit.audit_chain_ok(self)

    @_graph_read_pinned
    async def verify_audit_chain(self) -> ChainReport:
        """T5-05: re-read the hash-chained audit records and verify the
        sequence, the links, each hash and the time order. A rolling log anchors at its oldest
        surviving record; an ephemeral log persists none."""
        return await trust_audit_chain.verify(self)

    async def _withheld_texts(self) -> list[str]:
        """#50: texts of records above ``consent.remote_llm_max_tier`` (every namespace)."""
        return await ops_trust._withheld_texts(self)

    def _remote_view(self, role: str, records: Sequence[MemoryRecord]) -> list[MemoryRecord]:
        """#50: ``records`` as a prompt for ``role`` may carry them. When ``role`` is
        bound to a remote provider under ``consent.remote_llm_max_tier``, a record
        above the tier (a lead block or derived record carries its parts' highest
        tier) shows :data:`WITHHELD_MARKER` instead of its text, before the prompt
        is rendered; the provider-boundary text match stays as the backstop."""
        return trust_privacy._remote_view(self, role, records)

    @_graph_read_pinned
    async def audit_taint(
        self, record_id: str, namespace: str = "default", cross_namespace: bool = False
    ) -> TaintReport:
        """E1 blast-radius audit: origin + every derivation, from the log.

        SEC-C3/ADR-018: scoped to ``namespace``. The seed record must belong to
        the caller's namespace; a foreign or unknown seed raises the ADR-014
        anti-oracle error. The taint WALK itself is not weakened — derivation
        edges are namespace-local post-P5/P6, so scoping the seed is sufficient.

        ``cross_namespace=True`` is the MTI forensic walk (G4): it also follows
        declared ``derived_from`` lineage across grants and lists reader
        namespaces that EXPOSE events show received tainted content. It reveals
        descendants outside ``namespace``, so it is an operator-level call.
        """
        return await trust_quarantine.audit_taint(self, record_id, namespace, cross_namespace)

    @_graph_mutation_pinned
    async def quarantine(
        self,
        record_id: str,
        namespace: str = "default",
        reason: str = "operator_quarantine",
        actor: str = "operator",
    ) -> MemoryRecord:
        """Quarantine an existing record (operator action).

        The same lifecycle event the firewall's own path uses (a DECAY_TRANSITION
        setting ``quarantined``), through the door, so it replays and is auditable.
        Model-facing reads stop serving the record at once; under
        ``integrity.live_reevaluation`` its descendants' effective trust drops to 0.
        Namespace-scoped like ``forget``: a foreign or missing id raises the same
        ``ConflictError`` (no existence oracle). Idempotent on a held record.
        """
        return await trust_quarantine.quarantine(self, record_id, namespace, reason, actor)

    async def rollback_taint(
        self,
        record_id: str,
        namespace: str = "default",
        actor: str = "operator",
        *,
        strict: bool = False,
    ) -> dict[str, list[str]]:
        """MG-9 repair: archive a poison seed and every content-tainted descendant.

        Uses the cross-namespace walk. Descendants that inherited taint only by
        *absorbing* it in a dedup merge (``merged@`` — the survivor kept its own
        content) are returned for review, not archived: their content is not the
        poison's (Paper A, Def. taint, T_c vs T_a). Archival is a DECAY_TRANSITION
        through the door, so it replays and is itself auditable.

        R2-9: a clean fact the poison displaced (``superseded_by_taint``) is
        restored as the current fact when nothing else holds its key now, and a
        contest the poison opened no longer marks the survivors ``disputed``.
        Restored ids are returned under ``"restored"``.

        #64: the walk needs the seed's origin WRITE in the log. When the log no longer
        holds it (``event_log.mode: ephemeral``, or a ``rolling`` window that pruned
        it), descendants cannot be traced: ``strict=True`` raises
        :class:`RollbackUnavailableError`; otherwise the call logs
        ``memory.rollback_beyond_window``, archives the seed alone (its ``valid_to``
        closed) and returns its id under ``"untraced"``.
        """
        return await trust_quarantine.rollback_taint(
            self, record_id, namespace, actor, strict=strict
        )

    async def _lineage_window(self, report: TaintReport, verb: str, strict: bool) -> bool:
        """#64: True when the log no longer holds the seed's origin WRITE, so the
        taint walk saw none of its descendants. Raises with ``strict``; else warns."""
        return await trust_quarantine._lineage_window(self, report, verb, strict)

    async def _undo_displacement(
        self, seed: str, report: TaintReport, removed: Sequence[str], actor: str
    ) -> list[str]:
        """R2-9: after a rollback/repair, give the fact keys back to clean records.

        1. A ``superseded_by_taint`` record (archived by the poison's UPDATE or
           INVALIDATE) is reactivated as the current fact, unless another
           record holds its key now (a later clean statement wins).
        2. On every key a removed record sat on, the ``disputed`` tag is cleared
           when no live contender is left (the contest was the poison's).
        """
        return await trust_quarantine._undo_displacement(self, seed, report, removed, actor)

    @_graph_read_pinned
    async def verify_integrity(
        self, key: bytes | None = None, expected_head: str | None = None
    ) -> IntegrityReport:
        """B2': offline integrity pass over the whole event log.

        Recomputes a SHA-256 (or, with ``key``, HMAC-SHA256) chain over every
        event, re-checks every stored fingerprint, and recomputes the monotone
        trust invariant for every WRITE that declares parents, from the log alone.
        Store ``chain_head`` outside the engine; pass it back as ``expected_head``
        to detect any later rewrite of history. Without ``key`` the head is only
        meaningful against such an external anchor.
        """
        return await trust_quarantine.verify_integrity(self, key, expected_head)

    async def repair_taint(
        self,
        record_id: str,
        namespace: str = "default",
        actor: str = "operator",
        *,
        strict: bool = False,
    ) -> dict[str, list[str]]:
        """B3: counterfactual repair (rollback that keeps benign knowledge).

        Like :meth:`rollback_taint`, content-tainted records are archived, but a
        consolidation SUMMARY that absorbed the seed is not simply thrown away:
        it is rebuilt from its untainted members with the same deterministic
        extractive summariser, so the result is exactly what consolidation would
        have produced had the seed never been written (tested). Summaries with
        no untainted member left are archived. Merge survivors go to review.

        #64: like :meth:`rollback_taint`, a seed whose origin WRITE the log no longer
        holds raises :class:`RollbackUnavailableError` with ``strict=True``, else is
        archived alone and returned under ``"untraced"``.
        """
        return await ops_trust.repair_taint(self, record_id, namespace, actor, strict=strict)

    async def _assess_write(self, record: MemoryRecord) -> FirewallVerdict:
        """Gather the firewall's namespace context: nearest-neighbour
        similarities (embedding outlier) + recent contents (MINJA prefixes).

        Quarantined rows are EXCLUDED from both signals: a cluster of similar
        poison writes must not dampen each other's outlier score or supply the
        MINJA bridge prefixes (they are held content, not namespace truth).

        The neighbour signal is the ``ANOMALY_MIN_NEIGHBOURS`` nearest NON-held
        rows: when the plain top-k holds a held row, the query is widened by the
        namespace's held count and the held rows dropped (#63). Filtering after a
        plain top-k let held rows shrink the count, and which equal-score row fell
        inside the cut depended on the vector store's tie order; this way neither
        the count nor the scores do.
        """
        return await ops_trust._assess_write(self, record)

    async def _gated_assess(self, record: MemoryRecord) -> MemoryRecord:
        """The full firewall gate as an injectable seam (E1): resource ingest
        and reflections get the SAME anomaly context as Engine.write — a
        context-free assess would silently disable the embedding-outlier and
        MINJA defenses on exactly the RAG-poisoning surface."""
        return await trust_firewall._gated_assess(self, record)

    async def _corroborate(self, namespace: str, incoming: MemoryRecord) -> None:
        """E1 promotion path: a trusted write that independently asserts what a
        quarantined record claims counts as corroboration; enough of them
        activate the record (through the door, as a delta).

        Independence is the security property (E1): the corroborator must be a
        *different, trusted* source than the quarantined write — a poison's own
        author (or any low-trust/external channel) can never vote itself out of
        quarantine. Because external channels are capped below the promotion
        floor, an attacker confined to retrieved/web/tool input cannot
        corroborate at all.
        """
        return await trust_firewall._corroborate(self, namespace, incoming)

    async def _release_change(self, namespace: str, held: MemoryRecord) -> dict[str, object]:
        """The lifecycle delta that lifts ``held`` out of quarantine (corroboration
        promotion or an operator approval)."""
        return await trust_firewall._release_change(self, namespace, held)

    @_graph_read_pinned
    async def list_quarantined(self, namespace: str = "default") -> list[MemoryRecord]:
        """#3: the records of ``namespace`` the firewall (or an operator) is holding,
        oldest first: the review queue for :meth:`approve_quarantined` and
        :meth:`reject_quarantined`."""
        return await trust_quarantine.list_quarantined(self, namespace)

    async def _held_record(self, ns: str, record_id: str) -> MemoryRecord:
        """A record of ``ns`` currently held in quarantine, or the anti-oracle error."""
        return await trust_quarantine._held_record(self, ns, record_id)

    @_graph_mutation_pinned
    async def approve_quarantined(
        self,
        record_id: str,
        namespace: str = "default",
        actor: str = "operator",
        reason: str = "operator_approved",
        principal: str | None = None,
    ) -> MemoryRecord:
        """#3: release a held record after review, as ``actor`` (logged on the event).

        The record leaves quarantine the way corroboration would release it: a
        semantic fact whose key already has another active fact becomes that
        fact's predecessor; a procedural skill resumes its ladder stage. A
        missing, foreign or not-held id raises ``ConflictError``.

        ``principal`` is the reviewer's authenticated identity when the caller
        knows it. A reviewer whose principal (or actor) is the held record's
        ``source.principal`` is refused with ``ConflictError``: an author cannot
        release its own held write."""
        released = await trust_quarantine.approve_quarantined(
            self, record_id, namespace, actor, reason, principal
        )
        await ingest_write.finish_held_edit(self, released.namespace, released, actor)
        return released

    @_graph_mutation_pinned
    async def reject_quarantined(
        self,
        record_id: str,
        namespace: str = "default",
        actor: str = "operator",
        reason: str = "operator_rejected",
    ) -> MemoryRecord:
        """#3: reject a held record after review, as ``actor`` (logged on the event).

        The record is archived, stays flagged ``quarantined`` and is tagged
        ``quarantine_rejected``, so no later corroboration can release it and the
        audit trail keeps it; ``forget(hard=True)`` erases it. A missing, foreign
        or not-held id raises ``ConflictError``."""
        return await trust_quarantine.reject_quarantined(self, record_id, namespace, actor, reason)

    async def feedback(
        self,
        record_id: str,
        signal: str,
        *,
        note: str | None = None,
        actor: str = "user",
        namespace: str = "default",
        channel: str | None = None,
        new_value: str | int | float | bool | None = None,
        new_text: str | None = None,
        rating: int | None = None,
        quote: str | None = None,
        turn: int | None = None,
        source_id: str | None = None,
    ) -> MemoryRecord:
        """Record deliberate correction, rejection, confirmation or rating feedback."""
        return await ops_trust.feedback(
            self,
            record_id,
            signal,
            note=note,
            actor=actor,
            namespace=namespace,
            channel=channel,
            new_value=new_value,
            new_text=new_text,
            rating=rating,
            quote=quote,
            turn=turn,
            source_id=source_id,
        )

    @_graph_read_pinned
    async def correction_latency(self, namespace: str = "default") -> LatencyStats:
        """O4-11 (``write.feedback``): turns from a wrong memory first being surfaced to its
        explicit correction, from the log (one turn = one search of the namespace)."""
        return await ops_trust.correction_latency(self, namespace)

    async def review_evidence(
        self,
        record_id: str,
        supporting_ids: Sequence[str],
        contradicting_ids: Sequence[str] = (),
        namespace: str = "default",
    ) -> str:
        """N26: decide a held (``pending_evidence``) record against its evidence.

        ``promote`` (at least one live supporter whose document-type tier reaches
        ``memories.semantic.policies.trust.authority_min_tier``, and no
        contradiction) releases it from quarantine; ``disputed`` (authoritative
        support and a contradiction) and ``pending_evidence`` leave it held.
        Supporters outside the namespace, held or not live count for nothing."""
        return await trust_firewall.review_evidence(
            self, record_id, supporting_ids, contradicting_ids, namespace
        )

    async def _lineage_roots(self, record: MemoryRecord) -> frozenset[str]:
        """W13: the records at the top of ``record``'s ``source.parents`` lineage (a
        record with no parents is its own root). Parents no longer stored count as
        roots under their id. Bounded walk (cycles and depth guarded)."""
        return await trust_quarantine._lineage_roots(self, record)

    async def _independent_principal(self, held: MemoryRecord, incoming: MemoryRecord) -> bool:
        """Principal-bound independence (integrity.principal_bound_corroboration).

        The corroborator must name a principal, differ from the held record's
        principal, and differ from every principal that already corroborated
        ``held`` — so k promotions need k distinct principals, not k sessions
        (Paper A, Prop. 4b). Earlier corroborators are read from the log.
        """
        return await trust_quarantine._independent_principal(self, held, incoming)

    async def _inherit_governance(self, event: MemoryEvent) -> MemoryEvent:
        """#50: a derived record's purposes and PII tier follow its parents.

        A WRITE whose record names ``source.parents`` (summaries, mined facts, list
        cards, entity and community summaries, surprise facts, cues, reflections,
        graph facts) gets the intersection of its parents' purposes and its own
        (:func:`inherited_consent`) and the highest of their PII tiers. Only
        parents in the record's own namespace count (a foreign id is no oracle).
        The event is returned unchanged when nothing changes, so logs without
        tagged or PII-tiered parents stay byte-identical."""
        return await trust_firewall._inherit_governance(
            self, event, audience=scope_guard.audience_inherited(self)
        )

    async def _offline_live(self, records: list[MemoryRecord]) -> list[MemoryRecord]:
        """FU-SAFE (T5-05): the records an offline stage may read (consent, erasure, quarantine)."""
        return await trust_consent.offline_live(self, records)
