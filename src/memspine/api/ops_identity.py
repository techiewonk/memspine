"""Entity reads that join a grantee's own records with explicitly bound foreign ones."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from memspine.api.ops_memory import _shared_record_view
from memspine.memories.shared import shared_identity
from memspine.services.storage.entity_index_tables import entity_index_store_of
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.trust.pipeline.erasure_state import visible_id
from memspine.trust.privacy import current_principal
from memspine.trust.visibility import visible_to


async def entity_records(
    eng: Any, entity_id: str, namespace: str, *, known_at: datetime | None = None
) -> list[MemoryRecord]:
    """A grantee's live local plus explicitly bound foreign entity records.

    The source IDs remain namespace-owned; this is a read-only assembled view.
    Historical reads conservatively omit updated source versions whose older
    content cannot be reconstructed from the current record row.
    """
    if known_at is not None and known_at.utcoffset() is None:
        raise ValueError("known_at must be timezone-aware")
    storage = eng._require_started()
    index = entity_index_store_of(storage)
    viewer = current_principal()
    found: dict[str, MemoryRecord] = {}

    def current_at(record: MemoryRecord | None, owner: str) -> bool:
        return bool(
            record is not None
            and record.namespace == owner
            and record.status is RecordStatus.ACTIVATED
            and not record.quarantined
            and visible_id(eng, record.record_id)
            and (known_at is None or (record.version == 1 and record.recorded_at <= known_at))
            and (viewer is None or visible_to(record, viewer))
            and eng._consent_ok(record)
        )

    for row in await index.select(namespace, "link", entity_id=entity_id):
        record = await storage.get_record(row.key)
        if current_at(record, namespace):
            assert record is not None
            found[record.record_id] = eng._inflate.inflate(record)

    if eng._shared is None:
        return list(found.values())
    grants = await eng._shared.grants_to(namespace)
    for binding in await shared_identity.visible_bindings(eng, namespace, known_at=known_at):
        if binding.keep.id != entity_id:
            continue
        owner = binding.absorb.namespace
        for row in await index.select(owner, "link", entity_id=binding.absorb.id):
            record = await storage.get_record(row.key)
            if not current_at(record, owner):
                continue
            assert record is not None
            if (
                binding.allowed_types is not None
                and record.memory_type not in binding.allowed_types
            ):
                continue
            viewed = await _shared_record_view(eng, record, namespace, grants)
            if viewed is not None:
                found[viewed.record_id] = viewed
    return list(found.values())
