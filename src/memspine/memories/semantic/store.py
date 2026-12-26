"""Semantic write pipeline (M13.3): sketch → dedup (M5) → entities → conflict (M4).

Every outcome flows through the write door as events — this store never
touches tables directly:

- duplicate      → MERGE audit event + WRITE of the reinforced kept record,
- same-key facts → CONFLICT audit event + verdict-dependent WRITEs
                   (UPDATE closes the old fact's validity bi-temporally),
- otherwise      → plain WRITE (backfill gets a closed validity interval).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import ClassVar

import orjson
from datasketch import MinHashLSH

from memspine.config.constants import CUE_TAG
from memspine.core import trace_sink
from memspine.core.policies.conflict import ConflictPolicy, ConflictVerdict
from memspine.core.policies.dedup import DedupPolicy
from memspine.derive.information.extract.gliner_mentions import bind_gliner_mentions
from memspine.memories.base import BaseMemory
from memspine.memories.semantic.entities import EntityExtractor
from memspine.memories.semantic.write_pipeline import EDGE_CHANNEL, ScreenDerived, WritePipeline
from memspine.observability import inspect as insp
from memspine.observability.logging import EVENT_CONFLICT, EVENT_MERGE, get_logger
from memspine.schemas.durable.lineage import LineageEdge
from memspine.schemas.durable.semantic import SemanticEnvelope
from memspine.services.embedding.base import EmbeddingService
from memspine.services.storage.base import StorageService
from memspine.store.claim_cardinality import (
    group_key,
    record_group_of,
    same_scoped_claim_or_untyped,
    transition_group_of,
    value_token,
)
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import (
    MemoryRecord,
    RecordStatus,
    RestatementSupportProof,
    chrono_key,
)
from memspine.store.visibility_policy import audience_key
from memspine.trust.restatement import claim_digest, independent_source, valid_proof
from memspine.trust.visibility import ACTING_AS, is_author, own_facts

__all__ = ["SemanticMemory", "SemanticWriteResult"]

_log = get_logger(__name__)

AppendEvent = Callable[[MemoryEvent], Awaitable[None]]

#: Channels of derived edge facts (C3 write-time, C2 extract_graph): such a record
#: never re-triggers the write pipeline (bounded, depth-1 recursion).
_DERIVED_EDGE_CHANNELS = frozenset({EDGE_CHANNEL, "extract_graph"})


def _explicit_claim_transition(record: MemoryRecord) -> bool:
    """A cited change/correction keeps the existing M4 transition behavior."""
    raw = record.fingerprint.envelope
    if raw is None:
        return False
    env = SemanticEnvelope.model_validate(raw)
    return bool(env.change_hint or "retract" in record.tags)


@dataclass(frozen=True)
class SemanticWriteResult:
    record: MemoryRecord  # the surviving record (kept original on merge/reject)
    action: str  # "added" | "merged" | "updated" | "rejected"


def _cosine(u: list[float], v: list[float]) -> float:
    if len(u) != len(v):
        return 0.0
    return sum(a * b for a, b in zip(u, v, strict=True))


class SemanticMemory(BaseMemory):
    name: ClassVar[str] = "semantic"

    def __init__(
        self,
        storage: StorageService,
        embedder: EmbeddingService,
        append_event: AppendEvent,
        conflict: ConflictPolicy,
        dedup: DedupPolicy,
        extractor: EntityExtractor | None = None,
        write_pipeline: WritePipeline | None = None,
        merge_reinforcement_gate: bool = False,
        screen_derived: ScreenDerived | None = None,
        is_visible: Callable[[str], bool] | None = None,
    ) -> None:
        self._storage = storage
        # POL-1 (RM-22 F1): erasure-hidden ids are invisible to every reader, the dedup merge
        # included; None (no erasure state wired) treats every id as visible.
        self._is_visible = is_visible
        # MTI (integrity.merge_reinforcement_gate): a less-trusted duplicate must
        # not reinforce a record. Off = pre-MTI behaviour (every merge reinforces).
        self._merge_reinforcement_gate = merge_reinforcement_gate
        self._embedder = embedder
        self._append_event = append_event
        self._conflict = conflict
        self._dedup = dedup
        self._extractor = extractor
        # C3: optional synchronous graphiti-style edge extraction (ADR-026).
        # None => single-pass write (default), byte-identical to v0.1.
        self._write_pipeline = write_pipeline
        # N2: the engine's firewall for the pipeline's edge facts (None: unscreened).
        self._screen_derived = screen_derived
        # Stage-1 LSH index per namespace, built lazily from stored signatures.
        self._indexes: dict[str, MinHashLSH] = {}
        # Per-namespace write serialization (read-modify-write on fact keys).
        self._ns_locks: dict[str, asyncio.Lock] = {}

    # ── index maintenance ────────────────────────────────────────────────────

    async def _index_for(self, namespace: str) -> MinHashLSH:
        index = self._indexes.get(namespace)
        if index is None:
            records = await self._storage.list_records(namespace, "semantic")
            # Only ACTIVE facts are merge targets (see _confirm_duplicate); cues
            # are retrieval keys, never facts, so never merge targets (R2-1).
            active = [
                r for r in records if r.status is RecordStatus.ACTIVATED and CUE_TAG not in r.tags
            ]

            def _build() -> MinHashLSH:
                # CPU-bound sketch reconstruction — off the event loop.
                built = self._dedup.new_index()
                for record in active:
                    self._dedup.index_add(built, record)
                return built

            index = await asyncio.to_thread(_build)
            self._indexes[namespace] = index
        return index

    def invalidate_index(self, namespace: str | None = None) -> None:
        """Drop cached LSH state (after rebuild/forget sweeps)."""
        if namespace is None:
            self._indexes.clear()
        else:
            self._indexes.pop(namespace, None)

    async def on_forget(self, namespace: str, record_id: str) -> None:
        """M7 delete hook: the namespace LSH cache must stop probing the ghost."""
        self.invalidate_index(namespace)

    # ── the write pipeline ───────────────────────────────────────────────────

    async def write(self, record: MemoryRecord) -> SemanticWriteResult:
        # Serialize per namespace: the find-active-fact -> write sequence is a
        # read-modify-write; two concurrent writes to the same fact key would
        # otherwise both see the same "existing" and both create active facts.
        lock = self._ns_locks.setdefault(record.namespace, asyncio.Lock())
        async with lock:
            return await self._write_locked(record)

    async def _write_locked(self, record: MemoryRecord) -> SemanticWriteResult:
        result = await self._write_primary(record)
        # C3: after the primary fact lands, extract relationship edges from the
        # same content and write each through this door (guarded by channel so
        # an edge record never recurses). Off unless a pipeline is injected.
        if self._write_pipeline is not None and record.source.channel not in _DERIVED_EDGE_CHANNELS:
            await self._write_pipeline.run(record, self._write_edge_fact)
        return result

    async def _write_edge_fact(self, fact: MemoryRecord) -> object:
        """C3 edge fact: firewall screening (N2), then this door's ladder.

        A quarantined fact is stored inert like any quarantined write: recorded
        for audit, never a dedup or ladder participant.
        """
        if self._screen_derived is not None:
            parents = [await self._storage.get_record(p) for p in fact.source.parents]
            cap = [p.trust for p in parents if p is not None] or [fact.trust]
            fact, reasons = await self._screen_derived(fact, cap)
            if reasons:
                await self._append_event(
                    MemoryEvent(
                        kind=EventKind.WRITE,
                        namespace=fact.namespace,
                        actor=fact.source.role,
                        payload={
                            "record": fact.model_dump(mode="json"),
                            "firewall": {"reasons": reasons},
                        },
                    )
                )
                _log.warning(
                    "memory.quarantined",
                    namespace=fact.namespace,
                    record_id=fact.record_id,
                    reasons=reasons,
                )
                return fact
        return await self._write_locked(fact)

    async def _write_primary(self, record: MemoryRecord) -> SemanticWriteResult:
        # Proof metadata is system-authored at the dedup boundary, never accepted from a caller or
        # model-produced envelope.
        if record.fingerprint.restatement_support is not None:
            record = record.model_copy(
                update={
                    "fingerprint": record.fingerprint.model_copy(
                        update={"restatement_support": None}
                    )
                }
            )
        # GLiNER yields unasserted source annotations, not fact keys. Run it
        # before dedup so a dropped duplicate carries its spans in the existing
        # MERGE dropped_record snapshot. Spans remain bound to the input source.
        record = await self._annotate_entity_mentions(record)
        # A fully accepted pinned one/contextual interpretation must be checked
        # before dedup or any canonical WRITE; an unavailable digest fails closed.
        scoped_group = record_group_of(record)
        transition_group = (
            transition_group_of(record) if _explicit_claim_transition(record) else None
        )
        # Sketch computation (minhash over tokens) is CPU-bound — off the loop.
        record = await asyncio.to_thread(self._dedup.annotate, record)
        index = await self._index_for(record.namespace)

        # M5 stage-1: LSH candidates; stage-2: cosine confirm via embeddings.
        duplicate = await self._confirm_duplicate(index, record)
        if duplicate is not None:
            trace_sink.write_note(
                "conflict", record_id=record.record_id, incumbent=duplicate.record_id,
                verdict="merge", rule="duplicate_lsh_cosine", key=[record.entity, record.attribute],
            )  # fmt: skip
            result = await self._merge(duplicate, record)
            if insp.inspect_enabled():  # TI-1: the dedup rung as a first-class event
                insp.ladder_event(
                    rid=record.record_id, incumbent=duplicate.record_id, verdict="merge",
                    rule="duplicate_lsh_cosine", action=result.action,
                    entity=record.entity, attribute=record.attribute,
                    trust_incoming=record.trust, trust_incumbent=duplicate.trust,
                )  # fmt: skip
            return result

        # M13.3: entity resolution BEFORE conflict detection. The prompt that
        # produced the keying lands in provenance (D-43/E1 audit trail).
        if (
            self._extractor is not None
            and record.entity is None
            and not callable(getattr(self._extractor, "extract_mentions", None))
        ):
            facts = await self._extractor.extract(record.content)
            if not facts:
                # Distinguishable in logs from "extraction not configured":
                # this record stays unkeyed and can never enter the M4 ladder.
                _log.info(
                    "semantic.extraction_yielded_no_facts",
                    namespace=record.namespace,
                    record_id=record.record_id,
                )
            if facts:
                primary = facts[0]
                updates: dict[str, object] = {
                    "entity": primary.entity,
                    "attribute": primary.attribute,
                }
                prompt_version = getattr(self._extractor, "prompt_version", None)
                if prompt_version is not None:
                    updates["source"] = record.source.model_copy(
                        update={"prompt_version": prompt_version}
                    )
                record = record.model_copy(update=updates)

        # M4: conflict ladder over the active fact with the same key.
        if (
            record.entity is not None
            and record.attribute is not None
            and not (scoped_group is not None and not _explicit_claim_transition(record))
        ):
            if transition_group is not None:
                peers = await self._storage.claim_group_snapshot(
                    record.namespace, group_key(transition_group)
                )
                comparable = [peer for peer in peers if record_group_of(peer) == transition_group]
                raw = record.fingerprint.envelope
                incoming_env = SemanticEnvelope.model_validate(raw) if raw is not None else None
                if "retract" in record.tags or (
                    incoming_env is not None
                    and (
                        incoming_env.assessment.modality == "negated"
                        or incoming_env.assessment.negated
                    )
                ):
                    retracted_value = (
                        value_token(incoming_env) if incoming_env is not None else None
                    )
                    comparable = [
                        peer
                        for peer in comparable
                        if retracted_value is not None
                        and peer.fingerprint.envelope is not None
                        and value_token(SemanticEnvelope.model_validate(peer.fingerprint.envelope))
                        == retracted_value
                    ]
                # A generic change hint does not identify one of several live
                # alternatives. Leave every incumbent current when ambiguous.
                existing = comparable[0] if len(comparable) == 1 else None
            else:
                existing = await self._storage.find_active_untyped_fact(
                    record.namespace, record.entity, record.attribute
                )
            if (
                existing is not None
                and transition_group is None
                and getattr(self._conflict, "perspective_key", False)
            ):
                existing = await self._incumbent_for_subject(record, existing)
            if (
                existing is None
                and transition_group is None
                and (writer := ACTING_AS.get()) is not None
            ):  # their own older word, from when somebody else's fact was the current one
                mine = await own_facts(
                    self._storage, record.namespace, record.entity, record.attribute, writer
                )
                existing = mine[0] if mine else None
            if existing is not None:
                return await self._resolve_conflict(index, record, existing)

        trace_sink.write_note(
            "conflict", record_id=record.record_id, incumbent=None, verdict="add",
            rule="no_incumbent" if record.entity is not None and record.attribute is not None
            else "unkeyed_record", key=[record.entity, record.attribute],
        )  # fmt: skip
        await self._write_through(index, record)
        if insp.inspect_enabled():
            insp.ladder_event(
                rid=record.record_id, incumbent=None, verdict="add",
                rule="no_incumbent"
                if record.entity is not None and record.attribute is not None
                else "unkeyed_record",
                action="added", entity=record.entity, attribute=record.attribute,
                trust_incoming=record.trust,
            )  # fmt: skip
        return SemanticWriteResult(record=record, action="added")

    async def _annotate_entity_mentions(self, record: MemoryRecord) -> MemoryRecord:
        """Attach typed GLiNER spans to the existing fingerprint blob."""
        extract_mentions = getattr(self._extractor, "extract_mentions", None)
        if not callable(extract_mentions):
            return record
        mentions = await extract_mentions(record.content)
        bound = bind_gliner_mentions(record, mentions) if mentions else ()
        fingerprint = record.fingerprint.model_copy(update={"entity_mentions": bound})
        return record.model_copy(update={"fingerprint": fingerprint})

    async def _incumbent_for_subject(
        self, record: MemoryRecord, existing: MemoryRecord
    ) -> MemoryRecord | None:
        """I55 (``conflict.perspective_key``): the active fact the incoming statement competes
        with: the newest active record on its key with the same subject and scope. When the
        latest active fact is about another subject / scope, look for one that is not."""
        if not self._conflict.coexists(record, existing):
            return existing
        rivals = [
            r
            for r in await self._storage.list_records(record.namespace, "semantic")
            if r.entity == record.entity
            and r.attribute == record.attribute
            and r.valid_to is None
            and r.status is RecordStatus.ACTIVATED
            and not r.quarantined
            and not self._conflict.coexists(record, r)
        ]
        return max(rivals, key=lambda r: r.recorded_at) if rivals else None

    # ── stages ───────────────────────────────────────────────────────────────

    async def _confirm_duplicate(
        self, index: MinHashLSH, record: MemoryRecord
    ) -> MemoryRecord | None:
        candidate_ids = self._dedup.candidates(index, record)
        if not candidate_ids:
            return None
        # Only ACTIVE records can absorb a duplicate: merging a re-asserted
        # fact into its ARCHIVED tombstone would silently swallow it and
        # bypass the conflict ladder ("I moved back to Paris" must reach
        # M4 against the current fact, not vanish into the old one).
        live: list[MemoryRecord] = []
        for candidate_id in candidate_ids:
            candidate = await self._storage.get_record(candidate_id)
            if (
                candidate is None
                or candidate.status is not RecordStatus.ACTIVATED
                or CUE_TAG in candidate.tags
                # An erasure-hidden record must not absorb a newly cited statement: the new
                # claim would stay invisible with the erased evidence (re-authorisation).
                or (self._is_visible is not None and not self._is_visible(candidate_id))
            ):
                _log.debug(
                    "dedup.stale_candidate_skipped",
                    namespace=record.namespace,
                    candidate_id=candidate_id,
                    status=candidate.status.value if candidate else "missing",
                )
                continue
            # A text/vector match cannot collapse distinct accepted typed
            # values, subjects or declared scopes. Exact same-value claims may
            # still corroborate through M5; both untyped retain legacy M5.
            if not same_scoped_claim_or_untyped(record, candidate):
                continue
            if audience_key(record) != audience_key(candidate):
                continue  # ADR-106: a merge would show or hide one person's memory to another
            who = ACTING_AS.get()
            if who is not None and not await is_author(self._storage, candidate, who):
                continue  # the same words of two people stay two memories
            live.append(candidate)
        if not live:
            return None
        # One batched embed for incoming + all candidates: a network-backed
        # embedder pays one round-trip, not N+1 (the E3 cache dedups repeats).
        vectors = await self._embedder.embed(
            [record.content, *(candidate.content for candidate in live)]
        )
        incoming_vec, candidate_vecs = vectors[0], vectors[1:]
        for candidate, candidate_vec in zip(live, candidate_vecs, strict=True):
            if _cosine(incoming_vec, candidate_vec) >= self._dedup.cosine_threshold:
                return candidate
        return None

    async def _merge(self, kept: MemoryRecord, incoming: MemoryRecord) -> SemanticWriteResult:
        """Union-preserving merge (M5): reinforce the kept record, never lose
        governance state — consent tags union, PII tier maxes upward."""
        reinforce = not (self._merge_reinforcement_gate and incoming.trust < kept.trust)
        scoring = (
            kept.scoring.model_copy(
                update={
                    "importance": min(1.0, kept.scoring.importance + 0.1),
                    "utility": min(1.0, kept.scoring.utility + 0.05),
                }
            )
            if reinforce
            else kept.scoring
        )
        merged = kept.model_copy(
            update={
                "consent_tags": sorted(set(kept.consent_tags) | set(incoming.consent_tags)),
                "pii_tier": max(kept.pii_tier, incoming.pii_tier, key=_pii_rank),
                "scoring": scoring,
                **_restated_support(kept, incoming),
            }
        )
        # State first, audit second (see _resolve_conflict ordering contract).
        await self._write_event(merged)
        await self._restatement_lineage(kept, merged)
        await self._append_event(
            MemoryEvent(
                kind=EventKind.MERGE,
                namespace=kept.namespace,
                actor="system",
                payload={
                    "kept_record_id": kept.record_id,
                    # Full snapshot: the dropped write exists nowhere else (E1).
                    "dropped_record": incoming.model_dump(mode="json"),
                    "reason": "two_stage_dedup",
                },
            )
        )
        _log.info(
            EVENT_MERGE,
            namespace=kept.namespace,
            kept=kept.record_id,
            dropped_fingerprint=incoming.content_fingerprint,
        )
        return SemanticWriteResult(record=merged, action="merged")

    async def _restatement_lineage(self, kept: MemoryRecord, merged: MemoryRecord) -> None:
        """RM-22: a claim whose lineage is tabled (``write.lineage_table``) gets one ``support``
        edge per newly added restatement source, so an erasure plan sees independent support."""
        added = [p for p in merged.source.parents if p not in kept.source.parents]
        add = getattr(self._storage, "add_lineage", None)
        parents_of = getattr(self._storage, "lineage_parents", None)
        if not added or add is None or parents_of is None:
            return
        if not (await parents_of([kept.record_id])).get(kept.record_id):
            return  # the table is not in use for this record
        found = {p: await self._storage.get_record(p) for p in added}
        proven = set(valid_proof(merged))
        await add(
            [
                LineageEdge(
                    child=kept.record_id,
                    parent=p,
                    role="support" if p in proven else "member",
                    parent_version=rec.version if rec is not None else None,
                )
                for p, rec in found.items()
            ],
            kept.namespace,
        )

    async def _resolve_conflict(
        self, index: MinHashLSH, incoming: MemoryRecord, existing: MemoryRecord
    ) -> SemanticWriteResult:
        """Apply the verdict, THEN append the CONFLICT audit event.

        Ordering contract: state-changing WRITEs land before their audit
        marker, so a crash between the two can only lose audit detail — the
        log can never claim a resolution whose state changes did not happen.
        The audit payload carries the full incoming snapshot: a rejected write
        never materializes in any projection, and E1 taint analysis must be
        able to recover its content and provenance from the log alone.
        """
        interval = bool(getattr(self._conflict, "interval_order", False))
        # ADR-106: a person's own write never replaces, restates or returns somebody else's fact
        who = ACTING_AS.get()
        foreign = who is not None and not await is_author(self._storage, existing, who)
        # #19 candidate split: the same edge restated (same key and endpoints) is a
        # duplicate of the current fact, never a contradiction of it. The R1
        # trust gate applies first: a markedly less trusted restatement is a
        # rejected write (NOOP below), never a merge that reinforces the fact
        # or widens its governance tags.
        if (
            interval
            and not foreign
            and self._conflict.same_endpoints(incoming, existing)
            and not self._conflict.trust_gated(incoming, existing)
        ):
            merged = await self._merge(existing, incoming)
            if insp.inspect_enabled():
                insp.ladder_event(
                    rid=incoming.record_id, incumbent=existing.record_id, verdict="merge",
                    rule="same_endpoints_restated", action=merged.action,
                    entity=incoming.entity, attribute=incoming.attribute,
                    trust_incoming=incoming.trust, trust_incumbent=existing.trust,
                )  # fmt: skip
            return merged
        decide = getattr(self._conflict, "decide", None)
        if decide is not None:
            verdict, rule = decide(incoming, existing)
        else:
            verdict, rule = self._conflict.resolve(incoming, existing), "resolve"
        if foreign and verdict is not ConflictVerdict.ADD:
            verdict, rule = ConflictVerdict.CONTEST, "not_the_author"
        trace_sink.write_note(
            "conflict", record_id=incoming.record_id, incumbent=existing.record_id,
            verdict=verdict.value, rule=rule, key=[incoming.entity, incoming.attribute],
            trust_incoming=incoming.trust, trust_incumbent=existing.trust,
        )  # fmt: skip
        #: #19: the world-time end a superseded/retracted fact gets (None = off).
        ended = {"invalid_at": incoming.valid_from} if interval else {}
        result: SemanticWriteResult
        if verdict is ConflictVerdict.NOOP:
            result = SemanticWriteResult(record=existing, action="rejected")
        elif verdict is ConflictVerdict.UPDATE:
            closed = existing.model_copy(
                update={
                    "valid_to": incoming.valid_from,
                    "superseded_at": incoming.recorded_at,
                    "status": RecordStatus.ARCHIVED,
                    "evolve_to": incoming.record_id,
                    "tags": _without_disputed(existing.tags),
                    **ended,
                }
            )
            await self._write_event(closed)
            await self._write_through(index, incoming)
            await self._clear_dispute(existing, keep={existing.record_id})
            result = SemanticWriteResult(record=incoming, action="updated")
        elif verdict is ConflictVerdict.INVALIDATE:
            # The incoming statement negates the fact: archive the existing
            # record with NO successor, and store the negation itself with a
            # closed validity interval (it asserts an end, not a new value).
            invalidated = existing.model_copy(
                update={
                    "valid_to": incoming.valid_from,
                    "superseded_at": incoming.recorded_at,
                    "status": RecordStatus.ARCHIVED,
                    "tags": _without_disputed(existing.tags),
                    **ended,
                }
            )
            await self._write_event(invalidated)
            await self._clear_dispute(existing, keep={existing.record_id})
            negation = incoming.model_copy(
                update={"valid_to": incoming.valid_from, "status": RecordStatus.ARCHIVED}
            )
            await self._write_through(index, negation)
            result = SemanticWriteResult(record=negation, action="invalidated")
        elif verdict is ConflictVerdict.CONTEST:
            # H9: both statements are kept and flagged. The current fact stays the
            # single active one (find_active_fact invariant); the contender gets a
            # zero-length interval like a bias-rejected statement, so it remains
            # retrievable evidence but never becomes "current".
            disputed = existing.model_copy(
                update={"tags": sorted(set(existing.tags) | {"disputed"})}
            )
            await self._write_event(disputed)
            contender = incoming.model_copy(
                update={
                    "valid_to": incoming.valid_from,
                    "tags": sorted(set(incoming.tags) | {"disputed"}),
                }
            )
            mine = (
                await own_facts(
                    self._storage, incoming.namespace, incoming.entity, incoming.attribute, who
                )
                if foreign and who is not None and incoming.entity and incoming.attribute
                else []
            )
            await self._write_through(index, contender)
            for earlier in mine:  # their own newer word replaces their own older one
                await self._write_event(
                    earlier.model_copy(
                        update={
                            "superseded_at": incoming.recorded_at,
                            "status": RecordStatus.ARCHIVED,
                            "evolve_to": contender.record_id,
                        }
                    )
                )
            result = SemanticWriteResult(record=contender, action="contested")
        else:
            # ADD on the SAME fact key never creates a second active fact: the
            # single-active-fact invariant (find_active_fact/fact_at) depends
            # on it. True backfill (older incoming) closes at the current
            # fact's start; a bias-rejected newer statement (bias="oldest")
            # is recorded with a zero-length interval — kept, never current.
            if interval and incoming.valid_from < existing.valid_from:
                backfilled = await self._interval_backfill(incoming, existing)
            else:
                backfilled = incoming.model_copy(
                    update={
                        "valid_to": (
                            existing.valid_from
                            if incoming.valid_from < existing.valid_from
                            else incoming.valid_from
                        )
                    }
                )
            late = rule == "R4_historical_backfill"
            if late and getattr(self._conflict, "integration", False):
                # W2-10: the older late arrival is history, not an active record
                backfilled = backfilled.model_copy(
                    update={
                        "status": RecordStatus.ARCHIVED,
                        "superseded_at": incoming.recorded_at,
                        "evolve_to": existing.record_id,
                    }
                )
            await self._write_through(index, backfilled)
            result = SemanticWriteResult(record=backfilled, action="added")

        if insp.inspect_enabled():
            insp.ladder_event(
                rid=incoming.record_id, incumbent=existing.record_id, verdict=verdict.value,
                rule=rule, action=result.action, entity=incoming.entity,
                attribute=incoming.attribute, trust_incoming=incoming.trust,
                trust_incumbent=existing.trust,
            )  # fmt: skip
        await self._append_event(
            MemoryEvent(
                kind=EventKind.CONFLICT,
                namespace=incoming.namespace,
                actor="system",
                payload={
                    "verdict": verdict.value,
                    "incoming_record": incoming.model_dump(mode="json"),
                    "existing_record_id": existing.record_id,
                    "fact_key": [incoming.entity, incoming.attribute],
                    "action": result.action,
                },
            )
        )
        _log.info(
            EVENT_CONFLICT,
            namespace=incoming.namespace,
            verdict=verdict.value,
            entity=incoming.entity,
            attribute=incoming.attribute,
        )
        return result

    async def _interval_backfill(
        self, incoming: MemoryRecord, existing: MemoryRecord
    ) -> MemoryRecord:
        """#19: an older-arriving statement on ``existing``'s key, placed in world time.

        It ends where the next statement on the key begins (the earliest later
        ``valid_from`` among the key's history and the current fact), so it is
        history, never current. The history entry it lands inside (the latest
        earlier statement whose interval covers its start) is closed at its start:
        that statement stopped being true when the incoming one began. Both get
        ``invalid_at`` = ``valid_to``. Zero-length entries (contenders,
        bias-rejected statements) and held or erased records are not history.
        Returns the incoming record with its interval; the caller writes it.
        """
        key = (incoming.entity, incoming.attribute)
        history = [
            r
            for r in await self._storage.list_records(incoming.namespace, "semantic")
            if (r.entity, r.attribute) == key
            and r.record_id != incoming.record_id
            and r.status is not RecordStatus.DELETED
            and not r.quarantined
            and CUE_TAG not in r.tags
            and (r.valid_to is None or r.valid_to > r.valid_from)
        ]
        later = [r.valid_from for r in history if r.valid_from > incoming.valid_from]
        end = min([existing.valid_from, *later])
        covering = [
            r
            for r in history
            if r.valid_from < incoming.valid_from
            and r.valid_to is not None
            and r.valid_to > incoming.valid_from
        ]
        if covering:
            previous = max(covering, key=chrono_key)
            await self._write_event(
                previous.model_copy(
                    update={"valid_to": incoming.valid_from, "invalid_at": incoming.valid_from}
                )
            )
        return incoming.model_copy(update={"valid_to": end, "invalid_at": end})

    async def _clear_dispute(self, existing: MemoryRecord, keep: set[str]) -> None:
        """R2-3: an UPDATE or INVALIDATE resolves a contest on the key.

        The contenders the CONTEST verdict tagged ``disputed`` stay as history,
        but they are no longer disputed: a later statement decided the key.
        Only runs when the incumbent was disputed (a contest happened), so the
        common write path pays nothing. ``keep`` = ids already rewritten.
        """
        if "disputed" not in existing.tags or existing.entity is None:
            return
        for record in await self._storage.list_records(existing.namespace, "semantic"):
            if (
                record.record_id in keep
                or record.entity != existing.entity
                or record.attribute != existing.attribute
                or "disputed" not in record.tags
                or record.status is RecordStatus.DELETED
            ):
                continue
            await self._write_event(
                record.model_copy(update={"tags": _without_disputed(record.tags)})
            )

    # ── event emission ───────────────────────────────────────────────────────

    async def _write_through(self, index: MinHashLSH, record: MemoryRecord) -> None:
        await self._write_event(record)
        self._dedup.index_add(index, record)

    async def _write_event(self, record: MemoryRecord) -> None:
        await self._append_event(
            MemoryEvent(
                kind=EventKind.WRITE,
                namespace=record.namespace,
                actor=record.source.role,
                payload={"record": record.model_dump(mode="json")},
            )
        )


def _without_disputed(tags: list[str]) -> list[str]:
    return [tag for tag in tags if tag != "disputed"]


def _restated_support(kept: MemoryRecord, incoming: MemoryRecord) -> dict[str, object]:
    """RM-22 (ADR-088 amendment 2026-11-02, multi-source restatement): when a canonical claim
    absorbs a restatement of itself, the kept claim also keeps the restating source: its
    parents gain the new source ids and its envelope the incoming evidence citing them (no
    other claim field changes). An erasure of one source then leaves the claim supported by
    the other. Records without a valid canonical envelope keep the plain M5 merge."""
    kept_env, new_env = kept.fingerprint.envelope, incoming.fingerprint.envelope
    added = [p for p in dict.fromkeys(incoming.source.parents) if p not in kept.source.parents]
    if not kept_env or not new_env or not added:
        return {}
    evidence = list(kept_env.get("evidence") or [])
    held = {orjson.dumps(item, option=orjson.OPT_SORT_KEYS) for item in evidence}
    for item in new_env.get("evidence") or []:
        turn = item.get("turn") if isinstance(item, dict) else None
        key = orjson.dumps(item, option=orjson.OPT_SORT_KEYS)
        if isinstance(turn, dict) and turn.get("source_id") in added and key not in held:
            held.add(key)
            evidence.append(item)

    # Role evidence is claim evidence too. Match bindings by their complete semantic identity,
    # excluding only their source-local id and citations, then retain citations from each newly
    # added source. If the binding sets do not match one-to-one, fail closed and do not union.
    def binding_key(binding: dict[str, object]) -> bytes:
        material = {k: v for k, v in binding.items() if k not in {"binding_id", "evidence"}}
        return orjson.dumps(material, option=orjson.OPT_SORT_KEYS)

    kept_bindings = list(kept_env.get("role_bindings") or [])
    incoming_bindings = list(new_env.get("role_bindings") or [])
    keyed: dict[bytes, list[dict[str, object]]] = {}
    for binding in kept_bindings:
        if isinstance(binding, dict):
            keyed.setdefault(binding_key(binding), []).append(binding)
    incoming_keys = sorted(
        binding_key(binding) for binding in incoming_bindings if isinstance(binding, dict)
    )
    kept_keys = sorted(
        binding_key(binding) for binding in kept_bindings if isinstance(binding, dict)
    )
    if incoming_keys != kept_keys:
        return {}
    merged_bindings: list[dict[str, object]] = []
    for binding in kept_bindings:
        if not isinstance(binding, dict):
            return {}
        matches = keyed.get(binding_key(binding), [])
        if not matches:
            return {}
        # Consume one matching incoming binding, preserving multiplicity.
        new_binding = next(
            candidate
            for candidate in incoming_bindings
            if isinstance(candidate, dict) and binding_key(candidate) == binding_key(binding)
        )
        incoming_bindings.remove(new_binding)
        held_evidence = list(binding.get("evidence") or [])
        held_binding = {orjson.dumps(item, option=orjson.OPT_SORT_KEYS) for item in held_evidence}
        for item in new_binding.get("evidence") or []:
            turn = item.get("turn") if isinstance(item, dict) else None
            encoded = orjson.dumps(item, option=orjson.OPT_SORT_KEYS)
            if (
                isinstance(turn, dict)
                and turn.get("source_id") in added
                and encoded not in held_binding
            ):
                held_binding.add(encoded)
                held_evidence.append(item)
        merged_bindings.append({**binding, "evidence": held_evidence})
    envelope = {**kept_env, "evidence": evidence, "role_bindings": merged_bindings}
    try:
        SemanticEnvelope.model_validate(envelope)
    except ValueError:
        return {}
    proof_sources = list(valid_proof(kept))
    kept_source = independent_source(kept)
    if not proof_sources and kept_source is not None:
        proof_sources = [kept_source]
    incoming_source = independent_source(incoming)
    digest = claim_digest(kept_env)
    incoming_digest = claim_digest(new_env)
    support_proof: RestatementSupportProof | None = kept.fingerprint.restatement_support
    if digest is not None and digest == incoming_digest and proof_sources and incoming_source:
        proof_sources = list(dict.fromkeys([*proof_sources, incoming_source]))
        support_proof = RestatementSupportProof(claim_digest=digest, source_ids=proof_sources)
    else:
        support_proof = kept.fingerprint.restatement_support
    return {
        "source": kept.source.model_copy(update={"parents": [*kept.source.parents, *added]}),
        "fingerprint": kept.fingerprint.model_copy(
            update={"envelope": envelope, "restatement_support": support_proof}
        ),
    }


_PII_ORDER = {"none": 0, "low": 1, "high": 2, "regulated": 3}


def _pii_rank(tier: object) -> int:
    return _PII_ORDER.get(getattr(tier, "value", str(tier)), 0)
