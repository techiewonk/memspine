"""Undoes or marks what a window derived when its sources change."""

from __future__ import annotations

import asyncio
from typing import Any

from memspine.store.events import EventKind, MemoryEvent, fingerprint_payload
from memspine.store.records import MemoryRecord, RecordStatus


def _remove_window_derived(eng: Any) -> Any:
    """RM-141: the compensation door of the window stage. Hard-forgets the derived records one
    window deposited (facts and summaries carry ``window:<id>``), so a projection the outbox
    fence refused after the commit leaves nothing behind. Returns how many were removed."""

    async def remove(namespace: str, window_id: str) -> int:
        from memspine.trust.pipeline.erasure_state import (
            _finish_forget,
            _forget_under_lock,
            prepare_window_correction_compensation,
            resume_window_correction_compensation,
        )

        storage = eng._require_started()
        tag = f"window:{window_id}"
        records = [r for r in await storage.list_records(namespace, "semantic") if tag in r.tags]
        removed = 0
        for candidate in records:
            record_id = candidate.record_id
            completion: tuple[str, list[str], list[str], list[str]] | None = None
            try:
                async with eng._write_locks.setdefault(namespace, asyncio.Lock()):
                    record = await storage.get_record(record_id)
                    if record is None or record.namespace != namespace or tag not in record.tags:
                        continue
                    if await _has_independent_committed_support(eng, storage, namespace, record):
                        continue
                    await prepare_window_correction_compensation(eng, storage, namespace, record_id)
                    completion = await _forget_under_lock(
                        eng,
                        storage,
                        namespace,
                        record_id,
                        None,
                        actor="system",
                        reason="window_fenced",
                    )
                    await resume_window_correction_compensation(eng, storage, namespace, record_id)
            finally:
                if completion is not None:
                    await _finish_forget(
                        eng, namespace, completion, actor="system", reason="window_fenced"
                    )
            removed += 1
        return removed

    return remove


async def _has_independent_committed_support(
    eng: Any, storage: Any, namespace: str, record: MemoryRecord
) -> bool:
    """A later proven restatement may survive the refused window's compensation."""
    from memspine.trust.pipeline.erasure_state import visible_id
    from memspine.trust.restatement import valid_proof

    proof_sources = valid_proof(record)
    windows = getattr(eng, "_windows", None)
    if not proof_sources or windows is None:
        return False
    original_parents: set[str] = set()
    after = 0
    while True:
        batch = await storage.read_events(after_seq=after, limit=1000)
        if not batch:
            break
        for event in batch:
            snapshot = event.payload.get("record")
            if (
                event.namespace == namespace
                and event.kind is EventKind.WRITE
                and isinstance(snapshot, dict)
                and snapshot.get("record_id") == record.record_id
            ):
                source = snapshot.get("source")
                if isinstance(source, dict) and isinstance(source.get("parents"), list):
                    original_parents = set(source["parents"])
                break
        if original_parents:
            break
        assert batch[-1].seq is not None
        after = batch[-1].seq
    if not original_parents:
        return False
    envelope = record.fingerprint.envelope or {}
    evidence: list[object] = list(envelope.get("evidence", []))
    roles = envelope.get("role_bindings")
    if isinstance(roles, list):
        evidence.extend(
            item for role in roles if isinstance(role, dict) for item in role.get("evidence", [])
        )
    for source_id in original_parents:
        source = await storage.get_record(source_id)
        if (
            source is not None
            and source.namespace == namespace
            and source.status is RecordStatus.ACTIVATED
            and not source.quarantined
            and visible_id(eng, source_id)
        ):
            continue
        if any(
            isinstance(item, dict)
            and isinstance(item.get("turn"), dict)
            and item["turn"].get("source_id") == source_id
            and isinstance(item.get("span"), dict)
            and item["span"].get("quote")
            for item in evidence
        ):
            return False
    effects = windows.derivation_effect_status(namespace)
    for source_id in proof_sources:
        if source_id in original_parents:
            continue
        source = await storage.get_record(source_id)
        if (
            source is None
            or source.namespace != namespace
            or source.status is not RecordStatus.ACTIVATED
            or source.quarantined
            or not visible_id(eng, source_id)
        ):
            continue
        content_hash = fingerprint_payload({"content": source.content})
        for effect in effects:
            identity = effect.get("identity")
            snapshots = identity.get("sources") if isinstance(identity, dict) else None
            if (
                effect.get("stage") == "window"
                and effect.get("layer") == "facts"
                and effect.get("state") == "complete"
                and isinstance(snapshots, list)
                and any(
                    isinstance(snapshot, dict)
                    and snapshot.get("record_id") == source_id
                    and snapshot.get("namespace") == namespace
                    and snapshot.get("source_version") == source.version
                    and snapshot.get("content_hash") == content_hash
                    for snapshot in snapshots
                )
            ):
                return True
    return False


def _mark_disputed(eng: Any) -> Any:
    """FU-GAPS: the tag-update door for the older side of a contest (replays like any event)."""

    async def mark(namespace: str, record_id: str) -> bool:
        record = await eng._storage.get_record(record_id)
        if (
            record is None
            or record.namespace != namespace
            or record.status is not RecordStatus.ACTIVATED
            or "disputed" in record.tags
        ):
            return False
        await eng._append_and_project(
            MemoryEvent(
                kind=EventKind.DECAY_TRANSITION,
                namespace=namespace,
                actor="system",
                payload={
                    "record_id": record_id,
                    "set": {"tags_add": ["disputed"]},
                    "transition": "fact->integration_contest",
                    "reason": "integration_contest",
                },
            )
        )
        return True

    return mark
