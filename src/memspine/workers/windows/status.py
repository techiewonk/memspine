"""Status: receipts, coverage, readiness and counters."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from memspine.derive.pipeline.stages.context import WindowEdgeBatch
from memspine.economy import ledger as _costs
from memspine.observability import inspect as insp
from memspine.observability.logging import get_logger
from memspine.services.storage.background_admission import background_admission_context
from memspine.store.events import fingerprint_payload
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.store.source_binding import source_binding
from memspine.workers.windows.state import WindowState
from memspine.workers.windows.types import DISCOVERY_STAGE, WINDOW_STAGE, _PendingReadinessOutcome

_log = get_logger(__name__)


class StatusPart(WindowState):
    """Status: receipts, coverage, readiness and counters."""

    @staticmethod
    def _receipt_exclusion_reason(record: MemoryRecord) -> str | None:
        if record.memory_type != "episodic":
            return None
        if record.status is RecordStatus.QUARANTINED and record.quarantined:
            return "quarantined"
        if record.status is RecordStatus.ACTIVATED and record.instruction_flag:
            return "instruction"
        return None

    @classmethod
    def _exclusion_snapshot(
        cls, record: MemoryRecord, policy_revision: str, reason: str
    ) -> dict[str, Any]:
        return {
            **cls._source_of(record),
            # The discovery-source row seals the raw snapshot and its policy disposition.
            "content_hash": fingerprint_payload(
                {
                    "binding": source_binding(record).binding_hash,
                    "source_seq": record.fingerprint.source_seq,
                    "status": record.status.value,
                    "quarantined": record.quarantined,
                    "instruction_flag": record.instruction_flag,
                    "policy_revision": policy_revision,
                    "reason": reason,
                }
            ),
        }

    async def mark_receipt_exclusions(
        self, namespace: str, records: Sequence[MemoryRecord], policy_revision: str
    ) -> None:
        """Seal policy-skipped raw sources at intake, before their discovery job is published."""
        outbox = self._outbox
        assert outbox is not None
        scope = self._scope(namespace)
        sources = [
            self._exclusion_snapshot(record, policy_revision, reason)
            for record in records
            if record.namespace == namespace
            and (reason := self._receipt_exclusion_reason(record)) is not None
            and not outbox.has_source(scope, DISCOVERY_STAGE, record.record_id)
            and not outbox.store.erased_sources(scope, WINDOW_STAGE, [record.record_id])
        ]
        if sources:
            await outbox.mark_sources(scope, DISCOVERY_STAGE, sources)

    async def receipt_coverage(
        self,
        namespace: str,
        record_ids: Sequence[str],
        discovery_offset: int,
        layers: Sequence[str],
        policy_revision: str,
        *,
        prior: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Bind a receipt's current sources to fixed targets and their durable dispositions.

        Membership alone is not completion: it is published after durable handoff,
        but a source can still be open, staged, pending, failed, or changed.
        Historical completed effects survive item pruning and remain valid under
        their unchanged source fence. A policy-excluded raw source needs an accepted
        discovery seal and settled discovery, with no window work for that source.
        """
        outbox = self._outbox
        if (
            outbox is None
            or not record_ids
            or len(set(record_ids)) != len(record_ids)
            or not policy_revision
        ):
            return None
        if type(discovery_offset) is not int or discovery_offset < 0:
            return None
        ids = set(record_ids)
        scope = self._scope(namespace)
        needed = {"facts": "facts", "graph": "graph_mentions", "summaries": "summaries"}
        if any(capability not in needed for capability in layers):
            return None
        expected: dict[str, dict[str, dict[str, Any]]] = {WINDOW_STAGE: {}, DISCOVERY_STAGE: {}}
        exclusions: dict[str, str] = {}
        for record_id in record_ids:
            record = await self._get(record_id)
            if record is None or record.namespace != namespace or record.record_id != record_id:
                return None
            reason = self._receipt_exclusion_reason(record)
            if reason is not None:
                exclusions[record_id] = reason
                expected[DISCOVERY_STAGE][record_id] = self._exclusion_snapshot(
                    record, policy_revision, reason
                )
            elif record.status is RecordStatus.ACTIVATED:
                expected[WINDOW_STAGE][record_id] = self._source_of(record)
            else:
                return None
        if exclusions and (
            outbox.store.erased_sources(scope, WINDOW_STAGE, list(exclusions))
            or any(outbox.has_source(scope, WINDOW_STAGE, record_id) for record_id in exclusions)
        ):
            return None
        snapshots: dict[str, tuple[str, str, int, str, int]] = {}
        for stage, sources in expected.items():
            if not sources:
                continue
            rows = outbox.source_snapshots(scope, stage, list(sources))
            if len(rows) != len(sources):
                return None
            for (record_id, source), row in zip(sources.items(), rows, strict=True):
                if (
                    row.get("namespace") != namespace
                    or any(row.get(key) != value for key, value in source.items())
                    or type(row.get("erasure_generation")) is not int
                ):
                    return None
                snapshots[record_id] = (
                    record_id,
                    str(row["source_id"]),
                    row["source_version"],
                    str(row["content_hash"]),
                    row["erasure_generation"],
                )
        store = self._stores.get(namespace)
        if store is not None and any(turn.record_id in ids for turn in store.segmenter.open_turns):
            return None
        if ids & (self._observing | set(self._unmarked) | set(self._marking)):
            return None
        if any(
            staged_ns == namespace and ids.intersection(payload.get("record_ids", ()))
            for staged_ns, payload in self._staged
        ):
            return None
        if any(
            ids.intersection(payload.get("record_ids", ()))
            for _, payload in outbox.staged_items(scope, WINDOW_STAGE)
        ):
            return None
        if any(outbox.store.draft_has_record(scope, WINDOW_STAGE, rid) for rid in ids):
            return None
        discovery_pending = [
            offset
            for offset, payload in outbox.pending_items(scope, DISCOVERY_STAGE)
            if isinstance(payload.get("manifest"), dict)
            and ids.intersection(payload["manifest"].get("source_record_ids", ()))
        ]
        window_pending: list[int] = []
        for offset, payload in outbox.pending_items(scope, WINDOW_STAGE):
            pending_ids = ids.intersection(payload.get("record_ids", ()))
            if pending_ids.intersection(exclusions):
                return None
            if pending_ids:
                window_pending.append(offset)
        d_progress = outbox.book.progress(scope, DISCOVERY_STAGE).watermark
        if discovery_offset > max(outbox.store.last_offset(scope, DISCOVERY_STAGE), d_progress):
            return None
        targets = {DISCOVERY_STAGE: max([discovery_offset, *discovery_pending])}
        prior_targets = prior.get("targets") if prior is not None else None
        if prior is not None and not isinstance(prior_targets, Mapping):
            return None
        if expected[WINDOW_STAGE]:
            w_base = (
                prior_targets.get(WINDOW_STAGE, -1)
                if isinstance(prior_targets, Mapping)
                else outbox.book.progress(scope, WINDOW_STAGE).watermark
            )
            w_target = max([w_base, *window_pending])
            if w_target < 0:
                return None  # another receipt's empty namespace barrier is not source coverage
            targets[WINDOW_STAGE] = w_target
        signature = tuple(snapshots[record_id] for record_id in record_ids)
        if prior is not None:
            assert isinstance(prior_targets, Mapping)
            if (
                signature != prior.get("snapshots")
                or exclusions != prior.get("exclusions")
                or policy_revision != prior.get("accepted_policy_revision")
                or targets.keys() != prior_targets.keys()
            ):
                return None
            if any(
                target > prior_targets[stage]
                or not self._frontier_settled(namespace, stage, prior_targets[stage])
                for stage, target in targets.items()
            ):
                return None
            targets = dict(prior_targets)
            effects = outbox.effect_status(scope) if expected[WINDOW_STAGE] else ()
            for record_id, source_id, version, content_hash, generation in signature:
                if record_id in exclusions:
                    continue
                for capability in layers:
                    layer = needed[capability]
                    if not any(
                        effect.get("stage") == WINDOW_STAGE
                        and effect.get("state") == "complete"
                        and effect.get("layer") == layer
                        and type(effect.get("offset")) is int
                        and effect["offset"] <= targets[WINDOW_STAGE]
                        and any(
                            source.get("namespace") == namespace
                            and source.get("record_id") == record_id
                            and source.get("source_id") == source_id
                            and source.get("source_version") == version
                            and source.get("content_hash") == content_hash
                            and source.get("erasure_generation") == generation
                            for source in effect.get("identity", {}).get("sources", ())
                            if isinstance(source, dict)
                        )
                        for effect in effects
                    ):
                        return None
        return {
            "targets": targets,
            "snapshots": signature,
            "accepted_policy_revision": policy_revision,
            "exclusions": exclusions,
        }

    async def readiness(
        self,
        namespace: str,
        capabilities: Sequence[str] = (WINDOW_STAGE,),
        timeout: float = 0.0,  # noqa: ASYNC109 - the barrier budget
        *,
        targets: Mapping[str, int] | None = None,
    ) -> Any:
        """Read barrier over the outbox (see ``InlineRunner.wait``); None when it is off."""
        if self._outbox is None:
            return None
        outbox = self._outbox
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(timeout, 0.0)
        requested = tuple(capabilities)

        def pending_result(outcome: Any | None = None) -> Any:
            if outcome is None:
                return _PendingReadinessOutcome(requested)
            if WINDOW_STAGE not in requested:
                return outcome
            return replace(
                outcome,
                status="partial",
                ready=tuple(cap for cap in outcome.ready if cap != WINDOW_STAGE),
                pending=tuple(dict.fromkeys((*outcome.pending, WINDOW_STAGE))),
            )

        if getattr(self, "_stopped", False):
            return pending_result()

        async def snapshot() -> Any:
            if targets is not None:
                return await outbox.wait_targets(self._scope(namespace), targets, 0.0)
            return await outbox.wait(self._scope(namespace), list(requested), 0.0)

        if timeout <= 0:
            # A zero budget cannot certify the current durable watermark: even
            # the outbox's snapshot can block on native storage. Its registered
            # stages are local configuration, so unavailable capabilities can
            # still be reported without touching storage or starting a task.
            if not requested:
                return _PendingReadinessOutcome((), status="ready")
            stages = getattr(outbox, "stages", None)
            available = set(stages) if stages is not None else set(requested)
            return _PendingReadinessOutcome(
                pending=tuple(cap for cap in requested if cap in available),
                unavailable=tuple(cap for cap in requested if cap not in available),
            )

        try:
            observed = await asyncio.wait_for(snapshot(), timeout=max(0.0, deadline - loop.time()))
        except Exception:
            return pending_result()
        recovery = self._recover_task
        if recovery is not None:
            try:
                await asyncio.wait_for(
                    asyncio.shield(recovery), timeout=max(0.0, deadline - loop.time())
                )
            except Exception as exc:
                # A pinned read can hold the old provider while a detached
                # recovery waits for mutation admission during DRAIN. A failed
                # recovery is also pending, never an all-ready checkpoint.
                # The worker continues after a timed-out read releases its holder.
                if not isinstance(exc, TimeoutError):
                    _log.warning("window.recovery_pending", error=type(exc).__name__)
                return pending_result(observed)
        self._recovered = True
        if getattr(self, "_stopped", False):
            return _PendingReadinessOutcome(requested)
        stages = getattr(self, "_readiness_stages", None)
        if stages is None:
            stages = self._readiness_stages = {}
        staged = stages.get(namespace)
        if staged is None or staged.done():
            if staged is not None:
                with contextlib.suppress(Exception):
                    staged.result()
            staged = loop.create_task(
                self._persist_staged(namespace=namespace),
                context=background_admission_context(),
            )
            stages[namespace] = staged
        try:
            await asyncio.wait_for(asyncio.shield(staged), timeout=max(0.0, deadline - loop.time()))
        except Exception as exc:
            if not isinstance(exc, TimeoutError):
                _log.warning("window.staging_pending", error=type(exc).__name__)
            return pending_result(observed)
        if getattr(self, "_stopped", False):
            return _PendingReadinessOutcome(requested)
        try:
            remaining = max(0.0, deadline - loop.time())
            observe = (
                outbox.wait_targets(self._scope(namespace), targets, remaining)
                if targets is not None
                else outbox.wait(self._scope(namespace), list(requested), remaining)
            )
            outcome = await asyncio.wait_for(observe, timeout=remaining)
        except Exception:
            return pending_result(observed)
        if WINDOW_STAGE in capabilities and outbox.staged_items(
            self._scope(namespace), WINDOW_STAGE
        ):
            return replace(
                outcome,
                status="partial",
                ready=tuple(cap for cap in outcome.ready if cap != WINDOW_STAGE),
                pending=tuple(dict.fromkeys((*outcome.pending, WINDOW_STAGE))),
            )
        return outcome

    def derivation_effect_status(self, namespace: str) -> list[dict[str, Any]]:
        """Durable layer counts/failures; empty when the outbox is disabled."""
        if self._outbox is None or not hasattr(self._outbox, "effect_status"):
            return []
        status = self._outbox.effect_status(self._scope(namespace))
        return status if isinstance(status, list) else []

    def unresolved_annotations(self, namespace: str) -> list[dict[str, Any]]:
        """RM-42: the current unresolved annotations of ``namespace`` (inspection; never facts).

        For every source, the latest window effect over it states its set (a later rules run,
        e.g. after a policy or registry activation, replaces an earlier one). An erased source
        has none: the erasure deleted every effect bound to it."""
        latest: dict[str, tuple[int, list[dict[str, Any]]]] = {}
        for row in self.derivation_effect_status(namespace):
            if row.get("layer") != "unresolved" or row.get("state") != "complete":
                continue
            offset = row.get("offset")
            artifact = row.get("artifact")
            identity = row.get("identity")
            if not isinstance(offset, int) or not isinstance(identity, dict):
                continue
            items = artifact.get("unresolved_annotations") if isinstance(artifact, dict) else None
            sources = identity.get("sources")
            if not isinstance(sources, list):
                continue
            items = items if isinstance(items, list) else []
            for source in sources:
                if not isinstance(source, dict) or not isinstance(source.get("record_id"), str):
                    continue
                record_id = source["record_id"]
                if record_id in latest and latest[record_id][0] > offset:
                    continue
                mine = [
                    item
                    for item in items
                    if isinstance(item, dict)
                    and isinstance(item.get("source"), dict)
                    and item["source"].get("record_id") == record_id
                ]
                latest[record_id] = (offset, mine)
        return [item for _, items in latest.values() for item in items]

    async def drain_activation(self, namespace: str) -> None:
        """Wake the durable window obligation after its activation transaction commits."""
        if self._outbox is not None:
            await self._outbox.drain(self._scope(namespace))

    async def resume_deferred(self, namespace: str) -> int:
        """Derive the windows a spent budget parked (W2-12). Does nothing while the namespace's
        budget is still spent. Returns the number of windows put back and drained."""
        if self._outbox is None:
            return 0
        ledger = _costs.installed()
        if ledger is not None and ledger.budget is not None and not ledger.budget.resume(namespace):
            return 0
        scope = self._scope(namespace)
        n = await self._outbox.resume_parked(scope, WINDOW_STAGE)
        if n:
            await self._outbox.drain(scope)
        return n  # type: ignore[no-any-return]  # CI-GREEN: pre-existing typing debt

    def deferred_count(self, namespace: str) -> int:
        if self._outbox is None:
            return 0
        return int(self._outbox.parked(self._scope(namespace), WINDOW_STAGE))

    def take_edges(self, namespace: str) -> list[WindowEdgeBatch]:
        """Hand the pending call-1 edge batches of ``namespace`` to the sleep stage."""
        store = self._stores.get(namespace)
        if store is None or not store.pending:
            return []
        out, store.pending = store.pending, []
        if insp.inspect_enabled():
            insp.edges_consumed([(b.window_id, len(b.edges)) for b in out])
        return out

    # -- counters (G-W13) ----------------------------------------------------------------------

    def stats(self, *, reset: bool = False) -> dict[str, Any]:
        """The write-quality counters: windows, boundaries, calls per layer, cache hits, parse
        failures, sections dropped, items dropped as ungrounded, deposits, cancellations."""
        c = self._counts
        sessions = sum(len(s.session_windows) for s in self._stores.values()) + c["sessions_closed"]
        out: dict[str, Any] = {
            "mode": "+".join(self.sections),
            "turns": c["turns"],
            "windows": c["windows"],
            "windows_by_reason": dict(self._reasons),
            "windows_processed": c["windows_processed"],
            "windows_per_session": round(c["windows"] / sessions, 3) if sessions else None,
            "turns_per_window": round(c["turns"] / c["windows"], 3) if c["windows"] else None,
            "calls": c["calls"],
            "calls_by_layer": dict(self._calls_by_layer),
            "calls_per_turn": round(c["calls"] / c["turns"], 4) if c["turns"] else None,
            "cache_hits": c["cache_hits"],
            "parse_failures": c["parse_failures"],
            "call_errors": c["call_errors"],
            "sections_dropped": c["sections_dropped"],
            "sections_dropped_by_layer": dict(self._dropped_by_layer),
            "facts_returned": c["facts_returned"],
            "facts_invalid": c["facts_invalid"],
            "facts_ungrounded": c["facts_ungrounded"],
            "facts_uncited": c["facts_uncited"],
            "facts_deposited": c["facts_deposited"],
            "facts_skipped_parent_gone": c["facts_skipped_parent_gone"],
            "facts_deposit_errors": c["facts_deposit_errors"],
            "rule_facts_returned": c["rule_facts_returned"],
            "rule_facts_unresolved": c["rule_facts_unresolved"],
            "edges_returned": c["edges_returned"],
            "edges_invalid": c["edges_invalid"],
            "edges_ungrounded": c["edges_ungrounded"],
            "edges_pending": sum(len(b.edges) for s in self._stores.values() for b in s.pending),
            "episodes_deposited": c["episodes_deposited"],
            "episodes_invalid": c["episodes_invalid"],
            "episodes_uncited": c["episodes_uncited"],
            "episodes_truncated": c["episodes_truncated"],
            "windows_cancelled_forget": c["windows_cancelled_forget"],
            "turns_dropped_forget": c["turns_dropped_forget"],
            "windows_empty": c["windows_empty"],
            "turns_excluded": c["turns_excluded"],
            "jobs_failed": c["jobs_failed"],
            "jobs_abandoned": c["jobs_abandoned"],
            "sessions_closed": c["sessions_closed"],
            "queued": sum(len(s.queue) for s in self._stores.values()),
        }
        if self._seg is not None:  # W2-05: only present with write.segmentation
            out["segmentation"] = True
            out["batches"] = c["batches"]
            out["batched_windows"] = c["batched_windows"]
            out["batch_held"] = c["batch_held"]
            out["batch_cross_window"] = c["batch_cross_window"]
            out["windows_per_call"] = (
                round(c["windows_processed"] / c["calls"], 3) if c["calls"] else None
            )
        if self._env is not None:  # W2-06a: present for fact extraction
            out["envelope"] = True
            out["items_valid"] = c["items_valid"]
            out["items_repaired"] = c["items_repaired"]
            out["items_dead"] = c["items_dead"]
            out["items_dropped"] = c["items_dead"] + c["items_duplicate"]
            out["items_duplicate"] = c["items_duplicate"]
            out["repair_calls"] = c["repair_calls"]
            out["items_dead_by_code"] = dict(self._dead_by_code)
            out["dead_letters"] = self._env.ledger.count()
            out["kinds"] = len(self._env.compiler.kinds)
            out["kinds_capped"] = self._env.compiler.kinds.capped
            if self._env.report_stages:  # W2-06c: only present with write.online_extractor
                out["online_extractor"] = {
                    "stages": [s.name for s in sorted(self._env.stages, key=lambda s: s.order)]
                }
                out["envelope_stages"] = dict(self._stage_notes)
        if self._prepass is not None:  # W2-13: only present with write.prepass
            out["prepass"] = self._prepass.mode
            out["windows_prepass_checked"] = c["prepass_checked"]
            out["windows_prepass_skipped"] = c["windows_prepass_skipped"]
            out["turns_prepass_skipped"] = c["turns_prepass_skipped"]
            if c["windows_prepass_episode_only"]:
                out["windows_prepass_episode_only"] = c["windows_prepass_episode_only"]
        if c["windows_deferred_backpressure"]:  # RT-02: only present once backpressure bit
            out["deferred_backpressure"] = c["windows_deferred_backpressure"]
        if c["windows_deferred_budget"]:  # W2-12: only present once a budget paused work
            out["deferred_budget"] = c["windows_deferred_budget"]
        if self._outbox is not None:
            out["queued"] += self._outbox.depth()
            out["outbox"] = True
            out["jobs_persisted"] = c["jobs_persisted"]
            # RM-163: the draft delta written so far, and what is open now
            out["draft_rows_written"] = c["draft_rows_written"]
            out["draft_rows_deleted"] = c["draft_rows_deleted"]
            out["draft_bytes_written"] = c["draft_bytes_written"]
            out["open_windows"] = sum(len(s.windows) for s in self._stores.values())
            out["open_turns"] = sum(
                len(w.segmenter.open_turns)
                for s in self._stores.values()
                for w in s.windows.values()
            )
        topic = {
            ns: {"pairs": s.topic.pairs, "level": s.topic.topic_level}
            for ns, s in self._stores.items()
        }
        out["topic_level"] = topic
        if reset:
            self._counts.clear()
            self._reasons.clear()
            self._calls_by_layer.clear()
            self._dropped_by_layer.clear()
            self._dead_by_code.clear()
            self._stage_notes.clear()
        return out
