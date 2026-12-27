"""The write path: one record, a turn list or an episode."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import perf_counter
from typing import Any, cast

from memspine.config import constants
from memspine.derive.run.budget import COVERS_SEQ
from memspine.exceptions import ConflictError, MissingServiceError
from memspine.ingest import role_wiring
from memspine.ingest.index_view import PENDING_INDEX_PREFIX, compose_index_text
from memspine.ingest.message_helpers import (
    INTAKE_LANDED,
    _index_view_prefixes,
    _looks_like_recall,
    _turn_content,
)
from memspine.ingest.stamping import PENDING_STAMP, apply_stamp
from memspine.ingest.write.screening import (
    _codes,
    _screen_text,
    _static_firewall_reasons,
    screen_keyed,
)
from memspine.memories.associative.entities import ENTITY_REF_TAG, subject_pin
from memspine.memories.associative.entity_index import validate_subject_pin
from memspine.memories.episodic.lifecycle import session_of
from memspine.models.encoders.query.temporal_query import SPEAKER_PREFIX, speaker_of
from memspine.observability import tap
from memspine.observability.logging import EVENT_WRITE, get_logger, redact_error
from memspine.read.pipeline import scope_guard
from memspine.semantics.domains import TOPIC_TAG_PREFIX, atopic_tags, topic_hook
from memspine.services.embedding.base import EmbeddingService
from memspine.services.storage.records_port import RecordsStore
from memspine.services.vector.base import VectorHit
from memspine.store.entity_pin import PIN_INTENT_NEW_ID, PIN_INTENT_WITNESS, PinPreconditionError
from memspine.store.events import EventKind, MemoryEvent, fingerprint_payload
from memspine.store.records import MemoryRecord, PiiTier, RecordStatus, SourceInfo, new_record_id
from memspine.store.scope import validate_namespace
from memspine.store.source_binding import person_label, spoken
from memspine.store.tri_temporal import derived_times, turn_times
from memspine.store.visibility_policy import AUTHOR_PREFIX
from memspine.trust.pipeline import consent as trust_consent
from memspine.trust.pipeline import gates
from memspine.trust.visibility import visibility_tag

_log = get_logger(__name__)

CUE_TAG = constants.CUE_TAG


def _reply_targets(record: MemoryRecord) -> list[str]:
    """G27: the record ids ``record``'s ``reply_to:<id>`` tags name."""
    prefix = constants.REPLY_TO_PREFIX
    return [tag[len(prefix) :] for tag in record.tags if tag.startswith(prefix) and tag != prefix]


def _caller_tags(tags: Sequence[str] | None, ns: str) -> list[str]:
    """Caller-supplied tags without the engine-only ones (``RESERVED_TAGS``): a
    caller must not mark its text as a lead block, a cue or a rolled-back record."""

    def reserved(tag: str) -> bool:
        # RM-91: ``gliner_topic:`` tags come only from the opt-in topic tagger
        return (
            tag in constants.RESERVED_TAGS
            or tag.startswith(TOPIC_TAG_PREFIX)
            or tag.strip().casefold().startswith(AUTHOR_PREFIX)
        )

    kept = [tag for tag in tags or [] if not reserved(tag)]
    if len(kept) != len(tags or []):
        dropped = sorted({tag for tag in tags or [] if reserved(tag)})
        _log.warning("memory.reserved_tags_dropped", namespace=ns, tags=dropped)
    return kept


async def _preflight_subject_pin(
    eng: Any, storage: RecordsStore, record: MemoryRecord, verb: str
) -> None:
    """Refuse an explicit subject binding before the caller's next WRITE side effect."""
    if not any(tag == "entity_ref" or tag.startswith(ENTITY_REF_TAG) for tag in record.tags):
        return
    if eng._entity_index is None or eng._entity_policy is None:
        raise MissingServiceError(
            "associative entity identity",
            hint="enable memories.associative with policies.entity_nodes: true",
        )
    try:
        pin = subject_pin(record, eng._entity_policy)
        if pin != "new":
            await eng._authorize_identity_change(record.namespace, verb)
        await validate_subject_pin(
            storage,
            record,
            eng._entity_policy,
            viewer_required=scope_guard.viewer_required(eng),
        )
    except ConflictError as exc:
        if isinstance(exc, PinPreconditionError):
            raise
        if PIN_INTENT_WITNESS.get() is not None or PIN_INTENT_NEW_ID.get() is not None:
            raise PinPreconditionError(str(exc)) from exc
        raise


