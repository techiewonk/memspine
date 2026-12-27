"""Trust: erasure (T5-04; LIB-09 ``trust/erasure_plan.py``), behind ``privacy.erasure``.

A hard forget plans over the lineage graph instead of cascading by ``source.parents``:

1. the graph is the lineage table (``write.lineage_table``) plus the edges the records and the log
   name (``source.parents`` = ``support``; ``consolidation`` / ``reflection`` / CONSOLIDATE member
   lists = ``member``), so a flag-off history still plans;
2. ``plan_erasure`` gives each dependant one action (``hide_and_rederive``, ``unbind_and_hide``,
   ``rerun_summary``, ``keep``);
3. the erasure state (erased and hidden ids, generation) is set first, so the erased record and its
   hidden dependants are invisible at once (every read gate ends in ``Engine._consent_ok``, which
   asks :func:`visible_id`; the read cache revalidates every hit, POL-1);
4. a content-free manifest (ids and the erasure generation) is stored as a MARKER event, with the
   hidden ids, the re-derivation queue and the purge ids (all ids, never content);
5. the erased record goes through the ordinary hard-forget path, its lineage edges are removed, and
   a tracked purge job removes erased and hidden ids from the vector, lexical and graph indexes and
   bumps the cache generation, one task at a time, with progress;
6. ``hide_and_rederive`` / ``rerun_summary`` items wait in a queue the offline runner consumes
   (:func:`queue`, :func:`release`); this module never re-derives.

The in-memory state is rebuilt from the MARKER events at start (:func:`load`).
"""

from __future__ import annotations

from memspine.trust.pipeline.erasure_state.cap import (
    _prepare_conditional_cap,
    resume_conditional_caps,
)
from memspine.trust.pipeline.erasure_state.correction import (
    prepare_window_correction_compensation,
    reopen_after_cancel,
    restore_after_hiding,
    resume_window_correction_compensation,
    settle_edit,
)
from memspine.trust.pipeline.erasure_state.forgetting import (
    _finish_forget,
    _forget_under_lock,
    forget,
)
from memspine.trust.pipeline.erasure_state.markers import (
    DROPPED,
    MARKER_DROP,
    MARKER_MANIFEST,
    MARKER_PURGE,
    MARKER_RELEASE,
    PURGE_BATCH,
    PURGE_STORES,
    enabled,
    queue,
    state,
    status,
    visible_id,
)
from memspine.trust.pipeline.erasure_state.planning import build_graph, classify_descendants
from memspine.trust.pipeline.erasure_state.replay import (
    load,
    manifests,
    mark_dropped,
    reapply_manifests,
    release,
    resume_purges,
)
from memspine.trust.pipeline.erasure_state.witness import _erased_correction_witness

__all__ = [
    "DROPPED",
    "MARKER_DROP",
    "MARKER_MANIFEST",
    "MARKER_PURGE",
    "MARKER_RELEASE",
    "PURGE_BATCH",
    "PURGE_STORES",
    "_erased_correction_witness",
    "_finish_forget",
    "_forget_under_lock",
    "_prepare_conditional_cap",
    "build_graph",
    "classify_descendants",
    "enabled",
    "forget",
    "load",
    "manifests",
    "mark_dropped",
    "prepare_window_correction_compensation",
    "queue",
    "reapply_manifests",
    "release",
    "reopen_after_cancel",
    "restore_after_hiding",
    "resume_conditional_caps",
    "resume_purges",
    "resume_window_correction_compensation",
    "settle_edit",
    "state",
    "status",
    "visible_id",
]
