"""ADR-106 (PRIV-01): "forget that ..." hides memories at once; a confirmation deletes them.

* :func:`settle` runs right after a request is written: the matching memories of the same person,
  what was derived from them and the request itself are held, so no read returns them and no fact
  is made from them. Nothing is deleted.
* :func:`forget_requests` lists what waits for an answer.
* :func:`confirm_forget` deletes it for good, :func:`cancel_forget` brings it back.

What matches is decided by rules on the words and the facts they state, never by a model. A weaker
match is only suggested to the application."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable, Sequence
from typing import Any

from memspine.config import constants
from memspine.core.forget_request import forget_target, forget_targets
from memspine.derive.information.extract.non_generative_facts import mine_grounded_facts
from memspine.exceptions import ConflictError, StorageError
from memspine.memories.episodic.lifecycle import session_of
from memspine.models.encoders.query.shape import content_words
from memspine.observability.logging import EVENT_FORGET, get_logger
from memspine.schemas.durable import OwnerScope
from memspine.scope import system_scope
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.store.scope import validate_namespace

__all__ = ["cancel_forget", "confirm_forget", "forget_requests", "settle"]

_log = get_logger(__name__)
_HOLD = constants.FORGET_HOLD_TAG_PREFIX
_WAS = constants.FORGET_WAS_TAG_PREFIX
_LIVE = (RecordStatus.ACTIVATED, RecordStatus.ARCHIVED, RecordStatus.RESOLVING)
_FIRST_PERSON = re.compile(r"\bI\b|\bI'")
#: A stated fact: predicate, value and whether it is affirmed.
_Claim = tuple[str, str, str]


def _norm(name: object) -> str:
    return str(name or "").strip().casefold()


def _speaker(record: MemoryRecord) -> str:
    """Who said a message ("" when nothing names them)."""
    sender = (record.source.message or {}).get("sender")
    if isinstance(sender, dict) and sender.get("id"):
        return _norm(sender["id"])
    if record.axes.participants:
        return _norm(record.axes.participants[0])
    spoken = next((t[4:] for t in record.tags if t.startswith("spk:")), "")
    return _norm(spoken)


def _is_request(record: MemoryRecord) -> bool:
    return constants.FORGET_REQUEST_TAG in record.tags


def _held_by(record: MemoryRecord) -> str | None:
    return next((t[len(_HOLD) :] for t in record.tags if t.startswith(_HOLD)), None)


def _same_word(a: str, b: str) -> bool:
    """``live`` and ``lives``, ``work`` and ``worked``: one stem, without a language model."""
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    stem = short.removesuffix("e")
    return len(stem) >= 3 and long.startswith(stem) and len(long) - len(stem) <= 3


def _share(wanted: Iterable[str], text: str) -> float:
    """The share of the ``wanted`` words that ``text`` has."""
    words, there = set(wanted), content_words(text)
    if not words:
        return 0.0
    return sum(any(_same_word(w, t) for t in there) for w in words) / len(words)


def _claims(record: MemoryRecord, text: str, ns: str) -> set[_Claim]:
    """The facts ``text`` states when ``record``'s author says it."""
    said = record.model_copy(update={"content": text})
    found = mine_grounded_facts(said, OwnerScope(tenant="default", owner=ns)).facts
    return {(f.predicate, f.object.casefold(), f.polarity) for f in found}


def _states(fact: MemoryRecord, claims: set[_Claim]) -> bool:
    """Whether a stored fact is one of ``claims``."""
    return any(
        f"predicate:{predicate}" in fact.tags and fact.content.casefold().endswith(value)
        for predicate, value, polarity in claims
        if polarity == "positive"
    )


