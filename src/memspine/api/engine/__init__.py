"""The Engine facade (D-01): one clean API over the event-sourced substrate.

Startup follows plan §4 (Phase-0 scope — runners join in Phase 1):

1. bootstrap secrets, then resolve config (two-phase, D-22)
2. validate the memory combination (C1b dependency closure) + required services (D-10)
3. construct services; missing service hard-fails naming the extra (D-10)
4. open the write door (event log) and register projectors
6. catch-up: projectors replay from their high-water marks
7. ``describe()`` returns the effective world
"""

from __future__ import annotations

from memspine.api.engine.background import BackgroundPart
from memspine.api.engine.composing import ComposingPart
from memspine.api.engine.erasure import ErasurePart
from memspine.api.engine.events import EventsPart
from memspine.api.engine.identity import IdentityPart
from memspine.api.engine.lifecycle import LifecyclePart
from memspine.api.engine.memory_types import MemoryTypesPart
from memspine.api.engine.models import ModelsPart
from memspine.api.engine.operations import OperationsPart
from memspine.api.engine.reading import ReadingPart
from memspine.api.engine.rebuild import RebuildPart
from memspine.api.engine.retrieval import RetrievalPart
from memspine.api.engine.trust import TrustPart
from memspine.api.engine.writing import WritingPart
from memspine.api.handle import Memory
from memspine.observability import bindings as _bindings
from memspine.schemas.durable import OwnerScope

__all__ = ["Engine"]


class Engine(
    LifecyclePart,
    ModelsPart,
    WritingPart,
    RetrievalPart,
    ReadingPart,
    ComposingPart,
    TrustPart,
    ErasurePart,
    MemoryTypesPart,
    IdentityPart,
    BackgroundPart,
    RebuildPart,
    EventsPart,
    OperationsPart,
):
    """Async-first facade; thin sync wrappers on the public verbs (D-01)."""

    # ── lifecycle ────────────────────────────────────────────────────────────

    def scope(
        self,
        scope: OwnerScope | str,
        *,
        principal: str | None = None,
        purpose: str | None = None,
        viewer: str | None = None,
        multi_party: bool = False,
    ) -> Memory:
        """A scoped handle (G-16 D): tenant/owner, principal, purpose and viewer are fixed once.

        A multi-party scope without a viewer bound to the principal raises
        :class:`~memspine.read.tiers.ReadRequestError`."""
        return Memory(
            self,
            scope,
            principal=principal,
            purpose=purpose,
            viewer=viewer,
            multi_party=multi_party,
        )


# RM-75: every public coroutine verb runs with this Engine's binding (gate, ledgers, tap).
# RM-75: every coroutine method, private ones too: the pipeline context callbacks, the facade
# helpers called from ``api.ops_*`` / ``api.handle`` and the window and sleep callbacks run as
# this Engine even when their caller (a direct pipeline call, a host thread) is unbound.
for _part in Engine.__mro__[:-1]:
    _bindings.bind_methods(_part)
