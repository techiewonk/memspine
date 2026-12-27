"""F-16c: the engine-side viewer guard (G-12 B, M-05) on every multi-party read verb.

``viewer_guarded(verb)`` wraps an engine read verb (search, read, assemble, retrieve, shared_search,
get_record, brief, conversation, ...). With ``isolation.viewer_required`` on, a read of a
multi-party namespace without a viewer is refused (:class:`~memspine.scope.ScopeRefused`, reason
``viewer_required``) and a ``scope.refused`` tap event names the reason. A verb that has no native
viewer filter gets one: records the viewer may not see (``trust.visibility.visible_to``) are dropped
from its result (``scope.filtered``). With the flag off nothing is refused; an explicit ``viewer``
still filters the verbs that did not take one before.

A namespace is multi-party when it is named in ``isolation.multi_party_namespaces`` (or inside one),
was declared by a ``Memory(..., multi_party=True)`` handle, or holds a record that names more
than one participant or carries a ``visibility:`` tag (detected once per store generation).

Internal engine work that has no caller (erasure, procedural lookups) runs under
:func:`system_scope`; a verb that is already inside a checked verb is not checked again.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable, Coroutine
from datetime import date, datetime
from typing import Any

from memspine.observability import tap
from memspine.read.pipeline.readers import replaced_for, without_notes
from memspine.scope import (
    CHECKED,
    Scope,
    ScopeRefused,
    ViewerPolicy,
    cross_scope_reason,
    system_scope,
)
from memspine.store.visibility_policy import VISIBILITY_PREFIX
from memspine.trust.pipeline.state import held_for_forgetting
from memspine.trust.visibility import participants_of, visible_to

__all__ = [
    "audience_inherited",
    "declare_multi_party",
    "invalidate_multi_party_cache",
    "is_multi_party",
    "record_in_scope",
    "refuse",
    "system_scope",
    "viewer_guarded",
    "viewer_required",
]


def _isolation(eng: Any) -> Any:
    resolved = getattr(eng, "_resolved", None)
    return getattr(getattr(resolved, "config", None), "isolation", None)


def viewer_required(eng: Any) -> bool:
    """True when ``isolation.viewer_required`` is on (False for an engine not started yet)."""
    return getattr(_isolation(eng), "viewer_required", False) is True


def audience_inherited(eng: Any) -> bool:
    """ADR-106: True when a derived record takes the audience of its sources: whenever messages
    carry their people (``write.stamping``) or reads must name a viewer."""
    config = getattr(getattr(eng, "_resolved", None), "config", None)
    return (
        viewer_required(eng) or getattr(getattr(config, "write", None), "stamping", False) is True
    )


def _state(eng: Any) -> dict[str, Any]:
    d = eng.__dict__
    state = d.get("_scope_state")
    if state is None:
        state = {"declared": set(), "detected": set(), "clean": {}}
        d["_scope_state"] = state
    return state  # type: ignore[no-any-return]


def declare_multi_party(eng: Any, namespace: str) -> None:
    """Mark ``namespace`` multi-party (a handle built with ``multi_party=True`` calls this)."""
    _state(eng)["declared"].add(namespace)


def invalidate_multi_party_cache(eng: Any, namespace: str) -> None:
    """Force the next scope check to rescan a namespace after a peer write.

    A different Engine on the same store does not advance this Engine's local
    generation, so a prior clean result cannot authorize a new mutation.
    """
    _state(eng)["clean"].pop(namespace, None)


def _is_multi_party_record(record: Any) -> bool:
    names = {n.strip().casefold() for n in participants_of(record)}
    return len(names) > 1 or any(t.startswith(VISIBILITY_PREFIX) for t in record.tags)


async def is_multi_party(eng: Any, namespace: str) -> bool:
    state = _state(eng)
    if namespace in state["declared"] or namespace in state["detected"]:
        return True
    for declared in _isolation(eng).multi_party_namespaces:
        if namespace == declared or namespace.startswith(declared.rstrip("/") + "/"):
            return True
    generation = eng.__dict__.get("_store_generation", 0)
    if state["clean"].get(namespace) == generation:
        return False
    storage = eng._storage
    if storage is None:
        return False
    for record in await storage.list_records(namespace):
        if _is_multi_party_record(record):
            state["detected"].add(namespace)
            tap.event("scope.multi_party", namespace=namespace, source="records")
            return True
    state["clean"][namespace] = generation
    return False


def refuse(verb: str, namespace: str, reason: str, *, viewer: str | None = None) -> ScopeRefused:
    """Emit ``scope.refused`` and build the error to raise."""
    tap.event(
        "scope.refused", verb=verb, namespace=namespace, reason=reason, viewer=viewer is not None
    )
    return ScopeRefused(reason, f"{verb} refused for {namespace!r}: {reason}")


def _record_of(item: Any) -> Any:
    return item[0] if isinstance(item, tuple) else item


def only_visible(verb: str, namespace: str, result: Any, viewer: str) -> Any:
    """``result`` without the records ``viewer`` may not see (a list, a record or anything else)."""
    if isinstance(result, list):
        kept = [
            item
            for item in result
            if not hasattr(_record_of(item), "tags") or visible_to(_record_of(item), viewer)
        ]
        if len(kept) != len(result):
            tap.event(
                "scope.filtered",
                verb=verb,
                namespace=namespace,
                dropped=len(result) - len(kept),
                reason="not_visible",
            )
        return kept
    # A memory hidden by a "forget that" request is not opened by its id either.
    if hasattr(result, "tags") and (held_for_forgetting(result) or not visible_to(result, viewer)):
        tap.event("scope.filtered", verb=verb, namespace=namespace, dropped=1, reason="not_visible")
        return None
    return result


#: verbs that list what holds now: a fact replaced for the viewer is left out (ADR-108)
_CURRENT = frozenset({"retrieve", "session_memories", "shared_search"})


def viewer_guarded[**P, R](
    verb: str, *, native: bool = False
) -> Callable[[Callable[P, Coroutine[Any, Any, R]]], Callable[P, Coroutine[Any, Any, R]]]:
    """Guard an engine read verb. ``native`` = the verb filters by ``viewer`` itself (search, read,
    assemble); otherwise the guard takes ``viewer=`` off the call and filters the result."""

    def deco(fn: Callable[P, Coroutine[Any, Any, R]]) -> Callable[P, Coroutine[Any, Any, R]]:
        signature = inspect.signature(fn)

        @functools.wraps(fn)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            eng: Any = args[0]
            viewer = kwargs.get("viewer") if native else kwargs.pop("viewer", None)
            if isinstance(viewer, str):
                viewer = viewer.strip() or None
            if CHECKED.get():
                return await fn(*args, **kwargs)
            bound = signature.bind_partial(*args, **kwargs).arguments
            if native and viewer is None:
                positional_viewer = bound.get("viewer")
                viewer = positional_viewer if isinstance(positional_viewer, str) else None
            namespace = str(bound.get("namespace", "default"))
            if viewer_required(eng):
                multi = await is_multi_party(eng, namespace)
                reason = ViewerPolicy(multi_party=multi, viewer=viewer).check()  # type: ignore[arg-type]  # CI-GREEN: pre-existing typing debt
                if reason is not None:
                    raise refuse(verb, namespace, reason, viewer=viewer)  # type: ignore[arg-type]  # CI-GREEN: pre-existing typing debt
            token = CHECKED.set(True)
            try:
                result = await fn(*args, **kwargs)
            finally:
                CHECKED.reset(token)
            if viewer is not None and not native:
                result = only_visible(verb, namespace, result, viewer)  # type: ignore[arg-type]  # CI-GREEN: pre-existing typing debt
                if verb in _CURRENT and isinstance(result, list):  # ADR-108
                    gone = await replaced_for(eng, namespace, str(viewer)) or {}
                    result = [  # type: ignore[assignment]
                        r
                        for r in result
                        if (r[0] if isinstance(r, tuple) else r).record_id not in gone
                    ]
            if viewer is not None:
                result = without_notes(result)
            # A persisted conflict flag is only a projection of its declared
            # audience. The current viewer and consent purpose can further
            # hide a rival, so every public record result gets an indexed,
            # request-local overlay before serialization or read hooks.
            from memspine.core.read_filters import to_utc
            from memspine.read.pipeline.cardinality_overlay import historical_flags, overlay_result
            from memspine.trust.pipeline import consent as trust_consent
            from memspine.trust.privacy import read_scope

            if eng._config().consent.enabled:
                await trust_consent.ensure_registry(eng)
            with read_scope(bound.get("purpose")):
                overlay_viewer = viewer if isinstance(viewer, str) else None
                raw_known = bound.get("recorded_before")
                historical: dict[str, bool] | None = None
                if isinstance(raw_known, (datetime, date, str)):
                    if bound.get("date_filter_mode") == "or":
                        historical = {}  # no complete historical window under an OR filter
                    else:
                        raw_valid = bound.get("as_of")
                        valid = (
                            to_utc(raw_valid)
                            if isinstance(raw_valid, (datetime, date, str))
                            else None
                        )
                        historical = await historical_flags(
                            eng,
                            namespace,
                            to_utc(raw_known),
                            viewer=overlay_viewer,
                            valid=valid,
                        )
                result = await overlay_result(
                    eng, result, viewer=overlay_viewer, cache={}, historical=historical
                )
            # FU-ASSET: the one post-read point. Only the outermost verb gets here (nested verbs
            # and system scopes returned above) and only after the viewer filter, so a hook sees
            # exactly what the caller will see.
            after = getattr(eng, "_after_read", None)
            if after is not None:
                result = await after(verb, namespace, result)
            return result

        return wrapper

    return deco


def record_in_scope(
    verb: str, reader_namespace: str, record_namespace: str, *, viewer: str | None = None
) -> bool:
    """A by-id read: the record must live in the reader's namespace (exact match). Emits
    ``scope.refused`` with ``cross_tenant`` / ``cross_owner`` otherwise."""
    reason = cross_scope_reason(Scope.from_namespace(reader_namespace), record_namespace)
    if reason is None:
        return True
    tap.event(
        "scope.refused",
        verb=verb,
        namespace=reader_namespace,
        reason=reason,
        viewer=viewer is not None,
    )
    return False
