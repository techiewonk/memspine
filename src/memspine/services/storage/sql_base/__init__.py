"""Dialect-neutral SQL storage base (D-36, Phase 6): the single write door (D0.1)
shared by the SQLite and Postgres adapters.

Everything here is portable SQLAlchemy Core over the injected client's async
engine; the only dialect-specific pieces are dispatched at runtime from the
bound engine's dialect:

- ``_insert(table)`` picks ``sqlalchemy.dialects.{sqlite,postgresql}.insert`` —
  both expose ``on_conflict_do_update`` with the same shape (D-36 upsert).
- ``_greatest(a, b)`` picks SQLite's scalar ``max(a, b)`` vs Postgres'
  ``greatest(a, b)`` for the advance-only offset high-water mark.

Subclasses supply only ``start()`` (schema bring-up differs: SQLite runs Alembic
for files / ``create_all`` for ``:memory:``; Postgres runs its fresh Alembic baseline) and
``manifest`` (the backend name). The event-log modes (D-45), zstd payload
compression (D-45/D-32), and M7 erasure all live here unchanged.
"""

from __future__ import annotations

from memspine.services.storage.sql_base.appending import AppendPart
from memspine.services.storage.sql_base.entity_index import EntityIndexPart
from memspine.services.storage.sql_base.erasure import ErasurePart
from memspine.services.storage.sql_base.events import EventsPart
from memspine.services.storage.sql_base.intake import IntakePart
from memspine.services.storage.sql_base.lineage import LineagePart
from memspine.services.storage.sql_base.records import RecordsPart
from memspine.services.storage.sql_base.records_projection import RecordsProjectionPart
from memspine.services.storage.sql_base.retention import RetentionPart
from memspine.services.storage.sql_base.support import SqlClient

__all__ = ["SqlClient", "SqlStorage"]


class SqlStorage(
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
    """Event log + relational read model over any SQLAlchemy-supported dialect."""
