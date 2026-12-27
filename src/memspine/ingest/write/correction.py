"""Correcting a stored record by hand."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from typing import Any

from memspine.config import constants
from memspine.core.correction import Correction
from memspine.exceptions import ConflictError
from memspine.ingest.write.corrected_claim import corrected_claim
from memspine.ingest.write.editing import _merge_correction_tags, edit_message
from memspine.ingest.write.screening import _screen_text
from memspine.ingest.write.writing import _preflight_subject_pin
from memspine.memories.associative.entities import ENTITY_REF_TAG
from memspine.models.encoders.query.shape import content_words
from memspine.observability.logging import EVENT_WRITE, get_logger
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import MemoryRecord, RecordStatus, SourceInfo
from memspine.store.scope import validate_namespace
from memspine.store.visibility_policy import AUTHOR_PREFIX, written_by
from memspine.trust.visibility import ACTING_AS, own_facts, record_authors

_log = get_logger(__name__)


async def _message_id(storage: Any, ns: str, record_id: str) -> str | None:
    """The id of the message this live record is, when it is one: its text is then edited, so
    its facts follow (ADR-107)."""
    record = await storage.get_record(record_id)
    if (
        record is None
        or record.namespace != ns
        or record.memory_type != "episodic"
        or record.source.parents
        or record.status is not RecordStatus.ACTIVATED
        or not isinstance(record.source.message, dict)
    ):
        return None
    message_id = record.source.message.get("message_id")
    return message_id if isinstance(message_id, str) and message_id else None


async def correct(
    eng: Any,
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

    A message is edited (:func:`edit_message`): it keeps its own source, so ``source`` is not used.
    """
    storage = eng._require_started()
    ns = validate_namespace(namespace)
    reason = _screen_text(reason, eng._config().firewall)[0]
    if isinstance(target, str) and (message_id := await _message_id(storage, ns, target)):
        return await edit_message(
            eng, message_id, new_value, namespace=ns, actor=actor, reason=reason, tags=tags
        )
    async with eng._write_locks.setdefault(ns, asyncio.Lock()):
        if isinstance(target, tuple):
            entity, attribute = target
            existing = await storage.find_active_fact(ns, entity, attribute)
            if (who := ACTING_AS.get()) is not None:
                own = await own_facts(storage, ns, entity, attribute, who)
                existing = own[0] if own else existing
            if existing is None:
                raise ConflictError(f"no current fact {entity}.{attribute} in namespace {ns!r}")
        else:
            existing = await storage.get_record(target)
            if existing is None or existing.namespace != ns:
                raise ConflictError(f"no such record {target!r} in namespace {ns!r}")
        if existing.status is not RecordStatus.ACTIVATED or existing.quarantined:
            raise ConflictError(f"record {existing.record_id} is not live — nothing to correct")
        if existing.memory_type == "shared":
            raise ConflictError("memory_type 'shared' is engine-internal — use grant()")
        authors = await record_authors(storage, existing)
        kept = _merge_correction_tags(existing.tags, tags, ns)
        if not written_by(kept):  # it stays its authors', all of them
            kept.extend(f"{AUTHOR_PREFIX}{name}" for name in sorted(authors))
        now = eng._clock()
        src = source or SourceInfo(role=actor, channel="correction")
        incoming = MemoryRecord(
            namespace=ns,
            memory_type=existing.memory_type,
            content=new_value,
            source=src,
            entity=existing.entity,
            attribute=existing.attribute,
            group_id=existing.group_id,
            tags=kept,
            pii_tier=existing.pii_tier,
            consent_tags=list(existing.consent_tags),
            axes=existing.axes,  # ADR-106: a correction keeps the audience of what it corrects
            valid_from=now,
            recorded_at=now,
        )
        incoming, verdict = await eng._screen_write(incoming, None)
        incoming = corrected_claim(existing, incoming)
        await _preflight_subject_pin(eng, storage, incoming, "correct")
        correction = {"supersedes": existing.record_id, "actor": actor, "reason": reason}
        if verdict.quarantine:
            await eng._append_and_project(
                MemoryEvent(
                    kind=EventKind.WRITE,
                    namespace=ns,
                    actor=actor,
                    payload={
                        "record": incoming.model_dump(mode="json"),
                        "firewall": {"reasons": verdict.reasons},
                        "correction": correction,
                    },
                )
            )
            _log.warning(
                "memory.correction_quarantined",
                namespace=ns,
                record_id=incoming.record_id,
                reasons=verdict.reasons,
            )
            return incoming
        closed = existing.model_copy(
            update={
                "valid_to": now,
                "superseded_at": now,
                "status": RecordStatus.ARCHIVED,
                "evolve_to": incoming.record_id,
                # This archival WRITE closes the old mention. Its previous pin
                # remains in the original event; it is not a fresh binding request.
                "tags": [
                    t
                    for t in existing.tags
                    if t != "disputed" and t != "entity_ref" and not t.startswith(ENTITY_REF_TAG)
                ],
            }
        )
        await eng._append_and_project(
            MemoryEvent(
                kind=EventKind.WRITE,
                namespace=ns,
                actor=actor,
                payload={"record": closed.model_dump(mode="json"), "correction": correction},
            )
        )
        await eng._append_and_project(
            MemoryEvent(
                kind=EventKind.WRITE,
                namespace=ns,
                actor=actor,
                payload={"record": incoming.model_dump(mode="json"), "correction": correction},
            )
        )
        if eng._semantic is not None and existing.memory_type == "semantic":
            await eng._semantic._clear_dispute(existing, keep={existing.record_id})
            eng._semantic.invalidate_index(ns)
    _log.info(
        EVENT_WRITE,
        namespace=ns,
        record_id=incoming.record_id,
        corrected=existing.record_id,
    )
    await eng._audit_action(
        "correct",
        ns,
        [existing.record_id, incoming.record_id],
        actor=actor,
        reason=reason or None,
    )
    return incoming


