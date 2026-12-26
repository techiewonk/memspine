"""Session windows: reopen, build, flush, close (F-09)."""

from __future__ import annotations

from memspine.ingest.windows.activation import activate_derivation_policy
from memspine.ingest.windows.building import (
    _build_windows,
    _envelope_stages,
    _prepass,
    forget_learned_aliases,
    register_outbox_factory,
)
from memspine.ingest.windows.compensation import _remove_window_derived
from memspine.ingest.windows.readiness import (
    inspect_unresolved_annotations,
    readiness,
    unresolved_annotations,
    wait_for_pending,
)
from memspine.ingest.windows.sessions import (
    _deposit_window_episode,
    _reopen_session,
    _window_session_closed,
    close_session,
    end_session,
    flush_windows,
    online_extractor,
)
from memspine.ingest.windows.sources import _decide_change, _load_source_record

__all__ = [
    "_build_windows",
    "_decide_change",
    "_deposit_window_episode",
    "_envelope_stages",
    "_load_source_record",
    "_prepass",
    "_remove_window_derived",
    "_reopen_session",
    "_window_session_closed",
    "activate_derivation_policy",
    "close_session",
    "end_session",
    "flush_windows",
    "forget_learned_aliases",
    "inspect_unresolved_annotations",
    "online_extractor",
    "readiness",
    "register_outbox_factory",
    "unresolved_annotations",
    "wait_for_pending",
]
