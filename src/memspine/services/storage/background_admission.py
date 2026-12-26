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
from memspine.store.visibility_policy import forget_the_caller


def background_admission_context() -> Context:
    """Copy the caller Context without stale task-owned admission bindings and without the person
    whose call started the work (ADR-106): it goes on to serve other people."""
    context = copy_context()
    context.run(_clear_maintenance)
    context.run(_clear_graph)
    context.run(forget_the_caller)
    return context