async def _apply_correction(
    eng: Any,
    ns: str,
    turn: MemoryRecord,
    correction: Correction,
    recent: Sequence[MemoryRecord],
) -> MemoryRecord | None:
    """W17d: act on a detected user correction.

    The target is the live keyed semantic fact with the highest word overlap
    on the negated span (or, without one, on the latest assistant turn within
    ``CORRECTION_LOOKBACK_TURNS``), when it reaches ``CORRECTION_MIN_OVERLAP``.
    With a replacement the fact is superseded on its key (the M4 ladder);
    without one it is retracted. With lessons on, a lesson records the
    correction so a later, different task retrieves it. Returns the new
    record (supersede or retraction) or None when no target qualified."""
    span = correction.negated
    if span is None:
        claims = [r for r in recent[-constants.CORRECTION_LOOKBACK_TURNS :]]
        claims = [r for r in claims if r.source.role == "assistant"]
        span = claims[-1].content if claims else None
    if not span:
        return None
    wanted = content_words(span)
    best: tuple[float, MemoryRecord] | None = None
    for fact in await eng._records(ns, "semantic"):
        if (
            fact.entity is None
            or fact.status is not RecordStatus.ACTIVATED
            or fact.quarantined
            or "retract" in fact.tags
        ):
            continue
        words = content_words(fact.content)
        if not words or not wanted:
            continue
        base = wanted if correction.negated else words
        overlap = len(wanted & words) / len(base)
        if best is None or overlap > best[0]:
            best = (overlap, fact)
    if best is None or best[0] < constants.CORRECTION_MIN_OVERLAP:
        return None
    fact = best[1]
    source = SourceInfo(role="user", channel="correction")
    if correction.replacement:
        content = correction.replacement
        if correction.negated:
            pattern = re.compile(re.escape(correction.negated), re.IGNORECASE)
            if pattern.search(fact.content):
                content = pattern.sub(correction.replacement, fact.content, count=1)
        written = await eng.write(
            content,
            namespace=ns,
            memory_type="semantic",
            source=source,
            entity=fact.entity,
            attribute=fact.attribute,
            group_id=turn.group_id,
            derived_from=[turn.record_id],
        )
    else:
        assert fact.entity is not None
        written = await eng.retract(
            fact.entity,
            fact.attribute or "",
            namespace=ns,
            reason="user correction",
            source=source.model_copy(update={"parents": [turn.record_id]}),
        )
    if eng._procedural is not None and eng._procedural_policy().get("lessons"):
        await eng.record_outcome(
            f"{fact.entity} {fact.attribute or ''}".strip(),
            "failure",
            namespace=ns,
            action=f"stated {fact.content}",
            error="the user corrected it",
            next_action=f"state {correction.replacement}" if correction.replacement else None,
            derived_from=[turn.record_id],
            actor="user",
        )
    return written  # type: ignore[no-any-return]  # CI-GREEN: pre-existing typing debt