async def _prescreen_subject_pin(eng: Any, record: MemoryRecord) -> MemoryRecord:
    """Check deterministic pin holds before an episodic intake intent is committed.

    The later write door still performs its complete, current screening. This
    precheck uses no embedding or neighbour/history query; it cannot replace
    the contextual firewall verdict. Governance may use the configured
    sensitivity decider, exactly as the write door does.
    """
    fw = eng._config().firewall
    screened = eng._redact_fields(record, fw)
    screened = await eng._govern_write(screened)
    if fw.enabled:
        verdict = (
            gates.assess_insert(eng._firewall, screened)
            if gates.gates_on(eng)
            else eng._firewall.assess(screened)
        )
        if verdict.quarantine or _static_firewall_reasons(screened, fw):
            raise ConflictError("entity_ref cannot bind a quarantined write")
    if eng._config().consent.enabled:
        await trust_consent.ensure_registry(eng)
        if trust_consent.store_denial(eng, screened) is not None:
            raise ConflictError("entity_ref cannot bind a consent-denied write")
    return cast(MemoryRecord, screened)


@dataclass(frozen=True)
class WriteOutcome:
    """What ``Engine.write_ex`` did (G8): the surviving record, the action taken,
    and a fresh per-call occurrence id."""

    record: MemoryRecord
    action: str
    occurrence_id: str


class _NeighbourBatch:
    """#63: the firewall's nearest-neighbour context for one ``ingest_messages`` call.

    ``prefetched`` holds, per content, the top-k hits of ONE batched vector query
    made before the first turn is written. Every WRITE or FORGET the namespace
    sees while the batch is open is observed (whatever task made it), so
    :meth:`neighbours` ranks those prefetched hits together with the rows written
    since, exactly the set a per-turn query would rank.
    """

    def __init__(self, namespace: str, prefetched: dict[str, list[VectorHit]]) -> None:
        self.namespace = namespace
        self.prefetched = prefetched
        self.written: dict[str, str] = {}  # record_id -> content, in write order
        self.forgotten: set[str] = set()
        self._ids: list[str] = []
        self._matrix: Any = None  # unit rows of the written vectors (float32)

    def observe(self, event: MemoryEvent) -> None:
        if event.kind is EventKind.WRITE:
            snapshot = event.payload.get("record")
            if isinstance(snapshot, dict) and snapshot.get("record_id") is not None:
                record_id = str(snapshot["record_id"])
                if record_id in self.written:
                    self._matrix = None  # a replaced row invalidates the cached rows
                self.written[record_id] = str(snapshot.get("content") or "")
                self.forgotten.discard(record_id)
        elif event.kind is EventKind.FORGET:
            record_id = str(event.payload.get("record_id"))
            self.forgotten.add(record_id)
            self.written.pop(record_id, None)
            self._matrix = None

    async def neighbours(
        self, content: str, vector: list[float], embedder: EmbeddingService, top_k: int
    ) -> list[VectorHit]:
        """Top-k cosine neighbours of ``vector`` over the prefetched and written rows."""
        written = [rid for rid in self.written if rid not in self.forgotten]
        hits = [
            hit
            for hit in self.prefetched[content]
            if hit.record_id not in self.written and hit.record_id not in self.forgotten
        ]
        if written:
            import numpy as np  # lancedb's own dependency; loaded only for batched ingest

            if self._matrix is None or written[: len(self._ids)] != self._ids:
                self._matrix, self._ids = np.zeros((0, len(vector)), dtype=np.float32), []
            fresh = written[len(self._ids) :]
            if fresh:  # rows are appended as turns are written: embed only the new ones
                rows = np.asarray(
                    await embedder.embed([self.written[rid] for rid in fresh]), dtype=np.float32
                )
                norms = np.linalg.norm(rows, axis=1, keepdims=True)
                self._matrix = np.vstack([self._matrix, rows / np.where(norms == 0, 1, norms)])
                self._ids = written
            query = np.asarray(vector, dtype=np.float32)
            norm = float(np.linalg.norm(query)) or 1.0
            scores = self._matrix @ (query / norm)
            hits.extend(
                VectorHit(record_id=rid, score=float(score))
                for rid, score in zip(written, scores, strict=True)
            )
        hits.sort(key=lambda hit: -hit.score)
        return hits[:top_k]


#: #63: the neighbour batch of the ``ingest_messages`` call running in this task.
_NEIGHBOUR_BATCH: ContextVar[_NeighbourBatch | None] = ContextVar(
    "memspine_neighbour_batch", default=None
)


