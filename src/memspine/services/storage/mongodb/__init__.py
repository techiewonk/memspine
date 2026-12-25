"""MongoDB ``records`` store (RM-112, ADR-081): the :class:`RecordsStore` port without SQL.

The adapter receives an open :class:`~memspine.clients.mongodb.MongoConnector` and never opens
a connection itself (``docs/CLIENT_ADAPTER_FACTORY_STANDARD.md``). It needs a replica set or a
sharded cluster: every log append is a multi-document transaction (the connector refuses a
standalone server). Contract text: ``docs/RECORDS_STORE_CONTRACT.md``.

Collections (``<prefix><name>``; schema version :data:`SCHEMA_REVISION` in ``meta``):

* ``events`` - the append-only log. ``_id`` is the ``seq``, taken from the ``events`` counter
  document by ``findOneAndUpdate($inc)`` INSIDE the append transaction, so two appenders
  conflict on the counter and serialise: seqs are dense, strictly increasing in commit order
  and never reused (an aborted append rolls the counter back with it). The payload is the
  canonical JSON bytes the fingerprint hashed (optionally zstd), so it round-trips exactly.
* ``outbox`` - outbox items, offset per ``(scope, stage)`` from a counter document in the
  same transaction as the event; a ``$jsonSchema`` validator is the store-side constraint.
* ``offsets`` - projector high-water marks (``$max`` upsert: advance-only, race-free).
* ``leases`` - epoch-fenced leases, judged by the server clock (``$$NOW``), on a sync client.
* ``records`` - the read model: the record as its pydantic JSON plus the indexed key fields.
* ``lineage`` - (child, parent, role) edges, unique, ordered by a counter-assigned ``order``.
* ``counters`` / ``meta`` - sequence counters, the schema version document and the deployment
  identity document (``_id: "deployment"``).
* ``projector_bindings`` - the provider target each projector checkpoint belongs to (RM-112).

Event-log modes: ``full`` and ``rolling``. ``ephemeral`` is refused: a cluster store that
persists nothing has no reason to exist, and an in-process seq is not shared by processes.
"""

from __future__ import annotations

from memspine.services.storage.mongodb.appending import AppendPart
from memspine.services.storage.mongodb.bindings import MongoProjectionBindingStore
from memspine.services.storage.mongodb.entity_index import EntityIndexPart
from memspine.services.storage.mongodb.entity_index_store import MongoEntityIndexStore
from memspine.services.storage.mongodb.erasure import ErasurePart
from memspine.services.storage.mongodb.events import EventsPart
from memspine.services.storage.mongodb.intake import IntakePart
from memspine.services.storage.mongodb.leases import MongoLeaseTable
from memspine.services.storage.mongodb.lineage import LineagePart
from memspine.services.storage.mongodb.records import RecordsPart
from memspine.services.storage.mongodb.records_projection import RecordsProjectionPart
from memspine.services.storage.mongodb.retention import RetentionPart
from memspine.services.storage.mongodb.support import SCHEMA_REVISION, SCHEMA_VERSION

__all__ = [
    "SCHEMA_REVISION",
    "SCHEMA_VERSION",
    "MongoEntityIndexStore",
    "MongoLeaseTable",
    "MongoProjectionBindingStore",
    "MongoRecordsStore",
]


class MongoRecordsStore(
    EventsPart,
    AppendPart,
    RetentionPart,
    ErasurePart,
    EntityIndexPart,
    RecordsProjectionPart,
    RecordsPart,
    LineagePart,
    IntakePart,
):
    """Event log, outbox, offsets, leases, read model and lineage in one MongoDB database."""
