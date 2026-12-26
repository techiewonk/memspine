"""Results and keys of the intake gateway."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass

from memspine.ingest.intake import scope_key, write_id
from memspine.schemas.public.receipt import Receipt
from memspine.schemas.steps.shared import Scope, Segment
from memspine.services.storage.entity_index_tables import EntityIndexRow
from memspine.store.entity_pin import PinProof
from memspine.store.records import MemoryRecord

#: ADR-090 (DS-05): the record (and ladder action) each ``write`` adapter apply produced, by
#: write id, for the ``Engine.write`` call waiting on it in this task.
_WRITE_RESULTS: ContextVar[dict[str, tuple[MemoryRecord, str]] | None] = ContextVar(
    "memspine_write_results", default=None
)


@dataclass(frozen=True)
class _LandedPinOutcome:
    record: MemoryRecord
    action: str = "added"
    subject_link: EntityIndexRow | None = None
    entity_revision: tuple[int, int] | None = None
    write_event_id: str | None = None
    accepted_seq: int | None = None
    accepted_proof: PinProof | None = None
    viewer: str | None = None


class SimulatedCrash(BaseException):
    """Raised by a test's ``IntakeGateway.fault`` hook at a named boundary."""


@dataclass(frozen=True)
class IdempotencyKey:
    """The identity of one segment write (W-03, S3-3).

    ``value`` is ``hash(owner scope, source id, version, position, content)``; position is the source
    time when the segment has one, else its index. The caller's own id (``caller_id``) is kept as a
    hint and never decides identity (S3-3: a client key must not let one caller's retry collide with
    another's write). The same words in a later source are a new write.
    """

    value: str
    caller_id: str | None = None

    @classmethod
    def of(
        cls, scope: Scope, source_id: str, version: int, seg: Segment, occurrence: int = 0
    ) -> IdempotencyKey:
        return cls(write_id(scope_key(scope), source_id, version, seg, occurrence), seg.caller_id)


@dataclass(frozen=True)
class GatewayResult:
    receipt: Receipt
    record_ids: tuple[str, ...]  # one per segment that became a record, in segment order
    replayed: bool = False
    noop: bool = False
