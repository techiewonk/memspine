"""Entity registry erasure and payload redaction in the event log."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import orjson
from sqlalchemy import func, or_, select, text

from memspine.exceptions import StorageError
from memspine.services.storage.entity_index_tables import entity_index_state
from memspine.services.storage.sql_base.state import SqlState
from memspine.services.storage.sql_base.support import _iso
from memspine.services.storage.sqlite.schema import (
    memory_events,
    memory_records,
    projector_offsets,
    record_append_erasure_fence,
    record_projection_visibility,
    records_projection_state,
)
from memspine.store.events import EventKind, EventLogMode, MemoryEvent, canonical_payload
from memspine.trust.erasure import redact_record, scrub_partition_nodes


class ErasurePart(SqlState):
    """Entity registry erasure and payload redaction in the event log."""

    async def begin_registry_erasure(self, namespace: str, source_ids: Sequence[str]) -> None:
        """Commit an ID-only erasure barrier before deleting or scrubbing source copies.

        A completed barrier is retained even in rolling mode. A failed later erase is
        safely retryable; its cited source can no longer authorize fresh registry text.
        """
        if self._mode is EventLogMode.EPHEMERAL:
            return  # no durable registry marker or cross-process event log exists
        ids = sorted(set(source_ids))
        if not ids:
            return
        barrier = MemoryEvent(
            kind=EventKind.REGISTRY_ERASURE_FENCE,
            namespace=namespace,
            actor="registry_erasure",
            payload={"source_ids": ids},
        )
        async with self._client.engine.begin() as conn:
            await self._guard_event_append(conn)
            if self._is_postgres:
                # PostgreSQL sequences allocate before commit. Fence polling uses
                # an increasing seq cursor across *all* namespaces, so fence
                # transactions must commit in allocation order globally.
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                    {"key": "registry:erasure-fence:global"},
                )
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                    {"key": f"registry:{namespace}"},
                )
            await conn.execute(self._event_insert(barrier))

    async def registry_erasure_fences(self, after_seq: int = 0) -> list[tuple[int, str, list[str]]]:
        if self._mode is EventLogMode.EPHEMERAL:
            return []
        stmt = (
            select(
                memory_events.c.seq,
                memory_events.c.namespace,
                memory_events.c.payload,
                memory_events.c.compressed,
            )
            .where(
                memory_events.c.kind == EventKind.REGISTRY_ERASURE_FENCE.value,
                memory_events.c.seq > after_seq,
            )
            .order_by(memory_events.c.seq)
        )
        async with self._client.engine.connect() as conn:
            rows = (await conn.execute(stmt)).all()
        fences: list[tuple[int, str, list[str]]] = []
        for seq, namespace, raw, compressed in rows:
            payload = orjson.loads(self._dctx.decompress(raw) if compressed else raw)
            ids = payload.get("source_ids") if isinstance(payload, dict) else None
            if not isinstance(ids, list) or not all(isinstance(rid, str) and rid for rid in ids):
                raise StorageError("malformed registry erasure fence")
            fences.append((int(seq), str(namespace), ids))
        return fences

    async def append_registry_marker(self, event: MemoryEvent) -> MemoryEvent:
        """Append a name-bearing resolver contribution under a native source fence."""
        from memspine.store.registry_evidence import (
            ENTITY_MARKERS,
            registry_marker_has_text,
            registry_marker_has_unattributed_text,
            valid_source_refs,
        )

        if event.seq is not None or event.kind is not EventKind.MARKER:
            raise StorageError("registry append requires a fresh marker")
        marker = event.payload.get("marker")
        if marker not in ENTITY_MARKERS:
            raise StorageError("registry append requires an entity marker")
        if registry_marker_has_unattributed_text(event.payload):
            raise StorageError("registry marker cannot carry unpinned text")
        if (
            marker in {"entity.create", "entity.alias"}
            and registry_marker_has_text(event.payload)
            and not valid_source_refs(event.payload)
        ):
            raise StorageError("registry append requires pinned raw source citations")
        if self._mode is EventLogMode.EPHEMERAL:
            raise StorageError("durable registry markers require a persisted event log")
        refs = (
            dict(zip(event.payload["source_ids"], event.payload["source_versions"], strict=True))
            if marker in {"entity.create", "entity.alias"}
            and registry_marker_has_text(event.payload)
            else {}
        )
        async with self._client.engine.begin() as conn:
            await self._guard_event_append(conn)
            if self._is_postgres:
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                    {"key": f"registry:{event.namespace}"},
                )
            # SQLite's first write takes its single-writer lock. In Postgres the
            # advisory lock orders this insert against begin_registry_erasure.
            result = await conn.execute(self._event_insert(event))
            rows = (
                (
                    await conn.execute(
                        select(memory_records)
                        .where(memory_records.c.record_id.in_(sorted(refs)))
                        .with_for_update()
                    )
                ).all()
                if refs
                else []
            )
            if len(rows) != len(refs) or any(
                row._mapping["namespace"] != event.namespace
                or row._mapping["memory_type"] not in {"episodic", "resource"}
                or row._mapping["version"] != refs[row._mapping["record_id"]]
                or row._mapping["status"] not in {"activated", "archived"}
                or row._mapping["quarantined"]
                for row in rows
            ):
                raise StorageError("registry source changed before marker append")
            fences = (
                await conn.execute(
                    select(memory_events.c.payload, memory_events.c.compressed).where(
                        memory_events.c.namespace == event.namespace,
                        memory_events.c.kind == EventKind.REGISTRY_ERASURE_FENCE.value,
                    )
                )
            ).all()
            for raw, compressed in fences:
                payload = orjson.loads(self._dctx.decompress(raw) if compressed else raw)
                fence_ids = payload.get("source_ids") if isinstance(payload, dict) else None
                if (
                    not isinstance(fence_ids, list)
                    or not all(isinstance(rid, str) and rid for rid in fence_ids)
                    or set(refs) & set(fence_ids)
                ):
                    raise StorageError("registry source is being erased")
        pk = result.inserted_primary_key
        if pk is None:
            raise StorageError("insert into memory_events returned no primary key")
        return event.model_copy(update={"seq": int(pk[0])})

    async def append_registry_projection(self, event: MemoryEvent) -> MemoryEvent:
        """Append or recover one finalized resolver contribution under native claim/source guards.

        This is separate from the legacy name marker door: a rule-window mention
        must be backed by a COMPLETE effect or an inline canonical WRITE intent.
        The deterministic event id returns the original resolution on retries.
        """
        from memspine.services.storage.outbox_tables import (
            outbox_effect,
            outbox_source_membership,
        )
        from memspine.store.events import fingerprint_payload
        from memspine.store.registry_evidence import ENTITY_MARKERS
        from memspine.store.resolver_projection import (
            ResolverProjectionManifest,
            ResolverProjectionProof,
            inline_authorization_key,
            inline_source_rows,
            projection_event_id,
            validate_projection_marker,
        )

        if (
            event.seq is not None
            or event.kind is not EventKind.MARKER
            or event.actor != "resolver_projection"
            or self._mode is EventLogMode.EPHEMERAL
        ):
            raise StorageError("resolver projection requires a fresh durable marker")
        try:
            proof = ResolverProjectionProof.model_validate(event.payload.get("projection"))
        except Exception as exc:
            raise StorageError("resolver projection proof is malformed") from exc
        ids = [proof.claim.record_id, *(source.record_id for source in proof.claim.raw_sources)]
        if len(ids) != len(set(ids)):
            raise StorageError("resolver projection claim cannot cite itself")
        async with self._client.engine.begin() as conn:
            await self._source_then_entity_lock(conn, event.namespace)
            await self._guard_event_append(conn)
            await self._records_writer_lock(conn)
            certified_cursor = await self._records_register(conn)
            committed_head = int(await conn.scalar(select(func.max(memory_events.c.seq))) or 0)
            pruned = int(
                await conn.scalar(
                    select(entity_index_state.c.pruned_seq).where(entity_index_state.c.id == 1)
                )
                or 0
            )
            if pruned > certified_cursor:
                raise StorageError("resolver records cursor predates pruned events")

            async def fold_neutral_marker(target: int) -> None:
                nonlocal certified_cursor
                if target <= certified_cursor:
                    return
                changed = await conn.execute(
                    records_projection_state.update()
                    .where(
                        records_projection_state.c.id == 1,
                        records_projection_state.c.cursor == certified_cursor,
                    )
                    .values(cursor=target)
                )
                checkpoint = await conn.execute(
                    projector_offsets.update()
                    .where(
                        projector_offsets.c.projector_name == "records",
                        projector_offsets.c.last_seq == certified_cursor,
                    )
                    .values(last_seq=target, updated_at=_iso(datetime.now(UTC)))
                )
                if changed.rowcount != 1 or checkpoint.rowcount != 1:
                    raise StorageError("resolver records cursor changed during marker fold")
                certified_cursor = target

            if committed_head > certified_cursor:
                suffix = (
                    await conn.execute(
                        select(memory_events)
                        .where(
                            memory_events.c.seq > certified_cursor,
                            memory_events.c.seq <= committed_head,
                        )
                        .order_by(memory_events.c.seq)
                        .limit(1025)
                    )
                ).all()
                if len(suffix) > 1024:
                    raise StorageError("resolver records projection lags committed events")
                for suffix_row in suffix:
                    old = self._row_to_event(suffix_row._mapping)
                    try:
                        old_proof = ResolverProjectionProof.model_validate(
                            old.payload.get("projection")
                        )
                        candidate = (
                            old.kind is EventKind.MARKER
                            and old.actor == "resolver_projection"
                            and old.payload.get("marker") in ENTITY_MARKERS
                            and old.event_id
                            == projection_event_id(
                                old_proof.authorization_key,
                                old_proof.claim.record_id,
                                old_proof.selector,
                            )
                        )
                        neutral = False
                        if candidate:
                            old_claim = (
                                (
                                    await conn.execute(
                                        select(memory_records)
                                        .where(
                                            memory_records.c.record_id == old_proof.claim.record_id
                                        )
                                        .with_for_update()
                                    )
                                )
                                .mappings()
                                .first()
                            )
                            if old_claim is not None:
                                fingerprint = orjson.loads(old_claim["fingerprint"])
                                old_envelope = (
                                    fingerprint.get("envelope")
                                    if isinstance(fingerprint, dict)
                                    else None
                                )
                                neutral = (
                                    old_claim["record_id"] == old_proof.claim.record_id
                                    and old_claim["namespace"] == old.namespace
                                    and old_claim["memory_type"] == "semantic"
                                    and int(old_claim["version"]) == old_proof.claim.version
                                    and old_claim["status"] in {"activated", "archived"}
                                    and not old_claim["quarantined"]
                                    and isinstance(old_envelope, dict)
                                    and fingerprint_payload(old_envelope)
                                    == old_proof.claim.envelope_digest
                                )
                                if neutral and isinstance(old_envelope, dict):
                                    validate_projection_marker(
                                        old.event_id, old.namespace, old.payload, old_envelope
                                    )
                    except Exception:
                        neutral = False
                    if not neutral:
                        raise StorageError("resolver records projection lags committed events")
                # Previous versions could leave a suffix of these records-neutral
                # markers behind the records cursor. Certify that exact suffix.
                await fold_neutral_marker(committed_head)
            if proof.mode == "outbox":
                # The completed effect is historical authorization. Current
                # membership is a separate native source fence, including its
                # erasure generation. Lock it before the record rows.
                for source in proof.claim.raw_sources:
                    member = (
                        await conn.execute(
                            select(outbox_source_membership)
                            .where(
                                outbox_source_membership.c.tenant == "default",
                                outbox_source_membership.c.owner == event.namespace,
                                outbox_source_membership.c.owner_kind == "user",
                                outbox_source_membership.c.stage == "window",
                                outbox_source_membership.c.record_id == source.record_id,
                            )
                            .with_for_update()
                        )
                    ).first()
                    if (
                        member is None
                        or not member.active
                        or member.source_id != source.record_id
                        or int(member.source_version) != source.version
                        or member.content_hash != source.content_hash
                        or int(member.erasure_generation) != source.erasure_generation
                    ):
                        raise StorageError("resolver outbox source membership changed")
            rows = (
                (
                    await conn.execute(
                        select(memory_records)
                        .where(memory_records.c.record_id.in_(ids))
                        .with_for_update()
                    )
                )
                .mappings()
                .all()
            )
            by_id = {str(row["record_id"]): row for row in rows}
            claim = by_id.get(proof.claim.record_id)
            if (
                claim is None
                or claim["namespace"] != event.namespace
                or claim["memory_type"] != "semantic"
                or int(claim["version"]) != proof.claim.version
                or claim["status"] not in {"activated", "archived"}
                or claim["quarantined"]
            ):
                raise StorageError("resolver canonical claim is unavailable")
            fingerprint = orjson.loads(claim["fingerprint"])
            envelope = fingerprint.get("envelope") if isinstance(fingerprint, dict) else None
            if (
                not isinstance(envelope, dict)
                or fingerprint_payload(envelope) != proof.claim.envelope_digest
            ):
                raise StorageError("resolver canonical envelope changed")
            try:
                validate_projection_marker(event.event_id, event.namespace, event.payload, envelope)
            except Exception as exc:
                raise StorageError("resolver marker differs from canonical claim") from exc
            for source in proof.claim.raw_sources:
                row = by_id.get(source.record_id)
                if (
                    row is None
                    or row["namespace"] != event.namespace
                    or row["memory_type"] not in {"episodic", "resource"}
                    or int(row["version"]) != source.version
                    or row["content_fingerprint"] != source.content_hash
                    or row["status"] not in {"activated", "archived"}
                    or row["quarantined"]
                ):
                    raise StorageError("resolver raw source changed")
            hidden = (
                await conn.execute(
                    select(record_projection_visibility.c.record_id).where(
                        record_projection_visibility.c.namespace == event.namespace,
                        record_projection_visibility.c.record_id.in_(ids),
                        or_(
                            record_projection_visibility.c.erased.is_(True),
                            record_projection_visibility.c.hidden.is_(True),
                        ),
                    )
                )
            ).first()
            erased = (
                await conn.execute(
                    select(record_append_erasure_fence.c.record_id).where(
                        record_append_erasure_fence.c.record_id.in_(ids)
                    )
                )
            ).first()
            if hidden is not None or erased is not None:
                raise StorageError("resolver claim or source is erased or hidden")
            fences = (
                await conn.execute(
                    select(memory_events.c.payload, memory_events.c.compressed).where(
                        memory_events.c.namespace == event.namespace,
                        memory_events.c.kind == EventKind.REGISTRY_ERASURE_FENCE.value,
                    )
                )
            ).all()
            for raw, compressed in fences:
                payload = orjson.loads(self._dctx.decompress(raw) if compressed else raw)
                fence_ids = payload.get("source_ids") if isinstance(payload, dict) else None
                if not isinstance(fence_ids, list) or set(ids) & set(fence_ids):
                    raise StorageError("resolver source is being erased")
            if proof.mode == "outbox":
                effect = (
                    await conn.execute(
                        select(outbox_effect.c.state, outbox_effect.c.artifact).where(
                            outbox_effect.c.effect_id == proof.authorization_key,
                            outbox_effect.c.owner == event.namespace,
                            outbox_effect.c.layer == "facts",
                        )
                    )
                ).first()
                artifact = (
                    json.loads(effect.artifact)
                    if effect is not None and effect.artifact is not None
                    else None
                )
                raw_manifest = (
                    artifact.get("resolver_projection") if isinstance(artifact, dict) else None
                )
                if effect is None or effect.state != "complete" or raw_manifest is None:
                    raise StorageError("resolver facts effect is not complete")
                manifest = ResolverProjectionManifest.model_validate(raw_manifest)
                if proof.claim not in manifest.claims:
                    raise StorageError("resolver claim is absent from completed effect")
            else:
                extras = envelope.get("extras")
                intent = (
                    extras.get("resolver_projection_inline") if isinstance(extras, dict) else None
                )
                if (
                    proof.authorization_key != inline_authorization_key(proof.claim)
                    or not isinstance(intent, dict)
                    or intent.get("schema_version") != 1
                    or intent.get("resolver_revision") != "rm51-v1"
                    or proof.selector not in intent.get("selectors", ())
                    or intent.get("raw_sources") != inline_source_rows(proof.claim.raw_sources)
                ):
                    raise StorageError("resolver inline canonical intent differs")
            prior = (
                await conn.execute(
                    select(memory_events).where(memory_events.c.event_id == event.event_id)
                )
            ).first()
            if prior is not None:
                original = self._row_to_event(prior._mapping)
                if original.actor != "resolver_projection" or original.payload.get(
                    "projection"
                ) != event.payload.get("projection"):
                    raise StorageError("resolver projection key reused with changed input")
                return original
            result = await conn.execute(self._event_insert(event))
            seq = result.inserted_primary_key
            if seq is None:
                raise StorageError("resolver marker insert returned no sequence")
            await fold_neutral_marker(int(seq[0]))
            return event.model_copy(update={"seq": int(seq[0])})

    async def redact_event_payloads(
        self, record_id: str | Sequence[str], node_renames: Mapping[str, str] | None = None
    ) -> list[int]:
        """M7 erasure: the ONE sanctioned mutation of the log.

        Rewrites every event payload carrying a snapshot of ``record_id`` (one
        id or several, in one pass over the log) so its identifying fields
        (content, fingerprint, fact key, tags, history; see
        :mod:`memspine.trust.erasure`) are emptied and a ``redacted`` marker
        is set — the event's seq, kind, and fingerprint (of the ORIGINAL
        payload) stay, so ordering and audit chains survive while the erased
        content is unrecoverable (GDPR erasure in an append-only design).
        Replay of a redacted WRITE materializes an empty-content row, which the
        subsequent FORGET(hard) event then removes — rebuild stays clean.

        ``node_renames`` (old entity node id -> opaque id) also renames those
        node ids in ``community_partition`` markers in the same pass
        (:func:`~memspine.trust.erasure.scrub_partition_nodes`).
        """
        if self._mode is EventLogMode.EPHEMERAL:
            return []
        record_ids = [record_id] if isinstance(record_id, str) else list(record_id)
        redacted: list[int] = []
        async with self._client.engine.begin() as conn:
            await self._source_then_entity_lock(conn, None, exclusive=True)
            await self._guard_event_append(conn)
            rows = (await conn.execute(select(memory_events))).all()
            for row in rows:
                mapping = row._mapping
                raw: bytes = mapping["payload"]
                if mapping["compressed"]:
                    raw = self._dctx.decompress(raw)
                payload = orjson.loads(raw)
                # Scrub EVERY snapshot/delta of this record, wherever it hides
                # (record / incoming_record / dropped_record / compress delta).
                changed = False
                for rid in record_ids:
                    changed |= redact_record(payload, rid)
                if node_renames:
                    changed |= scrub_partition_nodes(payload, node_renames)
                if not changed:
                    continue
                payload["redacted"] = True
                encoded = canonical_payload(payload)
                if mapping["compressed"]:
                    encoded = self._cctx.compress(encoded)
                await conn.execute(
                    memory_events.update()
                    .where(memory_events.c.seq == mapping["seq"])
                    .values(payload=encoded)
                )
                redacted.append(int(mapping["seq"]))
        return redacted

    async def scrub_marker_payloads(
        self, marker: str, scrub: Callable[[dict[str, Any]], bool], *, namespace: str
    ) -> list[int]:
        """FU-CLOSE: the same log-redaction pass as :meth:`redact_event_payloads`, for MARKER events
        named ``marker`` (e.g. the ``profile_card`` card, which carries entry text).

        ``scrub`` mutates a decoded payload in place and returns True when it changed anything;
        a changed payload gets the ``redacted`` flag and is rewritten, keeping seq and kind.
        Returns the rewritten seqs."""

        def change(payload: dict[str, Any]) -> bool:
            return payload.get("marker") == marker and scrub(payload)

        return await self._rewrite_payloads(change, namespace, EventKind.MARKER)

    async def rewrite_event_payloads(
        self,
        change: Callable[[dict[str, Any]], bool],
        *,
        namespace: str,
        actor: Callable[[str], str] | None = None,
    ) -> list[int]:
        """The same pass over every event of ``namespace`` (ADR-106: a name leaves the log)."""
        if actor is not None and self._mode is not EventLogMode.EPHEMERAL:
            async with self._client.engine.begin() as conn:
                await self._source_then_entity_lock(conn, namespace)
                await self._guard_event_append(conn)
                here = memory_events.c.namespace == namespace
                found = await conn.execute(select(memory_events.c.actor).where(here).distinct())
                for (name,) in found.all():
                    if name and (new := actor(name)) != name:
                        await conn.execute(
                            memory_events.update()
                            .where(here, memory_events.c.actor == name)
                            .values(actor=new)
                        )
        return await self._rewrite_payloads(change, namespace)

    async def _rewrite_payloads(
        self,
        change: Callable[[dict[str, Any]], bool],
        namespace: str,
        kind: EventKind | None = None,
    ) -> list[int]:
        if self._mode is EventLogMode.EPHEMERAL:
            return []
        rewritten: list[int] = []
        async with self._client.engine.begin() as conn:
            await self._source_then_entity_lock(conn, namespace)
            await self._guard_event_append(conn)
            statement = select(memory_events).where(memory_events.c.namespace == namespace)
            if kind is not None:
                statement = statement.where(memory_events.c.kind == kind.value)
            rows = (await conn.execute(statement)).all()
            for row in rows:
                mapping = row._mapping
                raw: bytes = mapping["payload"]
                if mapping["compressed"]:
                    raw = self._dctx.decompress(raw)
                payload = orjson.loads(raw)
                if not isinstance(payload, dict) or not change(payload):
                    continue
                payload["redacted"] = True
                encoded = canonical_payload(payload)
                if mapping["compressed"]:
                    encoded = self._cctx.compress(encoded)
                await conn.execute(
                    memory_events.update()
                    .where(memory_events.c.seq == mapping["seq"])
                    .values(payload=encoded)
                )
                rewritten.append(int(mapping["seq"]))
        return rewritten