def _message_sender(record: MemoryRecord) -> str | None:
    """B5: the sender namespace of a :meth:`Engine.send` message, else None."""
    if record.source.channel != "message":
        return None
    for tag in record.tags:
        if tag.startswith("from:") and tag[5:] != record.namespace:
            return tag[5:]
    return None


async def write(
    eng: Any,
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
    *,
    record_id: str | None = None,
) -> MemoryRecord:
    """Append a WRITE event through the single door; projection materializes it.

    ``record_id`` (internal, the intake ``write`` adapter): the id fixed in the intent.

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
    is "now", which keeps every existing caller unchanged.

    ``purposes`` (#50) are the read purposes the record may serve, stored as its
    ``consent_tags`` (``*`` = any); enforced only under ``consent.enforce``.

    ``reply_to`` (G27, ADR-061) names the record this one answers, in the same
    namespace (a missing, foreign or erased one is refused like a missing
    record). It is stored as a ``reply_to:<id>`` tag, so ``read.reply_links``
    can show the answered message beside a replayed reply; with associative
    memory on, a ``reply_to`` LINK (reply -> answered) is written too, unless
    either end is held or at its link budget (logged, the write stands).

    ``participants`` / ``visibility`` (I53): the speakers present (the first is the
    speaker of this record) and who may see it (``private`` | ``participants`` |
    ``owner_shared``), stored as typed ``axes.participants`` and ``visibility:<v>`` tags. They
    matter only to a read with ``viewer=``; the namespace stays the isolation boundary.
    """
    if memory_type == "episodic" and INTAKE_LANDED.get() is None:
        # ADR-090 (DS-05): a direct episodic write takes the one durable path (intent +
        # manifest before the record, outbox discovery after it). Checks that would make the
        # apply fail run first, so a committed intent is always applicable.
        from memspine.ingest import gateway

        if gateway.accepts_writes(eng):
            ns = validate_namespace(namespace)
            if valid_from is not None:
                eng._localize(valid_from)
            if reply_to is not None:
                target = await eng._require_started().get_record(reply_to)
                if (
                    target is None
                    or target.namespace != ns
                    or target.status is RecordStatus.DELETED
                ):
                    raise ConflictError(f"no such record {reply_to!r} in namespace {ns!r}")
            # ADR-106: masked before the intent is saved, not only at the write door
            fw = eng._config().firewall
            content = screen_keyed(_screen_text(content, fw)[0], attribute, fw)
            entity, attribute, extraction_hint = (
                text and _screen_text(text, fw)[0] for text in (entity, attribute, extraction_hint)
            )
            tags = tags and [_screen_text(tag, fw)[0] for tag in tags]
            return await gateway.submit_write(
                eng,
                {
                    "content": content,
                    "namespace": ns,
                    "memory_type": memory_type,
                    "source": source,
                    "pii_tier": pii_tier,
                    "actor": actor,
                    "entity": entity,
                    "attribute": attribute,
                    "group_id": group_id,
                    "tags": tags,
                    "derived_from": derived_from,
                    "valid_from": valid_from,
                    "session_id": session_id,
                    "ledger_id": ledger_id,
                    "extraction_hint": extraction_hint,
                    "parent_weights": parent_weights,
                    "purposes": purposes,
                    "reply_to": reply_to,
                    "participants": participants,
                    "visibility": visibility,
                },
            )
    if tap.enabled():
        tap.event(
            "write.received",
            memory_type=memory_type,
            actor=actor,
            chars=len(content),
            has_entity=entity is not None,
            reply=reply_to is not None,
        )
    wt = eng._write_timers  # I73: None (the default) costs one attribute read
    t_validation = perf_counter() if wt is not None else 0.0
    session_id = ledger_id if ledger_id is not None else session_id  # I9
    if visibility is not None:
        tags = [*(tags or []), visibility_tag(visibility)]
    if extraction_hint:  # G-8: rides as a tag; extract_graph passes it to the prompt
        tags = [*(tags or []), constants.EXTRACTION_HINT_PREFIX + extraction_hint.strip()]
    storage = eng._require_started()
    ns = validate_namespace(namespace)
    if reply_to is not None:
        target = await storage.get_record(reply_to)
        if target is None or target.namespace != ns or target.status is RecordStatus.DELETED:
            if source is not None and source.message and source.message.get("reply_to"):
                from memspine.ingest.message_parent import ReplyParentUnavailable

                raise ReplyParentUnavailable("reply parent is unavailable")
            raise ConflictError(f"no such record {reply_to!r} in namespace {ns!r}")
        tags = [*(tags or []), f"{constants.REPLY_TO_PREFIX}{reply_to}"]
    # SEC-H1/ADR-018: the "shared" type is engine-internal bookkeeping
    # (grants + subscriptions carry authorization state). A public write of
    # it would forge a live grant — parse_grant only checks shape, so a
    # crafted content='{"grant":...}' would bypass grant()'s scope/self-grant/
    # supersession guards. Grants come ONLY from grant()/subscribe(), which
    # build the record and go through _write_locked directly.
    if memory_type == "shared":
        raise ConflictError("memory_type 'shared' is engine-internal — use grant()/subscribe()")
    source = source or SourceInfo(role=actor)
    tags = _caller_tags(tags, ns)
    if wt is not None:
        wt.record("validation", perf_counter() - t_validation)
    if memory_type == "episodic" and eng._memory_policy(eng._config(), "episodic").get(
        "subject_tagging"
    ):
        # W8 (plan v3.2): the speaker of a "Name: text" turn becomes a tag.
        speaker = speaker_of(content)
        if speaker and f"{SPEAKER_PREFIX}{speaker}" not in (tags or []):
            tags = [*(tags or []), f"{SPEAKER_PREFIX}{speaker}"]
    if memory_type == "episodic":
        opts = eng._perspective_options()
        if opts.on:  # I39: speaker / addressee / subject / stance tags; content untouched
            tags = await eng._annotate_perspective(ns, content, source.role, tags, opts, valid_from)
    # RM-91 (d) / RM-106: opt-in topic tags; off unless ``model.extraction.topic`` is set
    # and a tagger is attached. A failing tagger is logged and never blocks the write.
    tagger = topic_hook(eng._config(), getattr(eng, "_topic_tagger", None))
    if tagger is not None:
        tags = [*(tags or []), *await atopic_tags(content, tagger)]
    implicit = eng._consume_reads(ns, session_id)
    parents = list(dict.fromkeys([*(derived_from or []), *implicit]))
    if parents:
        source = source.model_copy(update={"parents": parents})
    record = MemoryRecord(
        record_id=record_id or new_record_id(),
        namespace=ns,
        memory_type=memory_type,
        content=content,
        source=source,
        pii_tier=pii_tier,
        entity=entity,
        attribute=attribute,
        group_id=group_id,
        tags=tags or [],
        consent_tags=list(dict.fromkeys(purposes or [])),
    )
    if participants:
        record = record.model_copy(
            update={
                "axes": record.axes.model_copy(
                    update={"participants": list(dict.fromkeys(participants))}
                )
            }
        )
    if memory_type == "episodic" and "spk:assistant" in record.tags:
        state = eng._persp_state.get(ns)
        if state is not None:  # I47: the turn the next user turn may acknowledge
            state["assistant"] = (record.record_id, content[:600])
    if valid_from is not None:
        stamp = eng._localize(valid_from)
        record = record.model_copy(
            update={"valid_from": stamp, **turn_times(stamp, record.source.message)}
        )
    elif eng._config().read.skip_defaulted_dates:
        # I7: the event time is the write clock, not the source's; date renders skip it.
        record = record.model_copy(update={"tags": [*record.tags, constants.UNDATED_TAG]})
    pending_stamp = PENDING_STAMP.get()
    if pending_stamp is not None and memory_type == "episodic":  # W2-02: write.stamping
        record = apply_stamp(record, pending_stamp)
    pending_role = role_wiring.PENDING_ROLE.get()
    if pending_role is not None and memory_type == "episodic":  # W2-03: write.role_policy
        record = role_wiring.apply_role(record, pending_role)
    trust_cap = await eng._parent_trust_cap(ns, record.source.parents)
    if trust_cap is not None and parent_weights:
        # B1 weighted lineage: a parent of weight w contributes
        # w*view + (1-w)*base, so strong edges (w=1) keep the full MTI-D and
        # the radius; weak edges (e.g. retrieved but barely used) drain less.
        base = eng._firewall.policy.trust_at_write(record.source)
        weighted = []
        for parent_id, view in zip(record.source.parents, trust_cap, strict=False):
            w = min(1.0, max(0.0, parent_weights.get(parent_id, 1.0)))
            weighted.append(w * view + (1.0 - w) * base)
        trust_cap = weighted
    if implicit:
        # B0: the view trust the session SAW at read time also caps the write
        # (a record's trust may have dropped since; never raise it back).
        trust_cap = [*(trust_cap or []), *implicit.values()]
    # One writer per namespace: the firewall's context reads, the write,
    # and corroboration form one unit racing writers must not interleave.
    async with eng._write_locks.setdefault(ns, asyncio.Lock()):
        if reply_to is not None and source.message and source.message.get("reply_to"):
            from memspine.ingest.message_parent import require_stored_parent

            await require_stored_parent(
                storage, ns, str(source.message["reply_to"]), reply_to, actor
            )
        written, action = await eng._write_locked_ex(
            storage, ns, record, memory_type, actor, trust_cap=trust_cap
        )
    eng._last_write_action = action
    if eng._sessions_horizon is not None and memory_type == "episodic":
        await eng._reopen_session(storage, ns, session_of(record))
    if reply_to is not None:
        await eng._link_reply(ns, written, reply_to)
    if eng._windows is not None and memory_type == "episodic" and action == "added":
        try:  # W1: the turn joins the open window; never fails the write
            await eng._windows.observe(written, session_of(written))
        except Exception as exc:
            # ADR-090 (DS-05): every episodic write is a committed intake intent, so with
            # the durable outbox its manifest is discovered and the turn replayed.
            _log.warning("window.observe_failed", namespace=ns, error=redact_error(exc))
    return written  # type: ignore[no-any-return]  # CI-GREEN: pre-existing typing debt