class _Matcher:
    """The memories of one namespace that one request may hide."""

    def __init__(self, eng: Any, request: MemoryRecord, records: Sequence[MemoryRecord]) -> None:
        self._request = request
        self._who = _speaker(request)
        self._ns = request.namespace
        self.by_id = {
            r.record_id: _readable(eng, r)
            for r in records
            if r.status in _LIVE
            and not r.quarantined
            and not _is_request(r)
            and r.record_id != request.record_id
        }

    def _own(self, record: MemoryRecord) -> bool:
        """Said by the requester, answered to them alone, or derived only from such messages."""
        if record.source.parents:
            parents = [self.by_id.get(str(p)) for p in record.source.parents]
            return all(p is not None and self._own(p) for p in parents)
        if record.source.role == "assistant":
            return [_norm(p) for p in record.axes.participants] in ([self._who], [])
        return _speaker(record) == self._who

    def _earlier(self) -> list[MemoryRecord]:
        return sorted(
            (
                r
                for r in self.by_id.values()
                if r.valid_from <= self._request.valid_from and self._own(r)
            ),
            key=lambda r: (r.valid_from, r.recorded_at),
            reverse=True,
        )

    def _just_said(self) -> list[MemoryRecord]:
        """The requester's last message of the same conversation."""
        session = self._request.source.message_id
        for record in self._earlier():
            if (
                record.memory_type == "episodic"
                and record.source.role == "user"
                and not record.source.parents
                and record.source.message_id == session
            ):
                return [record]
        return []

    def _named(self, target: str) -> tuple[list[MemoryRecord], list[MemoryRecord]]:
        claims = _claims(self._request, target, self._ns)
        wanted = content_words(target)
        sure: list[MemoryRecord] = []
        maybe: list[MemoryRecord] = []
        for record in self._earlier():
            share = _share(wanted, record.content)
            if claims and record.source.parents:
                match = _states(record, claims)
            elif claims and record.source.role == "user":
                match = bool(
                    any(value in record.content.casefold() for _, value, _ in claims)
                    and claims & _claims(record, record.content, self._ns)
                ) or (share == 1.0 and _FIRST_PERSON.search(record.content) is not None)
            else:
                match = share >= constants.FORGET_HIDE_SHARE
            if match:
                sure.append(record)
            elif share >= constants.FORGET_MATCH_SHARE:
                maybe.append(record)
        # A fact that is hidden takes the messages it was read from with it.
        for fact in [r for r in sure if r.source.parents and r.memory_type == "semantic"]:
            sure.extend(self.by_id[str(p)] for p in fact.source.parents)
        return sure, maybe

    def match(self) -> tuple[list[str], list[str]]:
        """``(hide, suggest)``: record ids, best first."""
        hide: list[str] = []
        suggest: list[str] = []
        for target in forget_targets(self._request.content):
            sure, maybe = self._named(target) if target else (self._just_said(), [])
            hide.extend(r.record_id for r in sure)
            suggest.extend(r.record_id for r in maybe)
        hide = list(dict.fromkeys(hide))
        suggest = [*hide[constants.FORGET_MATCH_LIMIT :], *suggest]
        hide = hide[: constants.FORGET_MATCH_LIMIT]
        return hide, [i for i in dict.fromkeys(suggest) if i not in hide]

    def derived(self, hidden: Sequence[str]) -> list[str]:
        """What was made from ``hidden``. A fact that another visible memory still supports
        stays; a summary goes, because it repeats what it was made from."""
        gone = set(hidden)
        out: list[str] = []
        grew = True
        while grew:
            grew = False
            for rid, record in self.by_id.items():
                parents = {str(p) for p in record.source.parents}
                if rid in gone or not parents & gone:
                    continue
                if record.memory_type == "semantic" and any(
                    p in self.by_id and p not in gone for p in parents
                ):
                    continue
                gone.add(rid)
                out.append(rid)
                grew = True
        return out


def _readable(eng: Any, record: MemoryRecord) -> MemoryRecord:
    try:
        return eng._inflate.inflate(record)  # type: ignore[no-any-return]
    except StorageError:
        return record


async def _hold(eng: Any, record: MemoryRecord, request_id: str, actor: str) -> None:
    await eng._append_and_project(
        MemoryEvent(
            kind=EventKind.DECAY_TRANSITION,
            namespace=record.namespace,
            actor=actor,
            payload={
                "record_id": record.record_id,
                "set": {
                    "quarantined": True,
                    "status": RecordStatus.QUARANTINED.value,
                    "tags_add": [f"{_HOLD}{request_id}", f"{_WAS}{record.status.value}"],
                },
                "transition": f"{record.status.value}->quarantined",
                "reason": "forget_request",
            },
        )
    )


def _refresh(eng: Any, ns: str) -> None:
    if eng._semantic is not None:
        eng._semantic.invalidate_index(ns)
    eng.__dict__.pop("_read_result_cache", None)


