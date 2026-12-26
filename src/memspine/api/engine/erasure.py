"""Forget, retention and erasure proofs."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from memspine.api.engine.state import EngineState
from memspine.api.engine.support import (
    _graph_mutation_pinned,
    _graph_read_pinned,
    _hard_forget_pinned,
)
from memspine.core.policies.retention import RetentionPolicy
from memspine.exceptions import ConfigError
from memspine.ingest import forget_requests as ingest_forget
from memspine.memories.shared import shared_identity
from memspine.schemas.durable.erasure import ErasureManifest, RetentionBoundary
from memspine.services.storage.records_port import RecordsStore
from memspine.store.records import MemoryRecord
from memspine.store.semantic_cap import SemanticCapAcceptance, SemanticCapAttempt
from memspine.trust.pipeline import erasure as trust_erasure
from memspine.trust.pipeline import erasure_state as trust_erasure_state
from memspine.trust.pipeline import horizon as trust_horizon
from memspine.trust.pipeline import retention as trust_retention


class ErasurePart(EngineState):
    """Forget, retention and erasure proofs."""

    @_hard_forget_pinned
    async def forget(
        self,
        record_id: str,
        namespace: str = "default",
        hard: bool = False,
        cascade: bool | None = None,
        *,
        actor: str = "user",
        reason: str | None = None,
        semantic_cap_attempt: SemanticCapAttempt | None = None,
    ) -> SemanticCapAcceptance | None:
        """Forget one memory (M7).

        Soft (default): FORGET event → status=DELETED in the read model,
        vector row removed; the log keeps the history.

        Hard (``hard=True``, the P4 cascade): the row leaves the read model
        entirely AND every log payload carrying its identifying data is
        redacted — GDPR-erasure semantics in an append-only design. Legal holds
        block it. The erased text's embedding and extraction cache entries are
        purged and a SQLite WAL is checkpointed (#43).

        ``cascade`` (default: the value of ``hard``) also forgets, the same way,
        every record of the namespace derived from this one through
        ``source.parents`` (mined facts, cues, reflections), transitively. A
        derived record repeats the erased content, so erasure is not complete
        without it (#43).

        ``actor`` and ``reason`` (#49) are recorded in a ``memory.audit`` event
        under ``audit.actions``.
        """
        if hard and self._graph_gate is not None:
            # Keep the privacy plan and its source writes on one generation.
            async with self._graph_gate.hold("mutation"):
                result = await trust_erasure.forget(
                    self,
                    record_id,
                    namespace,
                    hard,
                    cascade,
                    actor=actor,
                    reason=reason,
                    semantic_cap_attempt=semantic_cap_attempt,
                )
        else:
            result = await trust_erasure.forget(
                self,
                record_id,
                namespace,
                hard,
                cascade,
                actor=actor,
                reason=reason,
                semantic_cap_attempt=semantic_cap_attempt,
            )
        if not isinstance(result, SemanticCapAcceptance) or result.status != "stale":
            await shared_identity.cleanup_invalid_assertions(self)
        return result

    @_graph_mutation_pinned
    async def erase_subject(
        self,
        subject: str,
        namespace: str = "default",
        *,
        actor: str = "user",
        reason: str | None = None,
        names: Sequence[str] = (),
    ) -> list[str]:
        """ADR-106: erase one person from ``namespace``. It cannot be taken back.

        What they said, what only they could see and every fact about them is deleted. What
        others said stays, with the name replaced by ``[removed person]``, in the log too.
        ``subject`` is a sender id or a whole name; one that could mean somebody else raises
        ``ConflictError`` and changes nothing. ``names`` adds names others use for the person
        (a nickname). ``actor`` and ``reason`` go into a ``memory.audit`` event under
        ``audit.actions`` (record ids only, never the name). Returns the deleted record ids."""
        if self._graph_gate is not None:
            async with self._graph_gate.hold("mutation"):
                ids = await trust_erasure.erase_subject(
                    self, subject, namespace, actor=actor, reason=reason, names=names
                )
        else:
            ids = await trust_erasure.erase_subject(
                self, subject, namespace, actor=actor, reason=reason, names=names
            )
        await shared_identity.cleanup_invalid_assertions(self)
        return ids

    @_graph_mutation_pinned
    async def erase_namespace(
        self, namespace: str, *, actor: str = "user", reason: str | None = None
    ) -> list[str]:
        """#43 per-namespace erasure: hard-forget every record of ``namespace``
        (any type and status) in one log pass. A legal hold on the namespace
        refuses the whole call before anything is touched. ``actor`` and
        ``reason`` go into a ``memory.audit`` event under ``audit.actions``.
        Returns the ids."""
        if self._graph_gate is not None:
            async with self._graph_gate.hold("mutation"):
                ids = await trust_erasure.erase_namespace(
                    self, namespace, actor=actor, reason=reason
                )
        else:
            ids = await trust_erasure.erase_namespace(self, namespace, actor=actor, reason=reason)
        await shared_identity.cleanup_invalid_assertions(self)
        return ids

    async def _descendants(self, storage: RecordsStore, ns: str, seeds: Sequence[str]) -> list[str]:
        """Every record of ``ns`` derived from ``seeds``, transitively, in discovery
        order (seeds excluded), that is still in the read model.

        Derivation is read from ``source.parents`` and, for summaries written
        before they carried parents, from the ``member_record_ids`` their WRITE
        (``consolidation``/``reflection``) and CONSOLIDATE events name. A summary
        of a forgotten member is forgotten with it (cascade), never re-derived."""
        return await trust_erasure._descendants(self, storage, ns, seeds)

    @staticmethod
    async def _log_derivations(storage: RecordsStore, ns: str) -> dict[str, list[str]]:
        """parent id -> ids of the records of ``ns`` whose log events name it: in
        a WRITE snapshot's ``source.parents`` or a ``member_record_ids`` list
        (one pass over the log)."""
        return await trust_erasure._log_derivations(storage, ns)

    async def _forget_many(
        self,
        storage: RecordsStore,
        ns: str,
        record_ids: Sequence[str],
        hard: bool,
        *,
        subject_names: Sequence[str] = (),
    ) -> None:
        """Forget ``record_ids`` (lock held). Hard: every legal hold is checked
        before the first FORGET, the log is redacted for all ids in one pass, then
        caches are purged and the WAL checkpointed. The same pass renames, in the
        community-partition markers, the entity node ids of ``subject_names`` and
        of the erased records' entities that no longer have a graph edge."""
        await trust_erasure._forget_many(
            self, storage, ns, record_ids, hard, subject_names=subject_names
        )

    async def _prepare_graph_erasure(self) -> None:
        """Close retained graph copies after legal-hold checks, before erasure writes."""
        from memspine.providers.graph_rebuild import cleanup_retained_neo4j

        await cleanup_retained_neo4j(self, required=True)

    async def _erased_entity_nodes(
        self, ns: str, names: Sequence[str], *, forced: Sequence[str] = ()
    ) -> dict[str, str]:
        """Entity node id -> opaque id for the erased ``names`` (KB-12 partition
        markers store node ids, which spell the name). A name in ``forced`` (the
        erased subject) is always renamed; another only once its node has no edge
        left (no live record mentions it). Empty without a graph store."""
        return await trust_erasure._erased_entity_nodes(self, ns, names, forced=forced)

    async def _forget_target(
        self, storage: RecordsStore, ns: str, record_id: str, hard: bool
    ) -> MemoryRecord | None:
        """The record to forget after the scope and legal-hold checks; None when
        a hard forget finds no row (an idempotent retry of the log redaction)."""
        return await trust_erasure._forget_target(self, storage, ns, record_id, hard)

    def _erasable_texts(self, record: MemoryRecord) -> list[str]:
        """The texts of ``record`` a cache may be keyed on: its (inflated) content
        and every archived version."""
        return trust_erasure._erasable_texts(self, record)

    async def _retract_compiled_edges(self, namespace: str, record_ids: Sequence[str]) -> None:
        """F-02c (``graph.edge_compiler``): compiled graph edges of erased records go."""
        from memspine.derive.pipeline.stages.knowledge.edge_compiler import retract_after_forget

        await retract_after_forget(self, namespace, record_ids)

    async def _scrub_profile_cards(
        self,
        namespace: str,
        record_ids: Sequence[str],
        hard: bool,
        *,
        storage: RecordsStore | None = None,
    ) -> None:
        """FU-CLOSE (``offline.profile_card``): a forgotten turn leaves the current profile
        card now (a new card marker), and on a hard forget its entry text is redacted from the
        older card markers in the log. Lock held by the forget flow."""
        if not self._config().offline.profile_card:
            return
        from memspine.derive.pipeline.stages.wisdom.profile_erasure import scrub_profile_cards

        await scrub_profile_cards(self, namespace, record_ids, hard, storage=storage)

    async def _purge_caches(self, texts: Sequence[str]) -> None:
        """#43: drop the embedding and extraction cache entries of erased texts, and
        the read-side caches keyed by text (N60 sentence vectors, N30 date spans, the
        lexical leg's stem memo, ADR-095) and the cached read results."""
        from memspine.read.legs.lexical import forget_stems

        if texts:
            forget_stems()
        self.__dict__.pop("_read_result_cache", None)
        return await trust_erasure._purge_caches(self, texts)

    async def _forget_locked(
        self, storage: RecordsStore, ns: str, record_id: str, hard: bool, *, redact: bool = True
    ) -> None:
        """Forget one record (lock held): FORGET event, log redaction when
        ``redact`` and hard, and the memory types' delete hooks."""
        return await trust_erasure._forget_locked(self, storage, ns, record_id, hard, redact=redact)

    @_graph_read_pinned
    async def forget_requests(
        self, namespace: str = "default", top_k: int = 5, *, viewer: str | None = None
    ) -> list[dict[str, object]]:
        """ADR-106 (``memories.episodic.policies.forget_detector``): the "forget that ..."
        requests of users that wait for an answer.

        Each has ``request_id``, ``target`` (what it names), ``state``, ``hidden`` (id, type and
        text of the memories no read returns any more) and ``suggested`` (ids of up to ``top_k``
        weaker matches that are still visible). ``candidates`` is both lists of ids. Answer with
        :meth:`confirm_forget` or :meth:`cancel_forget`. With ``viewer``, only the requests that
        person made. Read-only."""
        return await ingest_forget.forget_requests(self, namespace, top_k, viewer=viewer)

    async def confirm_forget(
        self,
        request_id: str,
        namespace: str = "default",
        *,
        actor: str = "user",
        viewer: str | None = None,
    ) -> list[str]:
        """ADR-106: delete for good what a forget request hid, and the request itself
        (:meth:`forget` with ``hard=True``). This cannot be undone. Returns the deleted ids."""
        return await ingest_forget.confirm_forget(
            self, request_id, namespace, actor=actor, viewer=viewer
        )

    @_graph_mutation_pinned
    async def cancel_forget(
        self,
        request_id: str,
        namespace: str = "default",
        *,
        actor: str = "user",
        viewer: str | None = None,
    ) -> list[str]:
        """ADR-106: bring back what a forget request hid. Returns the restored ids."""
        return await ingest_forget.cancel_forget(
            self, request_id, namespace, actor=actor, viewer=viewer
        )

    @_graph_read_pinned
    async def verify_forget(
        self, record_id: str, namespace: str = "default", *, probe: str | None = None
    ) -> dict[str, object]:
        """M7 ``forget --verify``: prove erasure across every store we own.

        Uses the SAME payload walker as the redactor (``retained_fields`` ↔
        ``redact_record``) so the proof cannot share a blind spot with the
        erasure. Every identifying field counts (#2): content, fingerprint, fact
        key, tags, history and dedup sketches; ``log_retained_fields`` names
        those still found. A record derived from this one (``source.parents``)
        that is still in the read model (found transitively, see
        :meth:`_descendants`) also keeps ``clean`` false. An unverifiable vector
        backend, a vector table whose older versions were not purged, and an
        ephemeral (unpersisted) log are reported as *unproven*, never silently as
        clean. ``residual_risks`` names what the proof cannot cover (deleted
        terms in an unmerged Tantivy segment).

        SEC-C2/ADR-018: scoped to ``namespace``. A record that still exists in
        another namespace raises the anti-oracle error — a caller must not probe
        erasure state of a namespace it does not own. (Post-hard-delete the row
        is absent, which is the normal verify path and proceeds.)
        """
        if self._graph_route is not None and self._graph_routes is not None:
            from memspine.providers.graph_rebuild import pending_graph_rebuilds

            pending = await pending_graph_rebuilds(
                self._graph_routes, self._graph_route.deployment_id, limit=1
            )
            if pending:
                raise ConfigError("graph erasure proof is pending generation cleanup")
        return await trust_erasure.verify_forget(self, record_id, namespace, probe=probe)

    def erasure_status(self) -> dict[str, object]:
        """T5-04 (``privacy.erasure``): generation, erased / hidden / queued counts and the
        purge jobs (state, done, total) by manifest id."""
        return trust_erasure_state.status(self)

    def erasure_queue(self, *, include_dropped: bool = False) -> list[dict[str, object]]:
        """T5-04: the re-derivation queue (record id, action, remaining live sources) the
        offline runner consumes; ids only. Entries ``privacy.erasure_redact_hidden`` marked
        ``dropped_no_rederive`` (hard-forgotten, nothing to re-derive) show only with
        ``include_dropped``."""
        return trust_erasure_state.queue(self, include_dropped=include_dropped)

    async def erasure_release(self, record_ids: Sequence[str], namespace: str = "default") -> int:
        """T5-04: hidden ids the offline runner re-derived (or dropped) become visible again;
        erased ids never do. Returns how many were released."""
        return await trust_erasure_state.release(self, record_ids, namespace)

    @_graph_mutation_pinned
    async def erasure_resume_purges(self) -> list[str]:
        """T5-04: re-run every purge job that is not done; returns the manifest ids now done."""
        return await trust_erasure_state.resume_purges(self)

    @_graph_read_pinned
    async def erasure_manifests(self) -> list[ErasureManifest]:
        """ADR-095: every erasure manifest in the log (ids and generations, never content).
        Keep them outside the backups: :meth:`reapply_erasure_manifests` needs them on restore."""
        return await trust_erasure_state.manifests(self)

    async def reapply_erasure_manifests(self, manifests: Sequence[ErasureManifest]) -> list[str]:
        """ADR-095: after restoring a backup, re-erase every id the given manifests name that the
        backup brought back (hard forget: hidden, redacted, purged). Returns the re-erased ids."""
        return await trust_erasure_state.reapply_manifests(self, manifests)

    def retention_boundary(self, namespace: str = "default") -> RetentionBoundary | None:
        """T5-05: the last retention boundary and rebuild mode planned for
        ``namespace`` (None before the first pass)."""
        return trust_retention.boundary(self, namespace)

    async def expire_retention(self, now: datetime | None = None) -> dict[str, object]:
        """#48: hard-forget every record past its retention class's TTL.

        Soft-forgotten records count too: a soft forget keeps the content in the
        read model and the log, so past the TTL it is hard-erased like any other.
        The age is measured from ``recorded_at``. A record whose type's ``retention``
        policy refuses deletion (legal hold, regulated PII: ``may_delete``) is kept,
        and so is one any of whose descendants would be; the rest go through
        :meth:`forget` (``hard=True``, cascading), each with an audit reason naming
        the class. No classes configured: nothing runs."""
        return await trust_horizon.expire_retention(self, now)

    def _retention(self, record: MemoryRecord) -> RetentionPolicy:
        """The ``retention`` policy bound for ``record``'s memory type."""
        return trust_horizon._retention(self, record)

    async def _derived_parents_gone(
        self, namespace: str, parents: Sequence[str], site: str
    ) -> bool:
        """I72: True (and audited) when any parent of a derived deposit is no longer live.

        Called with the namespace lock held, immediately before a sleep-stage deposit:
        the stage read its parents, awaited an LLM call outside the lock, and a hard
        forget (and its cascade) may have run in between. A parent that is missing,
        erased, archived or quarantined means the derived text may restate erased
        content, so the deposit is skipped, never written. The skip is logged and,
        under ``audit.actions``, recorded as a ``derived_deposit_skipped`` audit event
        naming the site and the vanished parent ids (ids only, never content)."""
        return await trust_erasure._derived_parents_gone(self, namespace, parents, site)
