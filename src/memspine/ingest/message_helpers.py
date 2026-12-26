"""Shared helpers and task-local state for the canonical message write path.

This module is deliberately independent of ``ingest.write`` so the apply loop can
be imported without a cycle while both paths keep using the same ContextVars.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from memspine.config import constants
from memspine.ingest.index_view import PENDING_INDEX_PREFIX, plan_prefixes  # noqa: F401
from memspine.ingest.stamping import (
    ASSENT_TAG_PREFIX,
    PENDING_STAMP,  # noqa: F401
    PEOPLE_ROLES,
    ConversationStamper,
    PendingStamp,
    participants_of_call,
)
from memspine.observability import tap
from memspine.read.pipeline import scope_guard
from memspine.store.scope import validate_namespace
from memspine.store.visibility_policy import visibility_of

_RECALL_MARKERS = (
    constants.UNTRUSTED_NOTE_MARKER,
    constants.CURRENT_STATE_MARKER,
    constants.HISTORY_MARKER,
    constants.DISPUTED_MARKER,
    constants.INSTRUCTION_FLAG_MARKER,
    constants.TIMELINE_MARKER,
    constants.STANDING_MARKER,
    constants.CLAIM_MARKER,
    constants.CARDS_MARKER,
    constants.PROFILE_MARKER,
    constants.COUNT_MARKER,
)

INTAKE_LANDED: ContextVar[dict[str, str] | None] = ContextVar("intake_landed", default=None)


def _looks_like_recall(content: str) -> bool:
    return any(marker in content for marker in _RECALL_MARKERS)


def _reply_target(turn: Mapping[str, Any], index: int, written: Mapping[int, str]) -> str | None:
    """Resolve a write-door reply to a record id."""
    raw: object = turn.get("reply_to")
    if raw is None:
        return None
    if isinstance(raw, str) and raw:
        return raw
    if isinstance(raw, int) and not isinstance(raw, bool) and 0 <= raw < index:
        parent = written.get(raw)
        if parent is None and turn.get("_message_envelope") is not None:
            from memspine.ingest.message_parent import ReplyParentUnavailable

            raise ReplyParentUnavailable("reply parent is unavailable")
        return parent
    raise ValueError(
        f"messages[{index}]['reply_to'] must be a record id or the index of an earlier message"
    )


def _speaker_of(turn: Mapping[str, Any]) -> str:
    return str(turn.get("speaker") or turn.get("name") or turn.get("role") or "")


def _turn_content(turn: Mapping[str, Any]) -> str:
    content = turn["content"]
    caption = turn.get("caption")
    return f"{content} [image: {caption}]".strip() if caption else content


def deterministic_skip_reason(
    turn: Mapping[str, Any],
    *,
    skip_roles: Collection[str],
    skip_injected_recall: bool,
    role_policy: bool,
) -> str | None:
    """Whether this raw turn is known to have no record before or during apply.

    Role policy retains raw turns even when their role or echo is excluded from
    derivation. Reuse this predicate at acceptance, apply, and crash recovery.
    """
    if role_policy:
        return None
    if turn.get("role") in skip_roles:
        return "role"
    if skip_injected_recall and _looks_like_recall(_turn_content(turn)):
        return "injected_recall"
    return None


def _index_view_prefixes(
    eng: Any, messages: Sequence[Mapping[str, Any]], valid_from: datetime | None
) -> list[str]:
    """R14-INDEXVIEW: one index prefix per turn (empty when the feature is off)."""
    wcfg = eng._config().write
    if not wcfg.index_view:
        return []

    def stamp_of(turn: Mapping[str, Any]) -> datetime | None:
        value = turn.get("timestamp")
        if isinstance(value, datetime):
            return value
        if value is not None:
            try:
                return datetime.fromisoformat(str(value))
            except ValueError:
                return None
        # ADR-090: a turn with civil (unresolved) source time gets no date words
        return None if "created_at" in turn else valid_from

    prefixes = plan_prefixes(
        [t if isinstance(t, Mapping) else {} for t in messages],
        speaker_of=_speaker_of,
        stamp_of=stamp_of,
        content_of=_turn_content,
        max_extra_tokens=wcfg.index_view_max_extra_tokens,
        elliptical_threshold=wcfg.index_view_elliptical_threshold,
        elliptical_max_words=wcfg.index_view_elliptical_max_words,
        carry=wcfg.index_view_carry,
    )
    tap.event(
        "write.index_view.plan",
        turns=len(prefixes),
        prefixed=sum(1 for p in prefixes if p),
        extra_tokens=sum(len(p.split()) for p in prefixes),
    )
    return prefixes


def _stamp_turn(
    eng: Any,
    conv: ConversationStamper,
    index: int,
    turn: Mapping[str, Any],
    role: str,
    content: str,
    session_tags_on: bool,
) -> PendingStamp:
    pending = conv.turn(index, turn, content, recorded_at=datetime.now(UTC))
    st = pending.stamped
    extra: list[str] = []
    verdict, proposal_id = conv.assent_for(role, content)
    if verdict is not None:
        if tap.enabled():
            tap.event(
                "write.stamp.assent",
                turn=index,
                kind=verdict.kind,
                binds=verdict.binds,
                matched=list(verdict.matched),
                reasons=list(verdict.reasons),
                proposal=proposal_id,
            )
        if verdict.confirms and proposal_id is not None:
            extra.append(f"{ASSENT_TAG_PREFIX}{proposal_id}")
    if tap.enabled():
        tap.event(
            "write.stamp.turn",
            turn=index,
            role=role,
            src_class=st.src_class,
            spk=st.spk,
            addr=st.addr,
            participants=len(st.participants),
            source_tz=st.source_tz,
            tz_unknown=st.tz_unknown,
            precision=st.precision,
            dated=st.source_at is not None,
            flags=list(st.flags),
        )
    return PendingStamp(st, tuple(extra))


async def _conversation_people(
    eng: Any, namespace: str, session_id: str | None, messages: Sequence[Any]
) -> tuple[str, ...]:
    """ADR-106: the people who have spoken in this conversation, up to and including this call.

    They are the audience of its messages, so a reply that arrives in a call of its own still
    belongs to the person it answers. Earlier speakers come from the stored turns once per
    conversation and engine; someone who joined through another process is missed until then,
    which shows them less, never more."""
    turns = [
        t
        for t in messages
        if isinstance(t, Mapping) and str(t.get("session_id") or session_id or "") == session_id
    ]
    here = participants_of_call(turns)
    if not session_id:
        return tuple(here)
    ns = validate_namespace(namespace)
    known = eng._session_people.get((ns, session_id))
    if known is None:
        earlier = await eng._require_started().list_session_records(
            ns, session_id, sorted(PEOPLE_ROLES)
        )
        known = tuple(dict.fromkeys(r.axes.speaker for r in earlier if r.axes.speaker))
    people = tuple(dict.fromkeys((*known, *here)))
    if len(eng._session_people) >= constants.SESSION_PEOPLE_CACHE:
        eng._session_people.clear()
    eng._session_people[(ns, session_id)] = people
    return people


async def _private_owner(
    eng: Any,
    namespace: str,
    session_id: str | None,
    turn: Mapping[str, Any],
    role: str,
    answered: str | None,
) -> str | None:
    """ADR-106: whose private message this is, when its speaker does not say: ``""`` when nobody
    can be named (then no viewer sees it), None when the turn is not private.

    A private turn of the assistant belongs to the person it is addressed to. A reply of the
    assistant to a private message is private too, even without a mark of its own."""
    marked = turn.get("visibility")
    named = turn.get("speaker") or turn.get("name")
    if role in PEOPLE_ROLES:
        return "" if marked == "private" and not named else None
    if marked not in (None, "private"):
        return None
    if marked and isinstance(to := turn.get("addressee"), str) and to.strip():
        return to
    storage = eng._require_started()
    before = await storage.get_record(answered) if answered else None
    if before is None and session_id:
        said = await storage.list_session_records(
            validate_namespace(namespace), session_id, sorted(PEOPLE_ROLES)
        )
        before = max(said, key=lambda r: (r.valid_from, r.recorded_at), default=None)
    speaker = str(before.axes.speaker or "") if before is not None else ""
    if marked == "private":
        return speaker
    private = before is not None and visibility_of(before.tags) == "private"
    return speaker if private else None


async def _participants_mode(eng: Any, namespace: str) -> str:
    configured = str(eng._config().write.participants)
    if configured != "off" or not scope_guard.viewer_required(eng):
        return configured
    if await scope_guard.is_multi_party(eng, validate_namespace(namespace)):
        return "session"
    return configured