async def _link_reply(eng: Any, ns: str, written: MemoryRecord, reply_to: str) -> None:
    """G27: the ``reply_to`` LINK beside the tag, when associative memory is on.
    A held endpoint or a full link budget skips it (the tag still links them)."""
    if eng._associative is None or written.quarantined or written.record_id == reply_to:
        return
    try:
        async with eng._write_locks.setdefault(ns, asyncio.Lock()):
            await eng._associative.link(
                ns,
                written.record_id,
                reply_to,
                rel=constants.REPLY_TO_REL,
                weight=max(0.01, min(1.0, written.trust)),
                reason="reply_to",
                actor="system",
            )
    except ConflictError as exc:
        _log.warning("memory.reply_link_skipped", namespace=ns, error=str(exc))


async def write_ex(eng: Any, content: str, **kwargs: Any) -> WriteOutcome:
    """``write`` that also reports what happened (G8).

    ``action`` is ``added`` | ``merged`` | ``updated`` | ``rejected`` |
    ``quarantined``. On ``merged`` the returned record is the KEPT record
    (its id predates this call) — a caller tracking lineage must alias its
    occurrence to that id instead of assuming a fresh record.
    ``occurrence_id`` is fresh per call, so two identical deposits remain
    distinguishable in the caller's own bookkeeping.
    """
    record = await eng.write(content, **kwargs)
    # Safe without a lock: ``write`` sets the action and returns with no
    # await in between, so no other task can run before it is read here.
    action = eng._last_write_action
    return WriteOutcome(record=record, action=action, occurrence_id=new_record_id())


