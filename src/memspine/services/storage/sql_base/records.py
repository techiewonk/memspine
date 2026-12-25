"""The read model: store, find and list memory records."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

import orjson
from sqlalchemy import String, any_, bindparam, delete, func, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection

from memspine.config.constants import READ_RECORD_MEMO_MAX, RECORD_BATCH_CHUNK
from memspine.exceptions import StorageError
from memspine.services.storage.records_port import shares_listed_records
from memspine.services.storage.sql_base.state import SqlState
from memspine.services.storage.sql_base.support import _iso, _parse_ts
from memspine.services.storage.sqlite.schema import (
    memory_records,
    record_append_erasure_fence,
    record_append_identity,
    record_projection_visibility,
)
from memspine.store.claim_cardinality import group_key, record_group_of
from memspine.store.records import MemoryRecord


class RecordsPart(SqlState):
    """The read model: store, find and list memory records."""

    # ── relational read model ────────────────────────────────────────────────

    async def _put_record_on(self, conn: AsyncConnection, record: MemoryRecord) -> None:
        group = record_group_of(record)
        values = {
            "namespace": record.namespace,
            "claim_group_key": group_key(group) if group is not None else None,
            "memory_type": record.memory_type,
            "content": record.content,
            "content_fingerprint": record.content_fingerprint,
            "entity": record.entity,
            "attribute": record.attribute,
            "valid_from": _iso(record.valid_from),
            "valid_to": _iso(record.valid_to) if record.valid_to else None,
            "recorded_at": _iso(record.recorded_at),
            "superseded_at": _iso(record.superseded_at) if record.superseded_at else None,
            "source": orjson.dumps(record.source.model_dump()),
            "status": record.status.value,
            "version": record.version,
            "history": orjson.dumps([v.model_dump(mode="json") for v in record.history]),
            "evolve_to": record.evolve_to,
            "pii_tier": record.pii_tier.value,
            "consent_tags": orjson.dumps(record.consent_tags),
            "scoring": orjson.dumps(record.scoring.model_dump(mode="json")),
            "trust": record.trust,
            "quarantined": record.quarantined,
            "instruction_flag": record.instruction_flag,
            "simhash": record.simhash,
            "minhash_sig": record.minhash_sig,
            "tier": record.tier,
            "content_zstd": record.content_zstd,
            "corroborations": record.corroborations,
            "skill_stage": record.skill_stage,
            "reflection_depth": record.reflection_depth,
            "group_id": record.group_id,
            "tags": orjson.dumps(record.tags),
            "invalid_at": _iso(record.invalid_at) if record.invalid_at else None,
            "session_key": record.source.message_id,  # I6
            "source_role": record.source.role,  # I6
            "layer": record.layer,  # F-02a envelope
            "type_tag": record.type_tag,
            "provenance_class": record.provenance_class,
            "spk": record.axes.speaker,
            "addr": record.axes.addressee,
            "ask": record.axes.asker,
            "sub": orjson.dumps(record.axes.subject),
            "fingerprint": orjson.dumps(record.fingerprint.model_dump(mode="json")),
            "schema_version": record.schema_version,
            "source_at": _iso(record.source_at) if record.source_at else None,  # F-02b
            "source_precision": record.source_precision,
            "event_precision": record.event_precision,
            "event_approximate": 1 if record.event_approximate else None,
            "event_basis": record.event_basis,
            "source_tz": record.source_tz,  # W2-02
            "participants": orjson.dumps(record.axes.participants)
            if record.axes.participants
            else None,
        }
        stmt = self._insert(memory_records).values(record_id=record.record_id, **values)
        stmt = stmt.on_conflict_do_update(index_elements=["record_id"], set_=values)
        await conn.execute(stmt)

    async def upsert_record(self, record: MemoryRecord) -> None:
        async with self._client.engine.begin() as conn:
            await self._source_then_entity_lock(conn, None)
            await self._records_writer_lock(conn)
            fenced = await conn.scalar(
                select(record_append_erasure_fence.c.record_id).where(
                    record_append_erasure_fence.c.record_id == record.record_id
                )
            )
            if fenced is not None:
                raise StorageError("record id is permanently erased")
            owner = await conn.scalar(
                select(memory_records.c.namespace).where(
                    memory_records.c.record_id == record.record_id
                )
            )
            if owner is not None and owner != record.namespace:
                raise StorageError("record id belongs to another namespace")
            append_owner = await conn.scalar(
                select(record_append_identity.c.namespace).where(
                    record_append_identity.c.record_id == record.record_id
                )
            )
            if append_owner is not None and append_owner != record.namespace:
                raise StorageError("record id belongs to another namespace")
            await self._put_record_on(conn, record)
        self._forget_listed(record.record_id, record.namespace)

    async def get_record(self, record_id: str) -> MemoryRecord | None:
        stmt = select(memory_records).where(memory_records.c.record_id == record_id)
        async with self._client.engine.connect() as conn:
            row = (await conn.execute(stmt)).first()
        return self._row_to_record(row._mapping) if row is not None else None

    async def claim_group_page(
        self, namespace: str, group_key: str, *, after_id: str | None, limit: int
    ) -> list[MemoryRecord]:
        """Peer read of one physical claim-group page; callers apply policy."""
        if limit <= 0:
            return []
        stmt = select(memory_records).where(
            memory_records.c.namespace == namespace,
            memory_records.c.claim_group_key == group_key,
        )
        if after_id is not None:
            stmt = stmt.where(memory_records.c.record_id > after_id)
        async with self._client.engine.connect() as conn:
            rows = (
                await conn.execute(stmt.order_by(memory_records.c.record_id).limit(limit))
            ).all()
        return [self._row_to_record(row._mapping) for row in rows]

    async def claim_group_snapshot(self, namespace: str, group_key: str) -> list[MemoryRecord]:
        """Read all currently visible group peers from one statement snapshot."""
        hidden = (
            select(record_projection_visibility.c.record_id)
            .where(
                record_projection_visibility.c.namespace == namespace,
                record_projection_visibility.c.record_id == memory_records.c.record_id,
                or_(
                    record_projection_visibility.c.erased.is_(True),
                    record_projection_visibility.c.hidden.is_(True),
                ),
            )
            .exists()
        )
        fenced = (
            select(record_append_erasure_fence.c.record_id)
            .where(record_append_erasure_fence.c.record_id == memory_records.c.record_id)
            .exists()
        )
        stmt = (
            select(memory_records)
            .where(
                memory_records.c.namespace == namespace,
                memory_records.c.claim_group_key == group_key,
                ~hidden,
                ~fenced,
            )
            .order_by(memory_records.c.record_id)
        )
        async with self._client.engine.connect() as conn:
            rows = (await conn.execute(stmt)).all()
        return [self._row_to_record(row._mapping) for row in rows]

    async def hidden_or_erased_record_ids(
        self, namespace: str, record_ids: Sequence[str]
    ) -> set[str]:
        """Read current negative visibility for historical candidates in one snapshot."""
        if not namespace:
            raise StorageError("record visibility requires a namespace")
        if any(not isinstance(record_id, str) or not record_id for record_id in record_ids):
            raise StorageError("record visibility requires nonempty record IDs")
        ids = list(dict.fromkeys(record_ids))
        if not ids:
            return set()
        chunks = [ids[i : i + RECORD_BATCH_CHUNK] for i in range(0, len(ids), RECORD_BATCH_CHUNK)]
        excluded: set[str] = set()
        async with self._client.engine.connect() as conn:
            if self._is_postgres:
                await conn.execution_options(isolation_level="REPEATABLE READ")
            async with conn.begin():
                for chunk in chunks:
                    hidden = await conn.execute(
                        select(record_projection_visibility.c.record_id).where(
                            record_projection_visibility.c.namespace == namespace,
                            record_projection_visibility.c.record_id.in_(chunk),
                            or_(
                                record_projection_visibility.c.erased.is_(True),
                                record_projection_visibility.c.hidden.is_(True),
                            ),
                        )
                    )
                    fenced = await conn.execute(
                        select(record_append_erasure_fence.c.record_id).where(
                            record_append_erasure_fence.c.record_id.in_(chunk)
                        )
                    )
                    excluded.update(str(row.record_id) for row in hidden)
                    excluded.update(str(row.record_id) for row in fenced)
        return excluded

    async def get_records(self, record_ids: Sequence[str]) -> dict[str, MemoryRecord]:
        """The records among ``record_ids`` that exist, keyed by id (missing ids are
        absent); duplicates are read once. Equal to one :meth:`get_record` per id, in
        one query per chunk: Postgres binds the ids as one array (``= ANY``), SQLite
        as ``IN`` lists of at most :data:`RECORD_BATCH_CHUNK` ids (its bind limit)."""
        ids = list(dict.fromkeys(str(r) for r in record_ids if r))
        if not ids:
            return {}
        if self._is_postgres:
            chunks = [ids]
        else:
            chunks = [
                ids[i : i + RECORD_BATCH_CHUNK] for i in range(0, len(ids), RECORD_BATCH_CHUNK)
            ]
        out: dict[str, MemoryRecord] = {}
        async with self._client.engine.connect() as conn:
            for chunk in chunks:
                cond = (
                    memory_records.c.record_id
                    == any_(bindparam("record_ids", chunk, type_=ARRAY(String)))
                    if self._is_postgres
                    else memory_records.c.record_id.in_(chunk)
                )
                for row in (await conn.execute(select(memory_records).where(cond))).all():
                    record = self._row_to_record(row._mapping)
                    out[record.record_id] = record
        return out

    async def list_namespaces(self) -> list[str]:
        """Every namespace with at least one materialized record — the sweep
        surface for the lifecycle pipelines (M2/M3/M6)."""
        stmt = select(memory_records.c.namespace).distinct().order_by(memory_records.c.namespace)
        async with self._client.engine.connect() as conn:
            rows = (await conn.execute(stmt)).all()
        return [str(row[0]) for row in rows]

    async def list_records(
        self,
        namespace: str,
        memory_type: str | None = None,
        group_id: str | None = None,
    ) -> list[MemoryRecord]:
        stmt = select(memory_records).where(memory_records.c.namespace == namespace)
        if memory_type is not None:
            stmt = stmt.where(memory_records.c.memory_type == memory_type)
        if group_id is not None:  # D2 sub-scoping facet
            stmt = stmt.where(memory_records.c.group_id == group_id)
        deadline = asyncio.get_running_loop().time() + float(
            getattr(self._client, "busy_timeout_s", 5.0)
        )
        delay = 0.005
        while True:
            try:
                async with self._client.engine.connect() as conn:
                    rows = (await conn.execute(stmt)).all()
                break
            except OperationalError as exc:
                # SQLite shared-cache :memory: databases report SQLITE_LOCKED
                # ("database table is locked"), which PRAGMA busy_timeout does
                # not retry. A concurrent grant/write is short-lived; retry the
                # read until the configured client deadline so callers observe
                # either the state before or after the transaction, never an
                # infrastructure exception or a torn partial result.
                if (
                    self._is_postgres
                    or "locked" not in str(exc).lower()
                    or asyncio.get_running_loop().time() >= deadline
                ):
                    raise
                await asyncio.sleep(delay)
                delay = min(delay * 2, 0.05)
        if shares_listed_records():
            return self._shared_records(namespace, rows, whole=memory_type is None and not group_id)
        return [self._row_to_record(row._mapping) for row in rows]

    def _shared_records(
        self, namespace: str, rows: Sequence[Any], *, whole: bool
    ) -> list[MemoryRecord]:
        """RM-161: the records of ``rows``, reusing the record built for an identical row by an
        earlier shared listing (no validation). A whole-namespace listing replaces the
        namespace's entries, so rows deleted elsewhere do not linger in memory."""
        memo = self._listed.pop(namespace, {})
        kept: dict[str, tuple[tuple[Any, ...], MemoryRecord]] = {} if whole else memo
        out: list[MemoryRecord] = []
        for row in rows:
            values = tuple(row)
            mapping = row._mapping
            record_id = mapping["record_id"]
            hit = memo.get(record_id)
            if hit is not None and hit[0] == values:
                record = hit[1]
            else:
                record = self._row_to_record(mapping)
            if record_id not in self._deleted_ids:
                kept[record_id] = (values, record)
            out.append(record)
        self._listed[namespace] = kept  # most recently listed last
        total = sum(len(entries) for entries in self._listed.values())
        while total > READ_RECORD_MEMO_MAX and self._listed:
            oldest = next(iter(self._listed))
            total -= len(self._listed.pop(oldest))
        return out

    def _forget_listed(self, record_id: str, namespace: str | None = None) -> None:
        """RM-161: drop the shared listing entry of one record (it is being written or
        deleted), in ``namespace`` or, unknown, in every namespace."""
        if namespace is not None:
            entries = self._listed.get(namespace)
            if entries is not None:
                entries.pop(record_id, None)
            return
        for entries in self._listed.values():
            entries.pop(record_id, None)

    async def list_session_records(
        self, namespace: str, session_key: str, roles: Sequence[str] | None = None
    ) -> list[MemoryRecord]:
        """I6: one conversation of one namespace, through ``ix_memory_records_ns_session``
        (optionally only some speaker roles)."""
        stmt = select(memory_records).where(
            memory_records.c.namespace == namespace,
            memory_records.c.session_key == session_key,
        )
        if roles is not None:
            stmt = stmt.where(memory_records.c.source_role.in_(list(roles)))
        async with self._client.engine.connect() as conn:
            rows = (await conn.execute(stmt)).all()
        return [self._row_to_record(row._mapping) for row in rows]

    async def quarantined_ids(self, record_ids: Sequence[str]) -> set[str]:
        """The ids among ``record_ids`` whose record exists and is quarantined.

        One query in place of a ``get_record`` per id when only the quarantine
        flag is needed (the firewall's neighbour check)."""
        if not record_ids:
            return set()
        stmt = select(memory_records.c.record_id, memory_records.c.quarantined).where(
            memory_records.c.record_id.in_(list(dict.fromkeys(record_ids)))
        )
        async with self._client.engine.connect() as conn:
            rows = (await conn.execute(stmt)).all()
        return {str(row[0]) for row in rows if row[1]}

    async def recent_contents(self, namespace: str, limit: int) -> list[str]:
        """Contents of the ``limit`` most recently recorded non-quarantined
        records of a namespace, oldest first.

        Equal to filtering :meth:`list_records` on ``not quarantined``, stable-
        sorting by ``recorded_at`` and keeping the last ``limit``, without
        building a :class:`MemoryRecord` per row. The rows come from the same
        unordered namespace select as :meth:`list_records`, so ties on
        ``recorded_at`` keep the same relative order."""
        stmt = select(
            memory_records.c.content,
            memory_records.c.recorded_at,
            memory_records.c.quarantined,
        ).where(memory_records.c.namespace == namespace)
        async with self._client.engine.connect() as conn:
            rows = (await conn.execute(stmt)).all()
        live = [(_parse_ts(row[1]), str(row[0])) for row in rows if not row[2]]
        live.sort(key=lambda pair: pair[0])
        return [content for _, content in live[-limit:]] if limit > 0 else []

    async def layer_counts(self, namespace: str) -> dict[str, int]:
        """Count live current-format records by their persisted layer."""
        statement = (
            select(memory_records.c.layer, func.count())
            .where(
                memory_records.c.namespace == namespace,
                memory_records.c.status.in_(("activated", "resolving")),
                memory_records.c.quarantined.is_(False),
            )
            .group_by(memory_records.c.layer)
        )
        async with self._client.engine.connect() as conn:
            rows = (await conn.execute(statement)).all()
        return {str(row[0]): int(row[1]) for row in rows}

    async def count_quarantined(self, namespace: str) -> int:
        """How many rows of ``namespace`` carry the quarantine flag (#63: the
        firewall oversamples its neighbour query by this much)."""
        stmt = (
            select(func.count())
            .select_from(memory_records)
            .where(
                memory_records.c.namespace == namespace,
                memory_records.c.quarantined.is_(True),
            )
        )
        async with self._client.engine.connect() as conn:
            return int((await conn.execute(stmt)).scalar_one())

    async def list_quarantined(self, namespace: str) -> list[MemoryRecord]:
        """:meth:`list_records` narrowed to rows whose quarantine flag is set,
        in the same relative order (the corroboration scan only visits those)."""
        stmt = select(memory_records).where(
            memory_records.c.namespace == namespace,
            memory_records.c.quarantined.is_(True),
        )
        async with self._client.engine.connect() as conn:
            rows = (await conn.execute(stmt)).all()
        return [self._row_to_record(row._mapping) for row in rows]

    async def find_active_fact(
        self, namespace: str, entity: str, attribute: str
    ) -> MemoryRecord | None:
        """The currently-valid record for one (entity, attribute) key (M4):
        open validity (valid_to IS NULL), not deleted, NOT quarantined (E1: a
        quarantined claim must never act as the incumbent fact the conflict
        ladder defends), latest recorded_at. SEMANTIC records only (ADR-016):
        other types reuse the key columns for non-fact identities — a skill's
        name, a prospective watch's watched target — and none of those may
        become the incumbent the M4 ladder supersedes (a semantic write would
        otherwise archive the watch instead of firing it)."""
        stmt = (
            select(memory_records)
            .where(
                memory_records.c.namespace == namespace,
                memory_records.c.memory_type == "semantic",
                memory_records.c.entity == entity,
                memory_records.c.attribute == attribute,
                memory_records.c.valid_to.is_(None),
                memory_records.c.status != "deleted",
                memory_records.c.quarantined.is_(False),
            )
            .order_by(memory_records.c.recorded_at.desc())
            .limit(1)
        )
        async with self._client.engine.connect() as conn:
            row = (await conn.execute(stmt)).first()
        return self._row_to_record(row._mapping) if row is not None else None

    async def find_active_untyped_fact(
        self, namespace: str, entity: str, attribute: str
    ) -> MemoryRecord | None:
        """Latest eligible M4 incumbent without a typed claim-group key."""
        stmt = (
            select(memory_records)
            .where(
                memory_records.c.namespace == namespace,
                memory_records.c.memory_type == "semantic",
                memory_records.c.entity == entity,
                memory_records.c.attribute == attribute,
                memory_records.c.valid_to.is_(None),
                memory_records.c.status != "deleted",
                memory_records.c.quarantined.is_(False),
                memory_records.c.claim_group_key.is_(None),
            )
            .order_by(memory_records.c.recorded_at.desc())
            .limit(1)
        )
        async with self._client.engine.connect() as conn:
            row = (await conn.execute(stmt)).first()
        return self._row_to_record(row._mapping) if row is not None else None

    async def delete_all_records(self) -> None:
        """Projector rebuild support: drop the read model, keep the log."""
        async with self._client.engine.begin() as conn:
            await self._source_then_entity_lock(conn, None)
            await self._records_writer_lock(conn)
            await conn.execute(delete(memory_records))
        self._listed.clear()
        self._deleted_ids.clear()  # the rebuild re-derives the read model from the redacted log

    async def _delete_record_on(self, conn: AsyncConnection, record_id: str) -> None:
        await conn.execute(delete(memory_records).where(memory_records.c.record_id == record_id))

    async def delete_record(self, record_id: str) -> None:
        """M7 hard-delete: remove one row from the read model (projector-driven
        by a FORGET(hard) event; the log side is ``redact_event_payloads``)."""
        async with self._client.engine.begin() as conn:
            await self._source_then_entity_lock(conn, None)
            await self._records_writer_lock(conn)
            await self._delete_record_on(conn, record_id)
        self._forget_listed(record_id)
        self._deleted_ids.add(record_id)

    async def list_children(self, namespace: str, parent_ids: Sequence[str]) -> list[MemoryRecord]:
        """#43: records of ``namespace`` whose ``source.parents`` name any of
        ``parent_ids`` (derived records: mined facts, cues, reflections, edges).

        Scans the namespace's ``source`` column only, and loads full rows for
        the matches (an erasure-time call, not a hot path)."""
        wanted = set(parent_ids)
        if not wanted:
            return []
        stmt = select(memory_records.c.record_id, memory_records.c.source).where(
            memory_records.c.namespace == namespace
        )
        async with self._client.engine.connect() as conn:
            rows = (await conn.execute(stmt)).all()
        hits: list[str] = []
        for record_id, raw in rows:
            parents = orjson.loads(raw).get("parents") or []
            if wanted & set(map(str, parents)):
                hits.append(str(record_id))
        records = [await self.get_record(record_id) for record_id in hits]
        return [record for record in records if record is not None]

    def _row_to_record(self, row: Any) -> MemoryRecord:
        return MemoryRecord.model_validate(
            {
                "record_id": row["record_id"],
                "namespace": row["namespace"],
                "memory_type": row["memory_type"],
                "content": row["content"],
                "content_fingerprint": row["content_fingerprint"],
                "entity": row["entity"],
                "attribute": row["attribute"],
                "valid_from": row["valid_from"],
                "valid_to": row["valid_to"],
                "recorded_at": row["recorded_at"],
                "superseded_at": row["superseded_at"],
                "source": orjson.loads(row["source"]),
                "status": row["status"],
                "version": row["version"],
                "history": orjson.loads(row["history"]),
                "evolve_to": row["evolve_to"],
                "pii_tier": row["pii_tier"],
                "consent_tags": orjson.loads(row["consent_tags"]),
                "scoring": orjson.loads(row["scoring"]),
                "trust": row["trust"],
                "quarantined": row["quarantined"],
                "instruction_flag": row["instruction_flag"],
                "simhash": row["simhash"],
                "minhash_sig": row["minhash_sig"],
                "tier": row["tier"],
                "content_zstd": row["content_zstd"],
                "corroborations": row["corroborations"],
                "skill_stage": row["skill_stage"],
                "reflection_depth": row["reflection_depth"],
                "group_id": row["group_id"],
                "tags": orjson.loads(row["tags"]),
                "invalid_at": row["invalid_at"],
                **self._envelope_fields(row),
            }
        )

    @staticmethod
    def _envelope_fields(row: Any) -> dict[str, Any]:
        """Read explicit current envelope columns without old-row inference."""
        out: dict[str, Any] = {
            "schema_version": row["schema_version"],
            "type_tag": row["type_tag"],
            "provenance_class": row["provenance_class"],
            "layer": row["layer"],
        }
        axes = {"speaker": row["spk"], "addressee": row["addr"], "asker": row["ask"]}
        if row["sub"] is not None or any(v is not None for v in axes.values()):
            axes["subject"] = orjson.loads(row["sub"]) if row["sub"] is not None else []
            if row["participants"] is not None:  # W2-02
                axes["participants"] = orjson.loads(row["participants"])
            out["axes"] = axes
        out["fingerprint"] = orjson.loads(row["fingerprint"])
        for key in ("source_at", "source_precision", "event_precision", "event_basis", "source_tz"):
            if row[key] is not None:
                out[key] = row[key]
        if row["event_approximate"]:
            out["event_approximate"] = True
        return out
