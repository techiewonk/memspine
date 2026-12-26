"""Erasure state of one engine: what is hidden, what waits, and the marker events."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from memspine.store.events import EventKind, MemoryEvent
from memspine.trust.erasure_plan import ErasureState, visible

#: queue-entry state of a hidden dependant hard-forgotten instead of re-derived: every one under
#: ``privacy.erasure_redact_hidden``, and by default one with no live source left (ADR-095)
DROPPED = "dropped_no_rederive"


MARKER_MANIFEST = "erasure_manifest"


MARKER_PURGE = "erasure_purge"


MARKER_RELEASE = "erasure_release"


MARKER_DROP = "erasure_drop"  # FU-ERASE: queue entries hard-forgotten as ``dropped_no_rederive``


PURGE_STORES = ("vector", "lexical", "graph", "cache")


PURGE_BATCH = 256


_EMPTY = ErasureState()


def enabled(eng: Any) -> bool:
    return True


def state(eng: Any) -> ErasureState:
    return eng.__dict__.get("_erasure_state") or _EMPTY


def visible_id(eng: Any, record_id: str) -> bool:
    """POL-1: False for an erased or hidden id. One dict read while nothing was ever erased."""
    st = eng.__dict__.get("_erasure_state")
    return st is None or visible(record_id, st)


def queue(eng: Any, *, include_dropped: bool = False) -> list[dict[str, object]]:
    """The re-derivation queue (ids, action, remaining live sources), oldest first. Entries marked
    ``dropped_no_rederive`` (``privacy.erasure_redact_hidden``) are left out unless asked for."""
    q: dict[str, dict[str, object]] = eng.__dict__.get("_erasure_queue", {})
    return [dict(v) for v in q.values() if include_dropped or v.get("state") != DROPPED]


def status(eng: Any) -> dict[str, object]:
    st = state(eng)
    purges: dict[str, dict[str, Any]] = eng.__dict__.get("_erasure_purges", {})
    return {
        "enabled": enabled(eng),
        "generation": max(st.generation, eng.__dict__.get("_erasure_generation", 0)),
        "erased": len(st.erased),
        "hidden": len(st.hidden),
        "queued": len(queue(eng)),
        "dropped_no_rederive": len(queue(eng, include_dropped=True)) - len(queue(eng)),
        "purges": {k: dict(v) for k, v in sorted(purges.items())},
    }


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


async def _marker(eng: Any, ns: str, payload: dict[str, object]) -> None:
    await eng._append_and_project(
        MemoryEvent(kind=EventKind.MARKER, namespace=ns, actor="system", payload=payload)
    )
