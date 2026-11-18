"""Bounded, read-only namespace metadata for a failed LoCoMo derivation barrier."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

STAGES = ("window.discovery", "window")
FLUSH_COUNTS = (
    "turns",
    "windows",
    "windows_processed",
    "calls",
    "facts_deposited",
    "jobs_failed",
    "jobs_abandoned",
    "sessions_closed",
    "queued",
)


class SnapshotError(ValueError):
    """A diagnostic source cannot be safely projected to the allowlist."""


def _task_state(task: Any) -> str:
    if task is None:
        return "absent"
    if not callable(getattr(task, "done", None)):
        return "unknown"
    if not task.done():
        return "running"
    if callable(getattr(task, "cancelled", None)) and task.cancelled():
        return "cancelled"
    return "done"


def safe_flush_metadata(value: Any) -> dict[str, Any]:
    """Keep only known numeric window counts and the finite-frontier outcome."""
    if not isinstance(value, Mapping):
        return {"state": "unavailable"}
    result: dict[str, Any] = {}
    for name in FLUSH_COUNTS:
        count = value.get(name)
        if count is None:
            continue
        if type(count) is not int or count < 0:
            raise SnapshotError(f"invalid flush count: {name}")
        result[name] = count
    frontier = value.get("frontier_pending")
    if frontier is not None:
        if type(frontier) is not str or frontier not in {"recovery", "discovery", "window"}:
            raise SnapshotError("invalid final flush frontier state")
        result["frontier_pending"] = frontier
    return result


def _config(engine: Any) -> dict[str, Any]:
    config = getattr(engine, "config", None)
    if config is None:
        return {"state": "unavailable"}
    write = getattr(config, "write", None)
    workers = getattr(config, "workers", None)
    result: dict[str, Any] = {}
    for name in ("window_extract", "window_async", "window_max_turns"):
        value = getattr(write, name, None)
        if value is not None and (type(value) in (str, int, bool)):
            result[name] = value
    for name in ("outbox", "transport"):
        value = getattr(workers, name, None)
        if value is not None and type(value) in (str, int, bool):
            result[name] = value
    return result or {"state": "unavailable"}


async def capture_namespace_snapshot(
    engine: Any,
    namespace: str,
    message_records: Mapping[str, str],
    flush_metadata: Any,
) -> dict[str, Any]:
    """Observe fixed metadata only. No drain, wait, recovery, status or query calls."""
    started = datetime.now(UTC).isoformat()
    if (
        not isinstance(namespace, str)
        or not namespace
        or not message_records
        or any(
            not isinstance(mid, str) or not mid or not isinstance(rid, str) or not rid
            for mid, rid in message_records.items()
        )
        or len(set(message_records.values())) != len(message_records)
    ):
        raise SnapshotError("accepted message-to-record map is incomplete")
    record_ids = set(message_records.values())
    result: dict[str, Any] = {
        "kind": "LOCOMO_DERIVATION_NAMESPACE_SNAPSHOT_V1",
        "non_atomic": True,
        "observed_started_at": started,
        "namespace": namespace,
        "message_record_ids": dict(message_records),
        "accepted_count": len(message_records),
        "final_flush": safe_flush_metadata(flush_metadata),
        "effective_window_config": _config(engine),
    }
    windows = getattr(engine, "_windows", None)
    if windows is None:
        result["window_state"] = {"state": "unavailable"}
        result["outbox"] = {"state": "unavailable"}
        result["observed_ended_at"] = datetime.now(UTC).isoformat()
        return result
    stores = getattr(windows, "_stores", None)
    store = stores.get(namespace) if isinstance(stores, Mapping) else None
    turns = getattr(getattr(store, "segmenter", None), "open_turns", ()) if store else ()
    if turns is None:
        raise SnapshotError("open-turn observation unavailable")
    in_memory_staged = getattr(windows, "_staged", ())
    result["window_state"] = {
        "open_turn_count": len(turns),
        "selected_open_turn_count": sum(
            getattr(turn, "record_id", None) in record_ids for turn in turns
        ),
        "open_session_count": len(getattr(store, "open_sessions", ())) if store else 0,
        "in_memory_staged_count": sum(item[0] == namespace for item in in_memory_staged),
        "selected_observing_count": len(record_ids & set(getattr(windows, "_observing", ()))),
        "selected_unmarked_count": len(record_ids & set(getattr(windows, "_unmarked", ()))),
        "selected_marking_count": len(record_ids & set(getattr(windows, "_marking", ()))),
        "recovery_task": _task_state(getattr(windows, "_recover_task", None)),
    }
    outbox = getattr(windows, "_outbox", None)
    if outbox is None:
        result["outbox"] = {"state": "unavailable"}
    else:
        scope = windows._scope(namespace)
        stages: dict[str, Any] = {}
        for stage in STAGES:
            progress = outbox.book.progress(scope, stage)
            holes = progress.holes
            last_offset = outbox.store.last_offset(scope, stage)
            if (
                type(last_offset) is not int
                or last_offset < -1
                or type(progress.watermark) is not int
                or progress.watermark < -1
                or any(type(hole.waived) is not bool for hole in holes)
            ):
                raise SnapshotError("invalid durable frontier metadata")
            stages[stage] = {
                "last_offset": last_offset,
                "watermark": progress.watermark,
                "hole_count": len(holes),
                "unwaived_hole_count": sum(not hole.waived for hole in holes),
                "pending_item_count": len(outbox.pending_items(scope, stage)),
                "staged_item_count": len(outbox.staged_items(scope, stage)),
            }
        snapshots = outbox.source_snapshots(scope, "window", list(record_ids))
        result["outbox"] = {
            "stages": stages,
            "selected_active_source_count": len(snapshots),
            "selected_source_count": len(record_ids),
        }
    result["observed_ended_at"] = datetime.now(UTC).isoformat()
    return result