async def apply_messages(
    eng: Any,
    messages: Sequence[Mapping[str, str]],
    namespace: str = "default",
    actor: str = "user",
    session_id: str | None = None,
    channel: str = "messages",
    group_id: str | None = None,
    tags: list[str] | None = None,
    valid_from: datetime | None = None,
) -> list[MemoryRecord]:
    """Internal gateway apply sink; never a second public ingestion path."""
    contents = eng._depositable_contents(messages)
    tap.event(
        "write.messages.received",
        turns=len(messages),
        depositable=len(contents),
        session=session_id,
        channel=channel,
    )
    await eng._prewarm_embeddings(contents)
    if eng._config().write.index_view:  # R14-INDEXVIEW: the vectors the projector will ask for
        await eng._prewarm_embeddings(_index_view_texts(eng, messages, valid_from))
    elif eng._config().write.index_sender:  # ADR-109
        await eng._prewarm_embeddings(_sender_texts(eng, messages))
    batch = await eng._prefetch_neighbours(validate_namespace(namespace), contents)
    if batch is None:
        async with eng._projection_batch():
            return await eng._write_turns(  # type: ignore[no-any-return]  # CI-GREEN: pre-existing typing debt
                messages, namespace, actor, session_id, channel, group_id, tags, valid_from
            )
    open_batches = eng._neighbour_batches.setdefault(batch.namespace, [])
    open_batches.append(batch)
    token = _NEIGHBOUR_BATCH.set(batch)
    try:
        async with eng._projection_batch():
            return await eng._write_turns(  # type: ignore[no-any-return]  # CI-GREEN: pre-existing typing debt
                messages, namespace, actor, session_id, channel, group_id, tags, valid_from
            )
    finally:
        _NEIGHBOUR_BATCH.reset(token)
        open_batches.remove(batch)
        if not open_batches:
            del eng._neighbour_batches[batch.namespace]


