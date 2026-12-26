"""Append events and project them to every store."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Literal

from memspine.api.engine.state import EngineState
from memspine.exceptions import ConfigError, MemspineError
from memspine.ingest import write as ingest_write
from memspine.ingest.write.screening import screen_event
from memspine.memories.associative.entity_index import (
    LINKS_KEY,
    EntityIndexProjectionIncomplete,
    relink_events,
    with_entity_links,
)
from memspine.observability import inspect as inspect_obs
from memspine.read.pipeline import freshness as read_freshness
from memspine.read.pipeline import legs as read_legs
from memspine.read.pipeline import request as read_request
from memspine.read.pipeline import scope_guard
from memspine.read.pipeline.state import _READ_SNAPSHOT
from memspine.services.storage.graph_admission import current_graph_token
from memspine.services.storage.maintenance_admission import current_maintenance_token
from memspine.services.storage.projector import fold_records
from memspine.services.storage.provider_maintenance_sql import MaintenanceBusy
from memspine.store.claim_cardinality import record_group_of
from memspine.store.entity_pin import (
    PIN_INTENT_NEW_ID,
    PIN_INTENT_WITNESS,
    PinPreconditionError,
    PinProjectionLag,
    PinProof,
    PinSecondaryDecisionChanged,
    PinWitness,
)
from memspine.store.events import EventKind, EventLogMode, MemoryEvent
from memspine.store.records import MemoryRecord
from memspine.store.replay import catch_up
from memspine.store.semantic_cap import SemanticCapAcceptance


class EventsPart(EngineState):
    """Append events and project them to every store."""

    async def _append_and_project(self, event: MemoryEvent) -> None:
        maintenance_token = current_maintenance_token()
        maintenance = self._maintenance_gate
        if maintenance is not None and maintenance_token is None:
            # Scheduler and provider workers may append without a namespace
            # lock. Admit the entire append and projection unit before its
            # first source write, including workers spawned after startup.
            async with maintenance.hold("mutation"):
                await self._append_and_project(event)
            return
        optional_read_feedback = (
            event.kind is EventKind.RETRIEVE
            and maintenance_token is not None
            and maintenance_token.kind == "read"
        )
        if (
            optional_read_feedback
            and maintenance is not None
            and await maintenance.port.state(maintenance.deployment_id) != "open"
        ):
            # The old read can finish while an exclusive rebuild drains its
            # holder. Its optional access feedback cannot upgrade that holder.
            return
        gate = self._graph_gate
        if gate is None:
            try:
                await self._append_and_project_admitted(event)
            except MaintenanceBusy:
                if optional_read_feedback:
                    return
                raise
        else:
            try:
                async with gate.hold("mutation"):
                    await self._append_and_project_admitted(event)
            except ConfigError:
                # RETRIEVE is optional access feedback for a pinned read. A
                # cutover can fence new writes while the old read and its
                # native graph calls still complete on the retained source.
                # Only omit this feedback when the durable route has moved or
                # is draining; all other configuration failures still surface.
                if (
                    optional_read_feedback
                    and maintenance is not None
                    and await maintenance.port.state(maintenance.deployment_id) != "open"
                ):
                    return
                token = current_graph_token()
                if event.kind is EventKind.RETRIEVE and token is not None and token.kind == "read":
                    state = await gate.port.admission_state(gate.route.deployment_id)
                    if state is not None and (
                        state.state != "open"
                        or state.generation_id != gate.route.generation_id
                        or state.epoch != gate.route.epoch
                    ):
                        return
                raise

    async def _append_and_project_admitted(self, event: MemoryEvent) -> None:
        """The one internal path from an event to its projections.

        Inline-runner semantics (P1): the appended event is in hand — apply it
        directly in every mode (startup catch-up already brought projectors to
        the head; set_offset is advance-only, so races cannot regress marks).
        """
        assert self._storage is not None
        snapshot = _READ_SNAPSHOT.get()
        if snapshot:  # I2: a write inside a read: later listings must see it
            snapshot.clear()
        event = screen_event(event, self._config().firewall)
        event = await self._inherit_governance(event)
        relink = False
        if event.kind is EventKind.WRITE:
            # A rejected explicit binding must precede even the repair markers below.
            incoming = MemoryRecord.model_validate(event.payload["record"])
            await ingest_write._preflight_subject_pin(self, self._storage, incoming, "write")
        base_event = event
        generated_links = LINKS_KEY not in event.payload
        if self._entity_index is not None and event.kind is EventKind.WRITE:
            # RM-130: a deferred / raced entity of these names is folded into its unique match
            # first (an event), so it never splits the names' candidates for this write.
            for marker in await relink_events(
                self._storage, event, self._entity_policy, projector=self._entity_index
            ):
                await self._append_and_project(marker)
            # RM-130: entity ids are minted here, once, into the event (never by a projector).
            event = await with_entity_links(
                self._storage,
                event,
                self._entity_policy,
                projector=self._entity_index,
                viewer_required=scope_guard.viewer_required(self),
            )
            relink = any(link.get("new") for link in event.payload.get(LINKS_KEY, ()))
        initial_pin = PinProof.from_event(event, accepted=False)
        if event.kind is EventKind.WRITE:
            # Fail closed on an otherwise eligible claim pinned to an unavailable
            # registry before its canonical event can enter the ordered log.
            record_group_of(MemoryRecord.model_validate(event.payload["record"]))
        ephemeral = self._storage.mode is EventLogMode.EPHEMERAL
        for pin_attempt in range(3):
            try:
                appended = (
                    await self._storage.append_ephemeral_records(
                        event,
                        fold_records,
                        self._entity_index.fold_ephemeral
                        if self._entity_index is not None
                        else None,
                    )
                    if ephemeral
                    else await self._storage.append_event(event)
                )
                break
            except PinSecondaryDecisionChanged as exc:
                if pin_attempt == 2 or not generated_links or initial_pin is None:
                    raise
                # Re-read and re-prepare only fresh automatic links outside the
                # native transaction. The subject identity and witness are fixed.
                await catch_up(self._storage, list(self._projectors))
                chosen = initial_pin.entity_id if initial_pin.mode == "new" else None
                witness = None
                if initial_pin.mode == "existing":
                    assert (
                        initial_pin.witness_id is not None
                        and initial_pin.witness_version is not None
                        and initial_pin.witness_digest is not None
                        and initial_pin.witness_link_seq is not None
                    )
                    witness = PinWitness(
                        initial_pin.witness_id,
                        initial_pin.entity_id,
                        initial_pin.witness_version,
                        initial_pin.witness_digest,
                        initial_pin.witness_link_seq,
                    )
                new_token = PIN_INTENT_NEW_ID.set(chosen)
                witness_token = PIN_INTENT_WITNESS.set(witness)
                try:
                    refreshed = await with_entity_links(
                        self._storage,
                        base_event,
                        self._entity_policy,
                        projector=self._entity_index,
                        viewer_required=scope_guard.viewer_required(self),
                    )
                finally:
                    PIN_INTENT_WITNESS.reset(witness_token)
                    PIN_INTENT_NEW_ID.reset(new_token)
                if PinProof.from_event(refreshed, accepted=False) != initial_pin:
                    raise PinPreconditionError("entity_ref subject decision changed") from exc
                event = refreshed
                relink = any(link.get("new") for link in event.payload.get(LINKS_KEY, ()))
            except PinProjectionLag:
                if pin_attempt == 2:
                    raise
                # A peer committed after preparation. Catch up outside the
                # native transaction, then recheck the same immutable decision.
                await catch_up(self._storage, list(self._projectors))
        if self._freshness_tracker is not None:  # O4-01b: the raw-turn seq the derived layers cover
            read_freshness.note_event(self._freshness_tracker, appended)
        if self._derive_sched is not None and event.kind is EventKind.WRITE:
            # O4-01a: count the deposit toward the sleep trigger
            await self._derive_sched.on_commit_async(event.namespace, appended.seq or 0)
        read_request._bump_generations(self, event)  # R3-15: read-cache generations
        if appended.seq is None:  # pragma: no cover - write door always assigns seq
            raise MemspineError("write door returned an event without seq")
        if self._neighbour_batches and event.kind in (EventKind.WRITE, EventKind.FORGET):
            for neighbour_batch in self._neighbour_batches.get(event.namespace, ()):
                neighbour_batch.observe(appended)  # #63: rows the vector store gains or loses
        batch = self._batch_offsets
        for projector in self._projectors:
            if projector.name == "records" and ephemeral:
                continue  # already folded atomically with the volatile seq
            if projector is self._entity_index and ephemeral:
                self._entity_index.ephemeral_committed(appended)
                continue  # same transaction as the ephemeral record fold
            try:
                await projector.apply(appended)
            except EntityIndexProjectionIncomplete:
                if projector is not self._entity_index:
                    raise
                continue  # no entity-index acknowledgement past the bounded page
            if projector is self._entity_index or projector.name == "records":
                continue  # ordered index door owns its durable cursor and global prefix
            if batch is not None:
                batch[projector.name] = appended.seq  # checkpointed at the flush
            else:
                await self._storage.set_offset(projector.name, appended.seq)
        if relink:
            # RM-130: re-check after the append. Another process may have minted the same name
            # between this write's resolution and its append; the newer entity is folded into
            # the older one by whichever writer sees both.
            for marker in await relink_events(
                self._storage, appended, self._entity_policy, projector=self._entity_index
            ):
                await self._append_and_project(marker)
        if inspect_obs.inspect_enabled():  # TI-1: per-record index membership, sleep per-item notes
            if appended.kind is EventKind.WRITE:
                inspect_obs.index_record(
                    appended, self._projectors, getattr(self._embedder, "embedder_id", None)
                )
            inspect_obs.note_event(appended)
        if self._query_encoder is not None:
            self._evict_from_encoder(event)

    async def _project_committed_semantic_cap(self, receipt: SemanticCapAcceptance) -> None:
        """Project a native accepted manifest and audit without appending them again."""
        assert self._storage is not None
        for event in (receipt.event, receipt.audit_event):
            if event is None:
                continue
            if event.seq is None:
                raise MemspineError("native semantic cap receipt lacks a committed sequence")
            snapshot = _READ_SNAPSHOT.get()
            if snapshot:
                snapshot.clear()
            if self._freshness_tracker is not None:
                read_freshness.note_event(self._freshness_tracker, event)
            read_request._bump_generations(self, event)
            for projector in self._projectors:
                if projector.name == "records":
                    continue  # the native acceptance already folded its full event batch
                if (
                    projector is not self._entity_index
                    and (await self._storage.get_offset(projector.name)) >= event.seq
                ):
                    continue  # an exact retry after a lost commit response
                try:
                    await projector.apply(event)
                except EntityIndexProjectionIncomplete:
                    if projector is not self._entity_index:
                        raise
                    continue
                if projector is self._entity_index:
                    continue
                if self._batch_offsets is not None:
                    self._batch_offsets[projector.name] = event.seq
                else:
                    await self._storage.set_offset(projector.name, event.seq)
            if inspect_obs.inspect_enabled():
                inspect_obs.note_event(event)
            if self._query_encoder is not None:
                self._evict_from_encoder(event)

    def _evict_from_encoder(self, event: MemoryEvent) -> None:
        return read_legs._evict_from_encoder(self, event)

    @asynccontextmanager
    async def _projection_batch(self) -> AsyncIterator[None]:
        gate = self._graph_gate
        if gate is None:
            async with self._projection_batch_admitted():
                yield
        else:
            async with gate.hold("mutation"), self._projection_batch_admitted():
                yield

    @asynccontextmanager
    async def _projection_batch_admitted(self) -> AsyncIterator[None]:
        """Group the projection work of many events (one ``ingest_messages`` call).

        Every event is still appended and applied one at a time, so the log, the
        records and every read in between are exactly as without the batch.
        Two costs move to the end: projectors may hold per-event commits (see
        :meth:`Projector.begin_batch`; RM-160: one LanceDB write and one Tantivy
        commit per batch, written earlier by any read), and the high-water marks are written
        once per projector instead of once per event. A mark is written only
        after that projector's flush succeeds, so a projection is never marked
        ahead of what it holds; after a crash catch-up re-applies the tail
        (applies are idempotent). Nested batches join the outermost one."""
        if self._batch_offsets is not None:
            yield
            return
        self._batch_offsets = {}
        for projector in self._projectors:
            projector.begin_batch()
        try:
            yield
        finally:
            offsets, self._batch_offsets = self._batch_offsets, None
            await self._flush_projections(offsets)

    async def _flush_projections(self, offsets: Mapping[str, int]) -> None:
        """Flush each projector, then checkpoint the ones that flushed."""
        assert self._storage is not None
        failure: BaseException | None = None
        for projector in self._projectors:
            try:
                await projector.flush()
            except Exception as exc:
                # Its mark stays behind, so catch-up re-applies its tail.
                failure = failure or exc
                continue
            seq = offsets.get(projector.name)
            if seq is None or projector is self._entity_index or projector.name == "records":
                continue
            try:
                await self._storage.set_offset(projector.name, seq)
            except Exception as exc:
                # RM-160: a mark that failed to advance only means a replay; every other
                # projector is still flushed, so none keeps its writes held past the batch.
                failure = failure or exc
        if failure is not None:
            raise failure

    @asynccontextmanager
    async def _operation_hold(self, kind: Literal["read", "mutation"]) -> AsyncIterator[None]:
        """Pin records maintenance before any graph generation or namespace lock."""
        async with contextlib.AsyncExitStack() as stack:
            if self._maintenance_gate is not None:
                await stack.enter_async_context(self._maintenance_gate.hold(kind))
            if self._graph_gate is not None:
                await stack.enter_async_context(self._graph_gate.hold(kind))
            yield