async def settle(eng: Any, request_id: str, namespace: str, *, actor: str = "user") -> list[str]:
    """Hide what the stored request ``request_id`` asks to forget, and the request itself.
    Returns the hidden ids without the request. Doing it twice changes nothing."""
    ns = validate_namespace(namespace)
    storage = eng._require_started()
    async with eng._write_locks.setdefault(ns, asyncio.Lock()):
        request = await storage.get_record(request_id)
        if (
            request is None
            or request.namespace != ns
            or not _is_request(request)
            or request.status is not RecordStatus.ACTIVATED
            or constants.FORGET_CANCELLED_TAG in request.tags
        ):
            return []
        matcher = _Matcher(eng, request, await storage.list_records(ns))
        named, _ = matcher.match()
        hidden = [*named, *matcher.derived(named)]
        for rid in hidden:
            await _hold(eng, matcher.by_id[rid], request_id, actor)
        # Last, so that a request interrupted here is still open and is settled again.
        await _hold(eng, request, request_id, actor)
        await eng._scrub_profile_cards(ns, hidden, False, storage=storage)
        _refresh(eng, ns)
    _log.info(EVENT_FORGET, namespace=ns, record_id=request_id, hidden=len(hidden), hard=False)
    await eng._audit_action("forget_request", ns, [request_id, *hidden], actor=actor, reason=None)
    return hidden


async def _open_request(eng: Any, ns: str, request_id: str, viewer: str | None) -> MemoryRecord:
    """The request ``request_id`` still waiting for an answer. With ``viewer``, only the person
    who asked may answer; anybody else gets the same error as for a missing one."""
    request = await eng._require_started().get_record(request_id)
    if (
        request is None
        or request.namespace != ns
        or not _waiting(request)
        or (viewer is not None and _speaker(request) != _norm(viewer))
    ):
        raise ConflictError(f"no open forget request {request_id!r} in namespace {ns!r}")
    return request  # type: ignore[no-any-return]


def _waiting(record: MemoryRecord) -> bool:
    return (
        _is_request(record)
        and constants.FORGET_CANCELLED_TAG not in record.tags
        and record.status in (RecordStatus.ACTIVATED, RecordStatus.QUARANTINED)
        and (_held_by(record) == record.record_id or not record.quarantined)
    )


async def forget_requests(
    eng: Any, namespace: str = "default", top_k: int = 5, *, viewer: str | None = None
) -> list[dict[str, object]]:
    """The requests waiting for an answer: ``state`` (``hidden``, ``nothing_matched``, or
    ``not_applied`` after an interrupted write), the ``hidden`` memories with their text, and up to
    ``top_k`` weaker matches that are still visible (``suggested``)."""
    ns = validate_namespace(namespace)
    storage = eng._require_started()
    everything = await storage.list_records(ns)
    out: list[dict[str, object]] = []
    for request in everything:
        if not _waiting(request) or (viewer is not None and _speaker(request) != _norm(viewer)):
            continue
        request = _readable(eng, request)
        held = [
            _readable(eng, r)
            for r in everything
            if r.record_id != request.record_id and _held_by(r) == request.record_id
        ]
        matcher = _Matcher(eng, request, everything)
        sure, maybe = matcher.match()
        suggested = [*sure, *maybe]
        target = forget_target(request.content)
        if target:
            with system_scope():
                hits = await eng.search(target, namespace=ns, top_k=top_k + 1)
            suggested += [
                r.record_id
                for r, _ in hits
                if r.record_id in matcher.by_id and r.valid_from <= request.valid_from
            ]
        if viewer is not None:
            from memspine.trust.visibility import visible_to

            suggested = [i for i in suggested if visible_to(matcher.by_id[i], viewer)]
        suggested = list(dict.fromkeys(suggested))[:top_k]
        out.append(
            {
                "request_id": request.record_id,
                "target": target,
                "state": "not_applied"
                if not request.quarantined
                else ("hidden" if held else "nothing_matched"),
                "hidden": [
                    {"record_id": r.record_id, "memory_type": r.memory_type, "content": r.content}
                    for r in held
                ],
                "suggested": suggested,
                "candidates": [*(r.record_id for r in held), *suggested],
            }
        )
    return out