async def _prefetch_neighbours(
    eng: Any, ns: str, contents: Sequence[str]
) -> _NeighbourBatch | None:
    """#63: the firewall's neighbour query for every turn, as one batched
    vector search (in chunks of ``model.embedding.batch_size``) before the first
    write. None (per-turn queries) below two distinct contents, with the
    firewall off, or when the vector store has no batched query."""
    query_many = getattr(eng._vector, "query_many", None)
    unique = list(dict.fromkeys(contents))
    if (
        len(unique) < 2
        or eng._embedder is None
        or not callable(query_many)
        or not eng._config().firewall.enabled
    ):
        return None
    prefetched: dict[str, list[VectorHit]] = {}
    # Enough rows that the nearest non-held ones are always among them (rows
    # held later in the batch are written ones, which are scored separately).
    top_k = constants.ANOMALY_MIN_NEIGHBOURS + await eng._require_started().count_quarantined(ns)
    size = eng._config().model.embedding.batch_size
    for start in range(0, len(unique), size):
        chunk = unique[start : start + size]
        vectors = await eng._embedder.embed(chunk)
        results = await query_many(
            ns,
            vectors,
            embedder_id=eng._embedder.embedder_id,
            top_k=top_k,
        )
        prefetched.update(zip(chunk, results, strict=True))
    return _NeighbourBatch(ns, prefetched)


async def _write_turns(
    eng: Any,
    messages: Sequence[Mapping[str, Any]],
    namespace: str,
    actor: str,
    session_id: str | None,
    channel: str,
    group_id: str | None,
    tags: list[str] | None,
    valid_from: datetime | None,
) -> list[MemoryRecord]:
    """Private Engine hook delegating the per-turn loop to its own module."""
    from memspine.ingest.message_apply import apply_turns

    return await apply_turns(
        eng, messages, namespace, actor, session_id, channel, group_id, tags, valid_from
    )


def _index_view_texts(
    eng: Any, messages: Sequence[Mapping[str, str]], valid_from: datetime | None
) -> list[str]:
    """R14-INDEXVIEW: the index texts the projectors will embed (for the up-front batch)."""
    texts: list[str] = []
    prefixes = _index_view_prefixes(eng, messages, valid_from)
    for turn, prefix in zip(messages, prefixes, strict=False):
        if not prefix:
            continue
        try:
            body = _screen_text(_turn_content(turn), eng._config().firewall)[0]
        except (KeyError, TypeError):
            continue
        texts.append(compose_index_text(prefix, body) or body)
    return texts


def _sender_texts(eng: Any, messages: Sequence[Mapping[str, Any]]) -> list[str]:
    """ADR-109: the search texts the projectors will embed (for the up-front batch). A text that
    differs from the one made of the stored record costs one more embedding, nothing else."""
    texts: list[str] = []
    for turn in messages:
        try:
            body = _screen_text(_turn_content(turn), eng._config().firewall)[0]
        except (KeyError, TypeError):
            continue
        texts.append(spoken(person_label(turn.get("name") or turn.get("speaker")), body))
    return texts


def _localize(eng: Any, value: datetime) -> datetime:
    """ADR-090 (DS-08): an aware datetime is returned as is. A naive one has no resolved
    instant and no zone is guessed, so it is refused with a clear error."""
    if value.tzinfo is not None and value.utcoffset() is not None:
        return value
    tap.event("write.time.parsed", anchored=False, unknown_tz=True)
    raise ValueError(
        f"naive datetime {value.isoformat()!r} has no timezone: pass an aware datetime "
        "(a message created_at without an offset is kept as civil source text instead)"
    )


