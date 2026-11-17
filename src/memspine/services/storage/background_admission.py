"""Context for detached work that must acquire its own native admission holders.

Only the two task-owned admission bindings and graph SQL delegation are removed.
Trace, privacy, priority, namespace, and job context keep their caller values.
Structured children of an active operation intentionally use the caller Context.
"""

from __future__ import annotations

from contextvars import Context, copy_context

from memspine.services.storage.graph_admission import (
    _clear_background_admission as _clear_graph,
)
from memspine.services.storage.maintenance_admission import (
    _clear_background_admission as _clear_maintenance,
)


def background_admission_context() -> Context:
    """Copy the caller Context, omitting only stale task-owned admission bindings."""
    context = copy_context()
    context.run(_clear_maintenance)
    context.run(_clear_graph)
    return context
