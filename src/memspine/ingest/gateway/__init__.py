"""Intake gateway (W2-01; W-01, W-02, W-03, W-24): the one door in front of the old write doors.

``ingest_messages``, ``write_episode`` and ``ingest`` become adapters (canonical intake): each call
is turned into a :class:`~memspine.schemas.steps.shared.SourceEnvelope`, run through the pure
``IntakeBook`` (LIB-30: validation, S3-3 write ids, idempotent retry, document version diff,
receipt), and the segments that are new go through the old write path unchanged.

Commit order (every arrow is a crash boundary, tested):

    validate -> [pre_commit] -> ledger commit (one SQL transaction) -> [post_commit] ->
    apply (old door, one record per segment, tagged ``idem:<write id>``) -> [pre_mark] ->
    ledger mark applied (real record ids, readiness, apply payload dropped) -> [post_mark]

* Before the ledger commit nothing is stored, so a retry writes everything.
* After it the apply payload is durable: ``start()`` calls :func:`recover`, which finds the records
  that already landed by their ``idem:`` tag and writes only the rest. A retry of the same call
  before a restart finishes the pending apply in-line, then returns the original receipt.
* After the mark a retry is a pure replay: the original receipt, no new record.

Receipt readiness is honest: ``raw_search`` becomes ``ready`` only once the records exist. ``facts``,
``graph`` and ``summaries`` are ``pending`` when their configured window pipeline has derivation to
prove. They become ``ready`` when the outbox barrier covers the completed effects for eligible turns
and discovery has settled any sources with a durable policy exclusion. Without the outbox they
stay ``pending``. ``profile`` is ``unavailable``: no per-write step produces it.

Names from the plan: ``IdempotencyKey`` and ``SourceVersioner`` are defined here;
``DerivationIntent`` is ``memspine.derive.run.intent``.
"""

from __future__ import annotations

from memspine.ingest.gateway.door import (
    IntakeGateway,
    accepts_writes,
    gateway_of,
    ingest_asset,
    ingest_data,
    ingest_resolved_messages,
    recover,
    submit_write,
)
from memspine.ingest.gateway.helpers import _policy_revision, capabilities_of
from memspine.ingest.gateway.types import (
    _WRITE_RESULTS,
    GatewayResult,
    IdempotencyKey,
    SimulatedCrash,
)
from memspine.ingest.gateway.versions import SourceVersioner

__all__ = [
    "_WRITE_RESULTS",
    "GatewayResult",
    "IdempotencyKey",
    "IntakeGateway",
    "SimulatedCrash",
    "SourceVersioner",
    "_policy_revision",
    "accepts_writes",
    "capabilities_of",
    "gateway_of",
    "ingest_asset",
    "ingest_data",
    "ingest_resolved_messages",
    "recover",
    "submit_write",
]