def _event_time(eng: Any, value: object) -> datetime | None:
    """ADR-090 (DS-08): an aware datetime, or ISO-8601 text with an offset -> that instant.
    A naive or date-only value is civil source text with no resolved instant: None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value))
        except ValueError:
            return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _sequenced(eng: Any, namespace: str, session_id: str, stamp: datetime) -> datetime:
    """F5 (``read.session_sequence``): the n-th write of one session at the same event
    time is stored ``n`` microseconds later, so ties keep write order."""
    key = (namespace, session_id, stamp)
    tick = eng._session_ticks.get(key, 0)
    eng._session_ticks[key] = tick + 1
    return stamp + timedelta(microseconds=tick)


def _depositable_contents(eng: Any, messages: Sequence[Mapping[str, str]]) -> list[str]:
    """The contents ``ingest_messages`` will send through the door, as the
    firewall will see them (role/recall skips applied, secrets redacted).

    Malformed turns are left out here; the write loop raises on them exactly
    as it did before batching existed."""
    fw = eng._config().firewall
    contents: list[str] = []
    for turn in messages:
        try:
            role = turn["role"]
            content = _turn_content(turn)
        except (KeyError, TypeError):
            continue
        if role in fw.skip_message_roles:
            continue
        if fw.skip_injected_recall and _looks_like_recall(content):
            continue
        contents.append(_screen_text(content, fw)[0])
    return contents


async def _prewarm_embeddings(eng: Any, texts: Sequence[str]) -> None:
    """G9: embed a batch of contents in chunked calls so the per-record
    write path finds every vector in the embedding cache (E3).

    Below two distinct texts this does nothing, so a single write makes
    the same embedding calls it always has."""
    if eng._embedder is None or eng._vector is None:
        return
    unique = list(dict.fromkeys(texts))
    if len(unique) < 2:
        return
    size = eng._config().model.embedding.batch_size
    for start in range(0, len(unique), size):
        await eng._embedder.embed(unique[start : start + size])


async def write_episode(
    eng: Any,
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
    session_id = fingerprint_payload({"episode": [str(turn) for turn in messages]})
    episode_messages: list[dict[str, Any]] = []
    for i, turn in enumerate(messages):
        item = dict(turn)
        if item.get("message_id") is None:
            item["message_id"] = fingerprint_payload({"episode": session_id, "index": i})
        episode_messages.append(item)
    conversation_id = next(
        (str(turn["conversation_id"]) for turn in episode_messages if turn.get("conversation_id")),
        session_id,
    )
    return await eng.ingest_messages(  # type: ignore[no-any-return]  # CI-GREEN: pre-existing typing debt
        episode_messages,
        namespace=namespace,
        actor=actor,
        session_id=session_id,
        channel=channel,
        group_id=session_id,
        tags=tags,
        conversation_id=conversation_id,
    )


async def _write_locked(
    eng: Any,
    storage: RecordsStore,
    ns: str,
    record: MemoryRecord,
    memory_type: str,
    actor: str,
    trust_cap: list[float] | None = None,
) -> MemoryRecord:
    written, _ = await eng._write_locked_ex(storage, ns, record, memory_type, actor, trust_cap)
    return written  # type: ignore[no-any-return]  # CI-GREEN: pre-existing typing debt


async def _write_locked_ex(
    eng: Any,
    storage: RecordsStore,
    ns: str,
    record: MemoryRecord,
    memory_type: str,
    actor: str,
    trust_cap: list[float] | None = None,
) -> tuple[MemoryRecord, str]:
    record = await _stamp_derived_times(storage, record)
    record = _stamp_covers_seq(record)
    record, verdict = await eng._screen_write(record, trust_cap)
    await _preflight_subject_pin(eng, storage, record, "write")
    if verdict.quarantine:
        # Quarantined content is stored inert: no dedup merging, no
        # conflict-ladder participation, no retrieval surface — but the
        # write IS recorded (audit + later corroboration need it).
        await eng._append_and_project(
            MemoryEvent(
                kind=EventKind.WRITE,
                namespace=ns,
                actor=actor,
                payload={
                    "record": record.model_dump(mode="json"),
                    "firewall": {"reasons": verdict.reasons},
                },
            )
        )
        _log.warning(
            "memory.quarantined",
            namespace=ns,
            record_id=record.record_id,
            reasons=verdict.reasons,
        )
        tap.event("write.quarantine", id=record.record_id, reasons=_codes(verdict.reasons))
        if (
            eng._procedural is not None
            and record.attribute != "lesson"
            and eng._procedural_policy().get("quarantine_lesson")
        ):
            await eng._quarantine_lesson(storage, ns, record, verdict.reasons)  # N24
        _tap_deposit(record, memory_type, "quarantined")
        return record, "quarantined"
    written, action = await eng._write_screened(storage, ns, record, memory_type, actor)
    _tap_deposit(written, memory_type, action)
    return written, action


def _stamp_covers_seq(record: MemoryRecord) -> MemoryRecord:
    """O4-01b: a record written inside a derivation (``offline.budget``) says how much of its
    namespace it covers. Fills only unset; outside a derivation nothing changes."""
    marks = COVERS_SEQ.get()
    if marks is None or record.fingerprint.covers_seq is not None:
        return record
    seq = marks.get(record.namespace)
    if seq is None:
        return record
    fp = record.fingerprint.model_copy(update={"covers_seq": seq})
    return record.model_copy(update={"fingerprint": fp})


async def _stamp_derived_times(storage: RecordsStore, record: MemoryRecord) -> MemoryRecord:
    """F-02b: a derived record inherits ``source_at`` from its earliest dated parent; window-derived
    records say their event time is the window start (basis ``inferred``). Fills only unset."""
    if record.source_at is not None or not record.source.parents:
        return record
    found = [await storage.get_record(p) for p in record.source.parents]
    parents = [r for r in found if r is not None]
    update = {
        k: v
        for k, v in derived_times(
            channel=record.source.channel,
            tags=record.tags,
            valid_from=record.valid_from,
            parents=parents,
        ).items()
        if k not in record.model_fields_set
    }
    return record.model_copy(update=update) if update else record


def _tap_deposit(record: MemoryRecord, memory_type: str, action: str) -> None:
    """WT-02: the door's outcome (added / merged / updated / superseded / rejected / quarantined)."""
    if not tap.enabled():
        return
    tap.event(
        "write.deposit",
        id=record.record_id,
        memory_type=memory_type,
        action=action,
        trust=record.trust,
        parents=len(record.source.parents),
    )
    if action == "rejected":
        tap.event("write.rejected", id=record.record_id, reason="write_door")


