"""Working, procedural, prospective and shared memory verbs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

from memspine.api import ops_advisory, ops_memory
from memspine.api.engine.state import EngineState
from memspine.api.engine.support import _graph_mutation_pinned, _graph_read_pinned
from memspine.config import constants
from memspine.memories.procedural import operations as memory_procedural
from memspine.memories.procedural.how_to import Suggestion
from memspine.memories.procedural.skills import ProceduralMemory
from memspine.memories.procedural.task_state import TaskState
from memspine.memories.procedural.trajectory import TrajectoryStep
from memspine.memories.prospective import operations as memory_prospective
from memspine.memories.prospective.reminders import Reminder
from memspine.memories.prospective.watches import ProspectiveMemory
from memspine.memories.shared import operations as memory_shared
from memspine.memories.shared.grants import Grant, SharedMemory
from memspine.memories.working import operations as memory_working
from memspine.read.pipeline import scope_guard
from memspine.services.storage.records_port import RecordsStore
from memspine.store.records import MemoryRecord, SourceInfo

if TYPE_CHECKING:
    from memspine.store.goal_contracts import ClaimEndpointRef


class MemoryTypesPart(EngineState):
    """Working, procedural, prospective and shared memory verbs."""

    async def _grants_cached(
        self, reader: str, cache: dict[str, Mapping[str, frozenset[str] | None]]
    ) -> Mapping[str, frozenset[str] | None]:
        """``reader``'s live grants, read once per caller-held ``cache``."""
        return await memory_shared._grants_cached(self, reader, cache)

    @_graph_mutation_pinned
    async def set_persona(self, namespace: str, text: str) -> MemoryRecord:
        """Pin the persona block (M13.1): first token of the E2 stable prefix.

        Updating supersedes in place: the persona keeps ONE stable record_id
        per namespace (version bumped, prior text archived to history) so the
        stable prefix stays stable instead of accumulating contradictory
        personas that paging can never evict.
        """
        return await memory_working.set_persona(self, namespace, text)

    # ── procedural + reflective verbs (P5: M13.4 / M13.7 / E6) ───────────────

    async def add_skill(
        self,
        content: str,
        name: str,
        namespace: str = "default",
        actor: str = "user",
        source: SourceInfo | None = None,
    ) -> MemoryRecord:
        """Store a skill at ``draft`` (M13.4). It must climb the ladder —
        staged → verified → dry-run-gated active — before it is ever offered."""
        return await memory_procedural.add_skill(self, content, name, namespace, actor, source)

    async def record_plan(
        self,
        task: str,
        content: str,
        namespace: str = "default",
        actor: str = "assistant",
        source: SourceInfo | None = None,
    ) -> MemoryRecord:
        """E6: capture a validated multi-step plan after a task SUCCEEDED.

        Plans enter at ``staged`` (success was the first validation) and are
        held out of every retrieval surface — like E1 quarantine — until they
        are promoted through ``verified`` and the dry-run gate into ``active``.
        """
        return await memory_procedural.record_plan(self, task, content, namespace, actor, source)

    async def _write_procedural(self, record: MemoryRecord, actor: str) -> MemoryRecord:
        return await memory_procedural._write_procedural(self, record, actor)

    async def promote_skill(
        self,
        record_id: str,
        namespace: str = "default",
        dry_run_passed: bool = False,
    ) -> MemoryRecord:
        """One legal step up draft→staged→verified→active; verified→active
        requires ``dry_run_passed=True`` (M13.4)."""
        return await memory_procedural.promote_skill(self, record_id, namespace, dry_run_passed)

    async def deprecate_skill(self, record_id: str, namespace: str = "default") -> MemoryRecord:
        """Retire a skill/plan (terminal, M13.4)."""
        return await memory_procedural.deprecate_skill(self, record_id, namespace)

    @_graph_read_pinned
    async def skills(
        self,
        namespace: str = "default",
        kind: str | None = None,
        usable_only: bool = True,
    ) -> list[MemoryRecord]:
        """Procedural records; by default only the usable (ACTIVE) set (M13.4)."""
        return await memory_procedural.skills(self, namespace, kind, usable_only)

    @_graph_read_pinned
    async def recall_plan(
        self,
        task: str,
        namespace: str = "default",
        min_similarity: float = constants.PLAN_RECALL_MIN_SIMILARITY,
    ) -> MemoryRecord | None:
        """E6 plan cache lookup: the usable plan whose *task* embedding is most
        similar to ``task`` — or None when nothing clears the floor.

        Similarity is computed over the stored plans' task strings (their
        ``entity``), not plan bodies: two different tasks can share plan steps
        without being interchangeable.
        """
        return await ops_memory.recall_plan(self, task, namespace, min_similarity)

    # ── plan v3.2 procedural rows W17a-f, N24, N26-N29 (ADR-060; no model calls) ──

    def _procedural_policy(self) -> dict[str, Any]:
        """``memories.procedural.policies`` as configured (empty when unset)."""
        return memory_procedural._procedural_policy(self)

    def _require_procedural(self) -> ProceduralMemory:
        return memory_procedural._require_procedural(self)

    @staticmethod
    def _is_live_advisory(record: MemoryRecord, kind: str) -> bool:
        """A lesson / exemplar that is still offered: advisory stage, held status
        (out of ordinary search), never quarantined, not retired."""
        return memory_procedural._is_live_advisory(record, kind)

    async def _append_feedback(self, ns: str, record_id: str, signal: str, note: str = "") -> None:
        """N28: one FEEDBACK event (caller holds the namespace write lock)."""
        return await memory_procedural._append_feedback(self, ns, record_id, signal, note)

    async def record_outcome(
        self,
        task: str,
        outcome: str,
        namespace: str = "default",
        *,
        action: str | None = None,
        error: str | None = None,
        next_action: str | None = None,
        reward: float | None = None,
        tool: str | None = None,
        used_ids: Sequence[str] = (),
        derived_from: Sequence[str] = (),
        lesson: bool = True,
        actor: str = "assistant",
    ) -> MemoryRecord | None:
        """W17a + N28: record a structured outcome receipt.

        Each plan or lesson in ``used_ids`` (what was injected for this run) gets a
        helpful (success) or harmful (failure) count, a FEEDBACK like / dislike on
        the log. With ``memories.procedural.policies.auto_verify_on_reward`` a
        reward of at least ``OUTCOME_AUTO_VERIFY_REWARD`` advances a used staged
        plan to verified (``active`` still needs the dry-run gate).

        With ``lesson`` (default), the receipt also becomes a ``kind="lesson"``
        record: the fixed-field template of :func:`lesson_text`, at the
        ``advisory`` stage (never executable, never promotable), trust capped at
        its ``derived_from`` parents (the trajectory's steps). A receipt whose key
        (trigger words, action signature, error class) matches a live lesson adds
        a repeat note to it instead of a new row. Returns the lesson (new or
        repeated) or None when ``lesson`` is false.
        """
        return await memory_procedural.record_outcome(
            self,
            task,
            outcome,
            namespace,
            action=action,
            error=error,
            next_action=next_action,
            reward=reward,
            tool=tool,
            used_ids=used_ids,
            derived_from=derived_from,
            lesson=lesson,
            actor=actor,
        )

    async def _repeat_lesson(
        self, storage: RecordsStore, ns: str, key_tag: str, note: str
    ) -> MemoryRecord | None:
        """N28: the live lesson carrying ``key_tag`` with one more repeat note, or None."""
        return await memory_procedural._repeat_lesson(self, storage, ns, key_tag, note)

    async def _quarantine_lesson(
        self, storage: RecordsStore, ns: str, held: MemoryRecord, reasons: list[str]
    ) -> None:
        """N24 (``memories.procedural.policies.quarantine_lesson``): a quarantine
        verdict becomes an advisory lesson naming the source, the reasons and the
        content hash, never the held text. Repeats from one source signature add
        notes (N28). The caller holds the namespace write lock."""
        return await memory_procedural._quarantine_lesson(self, storage, ns, held, reasons)

    async def _similar_advisory(
        self, ns: str, query: str, kind: str, min_similarity: float
    ) -> list[tuple[MemoryRecord, float]]:
        """Live advisory records of ``kind`` by cosine of ``query`` to their trigger."""
        return await ops_memory._similar_advisory(self, ns, query, kind, min_similarity)

    @_graph_read_pinned
    async def recall_lessons(
        self,
        task: str,
        namespace: str = "default",
        k: int = constants.LESSON_BLOCK_MAX,
        min_similarity: float = constants.LESSON_MIN_SIMILARITY,
    ) -> list[tuple[MemoryRecord, float]]:
        """W17a: the live lessons whose task trigger is most similar to ``task``,
        ranked by ``cos x (1 + helpful) / (1 + harmful)`` (N28), at most ``k``.
        Each returned lesson's use rides the log as a RETRIEVE."""
        return await memory_procedural.recall_lessons(self, task, namespace, k, min_similarity)

    @_graph_read_pinned
    async def recall_plans(
        self,
        task: str,
        namespace: str = "default",
        k: int | None = None,
        min_similarity: float = constants.PLAN_RECALL_MIN_SIMILARITY,
        include_lessons: bool = False,
    ) -> list[tuple[MemoryRecord, float]]:
        """W17b: the top-``k`` usable plans for ``task`` (default
        ``memories.procedural.policies.recall_k``, else ``PLAN_RECALL_K``).

        Candidates clear ``min_similarity`` on the task embedding, are ranked by
        ``cos x (1 + helpful) / (1 + harmful)`` (N28; plain cosine with no
        outcomes), and plans whose failures dominate (at least
        ``OUTCOME_DEMOTE_MIN_HARMFUL`` harmful, more harmful than helpful) are
        pruned. One plan per action signature is kept (diversity). With
        ``include_lessons`` the live lessons compete in the same ranking. Each
        hit's use rides the log as a RETRIEVE."""
        return await ops_memory.recall_plans(
            self, task, namespace, k, min_similarity, include_lessons
        )

    async def prune_experience(self, namespace: str = "default") -> list[str]:
        """N28: retire (deprecate, terminal) plans and lessons whose failures
        dominate, or that were used at least ``OUTCOME_RETIRE_MIN_USED`` times with
        a helpful share below ``OUTCOME_RETIRE_MIN_RATIO``. Returns retired ids."""
        return await memory_procedural.prune_experience(self, namespace)

    async def record_trajectory(
        self,
        goal: str,
        steps: Sequence[TrajectoryStep | Mapping[str, str]],
        outcome: str,
        namespace: str = "default",
        *,
        reward: float | None = None,
        trajectory_id: str | None = None,
        start: str | None = None,
        actor: str = "assistant",
    ) -> list[MemoryRecord]:
        """W17c + N27: a trajectory as one episodic group (``group_id`` =
        ``trajectory_id``, new when None). Each step is one record (tag
        ``step:<i>``) holding its action, page and the observation as a line diff
        against the previous step; the head record (``trajectory_head``) is the
        deterministic manifest of :func:`trajectory_manifest`. Returns the head
        first, then the steps; pass the step ids as ``derived_from`` of the plan or
        lesson the run produced."""
        return await memory_procedural.record_trajectory(
            self,
            goal,
            steps,
            outcome,
            namespace,
            reward=reward,
            trajectory_id=trajectory_id,
            start=start,
            actor=actor,
        )

    @_graph_read_pinned
    async def trajectory_window(
        self,
        record_id: str,
        namespace: str = "default",
        radius: int = constants.TRAJECTORY_WINDOW_RADIUS,
        cap: int = constants.TRAJECTORY_WINDOW_CAP,
    ) -> list[MemoryRecord]:
        """N27: the steps around a trajectory hit (a step: within ``radius``; the
        head: the first steps), inside its group only, at most ``cap`` states, in
        step order. A record outside any trajectory gives an empty list."""
        return await memory_procedural.trajectory_window(self, record_id, namespace, radius, cap)

    async def _task_state_record(self, ns: str, task_id: str) -> MemoryRecord | None:
        return await memory_procedural._task_state_record(self, ns, task_id)

    async def _put_task_state(
        self, ns: str, state: TaskState, prior: MemoryRecord | None, reason: str
    ) -> MemoryRecord:
        """Keyed supersede in place (the persona pattern): one stable record per
        task, the prior state archived to its history, every version on the log."""
        return await memory_procedural._put_task_state(self, ns, state, prior, reason)

    async def set_task_state(
        self,
        task_id: str,
        goal: str,
        namespace: str = "default",
        *,
        subgoals: Sequence[str | Mapping[str, str]] = (),
        constraints: Sequence[str] = (),
        budget_left: float | None = None,
    ) -> TaskState:
        """W17e: open (or reset) the task-state record of ``task_id``: goal,
        constraints, subgoals (all ``pending``) and budget. The record lives in
        working memory (channel ``task_state``, ``group_id`` = ``task_id``); with
        ``memories.procedural.policies.task_state`` a read whose ``session_id`` is
        the task pins it right after the persona."""
        return await memory_procedural.set_task_state(
            self,
            task_id,
            goal,
            namespace,
            subgoals=subgoals,
            constraints=constraints,
            budget_left=budget_left,
        )

    @_graph_read_pinned
    async def task_state(self, task_id: str, namespace: str = "default") -> TaskState | None:
        """W17e: the current state of ``task_id`` (None when never opened)."""
        return await memory_procedural.task_state(self, task_id, namespace)

    async def update_subgoal(
        self,
        task_id: str,
        subgoal_id: str,
        status: str,
        namespace: str = "default",
        *,
        receipt_id: str | None = None,
        result: str | None = None,
        budget_left: float | None = None,
    ) -> TaskState:
        """W17e: move one subgoal to ``pending`` / ``done`` / ``failed`` (a keyed
        supersede of the task state). ``done`` requires ``receipt_id``."""
        return await memory_procedural.update_subgoal(
            self,
            task_id,
            subgoal_id,
            status,
            namespace,
            receipt_id=receipt_id,
            result=result,
            budget_left=budget_left,
        )

    async def close_task(self, task_id: str, namespace: str = "default") -> TaskState:
        """W17e: close the task (an explicit done, or a fired prospective watch):
        the state stays on the log but is no longer pinned in reads."""
        return await memory_procedural.close_task(self, task_id, namespace)

    @_graph_read_pinned
    async def task_search(
        self, task_id: str, query: str, namespace: str = "default", top_k: int = 10
    ) -> list[tuple[MemoryRecord, float]]:
        """W17e: a read scoped to the task first (``group_id`` = ``task_id``), then
        filled from the whole namespace (MemoryArena: all@10 = 0 unscoped)."""
        return await memory_procedural.task_search(self, task_id, query, namespace, top_k)

    async def add_exemplar(
        self,
        text: str,
        label: str,
        namespace: str = "default",
        group: str = "default",
        actor: str = "user",
    ) -> MemoryRecord:
        """W17f: store a labelled exemplar (``kind="mapping"``, advisory stage) in
        the mapping group ``group``, through the firewall like any write."""
        return await memory_procedural.add_exemplar(self, text, label, namespace, group, actor)

    @_graph_read_pinned
    async def classify(
        self,
        text: str,
        namespace: str = "default",
        group: str = "default",
        k: int = constants.KNN_VOTE_K,
    ) -> dict[str, Any]:
        """W17f + N29: the kNN label vote for ``text`` over the group's exemplars
        (BM25 and dense cosine fused by reciprocal rank, score-weighted vote).
        Returns ``label`` (None without a match), ``margin``, ``votes``, the voting
        ``exemplars`` (text, label, score), the ``label_table`` (label -> its most
        distinctive terms) and ``table_text``. The caller's reader may override."""
        return await ops_memory.classify(self, text, namespace, group, k)

    # ── prospective + shared verbs (P7: M13.8 / R2 / ADR-016) ────────────────

    @_graph_mutation_pinned
    async def watch(
        self,
        content: str,
        namespace: str = "default",
        due_at: datetime | None = None,
        entity: str | None = None,
        attribute: str | None = None,
        actor: str = "user",
        source: SourceInfo | None = None,
        *,
        goal: ClaimEndpointRef | None = None,
    ) -> MemoryRecord:
        """Store a prospective watch (M13.8): ``content`` is what to do or
        remember when it fires — at ``due_at`` (bi-temporal reuse: the due
        time rides ``valid_from``) OR when the watched ``entity``/``attribute``
        fact key is invalidated by the M4 conflict ladder.

        A watch is a write like any other: it enters through the firewall
        gate (E1) — instruction-shaped watch content is quarantined and can
        never fire.
        """
        return await memory_prospective.watch(
            self, content, namespace, due_at, entity, attribute, actor, source, goal=goal
        )

    @_graph_read_pinned
    async def due(
        self, namespace: str = "default", now: datetime | None = None
    ) -> list[MemoryRecord]:
        """Fired-but-unacknowledged watches (M13.8): due time reached or the
        watched fact key invalidated. Read-only and pull-based (ADR-016) —
        a fired watch stays here until ``acknowledge_watch`` archives it.
        ``now`` defaults to the current UTC instant; pass it explicitly to
        own time (tests always should)."""
        return await memory_prospective.due(self, namespace, now)

    @_graph_read_pinned
    async def reminders(
        self,
        namespace: str = "default",
        now: datetime | None = None,
        cues: Sequence[str] = (),
    ) -> list[Reminder]:
        """Advisory reminders from stated plans (O4-10, ``memories.prospective.policies.enabled``).
        Read-only and pull-based: it never acts, writes or delivers. See ``ops_advisory``."""
        return await ops_advisory.reminders(self, namespace, now, cues)

    @_graph_read_pinned
    async def suggest_procedures(
        self,
        context_tags: Sequence[str],
        namespace: str = "default",
        limit: int | None = None,
    ) -> list[Suggestion]:
        """Advisory procedure ranking (O4-10, ``memories.procedural.policies.enabled``); counts move on
        explicit feedback only. Never executes anything. See ``ops_advisory``."""
        return await ops_advisory.suggest_procedures(self, context_tags, namespace, limit)

    @_graph_mutation_pinned
    async def acknowledge_watch(self, record_id: str, namespace: str = "default") -> MemoryRecord:
        """Acknowledge a fired watch: archived via a delta event
        (``reason="watch_fired"``), idempotent (M13.8)."""
        return await memory_prospective.acknowledge_watch(self, record_id, namespace)

    @_graph_mutation_pinned
    async def grant(
        self,
        to_namespace: str,
        namespace: str = "default",
        memory_types: list[str] | None = None,
        actor: str = "user",
    ) -> MemoryRecord:
        """Grant ``to_namespace`` read access to ``namespace``'s records (R2),
        optionally scoped to ``memory_types``. The grant record rides the log
        (D0.1); enforcement lives in ``core.namespace.grant_allows``. Grant
        content is engine-built canonical JSON — the stated firewall
        exemption shared with prompt sync (ADR-014 §2/ADR-016)."""
        return await memory_shared.grant(self, to_namespace, namespace, memory_types, actor)

    @_graph_mutation_pinned
    async def revoke(
        self, to_namespace: str, namespace: str = "default", *, actor: str = "user"
    ) -> MemoryRecord:
        """Revoke ``to_namespace``'s read access to ``namespace`` (R2): the
        grant record is archived via a delta event; raises when no grant is
        live (a typo'd grantee must not read as success). ``actor`` goes into a
        ``memory.audit`` event under ``audit.actions``."""
        return await memory_shared.revoke(self, to_namespace, namespace, actor=actor)

    @_graph_read_pinned
    @scope_guard.viewer_guarded("shared_search")
    async def shared_search(
        self,
        query: str,
        namespace: str = "default",
        top_k: int = constants.SEARCH_TOP_K,
        session_id: str | None = None,
        ledger_id: str | None = None,
        purpose: str | None = None,
    ) -> list[tuple[MemoryRecord, float]]:
        """Own-namespace search plus granted foreign results (see :meth:`_shared_search`).

        ``purpose`` (#50): the read's purpose, checked under ``consent.enabled``
        for own and foreign records alike."""
        return await memory_shared.shared_search(
            self, query, namespace, top_k, session_id, ledger_id, purpose
        )

    async def _shared_search(
        self,
        query: str,
        namespace: str = "default",
        top_k: int = constants.SEARCH_TOP_K,
        session_id: str | None = None,
    ) -> list[tuple[MemoryRecord, float]]:
        """Own-namespace search plus granted foreign results (R2/E1).

        Foreign records are LIVE VIEWS into the grantor namespace — never
        copied (no second source of truth) — and are clearly marked by their
        differing ``record.namespace``. Their trust is capped at
        ``TRUST_RETRIEVED_CAP``: content crossing a grant is foreign, and its
        home-namespace trust must never ride along (E1). Quarantined or
        non-ACTIVATED records never cross, ``shared`` bookkeeping records
        never cross, and foreign reads append NO events — a reader must not
        mutate grantor state (no reinforcement across the boundary).
        """
        return await ops_memory._shared_search(self, query, namespace, top_k, session_id)

    @_graph_mutation_pinned
    async def subscribe(
        self,
        query: str,
        namespace: str = "default",
        actor: str = "user",
        source: SourceInfo | None = None,
    ) -> MemoryRecord:
        """Store a standing query (ADR-016, v0.1 minimal). Caller free text —
        it enters through the firewall gate like any write. Pull-based: feed
        ``record.content`` to ``shared_search`` yourself; push delivery is
        deferred to the taskiq build."""
        return await memory_shared.subscribe(self, query, namespace, actor, source)

    @_graph_read_pinned
    async def subscriptions(self, namespace: str = "default") -> list[MemoryRecord]:
        """Live standing-query records in ``namespace`` (ADR-016)."""
        return await memory_shared.subscriptions(self, namespace)

    @_graph_read_pinned
    async def grants_from(self, namespace: str = "default") -> list[Grant]:
        """The live grants ``namespace`` has issued (operator listing surface,
        R2/ADR-016). Scoped to the grantor — a caller lists only its OWN
        grants, never another namespace's."""
        return await memory_shared.grants_from(self, namespace)

    def _require_prospective(self) -> ProspectiveMemory:
        return memory_prospective._require_prospective(self)

    async def _independent_roots(self, held: MemoryRecord, incoming: MemoryRecord) -> bool:
        """W13 (plan v3.2, ``integrity.corroboration_roots``): the corroborator's
        lineage roots must not overlap the held record's, nor any earlier
        corroborator's (read from the log). A summary of, or a re-statement derived
        from, the poison's own source turns is then not a second opinion."""
        return await ops_memory._independent_roots(self, held, incoming)

    def _require_shared(self) -> SharedMemory:
        return memory_shared._require_shared(self)
