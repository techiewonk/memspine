"""Lookups, export, statistics and reports."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import orjson

from memspine.api import admin, handle
from memspine.api.engine.state import EngineState
from memspine.api.engine.support import _graph_read_pinned
from memspine.config import constants
from memspine.exceptions import MemspineError, StorageError
from memspine.observability.logging import get_logger
from memspine.ops import ledger as _ops
from memspine.read.pipeline import freshness as read_freshness
from memspine.read.pipeline import scope_guard
from memspine.schemas.durable import SemanticEnvelope
from memspine.services.llm.base import LLMService
from memspine.store.records import MemoryRecord, PiiTier, RecordStatus
from memspine.store.scope import validate_namespace
from memspine.trust.erasure import redact_record
from memspine.trust.pipeline import erasure_state as trust_erasure_state
from memspine.trust.pipeline.state import held_for_forgetting
from memspine.trust.privacy import (
    current_principal,
    export_line,
    export_record,
    payload_mentions,
    read_scope,
)
from memspine.trust.visibility import visible_to

_log = get_logger(__name__)


class OperationsPart(EngineState):
    """Lookups, export, statistics and reports."""

    def asset_stats(self) -> dict[str, int]:
        """E04 cost counters of this engine (fetches, vision calls, failures, cache hits)."""
        return admin.asset_stats(self)

    def external_stats(self) -> dict[str, int]:
        """E03 counters: network calls made, cache hits and misses, refusals, errors."""
        return admin.external_stats(self)

    @_graph_read_pinned
    async def rating_profile(self, namespace: str = "default") -> dict[str, dict[str, float]]:
        """G12 (plan v3.2, LaMP / MemoryCD): the user's behaviour profile from logged
        records tagged ``rating:<number>`` (and ``domain:<name>``; untagged -> ``all``):
        per domain the mean, the standard deviation and the count of ratings. A
        recommender reads the mean as the user's level and the deviation as how
        selective they are. Read-only, no model."""
        return await handle.rating_profile(self, namespace)

    @_graph_read_pinned
    @scope_guard.viewer_guarded("brief", native=True)
    async def brief(
        self,
        namespace: str = "default",
        budget_tokens: int = constants.ASSEMBLE_BUDGET_TOKENS,
        *,
        summaries: int = 3,
        recent_turns: int = 6,
        viewer: str | None = None,
    ) -> list[MemoryRecord]:
        """G-20 (SimpleMem session-start injection): context for the start of a new
        session, with no question. In order, while they fit ``budget_tokens``:
        - the profile block (``read.profile_slots_header``), when on and known;
        - the newest session summaries (``session_summary`` / consolidation records);
        - the last ``recent_turns`` episodic turns, oldest first.
        Every record passes the read gates (status, quarantine, consent, trust), and the
        blocks carry their own markers. No model call."""
        return await handle.brief(
            self,
            namespace,
            budget_tokens,
            summaries=summaries,
            recent_turns=recent_turns,
            viewer=viewer,
        )

    @_graph_read_pinned
    @scope_guard.viewer_guarded("get_record")
    async def get_record(self, record_id: str, namespace: str = "default") -> MemoryRecord | None:
        """F-16c: one record by id, only from ``namespace`` (exact match). A record that lives in
        another tenant or owner is refused (``scope.refused``, ``cross_tenant`` / ``cross_owner``)
        and reads as missing. Status is not filtered (an archived record is returned); a
        record an erasure hid until it is re-derived reads as missing. ``viewer=``
        hides a record the viewer may not see; a multi-party namespace needs one under
        ``isolation.viewer_required``."""
        ns = validate_namespace(namespace)
        record = await self._require_started().get_record(record_id)
        if record is None or not scope_guard.record_in_scope("get_record", ns, record.namespace):
            return None
        return record if trust_erasure_state.visible_id(self, record_id) else None

    @_graph_read_pinned
    async def get_envelope(
        self, record_id: str, namespace: str = "default"
    ) -> SemanticEnvelope | None:
        """FU-GAPS: the compiled assertion envelope a window fact was written from (time axes,
        evidence roles, integration verdict), or None when the record has none (it was not
        written under ``write.envelope``, or does not exist in ``namespace``). Same scope rules
        as :meth:`get_record`."""
        record = await self.get_record(record_id, namespace)
        if record is None or record.fingerprint.envelope is None:
            return None
        return SemanticEnvelope.model_validate(record.fingerprint.envelope)

    @_graph_read_pinned
    @scope_guard.viewer_guarded("list_records")
    async def list_records(
        self,
        namespace: str = "default",
        memory_type: str | None = None,
        *,
        include_hidden: bool = False,
    ) -> list[MemoryRecord]:
        """F-16c: every stored record of ``namespace`` (optionally one memory type), unfiltered by
        status, without records an erasure hid (they may still hold the erased text). The
        multi-party viewer rule applies like every other read verb. Memories hidden by a
        "forget that ..." request (ADR-106) are left out unless ``include_hidden``."""
        storage = self._require_started()
        listed = await storage.list_records(validate_namespace(namespace), memory_type)
        return [
            r
            for r in listed
            if trust_erasure_state.visible_id(self, r.record_id)
            and (include_hidden or not held_for_forgetting(r))
        ]

    @_graph_read_pinned
    @scope_guard.viewer_guarded("namespace_stats", native=True)
    async def namespace_stats(
        self, namespace: str = "default", *, viewer: str | None = None
    ) -> dict[str, Any]:
        """I5 (isolation review 2026-10-08): how big one user's memory is. Counts of
        live records by memory type and status, distinct conversations, quarantined
        and erased records, an estimate of stored tokens, and the time span covered.
        Read-only; no model call."""
        return await handle.namespace_stats(self, namespace, viewer)

    @_graph_read_pinned
    @scope_guard.viewer_guarded("conversation")
    async def conversation(
        self,
        namespace: str = "default",
        session_id: str = "",
        roles: Sequence[str] | None = None,
    ) -> list[MemoryRecord]:
        """I6: the live turns of one conversation (``ingest_messages(session_id=...)``),
        in time order, read through the indexed ``session_key`` column; ``roles`` keeps
        only some speakers. Passes the same context gates as a read (erased, quarantined
        or untrusted turns are left out)."""
        return await handle.conversation(self, namespace, session_id, roles)

    @_graph_read_pinned
    @scope_guard.viewer_guarded("session_memories")
    async def session_memories(
        self, namespace: str = "default", session_record_ids: Sequence[str] = ()
    ) -> list[MemoryRecord]:
        """N19 (plan v3.2, HaluMem ``get_session_memories``): the live derived records
        (mined facts, summaries, reflections, cards) whose ``source.parents`` include
        any of ``session_record_ids`` — what memory extracted from those turns, oldest
        first. Read-only; the raw turns themselves are not listed."""
        return await handle.session_memories(self, namespace, session_record_ids)

    @_graph_read_pinned
    async def export(
        self,
        namespace: str = "default",
        *,
        subject: str | None = None,
        include_history: bool = True,
        include_events: bool = False,
        viewer: str | None = None,
    ) -> list[str]:
        """#46 subject-access export: the namespace's data as JSONL lines.

        Line 1 is a header (``type: export``); then one ``type: record`` line per
        live, archived or held record (soft-forgotten and erasure-hidden ones are left out), sorted
        by ``(recorded_at, record_id)``, with content inflated and provenance
        (``source``) kept; ``include_history`` keeps archived versions. With
        ``subject``, only records about it (fact-key ``entity`` equal, case-folded,
        or ``source.principal`` equal, as in :meth:`erase_subject`) and the records
        derived from them. ``include_events`` adds the namespace's log events in seq
        order (only those that mention an exported record when ``subject`` is set),
        as stored, so hard-erased content is already redacted; the content of
        records left out is scrubbed from them too. Same data, same bytes. With ``viewer``,
        records that person may not see are left out in the same way (ADR-106).
        """
        storage = self._require_started()
        ns = validate_namespace(namespace)
        listed = await storage.list_records(ns)
        # A record an erasure hid may still hold the erased text: leave it out like a forgotten one.
        forgotten = [
            r.record_id
            for r in listed
            if r.status is RecordStatus.DELETED
            or not trust_erasure_state.visible_id(self, r.record_id)
            or (viewer is not None and not visible_to(r, viewer))
        ]
        left_out = set(forgotten)
        records = [r for r in listed if r.record_id not in left_out]
        if subject is not None:
            wanted = subject.casefold()
            seeds = [
                r.record_id
                for r in records
                if (r.entity is not None and r.entity.casefold() == wanted)
                or r.source.principal == subject
            ]
            keep = {*seeds, *await self._descendants(storage, ns, seeds)}
            records = [r for r in records if r.record_id in keep]
        inflated: list[MemoryRecord] = []
        for record in records:
            try:
                inflated.append(self._inflate.inflate(record))
            except StorageError:
                _log.warning("export.inflate_failed", namespace=ns, record_id=record.record_id)
                inflated.append(record)
        inflated.sort(key=lambda r: (r.recorded_at, r.record_id))
        ids = {r.record_id for r in inflated}
        lines = [
            export_line(
                "export",
                {
                    "format": 1,
                    "namespace": ns,
                    "subject": subject,
                    "records": len(inflated),
                    "include_history": include_history,
                    "include_events": include_events,
                },
            )
        ]
        lines.extend(
            export_line("record", {"record": export_record(r, include_history=include_history)})
            for r in inflated
        )
        if include_events:
            after = 0
            while True:
                batch = await storage.read_events(after_seq=after, limit=1000)
                if not batch:
                    break
                for event in batch:
                    if event.namespace != ns:
                        continue
                    if subject is not None and not payload_mentions(event.payload, ids):
                        continue
                    payload = orjson.loads(orjson.dumps(event.payload))
                    for record_id in forgotten:
                        redact_record(payload, record_id)
                    lines.append(
                        export_line(
                            "event",
                            {
                                "seq": event.seq,
                                "kind": event.kind.value,
                                "ts": event.ts.isoformat(),
                                "actor": event.actor,
                                "payload": payload,
                            },
                        )
                    )
                after = max(e.seq for e in batch if e.seq is not None)
        with read_scope(None) as outer:
            if outer:
                await self._audit_read("export", ns, [r.record_id for r in inflated])
        await self._audit_action(
            "export",
            ns,
            [r.record_id for r in inflated],
            actor=current_principal() or "operator",
            reason=None,
            subject=subject,
        )
        return lines

    async def ingest_data(
        self,
        path: str | Path,
        namespace: str = "default",
        pii_tier: PiiTier = PiiTier.NONE,
    ) -> list[MemoryRecord]:
        """Ingest a document (D-29): extract → chunk → resource records."""
        return await handle.ingest_data(self, path, namespace, pii_tier)

    def model_calls(self) -> dict[str, int]:
        """LLM calls this engine has made since ``start()``, per role (read and
        write path alike). Empty when no LLM is configured."""
        return admin.model_calls(self)

    def rerank_stats(self) -> dict[str, Any]:
        """E8 reranker use since construction: ``{"mode", "calls", "failures",
        "unavailable"}``. ``calls`` counts rerank attempts, ``failures`` those that
        raised (retrieval fell back to vector order), ``unavailable`` that the adapter
        could not be built and the stage disabled itself. Read-only."""
        return admin.rerank_stats(self)

    def model_usage(self) -> dict[str, dict[str, Any]]:
        """Per-role LLM spend since ``start()``: ``{"model", "calls", "prompt", "completion"}``.

        Token counts are the provider's own usage report where it gives one (OpenAICompat),
        else a four-characters-per-token estimate. Roles never called are omitted.
        """
        return admin.model_usage(self)

    def usage(self, *, reset: bool = False) -> dict[str, dict[str, Any]]:
        """#33: LLM calls and tokens per named prompt since ``start()`` or the last reset.

        Keyed by ``prompt_version`` (``<id>@<version>``; ``"<unnamed>"`` for a caller's
        own messages sent through :meth:`llm`). Each entry holds ``prompt_id``,
        ``prompt_version``, ``roles``, ``calls``, ``input_tokens``, ``output_tokens``,
        ``estimated_calls`` and ``estimated``. Tokens are the provider's own usage
        report when it gives one, else a characters/4 estimate, and such calls are
        counted in ``estimated_calls``. ``reset=True`` clears the counters after the
        snapshot is taken. In-process only; empty when no LLM role is bound.
        """
        return admin.usage(self, reset=reset)

    def structured_stats(self, *, reset: bool = False) -> dict[str, dict[str, Any]]:
        """I69: structured-output outcomes per prompt version: ``calls``, ``clean``,
        ``repaired`` (strict parse failed, the repair net rescued it), ``validation_failed``,
        ``llm_errors``, ``retried`` / ``retry_ok`` / ``retry_failed`` (``llm.structured``),
        ``constrained_retries``, plus ``repair_rate`` and ``failure_rate``. Process-wide
        (shared by engines in one process), in memory only."""
        return admin.structured_stats(self, reset=reset)

    def llm(self, role: str) -> LLMService:
        """The provider bound to a role (D-07/D-22): extract / judge / chat.

        Returns a counting wrapper, not the bare provider: every ``chat`` call made
        through it is added to :meth:`model_calls` under ``role``. Other attributes are
        delegated to the bound provider.
        """
        return admin.llm(self, role)

    @_graph_read_pinned
    async def freshness(self, namespace: str = "default") -> dict[str, Any]:
        """O4-01b (O-06): per derived layer, the gap between the namespace's latest raw-turn seq and
        the minimum ``covers_seq`` of the layer's stamped records, and its ``stale`` flag. Needs
        ``offline.budget`` or ``read.freshness``."""
        self._require_started()
        if self._freshness_tracker is None:
            raise MemspineError("freshness needs offline.budget or read.freshness")
        return (await read_freshness.report(self, validate_namespace(namespace))).as_dict()

    def describe(self) -> dict[str, Any]:
        """The effective world (§4 step 7). Only meaningful on a started engine."""
        return admin.describe(self)

    def cost_report(self, namespace: str | None = None) -> dict[str, Any]:
        """W2-12 (``economy.ledger``): model calls, tokens in/out, latency and embed calls of
        the writes since ``start()``, in total and split per layer, stage (``window_extract``,
        each sleep stage) and namespace; ``namespace`` filters. Engine-wide sleep stages sit under
        namespace ``"-"``. ``budget`` is None without ``economy.budget``. ``{}`` when the flag is
        off."""
        ledger = self._cost_ledger
        if ledger is None:
            return {}
        ledger.flush()
        report = ledger.report(namespace)
        if namespace is not None and self._windows is not None:
            report["deferred_windows"] = self._windows.deferred_count(namespace)
        return report

    def ops_report(self, namespace: str | None = None) -> dict[str, Any]:
        """T5-06 (G-20): one report over the ops ledger (``observability.ops_ledger``: runs,
        errors, items, dropped, deferred and p50 / p95 per read verb, write verb, window extract
        and sleep stage), the SLO ledger (``runtime.scheduler``: read p95, lag, backlog) and the
        write cost ledger (``economy.ledger``: model calls, tokens, embed calls, budget). A
        ledger that is off contributes nothing; ``namespace`` filters the cost rows. Ids, counts
        and durations only."""
        slo_ledger = self._binding.slo_ledger
        return _ops.ops_report(
            self._ops_ledger,
            slo=slo_ledger.report() if slo_ledger is not None else None,
            cost=self._cost_ledger,
            namespace=namespace,
            otel=self._otel.stats() if self._otel is not None else None,
        )

    def window_stats(self, *, reset: bool = False) -> dict[str, Any]:
        """G-W13 write-quality counters of the window write (``{}`` when it is off): windows and
        why they closed, calls per layer, cache hits, parse failures, sections dropped, items
        dropped as ungrounded, deposits, cancellations, windows per session, calls per turn."""
        return admin.window_stats(self, reset=reset)
