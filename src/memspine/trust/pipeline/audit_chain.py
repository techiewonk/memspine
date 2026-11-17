"""Trust: content-free hash-chained audit records (LIB-41).

With the flag on, ``Engine._audit_action`` and ``Engine._audit_read`` seal one LIB-41
``AuditRecord`` instead of a ``memory.audit`` / ``memory.read_audit`` event: who, which action,
which ids, purpose, time, outcome, never content (the free-form ``extra`` fields and the reason
text are dropped; the reason is reduced to a short code). The records ride the event log as MARKER
events and form one chain per engine (``prev_hash``). What is audited follows the retention
profile (:func:`memspine.trust.retention.must_audit`): erase, consent and admin always, a
correction, reads only under ``audit.reads``. :func:`verify` re-reads the chain and runs
``verify_chain``.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from memspine.observability import tap
from memspine.store.events import EventKind, EventLogMode, MemoryEvent
from memspine.store.scope import validate_namespace
from memspine.store.semantic_cap import (
    SemanticCapAuditAnchor,
    SemanticCapAuditSidecar,
    SemanticCapPrecondition,
)
from memspine.trust.privacy import current_principal, current_purpose
from memspine.trust.retention import (
    GENESIS_HASH,
    AuditAction,
    AuditEntry,
    AuditLog,
    AuditRecord,
    ChainReport,
    must_audit,
    verify_chain,
)
from memspine.trust.retention_profile import build_profile

__all__ = [
    "MARKER_AUDIT",
    "action",
    "append",
    "certified_anchor",
    "enabled",
    "prepare_semantic_cap_sidecar",
    "read",
    "verify",
]

MARKER_AUDIT = "audit_chain"

_ID_BAD = re.compile(r"[^A-Za-z0-9._:@/\-]")
_CODE_BAD = re.compile(r"[^a-z0-9_.:\-]")
_PURPOSE_OK = re.compile(r"^[A-Za-z0-9*][A-Za-z0-9._:*\-]{0,63}$")

_ERASE = frozenset({"forget", "erase_subject", "erase_namespace", "retention_expiry"})
_CONSENT = frozenset({"grant", "revoke", "share", "unshare", "subscribe", "unsubscribe"})


def enabled(eng: Any) -> bool:
    config = eng._config().audit
    return bool(config.reads or config.actions)


def _ident(value: str | None, default: str) -> str:
    text = _ID_BAD.sub("_", str(value or ""))[:128].lstrip("._:@/-")
    return text or default


def _code(value: str | None) -> str | None:
    text = _CODE_BAD.sub("_", str(value or "").lower())[:64].lstrip("_.:-")
    return text or None


def _classify(name: str) -> tuple[AuditAction, str]:
    op = _code(name) or "admin"
    if name in _ERASE:
        return "erase", op
    if name == "correct":
        return "write", "correct"
    if name in _CONSENT:
        return "consent", op
    return "admin", op


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _entry(
    eng: Any,
    kind: AuditAction,
    op: str,
    ns: str,
    ids: Sequence[str],
    actor: str,
    reason: str | None,
) -> AuditEntry:
    purpose = current_purpose() or "*"
    return AuditEntry(
        actor=_ident(actor, "system"),
        action=kind,
        op=_code(op) or "op",
        ids=tuple(_ident(i, "id") for i in ids),
        purpose=purpose if _PURPOSE_OK.match(purpose) else "*",
        at=_aware(eng._clock()),
        reason=_code(reason),
        tenant=_ident(ns, "default"),
    )


async def records(eng: Any) -> list[AuditRecord]:
    storage = eng._require_started()
    out: list[AuditRecord] = []
    after = 0
    while True:
        batch = await storage.read_events(after_seq=after, limit=1000)
        if not batch:
            return out
        for ev in batch:
            if ev.kind is EventKind.MARKER and ev.payload.get("marker") == MARKER_AUDIT:
                out.append(AuditRecord.model_validate(ev.payload["record"]))
        after = max(e.seq for e in batch if e.seq is not None)


async def _head(eng: Any) -> tuple[int, str, datetime | None]:
    """(last seq, last hash, last time), loaded once from the log."""
    head = eng.__dict__.get("_audit_head")
    if head is None:
        seq, digest, at = 0, GENESIS_HASH, None
        for rec in await records(eng):
            seq, digest, at = rec.seq, rec.hash, rec.at
        head = eng.__dict__["_audit_head"] = (seq, digest, at)
    return head  # type: ignore[no-any-return]


async def certified_anchor(
    eng: Any,
    committed_head: int,
    *,
    page_size: int = 1000,
    max_pages: int = 8,
) -> SemanticCapAuditAnchor:
    """Verify a bounded canonical prefix and its audit chain through ``committed_head``.

    The cache is a checked event position, never the ordinary writer's cached
    audit head. A true prune invalidates this proof even when the log is empty;
    the native acceptance must check the prune state again in its transaction.
    """
    if committed_head < 0 or page_size <= 0 or max_pages <= 0:
        raise ValueError("invalid semantic cap audit scan bound")
    storage = eng._require_started()
    await storage.assert_full_event_history()
    cached = eng.__dict__.get("_semantic_cap_audit_anchor")
    anchor = (
        cached
        if isinstance(cached, SemanticCapAuditAnchor)
        and cached.checked_event_head <= committed_head
        else SemanticCapAuditAnchor(0, 0, GENESIS_HASH, None)
    )
    if anchor.checked_event_head == committed_head:
        return anchor
    after = anchor.checked_event_head
    audit_seq, digest, last_at = anchor.audit_seq, anchor.audit_hash, anchor.last_at
    for _ in range(max_pages):
        batch = await storage.read_events(after_seq=after, limit=page_size)
        if not batch:
            raise ValueError("semantic cap audit prefix has an unknown event gap")
        for event in batch:
            if event.seq is None or event.seq <= after:
                raise ValueError("uncertified semantic cap audit event order")
            if event.seq > committed_head:
                break
            if event.kind is not EventKind.MARKER or event.payload.get("marker") != MARKER_AUDIT:
                continue
            record = AuditRecord.model_validate(event.payload["record"])
            if (
                record.seq != audit_seq + 1
                or record.prev_hash != digest
                or record.hash != record.compute_hash()
                or (last_at is not None and record.at < last_at)
            ):
                raise ValueError("uncertified semantic cap audit chain")
            audit_seq, digest, last_at = record.seq, record.hash, record.at
        if batch[-1].seq >= committed_head:
            certified = SemanticCapAuditAnchor(committed_head, audit_seq, digest, last_at)
            eng.__dict__["_semantic_cap_audit_anchor"] = certified
            return certified
        if len(batch) < page_size:
            raise ValueError("semantic cap audit prefix has an unknown event gap")
        after = batch[-1].seq
        eng.__dict__["_semantic_cap_audit_anchor"] = SemanticCapAuditAnchor(
            after, audit_seq, digest, last_at
        )
    raise ValueError("semantic cap audit prefix exceeds bounded scan budget")


async def prepare_semantic_cap_sidecar(
    eng: Any,
    precondition: SemanticCapPrecondition,
    record_ids: Sequence[str],
) -> SemanticCapAuditSidecar | None:
    """Seal the existing forget audit against a certified planning prefix."""
    if not eng._config().audit.actions or not must_audit(
        build_profile(eng._config()), "erase", "forget"
    ):
        return None
    anchor = await certified_anchor(eng, precondition.event_head_seq)
    entry = _entry(
        eng,
        "erase",
        "forget",
        precondition.namespace,
        record_ids,
        "system",
        "retention:semantic_cap",
    )
    if anchor.last_at is not None and entry.at < anchor.last_at:
        entry = entry.model_copy(update={"at": anchor.last_at})
    sealed = (
        AuditLog(anchor_hash=anchor.audit_hash, anchor_seq=anchor.audit_seq)
        .append(entry)
        .records[0]
    )
    event = MemoryEvent(
        event_id=f"{precondition.operation_id}:audit",
        kind=EventKind.MARKER,
        namespace=precondition.namespace,
        actor="system",
        payload={"marker": MARKER_AUDIT, "record": sealed.model_dump(mode="json")},
    )
    return SemanticCapAuditSidecar(anchor, event)


async def append(eng: Any, entry: AuditEntry) -> AuditRecord | None:
    """Seal ``entry`` into the chain when the profile audits that action. Serialized."""
    profile = build_profile(eng._config())
    if not must_audit(profile, entry.action, entry.op):
        if tap.enabled():
            tap.event("trust.audit.append", appended=False, action=entry.action, op=entry.op)
        return None
    async with eng._audit_lock:
        seq, digest, last_at = await _head(eng)
        if last_at is not None and entry.at < last_at:
            entry = entry.model_copy(update={"at": last_at})  # the chain checks time order
        sealed = AuditLog(anchor_hash=digest, anchor_seq=seq).append(entry).records[0]
        await eng._append_and_project(
            MemoryEvent(
                kind=EventKind.MARKER,
                namespace=entry.tenant or "default",
                actor="system",
                payload={"marker": MARKER_AUDIT, "record": sealed.model_dump(mode="json")},
            )
        )
        eng.__dict__["_audit_head"] = (sealed.seq, sealed.hash, sealed.at)
    if tap.enabled():
        tap.event(
            "trust.audit.append",
            appended=True,
            action=sealed.action,
            op=sealed.op,
            seq=sealed.seq,
            ids=len(sealed.ids),
        )
    return sealed


async def action(
    eng: Any, name: str, ns: str, record_ids: Sequence[str], *, actor: str, reason: str | None
) -> None:
    kind, op = _classify(name)
    await append(eng, _entry(eng, kind, op, ns, record_ids, actor, reason))


async def read(eng: Any, verb: str, namespace: str, record_ids: Sequence[str]) -> None:
    principal = current_principal() or "anonymous"
    await append(
        eng,
        _entry(eng, "read", verb, validate_namespace(namespace), record_ids, principal, None),
    )


async def verify(eng: Any) -> ChainReport:
    """Re-read the persisted chain and verify it (seq, links, hashes, time order). A rolling log
    anchors at its oldest surviving record; an ephemeral log persists none."""
    entries = await records(eng)
    if eng._config().event_log.mode is not EventLogMode.FULL and entries:
        first = entries[0]
        report = verify_chain(entries, anchor_hash=first.prev_hash, anchor_seq=first.seq - 1)
    else:
        report = verify_chain(entries)
    if tap.enabled():
        tap.event(
            "trust.audit.verify",
            ok=report.ok,
            checked=report.checked,
            broken_at=report.broken_at,
            reason=report.reason,
        )
    return report