async def confirm_forget(
    eng: Any,
    request_id: str,
    namespace: str = "default",
    *,
    actor: str = "user",
    viewer: str | None = None,
) -> list[str]:
    """Delete for good what the request hid, and the request itself. Returns the deleted ids."""
    ns = validate_namespace(namespace)
    storage = eng._require_started()
    request = await _open_request(eng, ns, request_id, viewer)
    if not request.quarantined:  # written, then interrupted before anything was hidden
        await settle(eng, request_id, ns, actor=actor)
    held = [r for r in await storage.list_records(ns) if _held_by(r) == request_id]
    # Sources first: what was derived only from them goes with them. The request is last, so an
    # interrupted confirmation can be repeated.
    held.sort(key=lambda r: (r.record_id == request_id, bool(r.source.parents)))
    gone: list[str] = []
    for record in held:
        if await storage.get_record(record.record_id) is not None:
            await eng.forget(
                record.record_id, namespace=ns, hard=True, actor=actor, reason="forget_request"
            )
        gone.append(record.record_id)
    _refresh(eng, ns)
    return gone


async def cancel_forget(
    eng: Any,
    request_id: str,
    namespace: str = "default",
    *,
    actor: str = "user",
    viewer: str | None = None,
) -> list[str]:
    """Bring back what the request hid. Returns the restored ids, without the request."""
    ns = validate_namespace(namespace)
    storage = eng._require_started()
    async with eng._write_locks.setdefault(ns, asyncio.Lock()):
        request = await _open_request(eng, ns, request_id, viewer)
        restored: list[str] = []
        held = [r for r in await storage.list_records(ns) if _held_by(r) == request_id]
        for record in [r for r in held if r.record_id != request_id]:
            await _restore(eng, record, actor, await _status_after(eng, record))
            restored.append(record.record_id)
        await _restore(
            eng,
            request,
            actor,
            {"status": RecordStatus.ACTIVATED},
            add=[constants.FORGET_CANCELLED_TAG],
        )
        _refresh(eng, ns)
    await _derive_again(eng, ns, restored)
    await eng._audit_action("cancel_forget", ns, [request_id, *restored], actor=actor, reason=None)
    return restored


async def _derive_again(eng: Any, ns: str, restored: Sequence[str]) -> None:
    """Queue the restored messages no fact was made from: they were hidden before the background
    work reached them, and that work skips hidden messages."""
    if eng._windows is None:
        return
    storage = eng._require_started()
    for rid in restored:
        record = await storage.get_record(rid)
        if (
            record is not None
            and record.memory_type == "episodic"
            and not record.source.parents
            and not await storage.list_children(ns, [rid])
        ):
            await eng._windows.observe(record, session_of(record))


async def _status_after(eng: Any, record: MemoryRecord) -> dict[str, object]:
    """The status a hidden memory returns to. A current fact becomes history when a newer
    statement took its place meanwhile."""
    was = next((t[len(_WAS) :] for t in record.tags if t.startswith(_WAS)), "activated")
    if was != RecordStatus.ACTIVATED.value or record.memory_type != "semantic":
        return {"status": RecordStatus(was)}
    change = await eng._release_change(record.namespace, record)
    out: dict[str, object] = {"status": RecordStatus(str(change["status"]))}
    if "evolve_to" in change:
        out["evolve_to"] = change["evolve_to"]
        out["valid_to"] = max(record.valid_from, _start_of(change, record))
    return out


def _start_of(change: dict[str, object], record: MemoryRecord) -> Any:
    from datetime import datetime

    ends = change.get("valid_to")
    return datetime.fromisoformat(ends) if isinstance(ends, str) else record.valid_from


async def _restore(
    eng: Any,
    record: MemoryRecord,
    actor: str,
    change: dict[str, object],
    add: Sequence[str] = (),
) -> None:
    tags = [t for t in record.tags if not t.startswith((_HOLD, _WAS))]
    back = record.model_copy(update={"quarantined": False, "tags": [*tags, *add], **change})
    await eng._append_and_project(
        MemoryEvent(
            kind=EventKind.WRITE,
            namespace=record.namespace,
            actor=actor,
            payload={"record": back.model_dump(mode="json"), "reason": "forget_cancelled"},
        )
    )