async def _write_screened(
    eng: Any,
    storage: RecordsStore,
    ns: str,
    record: MemoryRecord,
    memory_type: str,
    actor: str,
) -> tuple[MemoryRecord, str]:
    """The door after an admitting firewall verdict: cue, semantic or plain WRITE."""
    if tap.enabled():
        route = (
            "cue"
            if CUE_TAG in record.tags
            else "semantic_pipeline"
            if memory_type == "semantic" and eng._semantic is not None
            else "plain"
        )
        tap.event("write.route", id=record.record_id, memory_type=memory_type, route=route)
    if CUE_TAG in record.tags:
        # R2-1: a cue is a retrieval key, not a fact. It skips dedup, entity
        # extraction and the M4 ladder (an extracted key would let the cue
        # archive the very fact it points at), and it corroborates nothing.
        await eng._append_and_project(
            MemoryEvent(
                kind=EventKind.WRITE,
                namespace=ns,
                actor=actor,
                payload={"record": record.model_dump(mode="json")},
            )
        )
        _log.info(EVENT_WRITE, namespace=ns, record_id=record.record_id, cue=True)
        return record, "added"

    # Semantic writes run the full M5/M4 pipeline (dedup → entities →
    # conflict); every other type is a plain WRITE through the door.
    if memory_type == "semantic" and eng._semantic is not None:
        result = await eng._semantic.write(record)
        _log.info(
            EVENT_WRITE,
            namespace=ns,
            record_id=result.record.record_id,
            action=result.action,
        )
        await eng._corroborate(ns, result.record)
        await eng._evolve_links(ns, result.record)
        return result.record, result.action

    payload: dict[str, Any] = {"record": record.model_dump(mode="json")}
    index_prefix = PENDING_INDEX_PREFIX.get()
    if index_prefix and memory_type == "episodic":  # R14-INDEXVIEW: embed/BM25 text only
        payload["index_text"] = compose_index_text(index_prefix, record.content)
        tap.event("write.index_view.text", id=record.record_id, extra=len(index_prefix.split()))
    event = MemoryEvent(kind=EventKind.WRITE, namespace=ns, actor=actor, payload=payload)
    await eng._append_and_project(event)
    _log.info(EVENT_WRITE, namespace=ns, record_id=record.record_id)
    await eng._corroborate(ns, record)
    await eng._evolve_links(ns, record)

    # Working memory keeps its hot window bounded (M13.1): overflow pages
    # out to episodic via DECAY_TRANSITION events through the same door.
    if memory_type == "working" and eng._working is not None:
        active = await storage.list_records(ns, "working")
        await eng._working.enforce(ns, active)
    return record, "added"
