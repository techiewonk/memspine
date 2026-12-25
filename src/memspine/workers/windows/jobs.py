"""Durable outbox handlers: prepare, commit, compensate and discover."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from memspine.core.window import Window, WindowTurn
from memspine.derive.information.extract.gliner_mentions import (
    GlinerMentionError,
    bind_gliner_mentions,
)
from memspine.derive.run.call_batcher import BatchItem
from memspine.economy import ledger as _costs
from memspine.observability import tap
from memspine.schemas.durable.common import OwnerScope
from memspine.schemas.durable.ingestion import AnnotationBatch
from memspine.store.records import RecordStatus
from memspine.workers.windows.sources import _excluded_batches, _snapshot_matches, _source_snapshot
from memspine.workers.windows.state import WindowState
from memspine.workers.windows.types import _MISSING, WINDOW_STAGE, _Job, _Prepared, _Store


class JobsPart(WindowState):
    """Durable outbox handlers: prepare, commit, compensate and discover."""

    async def _outbox_prepare(self, scope: OwnerScope, offset: int, payload: dict[str, Any]) -> Any:
        """Outbox handler, phase 1 (no lock held): the window's model calls, or the session
        hook (call 2, a model call in waiting)."""
        ns = scope.owner
        store = self._store(ns)
        kind = payload.get("kind")
        if kind == "closed":
            return ("closed", payload)
        if kind == "window_context_missing":
            raise RuntimeError("survivor re-derive is blocked: completed window context is missing")
        if kind != "window":
            return None
        ledger = _costs.installed()
        if ledger is not None and ledger.budget is not None and ledger.budget_exhausted(ns):
            # W2-12 (W-26 D): the namespace's budget is spent. No model call; the commit phase
            # parks the item underived in the outbox, and ``resume_deferred`` derives it later.
            ledger.budget.note_paused(ns)
            self._counts["windows_deferred_budget"] += 1
            return ("deferred", payload)
        record_ids = self._survivor_rederive_ids(ns, payload)
        window_context = self._window_context(payload)
        window = Window(
            turns=[WindowTurn(record_id=r, text="", tokens=1) for r in record_ids],
            reason=str(payload.get("reason", "")),
            session=payload.get("session"),
        )
        if self._batcher is not None:  # W2-05: a batched call may have prepared this offset already
            if (ns, offset) in self._prefetched:
                ready = self._prefetched.pop((ns, offset))
                if (
                    ready is not None
                    and not ready.job.cancelled
                    and ready.job.members == frozenset(record_ids)
                ):
                    store.inflight = ready.job
                    annotated = await self._with_model_annotations(ns, ready)
                    if isinstance(annotated, _Prepared):
                        annotated = replace(annotated, window_context=window_context)
                    return ("window", annotated)
                store.inflight = (
                    None  # stale batch result: rebuild from this item's current sources
                )
            batched = await self._outbox_prepare_batch(ns, store, offset)
            if batched is not _MISSING:
                return ("window", await self._with_model_annotations(ns, batched))
        job = _Job(
            ns,
            window=window,
            members=frozenset(window.record_ids),
            conversation_id=payload.get("conversation_id"),
        )
        store.inflight = job  # a forget during the call cancels it
        try:
            prepared = await self._prepare_job(ns, job, strict=True)
            if prepared is None:
                return ("context_only", window_context)
            prepared = await self._with_model_annotations(ns, prepared)
            if isinstance(prepared, _Prepared):
                prepared = replace(prepared, window_context=window_context)
        except BaseException:
            store.inflight = None
            raise
        return ("window", prepared)

    async def _with_model_annotations(self, ns: str, prepared: Any) -> Any:
        """DS-04 (ADR-090 item 6): the model path's per-source annotation batches.

        Like the rules-only path, every source of the window item gets one batch whatever the
        fact yield: zero facts, rejected facts or an uncited source still record their exact
        source mentions (an explicit empty batch for a source that is not a live input). The
        mentions are the pre-pass GLiNER hints when the pre-pass runs GLiNER, else the source
        record's own bound mentions. They are unasserted annotations (ADR-076), never facts."""
        if (
            self._rule_only
            or not isinstance(prepared, _Prepared)
            or prepared.annotation_batches
            or prepared.job.window is None
        ):
            return prepared
        window = prepared.job.window
        snapshots = self._membership(ns, window.record_ids)
        records = [
            r
            for r in prepared.records
            if snapshots is None or _snapshot_matches(snapshots.get(r.record_id), r)
        ]
        live_ids = {r.record_id for r in records}
        excluded = [rid for rid in window.record_ids if rid not in live_ids]
        by_record: dict[str, list[Any]] = {}
        pre = self._prepass if self._prepass is not None and self._prepass.uses_gliner else None
        # RM-154: the revision comes from configuration, never from what was found or read.
        revision = f"prepass:{pre.producer_id}" if pre is not None else "window-extraction:base"
        if pre is not None and records:
            # RM-154: only the live snapshot inputs reach the model (a stale or erased source's
            # text is never run, and so never cached as hints either).
            hints = await pre.ahints(records, namespace=ns)
            for line, mention in hints.gliner_mentions:
                if 1 <= line <= len(records):
                    rid = records[line - 1].record_id
                    by_record.setdefault(rid, []).append(mention)
        batches: list[AnnotationBatch] = []
        for record in records:
            mentions: tuple[Any, ...] = record.fingerprint.entity_mentions
            found = by_record.get(record.record_id)
            if found:
                try:
                    mentions = bind_gliner_mentions(record, found)
                except GlinerMentionError:
                    self._counts["annotations_source_changed"] += 1
                    mentions = ()
            batches.append(
                AnnotationBatch(
                    source=_source_snapshot(record, snapshots),
                    mentions=mentions,
                    producer_revision=revision,
                )
            )
        batches.extend(_excluded_batches(excluded, snapshots, revision))
        if excluded:
            self._counts["annotation_sources_excluded"] += len(excluded)
        if not batches:
            return prepared
        self._counts["annotation_batches"] += len(batches)
        return replace(prepared, annotation_batches=tuple(batches))

    async def _discovery_prepare(
        self, scope: OwnerScope, offset: int, payload: dict[str, Any]
    ) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
        """Resolve a discovery manifest to ``(namespace, replay, repair)``: the sources missing
        from durable window state (replayed through ``observe``), and the sources that are in a
        durable item or draft but have no active membership (RM-143 (a): a crash after the
        work was persisted and before the membership was published; only the membership is
        written again)."""
        if payload.get("kind") != "required_derivation":
            raise ValueError("window discovery item has an unknown kind")
        manifest = payload.get("manifest")
        if not isinstance(manifest, dict):
            raise ValueError("window discovery item has no manifest")
        ids = tuple(str(record_id) for record_id in manifest.get("source_record_ids", []))
        if not ids:
            raise ValueError("window discovery manifest has no source records")
        namespace = manifest.get("namespace")
        if not isinstance(namespace, str) or not namespace:
            raise ValueError("window discovery manifest has no namespace")
        window_scope = self._scope(namespace)
        assert self._outbox is not None
        replay: list[str] = []
        repair: list[str] = []
        for record_id in ids:
            if (
                record_id in self._observing
                or record_id in self._unmarked
                or record_id in self._marking
            ):
                continue  # this process is accepting it right now: never observe it twice
            if not self._outbox.contains_record(window_scope, WINDOW_STAGE, record_id):
                replay.append(record_id)
            elif not self._outbox.has_source(window_scope, WINDOW_STAGE, record_id):
                repair.append(record_id)
        return namespace, tuple(replay), tuple(repair)

    async def _discovery_commit(
        self, scope: OwnerScope, offset: int, prepared: tuple[str, tuple[str, ...], tuple[str, ...]]
    ) -> None:
        """Replay missing raw records through the one canonical window observer, and publish
        the missing membership of records already in durable work."""
        namespace, replay, repair = prepared
        sources: list[dict[str, Any]] = []
        for record_id in repair:
            record = await self._get(record_id)
            if record is None or record.status is not RecordStatus.ACTIVATED:
                continue  # forgotten meanwhile: its membership stays absent (the fence holds)
            sources.append(self._source_of(record))
        if sources:
            assert self._outbox is not None
            # An erased (inactive) row is never reactivated: ``mark_sources`` refuses it.
            await self._outbox.mark_sources(self._scope(namespace), WINDOW_STAGE, sources)
            self._counts["membership_repaired"] += len(sources)
        for record_id in replay:
            record = await self._get(record_id)
            if record is None or record.status is RecordStatus.DELETED:
                continue
            message = record.source.message or {}
            session = message.get("session_id") if isinstance(message, dict) else None
            await self.observe(record, session if isinstance(session, str) else None)

    # -- batching (W2-05) ---------------------------------------------------------------------

    def _outbox_items(self, ns: str, start: int | None) -> tuple[list[BatchItem], bool]:
        """The leading run of queued window items (from offset ``start``) and whether a
        non-window item (a session close) follows them, which makes the run final."""
        assert self._outbox is not None
        scope = self._scope(ns)
        items: list[BatchItem] = []
        sentinel = False
        for offset, payload in self._outbox.pending_items(scope, WINDOW_STAGE):
            if start is not None and offset < start:
                continue
            if payload.get("kind") != "window":
                sentinel = True
                break
            items.append(
                BatchItem(
                    (scope.tenant, scope.owner, payload.get("conversation_id")),
                    (offset, payload),
                    max(int(payload.get("tokens", 1)), 1),
                    float(payload.get("staged_at", 0.0)),  # no stamp (old row): old enough
                )
            )
        return items, sentinel

    async def _outbox_prepare_batch(self, ns: str, store: _Store, offset: int) -> Any:
        """Outbox mode: if ``offset`` opens a batch of 2+ queued windows, make ONE call for all of
        them, keep the other windows' results for their own offsets and return this one's.
        ``_MISSING`` when the window is to run alone. A crash loses nothing: every window is
        still its own durable row, the stash is only a cache."""
        assert self._batcher is not None
        items, _ = self._outbox_items(ns, offset)
        if not items or items[0].ref[0] != offset:  # type: ignore[index]
            return _MISSING
        plans = self._batcher.plan(items, self._clock(), final=True)
        batch = plans[0].items if plans else ()
        if len(batch) < 2:
            return _MISSING
        jobs: list[_Job] = []
        for item in batch:
            payload = item.ref[1]  # type: ignore[index]
            record_ids = self._survivor_rederive_ids(ns, payload)
            window = Window(
                turns=[WindowTurn(record_id=r, text="", tokens=1) for r in record_ids],
                reason=str(payload.get("reason", "")),
                session=payload.get("session"),
            )
            jobs.append(
                _Job(
                    ns,
                    window=window,
                    members=frozenset(window.record_ids),
                    conversation_id=payload.get("conversation_id"),
                )
            )
        store.inflight_batch = jobs
        try:
            prepared = await self._prepare_batch(ns, jobs, strict=True, reason=plans[0].reason)
        finally:
            store.inflight_batch = []
        for item, ready in zip(batch[1:], prepared[1:], strict=True):
            payload = item.ref[1]  # type: ignore[index]
            if isinstance(ready, _Prepared):
                ready = replace(ready, window_context=self._window_context(payload))
            self._prefetched[(ns, item.ref[0])] = ready  # type: ignore[index]
        first = prepared[0]
        first_payload = batch[0].ref[1]  # type: ignore[index]
        if isinstance(first, _Prepared):
            first = replace(first, window_context=self._window_context(first_payload))
        store.inflight = first.job if first is not None else None
        return first

    @staticmethod
    def _window_context(payload: Mapping[str, Any]) -> dict[str, Any]:
        """The non-content fields needed to replay the original window grouping and rules."""
        return {
            "window_key": payload.get("window_key"),
            "reason": payload.get("reason"),
            "session": payload.get("session"),
            "conversation_id": payload.get("conversation_id"),
        }

    def _survivor_rederive_ids(self, namespace: str, payload: Mapping[str, Any]) -> list[str]:
        """Honor the source snapshots captured atomically with survivor intent creation."""
        ids = [str(value) for value in payload.get("record_ids", ()) if value]
        expected = payload.get("survivor_sources")
        if not isinstance(expected, list):
            return ids
        by_id = {
            str(source.get("record_id")): source
            for source in expected
            if isinstance(source, Mapping) and source.get("record_id")
        }
        if not ids or len(by_id) != len(ids) or self._outbox is None:
            return []
        snapshots = self._membership(namespace, ids)
        if snapshots is None:
            return []
        current = {str(source.get("record_id")): source for source in snapshots.values()}
        fields = ("source_id", "source_version", "content_hash", "erasure_generation")
        return [
            record_id
            for record_id in ids
            if record_id in current
            and all(current[record_id].get(key) == by_id[record_id].get(key) for key in fields)
        ]

    async def _outbox_commit(self, scope: OwnerScope, offset: int, prepared: Any) -> None:
        """Outbox handler, phase 2: the deposits (each locks the namespace itself)."""
        if prepared is None:
            return
        ns = scope.owner
        store = self._store(ns)
        kind, body = prepared
        try:
            if kind == "closed":
                await self._session_closed(ns, store, body["session"], int(body.get("windows", 0)))
            elif kind == "context_only":
                return
            elif kind == "deferred":
                assert self._outbox is not None
                await self._outbox.park(scope, WINDOW_STAGE, body)
            elif body is not None:
                await self._commit_job(ns, store, body)
        finally:
            store.inflight = None

    def _outbox_finalization_artifacts(self, prepared: Any, effects: list[dict[str, Any]]) -> None:
        """Bind the facts effect to the canonical records actually deposited."""
        from memspine.store.resolver_projection import ResolverProjectionManifest

        if not isinstance(prepared, tuple) or prepared[0] != "window":
            return
        body = prepared[1]
        if not isinstance(body, _Prepared) or not self._resolver_enabled:
            return
        manifest = ResolverProjectionManifest.model_validate(
            {"claims": body.rule_deposits}
        ).model_dump(mode="json")
        for effect in effects:
            if effect.get("layer") == "facts":
                artifact = effect.get("artifact")
                if artifact is not None and not isinstance(artifact, dict):
                    raise ValueError("facts effect artifact is malformed")
                effect["artifact"] = {**(artifact or {}), "resolver_projection": manifest}
                return
        if manifest["claims"]:
            raise ValueError("deposited resolver claims have no facts effect")

    async def _outbox_project_finalized(
        self, scope: OwnerScope, offset: int, effects: Sequence[dict[str, Any]]
    ) -> None:
        """Recover or project only the persisted, complete facts receipt."""
        if self._resolver is None:
            return
        facts = [effect for effect in effects if effect.get("layer") == "facts"]
        if len(facts) != 1:
            raise ValueError("completed window has no unique facts receipt")
        await self._resolver.project_finalized_receipt(scope.owner, facts[0], offset=offset)

    def _outbox_effect_results(self, prepared: Any) -> dict[str, Any]:
        """Summarise committed window outputs for the durable readiness ledger."""
        layers: dict[str, int] = {}
        if "facts" in self.sections:
            layers["facts"] = 0
        if "edges" in self.sections:
            layers["graph_mentions"] = 0
        if "episode" in self.sections:
            layers["summaries"] = 0
        if self._rule_only:  # RM-42: the unresolved candidates of every rules window
            layers["unresolved"] = 0
        if prepared is None:
            return layers
        kind, body = prepared
        if kind == "context_only":
            results = {
                layer: {
                    "count": 0,
                    "producer_revision": "window-extraction:base",
                    "policy_revision": self._policy_revision,
                }
                for layer in layers
            }
            if results:
                layer = "facts" if "facts" in results else next(iter(results))
                results[layer]["artifact"] = {"window_context": dict(body)}
            return results
        if kind != "window" or body is None:
            return layers
        merged = body.merged
        if "facts" in layers and isinstance(merged.get("facts"), list):
            layers["facts"] = len(merged["facts"])
        if "facts" in layers and body.rule_facts:
            layers["facts"] = len(body.rule_facts)
        if body.annotation_batches:
            layers["annotations"] = sum(len(batch.mentions) for batch in body.annotation_batches)
        if "unresolved" in layers:
            layers["unresolved"] = len(body.unresolved)
        if "graph_mentions" in layers and isinstance(merged.get("edges"), list):
            layers["graph_mentions"] = len(merged["edges"])
        if "summaries" in layers and merged.get("episode") not in (None, "", [], {}):
            layers["summaries"] = 1
        results = {
            layer: {
                "count": count,
                "producer_revision": "window-extraction:base",
                "policy_revision": self._policy_revision,
            }
            for layer, count in layers.items()
        }
        if body.annotation_batches:
            results["annotations"] = {
                "count": layers["annotations"],
                "artifact": {
                    "annotation_batches": [
                        batch.model_dump(mode="json") for batch in body.annotation_batches
                    ]
                },
                "producer_revision": "+".join(
                    sorted({batch.producer_revision for batch in body.annotation_batches})
                ),
                "policy_revision": self._policy_revision,
            }
        if "unresolved" in layers:
            # Always written for a rules window (an empty list too): the latest effect over a
            # source states its current unresolved set, so a re-resolution can empty it.
            results["unresolved"] = {
                "count": layers["unresolved"],
                "artifact": {
                    "unresolved_annotations": [a.model_dump(mode="json") for a in body.unresolved]
                },
                "producer_revision": "+".join(
                    sorted({a.producer_revision for a in body.unresolved})
                )
                or "personal-rules:1",
                "policy_revision": self._policy_revision,
            }
        if isinstance(prepared, tuple) and prepared[0] == "window":
            body = prepared[1]
            if isinstance(body, _Prepared) and body.window_context is not None:
                unresolved = results.get("unresolved")
                if isinstance(unresolved, dict):
                    artifact = unresolved.get("artifact")
                    artifact = dict(artifact) if isinstance(artifact, dict) else {}
                    artifact["window_context"] = dict(body.window_context)
                    unresolved["artifact"] = artifact
                # This quote-free artifact survives item compaction with the effect. The erasure
                # transaction deletes it together with every source-bound effect row.
                for layer in ("facts", "unresolved", *results.keys()):
                    result = results.get(layer)
                    if not isinstance(result, dict) or layer == "annotations":
                        continue
                    artifact = result.get("artifact")
                    artifact = dict(artifact) if isinstance(artifact, dict) else {}
                    artifact["window_context"] = dict(body.window_context)
                    result["artifact"] = artifact
                    break
        return results

    async def _outbox_compensate(
        self,
        scope: OwnerScope,
        offset: int,
        prepared: Any,
        effects: Sequence[Mapping[str, Any]],
    ) -> None:
        """RM-141 compensation: the fence refused a projection after the commit (a source was
        erased or changed while the deposits ran). Remove everything this window projected:

        * facts and summaries: the derived records tagged ``window:<id>`` (``remove_derived``);
        * edges: the window's pending call-1 edge batch;
        * annotations: they exist only as the effect row's artifact, which the erasure (or the
          source change) already deleted with the effect.

        The offset is not checkpointed, so a later drain derives the item again from its
        rewritten sources."""
        if prepared is None:
            return
        kind, body = prepared
        if kind != "window" or body is None:
            return
        ns = scope.owner
        body.job.cancelled = True
        store = self._store(ns)
        before = len(store.pending)
        store.pending = [b for b in store.pending if b.window_id != body.window_id]
        removed = before - len(store.pending)
        if self._remove_derived is not None:
            removed += await self._remove_derived(ns, body.window_id)
        await self._purge_window_cache([r.record_id for r in body.records])
        self._counts["windows_compensated"] += 1
        self._counts["derived_compensated"] += removed
        tap.event(
            "write.window.compensated",
            id=body.window_id,
            layers=sorted({str(e.get("layer")) for e in effects}),
            removed=removed,
        )
