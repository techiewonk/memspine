"""Prepare: read a window's live messages and extract its facts, edges and episode."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from memspine.core.window import Window, estimate_tokens
from memspine.derive.information.check import role_filter
from memspine.derive.information.envelope.compile import WindowLine
from memspine.derive.information.envelope.envelope_stages import (
    EnvelopeStageContext,
    run_envelope_stages,
)
from memspine.derive.information.envelope.items import process_items
from memspine.derive.information.extract.gliner_mentions import (
    GlinerMentionError,
    bind_gliner_mentions,
)
from memspine.observability import inspect as insp
from memspine.observability import tap
from memspine.observability.logging import get_logger
from memspine.prompts.structured import extraction_messages
from memspine.schemas.durable.common import OwnerScope
from memspine.schemas.durable.ingestion import AnnotationBatch, IngestionSourceSnapshot
from memspine.scope import Scope
from memspine.store.events import fingerprint_payload
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.store.source_binding import source_binding
from memspine.workers.windows.extractor import _cost_scope
from memspine.workers.windows.sections import (
    _speaker_label,
    build_transcript,
    split_batch_episodes,
    split_batch_section,
)
from memspine.workers.windows.sources import (
    _conversation_id,
    _excluded,
    _excluded_batches,
    _known_batch_horizon,
    _known_horizon,
    _snapshot_matches,
    _source_snapshot,
)
from memspine.workers.windows.state import WindowState
from memspine.workers.windows.types import (
    _MISSING,
    _TENANT,
    WINDOW_STAGE,
    WindowCallFailed,
    _Job,
    _Prepared,
)

_log = get_logger(__name__)


class PreparePart(WindowState):
    """Prepare: read a window's live messages and extract its facts, edges and episode."""

    def _rule_annotations(
        self, record: MemoryRecord, source: IngestionSourceSnapshot, result: Any
    ) -> AnnotationBatch:
        """The rules-only batch of one source: its bound mentions plus the exact mentions a
        configured extractor found (DS-18), bound to the source here; the batch is recorded
        even when they do not bind (the source changed): never a fact either way."""
        mentions: list[Any] = list(record.fingerprint.entity_mentions)
        found = tuple(getattr(result, "mentions", ()) or ())
        if found:
            try:
                bound = bind_gliner_mentions(record, found)
            except GlinerMentionError:
                self._counts["annotations_source_changed"] += 1
                bound = ()
            held = {(m.start, m.end, m.label) for m in mentions}
            mentions.extend(m for m in bound if (m.start, m.end, m.label) not in held)
        return AnnotationBatch(
            source=source, mentions=tuple(mentions), producer_revision=self._rules_revision()
        )

    def _rules_revision(self) -> str:
        """RM-154: the rules path's producer revision, from configuration only: the configured
        extractor's identity whenever one is configured, whatever it found (an empty result is
        still that extractor's), the same for every batch of an item, excluded sources too."""
        if self._non_generative_extractor is None:
            return "personal-rules:1"
        identity = str(getattr(self._non_generative_extractor, "identity", "configured"))
        return f"personal-rules:1+{identity}"

    async def _prepare_batch(
        self, ns: str, jobs: list[_Job], *, strict: bool, reason: str = ""
    ) -> list[_Prepared | None]:
        """ONE extraction call for several windows of one namespace. The windows keep their own
        numbered blocks (line numbers run on across the blocks, so a cited line names one window),
        and each window's items are mapped back to its own turns and validated against its own
        lines. Episodes stay one call per window. Result aligned with ``jobs``."""
        out: list[_Prepared | None] = [None] * len(jobs)
        live: list[tuple[int, _Job, list[MemoryRecord]]] = []
        for i, job in enumerate(jobs):
            if job.cancelled or job.window is None:
                continue
            records = await self._live_turns(job.window)
            if not records:
                self._counts["windows_empty"] += 1
                tap.event(
                    "write.window.skipped", reason="no_live_turns", turns=len(job.window.turns)
                )
                if insp.inspect_enabled():
                    self._members_event(
                        ns,
                        job.window,
                        [t.record_id for t in job.window.turns],
                        "skipped",
                        reason="no_live_turns",
                    )
                continue
            if not self._rule_only:
                records = self._snapshot_live(ns, job.window, records)
                if not records:
                    out[i] = self._stale_only(job, ns)
                    continue
            verdict = await self._prepass_verdict(records, namespace=ns)
            if verdict == "skip":
                out[i] = self._skipped(job, records, ns)
                continue
            if verdict == "episode_only":  # FU-GAPS: a quiet window still gets its episode
                out[i] = await self._prepare_records(
                    ns, job, records, strict=strict, episode_only=True
                )
                continue
            live.append((i, job, records))
        if len(live) == 1:
            i, job, records = live[0]
            out[i] = await self._prepare_records(ns, job, records, strict=strict)
            return out
        if not live:
            return out
        lines: list[str] = []
        spans: list[tuple[int, int]] = []
        texts_by_window: list[list[str]] = []
        people: list[str] = []
        base = 0
        for w, (_i, _job, records) in enumerate(live):
            _, texts, who = build_transcript(records)
            people.extend(p for p in who if p not in people)
            lines.append(f"=== window {w + 1} of {len(live)} ===")
            lines.extend(
                f"[{base + n}] [{rec.valid_from:%Y-%m-%d}] {text}"
                for n, (rec, text) in enumerate(zip(records, texts, strict=True), 1)
            )
            spans.append((base, len(records)))
            texts_by_window.append(texts)
            base += len(records)
        transcript = "\n".join(lines)
        all_ids = [r.record_id for _, _, records in live for r in records]
        batch_id = fingerprint_payload({"ns": ns, "turns": all_ids})[:12]
        variables: dict[str, Any] = {
            "content": transcript,
            "participants": ", ".join(people),
            "turn_count": base,
        }
        if self._ctx is not None:
            known_seq, horizon_limited = _known_batch_horizon([records for _, _, records in live])
            variables = await self._with_prompt_context(
                ns,
                variables,
                [t for texts in texts_by_window for t in texts],
                len(live),
                live[0][1].conversation_id,
                known_seq=known_seq,
                horizon_limited=horizon_limited,
            )
        self._counts["windows_processed"] += len(live)
        self._counts["batches"] += 1
        self._counts["batched_windows"] += len(live)
        tap.event(
            "write.batch.planned",
            id=batch_id,
            windows=len(live),
            turns=base,
            tokens=estimate_tokens(transcript),
            reason=reason,
            sections=list(self._batch_sections),
        )
        merged_all, failed = await self._run_groups(
            ns, [self._batch_sections], variables, transcript, all_ids, batch_id
        )
        if strict and failed and not merged_all:
            tap.event("write.batch.failed", id=batch_id, windows=len(live))
            if insp.inspect_enabled():
                for _i, failed_job, failed_records in live:
                    self._members_event(
                        ns,
                        failed_job.window,
                        [r.record_id for r in failed_records],
                        "failed",
                        batch=batch_id,
                        reason="batch_call_failed",
                    )
            raise WindowCallFailed("the batched window call failed")
        per_window: list[dict[str, Any]] = [{} for _ in live]
        for section, raw in merged_all.items():
            if raw is _MISSING:
                for merged in per_window:
                    merged[section] = _MISSING
                continue
            if section == "episode":
                for merged, part in zip(per_window, split_batch_episodes(raw, spans), strict=True):
                    merged[section] = part
                continue
            parts, cross = split_batch_section(section, raw, spans)
            for merged, part in zip(per_window, parts, strict=True):
                merged[section] = part
            if cross:
                self._counts["batch_cross_window"] += cross
                if section == "facts":  # an item that cites two windows is grounded in neither
                    self._counts["facts_returned"] += cross
                    self._counts["facts_ungrounded"] += cross
                tap.event("write.batch.cross_window", section=section, dropped=cross, id=batch_id)
        for w, (i, job, records) in enumerate(live):
            member_ids = [r.record_id for r in records]
            window_id = fingerprint_payload({"ns": ns, "turns": member_ids})[:12]
            window_failed = failed
            if "episode" in self.sections and self._ctx is None:
                ep_transcript, _, who = build_transcript(records)
                ep_vars = {
                    "content": ep_transcript,
                    "participants": ", ".join(who),
                    "turn_count": len(records),
                }
                got, ep_failed = await self._run_groups(
                    ns, [("episode",)], ep_vars, ep_transcript, member_ids, window_id
                )
                per_window[w].update(got)
                window_failed = window_failed or ep_failed
            tap.event(
                "write.batch.window",
                id=window_id,
                batch=batch_id,
                first_line=spans[w][0] + 1,
                turns=len(records),
            )
            if insp.inspect_enabled():
                self._members_event(
                    ns,
                    job.window,
                    member_ids,
                    "failed" if window_failed else "planned",
                    window_id=window_id,
                    batch=batch_id,
                    reason="batch_call_failed" if window_failed else None,
                    prepass="full" if self._prepass else None,
                    excluded=_excluded(job.window, member_ids),
                )
            with insp.inspect_scope(window_id=window_id):
                await self._compile_items(ns, job, records, per_window[w], window_id)
            if job.cancelled:
                self._counts["windows_cancelled_forget"] += 1
                await self._purge_window_cache(member_ids)
                continue
            out[i] = _Prepared(
                job,
                records,
                per_window[w],
                texts_by_window[w],
                window_id,
                2 if "episode" in self.sections and self._ctx is None else 1,
                window_failed,
            )
        return out

    # -- one window -------------------------------------------------------------------------

    def _groups(self) -> list[tuple[str, ...]]:
        """The base extraction prompt requests every selected section together."""
        return [self.sections]

    async def _call(
        self,
        group: tuple[str, ...],
        variables: Mapping[str, object],
        transcript: str,
        member_ids: Sequence[str],
        window_id: str = "",
    ) -> Mapping[str, Any]:
        key = ""
        if self._cache is not None:
            key = "window:" + fingerprint_payload(
                {
                    "id": self._extract.identity,
                    "sections": list(group),
                    "content": transcript,
                    "participants": variables.get("participants"),
                    **(
                        {"ctx": [variables.get("context"), variables.get("known")]}
                        if self._ctx is not None
                        else {}
                    ),
                }
            )
            try:
                hit = await self._cache.get(key)
            except Exception:
                hit = None
            if hit is not None:
                for rid in member_ids:
                    self._keys_by_record.setdefault(rid, set()).add(key)
                self._counts["cache_hits"] += 1
                tap.event("write.extract.call", sections=list(group), cached=True, outcome="ok")
                cached: Mapping[str, Any] = json.loads(hit)
                if insp.inspect_enabled():  # TI-1: a cache hit has no prompt or reply to show
                    insp.extract_io(
                        window_id=window_id,
                        sections=group,
                        cached=True,
                        prompt_id=self._extract.identity,
                        transcript=transcript,
                        member_ids=member_ids,
                        captured={},
                        parsed=cached,
                    )
                return cached
        self._counts["calls"] += 1
        if len(group) < len(self.sections):
            self._counts["split_calls"] += 1
        for section in group:
            self._calls_by_layer[section] += 1
        if insp.inspect_enabled():  # TI-1: capture the rendered prompt and the raw reply
            captured: dict[str, Any]
            started = time.perf_counter()
            with (
                insp.io_capture() as captured,
                tap.span("write.extract.call", sections=list(group), cached=False),
            ):
                try:
                    raw = await self._extract(group, variables)
                except BaseException as exc:
                    insp.extract_io(
                        window_id=window_id,
                        sections=group,
                        cached=False,
                        prompt_id=self._extract.identity,
                        transcript=transcript,
                        member_ids=member_ids,
                        captured=captured,
                        parsed=None,
                        failed=type(exc).__name__,
                    )
                    raise
            insp.extract_io(
                window_id=window_id,
                sections=group,
                cached=False,
                prompt_id=self._extract.identity,
                transcript=transcript,
                member_ids=member_ids,
                captured=captured,
                parsed=raw,
                ms=round((time.perf_counter() - started) * 1000.0, 1),
            )
        else:
            with tap.span("write.extract.call", sections=list(group), cached=False):
                raw = await self._extract(group, variables)
        if self._cache is not None and key:
            try:
                await self._cache.set(key, json.dumps(dict(raw), default=str).encode())
                for rid in member_ids:
                    self._keys_by_record.setdefault(rid, set()).add(key)
            except Exception as exc:
                _log.warning("window.cache_write_failed", error=str(exc))
        return raw

    def source_exclusion_reason(self, record: MemoryRecord) -> str | None:
        """The current source policy shared by window preparation and unresolved inspection."""
        if record.status is not RecordStatus.ACTIVATED:
            return "inactive"
        if record.quarantined:
            return "quarantined"
        if record.instruction_flag:
            return "instruction"
        if self._role_policy:
            reason = role_filter.block_reason(record.tags)
            if reason is not None:
                return reason
        if role_filter.derive_use_of(record.tags) == "excluded":
            return "excluded"
        return None

    async def _live_turns(self, window: Window) -> list[MemoryRecord]:
        live: list[MemoryRecord] = []
        for turn in window.turns:
            record = await self._get(turn.record_id)
            if record is None:
                self._counts["turns_excluded"] += 1
                continue
            reason = self.source_exclusion_reason(record)
            if reason in ("inactive", "quarantined", "instruction"):
                self._counts["turns_excluded"] += 1
                continue
            if reason is not None:  # W2-03: system turns and echoes are raw only
                self._counts[f"turns_excluded_{reason}"] += 1
                tap.event("write.role.derive_skip", reason=reason, id=record.record_id)
                continue
            live.append(record)
        return live

    def _members_event(
        self,
        ns: str,
        window: Window | None,
        member_ids: Sequence[str],
        status: str,
        *,
        window_id: str | None = None,
        reason: str | None = None,
        prepass: str | None = None,
        excluded: Sequence[str] = (),
        batch: str | None = None,
    ) -> None:
        """TI-1 (write.window.members): who is in this window and what became of it."""
        insp.window_members(
            window_id=window_id or fingerprint_payload({"ns": ns, "turns": list(member_ids)})[:12],
            member_ids=member_ids,
            status=status,
            reason=reason,
            cut_reason=window.reason if window is not None else None,
            prepass=prepass,
            excluded=excluded,
            batch=batch,
            session=window.session if window is not None else None,
        )

    async def _prepare_job(self, ns: str, job: _Job, *, strict: bool = False) -> _Prepared | None:
        """The lock-free half of one window: live turns, then the model calls. ``strict`` (outbox
        mode) raises :class:`WindowCallFailed` when every call failed, so the offset is a hole."""
        window = job.window
        assert window is not None
        if job.cancelled:
            return None
        records = await self._live_turns(window)
        if not records:
            self._counts["windows_empty"] += 1
            tap.event("write.window.skipped", reason="no_live_turns", turns=len(window.turns))
            if insp.inspect_enabled():
                self._members_event(
                    ns,
                    window,
                    [t.record_id for t in window.turns],
                    "skipped",
                    reason="no_live_turns",
                )
            return None
        return await self._prepare_records(ns, job, records, strict=strict)

    async def _prepare_records(
        self,
        ns: str,
        job: _Job,
        records: list[MemoryRecord],
        *,
        strict: bool,
        episode_only: bool = False,
    ) -> _Prepared | None:
        """The model calls of one window whose live turns are known (``_prepare_job`` and the
        single-window case of a batch)."""
        window = job.window
        assert window is not None
        if self._rule_only:
            from memspine.derive.information.extract.non_generative_facts import (
                FactStageResult,
                UnresolvedAnnotation,
                UnresolvedFactCandidate,
                compile_grounded_facts,
                mine_grounded_facts,
            )

            scope = OwnerScope(tenant=_TENANT, owner=ns)
            facts: list[Any] = []
            unresolved: list[Any] = []
            annotations: list[Any] = []
            targets: dict[str, Any] = {}
            # RM-143 (c): the effect identity is fenced on every source of the window item, so
            # the annotation batches cover exactly that set. A source that is not a live input
            # (role-blocked, quarantined, deleted, or changed since its membership snapshot)
            # gets an explicit empty batch and yields nothing.
            snapshots = self._membership(ns, window.record_ids)
            live_ids = {
                r.record_id
                for r in records
                if snapshots is None or _snapshot_matches(snapshots.get(r.record_id), r)
            }
            excluded = [rid for rid in window.record_ids if rid not in live_ids]
            records = [r for r in records if r.record_id in live_ids]
            for record in records:
                if self._non_generative_extractor is None:
                    result = mine_grounded_facts(record, scope)
                else:
                    try:
                        result = await self._non_generative_extractor.extract(record, scope)
                        if not isinstance(result, FactStageResult) or result.generative_calls != 0:
                            raise TypeError("non-generative extractor returned an invalid result")
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        result = FactStageResult(
                            unresolved=(
                                UnresolvedFactCandidate(
                                    source_id=record.record_id,
                                    source_version=record.version,
                                    reason="extractor_failed",
                                ),
                            )
                        )
                result, cited = await self._resolve_pending(ns, record, result)
                result = await self._resolve_corrections(ns, record, scope, result, facts, targets)
                if self._non_generative_extractor is None:
                    bound, parent = await self._reply_move_origin(ns, record, scope)
                    if bound is not None and parent is not None:
                        result = result.model_copy(update={"facts": (*result.facts, bound)})
                        cited.append(parent)
                result = await self._resolve_moves(ns, records, result, facts)
                result = await self._resolve_endings(ns, record, scope, result, facts, targets)
                result = await self._resolve_changes(ns, record, scope, result, facts, targets)
                compiled = compile_grounded_facts(result, [*records, *cited], scope)
                for index, target in compiled.targets.items():
                    targets[compiled.envelopes[index].write_id] = target
                facts.extend(compiled.envelopes)
                source = _source_snapshot(record, snapshots)
                annotations.append(self._rule_annotations(record, source, result))
                # RM-42 (ADR-090 item 5): every unresolved candidate is kept, bound to the
                # exact source version it was read from; one that names no source is counted.
                for candidate in compiled.unresolved:
                    if candidate.source_id != record.record_id:
                        self._counts["rule_facts_unresolved_unbound"] += 1
                        continue
                    unresolved.append(UnresolvedAnnotation.of(candidate, source))
                # The built-in miner alone can certify that it attempted this eligible
                # source and found no supported rule. Resolve pending changes and reply
                # bindings first; a successful or rejected candidate takes precedence.
                if (
                    self._non_generative_extractor is None
                    and result.extraction_assessment == "no_supported_rule"
                    and not compiled.envelopes
                    and not compiled.unresolved
                ):
                    unresolved.append(
                        UnresolvedAnnotation.no_supported_rule(
                            source,
                            content_length=len(record.content),
                            policy_revision=self._policy_revision,
                        )
                    )
            annotations.extend(_excluded_batches(excluded, snapshots, self._rules_revision()))
            if excluded:
                self._counts["annotation_sources_excluded"] += len(excluded)
            # RM-143 (d): report only the facts that will be deposited (see _storable_facts).
            facts = self._storable_facts(facts, records)
            member_ids = [record.record_id for record in records]
            window_id = fingerprint_payload({"ns": ns, "turns": member_ids})[:12]
            self._counts["windows_processed"] += 1
            self._counts["rule_facts_returned"] += len(facts)
            self._counts["rule_facts_unresolved"] += len(unresolved)
            tap.event(
                "write.extract.non_generative",
                id=window_id,
                facts=len(facts),
                unresolved=len(unresolved),
                generative_calls=0,
            )
            return _Prepared(
                job,
                records,
                {},
                [record.content for record in records],
                window_id,
                0,
                False,
                tuple(facts),
                tuple(unresolved),
                tuple(annotations),
                {env.write_id: targets[env.write_id] for env in facts if env.write_id in targets},
            )
        # RM-154: the model path reads only the live snapshot inputs, like the rules path: a
        # stale or erased source's text reaches no model (window call, KNOWN pre-pass, GLiNER
        # hints, envelope stages), so nothing is computed or cached from it.
        records = self._snapshot_live(ns, window, records)
        if not records:
            return self._stale_only(job, ns)
        if not episode_only:
            verdict = await self._prepass_verdict(records, namespace=ns)
            if verdict == "skip":
                return self._skipped(job, records, ns)
            episode_only = verdict == "episode_only"
        member_ids = [r.record_id for r in records]
        window_id = fingerprint_payload({"ns": ns, "turns": member_ids})[:12]
        transcript, line_texts, people = build_transcript(records)
        variables = {
            "content": transcript,
            "participants": ", ".join(people),
            "turn_count": len(records),
        }
        if self._ctx is not None:
            source_horizon = _known_horizon(records)
            variables = await self._with_prompt_context(
                ns,
                variables,
                line_texts,
                conversation_id=_conversation_id(records[0]),
                known_seq=source_horizon or 0,
                horizon_limited=source_horizon is None,
            )
        self._counts["windows_processed"] += 1
        tap.event(
            "write.window.planned",
            id=window_id,
            reason=window.reason,
            turns=len(records),
            excluded=len(window.turns) - len(records),
            tokens=window.tokens,
            groups=len(self._groups()),
        )
        groups = [("episode",)] if episode_only else self._groups()
        inspecting = insp.inspect_enabled()
        if inspecting:
            self._members_event(
                ns,
                window,
                member_ids,
                "planned",
                window_id=window_id,
                prepass="episode_only" if episode_only else ("full" if self._prepass else None),
                excluded=_excluded(window, member_ids),
            )
        with insp.inspect_scope(window_id=window_id):
            merged, failed = await self._run_groups(
                ns, groups, variables, transcript, member_ids, window_id
            )
            if job.cancelled:
                self._counts["windows_cancelled_forget"] += 1
                await self._purge_window_cache(member_ids)
                if inspecting:
                    self._members_event(
                        ns, window, member_ids, "cancelled", window_id=window_id, reason="forget"
                    )
                return None
            if inspecting and failed:
                self._members_event(
                    ns,
                    window,
                    member_ids,
                    "failed",
                    window_id=window_id,
                    reason="some_calls_failed" if merged else "all_calls_failed",
                )
            if strict and failed and not merged:
                raise WindowCallFailed(f"all {len(groups)} window call(s) failed")
            await self._compile_items(ns, job, records, merged, window_id)
            if job.cancelled:
                self._counts["windows_cancelled_forget"] += 1
                await self._purge_window_cache(member_ids)
                return None
        return _Prepared(job, records, merged, line_texts, window_id, len(groups), failed)

    async def _with_prompt_context(
        self,
        ns: str,
        variables: dict[str, Any],
        texts: Sequence[str],
        windows: int = 0,
        conversation_id: str | None = None,
        *,
        known_seq: int | None = None,
        horizon_limited: bool = False,
    ) -> dict[str, Any]:
        """W2-06b: add CONTEXT (the previous window's tail) and KNOWN to the prompt variables."""
        assert self._ctx is not None
        store = self._store(ns)
        tail = store.tails.get(conversation_id, [])
        built = await self._ctx.build(ns, "\n".join(texts), tail, known_seq=known_seq)
        if horizon_limited:
            built = replace(built, deferred=tuple(dict.fromkeys((*built.deferred, "horizon"))))
        store.tails[conversation_id] = self._ctx.tail(texts)
        if built.deferred:  # DS-12: KNOWN was capped or partly read (a hint, never complete)
            self._counts["known_deferred"] += 1
        out = {
            **variables,
            "context": built.context,
            "known": built.known,
            "known_count": built.known_count,
        }
        if windows:
            out["windows"] = windows
        return out

    async def _prepass_verdict(self, records: list[MemoryRecord], *, namespace: str) -> str | None:
        """W2-13: ``"skip"`` when the pre-pass found nothing extractable (filler) in this window.
        With the ``episode`` section on the episode of a quiet window is still wanted, so the
        verdict is ``"episode_only"`` (FU-GAPS): the facts and edges part is dropped from the
        call and only the episode is asked for. None when the window goes through in full."""
        pre = self._prepass
        if pre is None:
            return None
        if self._env is not None and self._env.learned is not None:
            await self._env.learned.load()  # the logged aliases feed the hints
        self._counts["prepass_checked"] += 1
        hints = await pre.ahints(records, namespace=namespace)
        if tap.enabled():
            tap.event(
                "write.prepass.window",
                turns=len(records),
                entities=len(hints.entities),
                dates=len(hints.dates),
                numbers=len(hints.numbers),
                skipped=hints.nothing_extractable,
            )
        if not hints.nothing_extractable:
            return None
        if "episode" in self.sections:
            if len(self.sections) == 1:  # nothing to trim
                return None
            self._counts["windows_prepass_episode_only"] += 1
            return "episode_only"
        return "skip"

    def _snapshot_live(
        self, ns: str, window: Window, records: list[MemoryRecord]
    ) -> list[MemoryRecord]:
        """RM-154: the records still exactly the version their membership snapshot pinned (every
        record without a durable outbox)."""
        snapshots = self._membership(ns, window.record_ids)
        if snapshots is None:
            return records
        live = [r for r in records if _snapshot_matches(snapshots.get(r.record_id), r)]
        if len(live) < len(records):
            self._counts["turns_excluded_stale"] += len(records) - len(live)
        return live

    def _stale_only(self, job: _Job, ns: str) -> _Prepared:
        """RM-154: a window none of whose live turns matches its snapshot: no model call; the
        annotation step still records an explicit empty batch per source."""
        window_id = fingerprint_payload({"ns": ns, "turns": []})[:12]
        tap.event("write.window.skipped", reason="stale_sources", id=window_id)
        return _Prepared(job, [], {}, [], window_id, 0, False)

    def _skipped(self, job: _Job, records: list[MemoryRecord], ns: str) -> _Prepared:
        """A window whose extraction call was skipped: nothing to deposit, no call, no cache."""
        self._counts["windows_prepass_skipped"] += 1
        self._counts["turns_prepass_skipped"] += len(records)
        member_ids = [r.record_id for r in records]
        window_id = fingerprint_payload({"ns": ns, "turns": member_ids})[:12]
        tap.event(
            "write.window.skipped",
            reason="prepass_nothing_extractable",
            id=window_id,
            turns=len(records),
        )
        if insp.inspect_enabled():
            self._members_event(
                ns,
                job.window,
                member_ids,
                "skipped",
                window_id=window_id,
                reason="prepass_nothing_extractable",
                prepass="skip",
                excluded=_excluded(job.window, member_ids),
            )
        return _Prepared(job, records, {}, [], window_id, 0, False)

    async def _compile_items(
        self,
        ns: str,
        job: _Job,
        records: list[MemoryRecord],
        merged: dict[str, Any],
        window_id: str,
    ) -> None:
        """the base extraction envelope: validate each ``facts`` item alone, repair the invalid with at
        most one re-ask, dead-letter what is still invalid and compile the rest into envelopes. The
        result replaces the raw list in ``merged``. Lock-free (it makes the repair model call). A
        section that is not a list is left alone: it fails closed like any malformed section."""
        env = self._env
        raw = merged.get("facts", _MISSING)
        if env is None or raw is _MISSING or not isinstance(raw, list) or job.cancelled:
            return
        if env.learned is not None:
            await env.learned.load()
        transcript, _texts, people = build_transcript(records)
        lines = {
            n: WindowLine(
                turn_id=rec.record_id,
                source_id=rec.record_id,  # evidence names the turn record: parents come from it
                source_version=rec.version,
                seg_index=int(fingerprint_payload({"r": rec.record_id})[:6], 16),
                role=rec.source.role or "user",
                speaker=rec.axes.speaker or _speaker_label(rec),
                source_at=rec.source_at or rec.valid_from,
                tz=rec.source_tz,
                # Evidence spans are persisted against the original source record. The model sees
                # the normalized/prefixed transcript above, but those presentation-only prefix
                # characters must never shift durable source offsets.
                content=rec.content,
                binding_hash=source_binding(rec).binding_hash,  # ADR-088: claims carry it
            )
            for n, rec in enumerate(records, 1)
        }
        ctx = env.compiler.context(
            Scope.from_namespace(ns).to_owner_scope(),
            window_id,
            lines,
            session_id=job.window.session if job.window is not None else None,
            source_time=records[0].valid_from,
        )
        base = extraction_messages(transcript, ", ".join(people), len(records))
        with _cost_scope(ns, "facts"):
            outcome = await process_items(
                raw,
                ctx,
                validator=env.validator,
                repair=env.repair,
                ledger=env.ledger,
                base_messages=base,
                ns=ns,
                window_id=window_id,
            )
        if insp.inspect_enabled():  # TI-1: every compiled envelope enters the lifecycle here
            insp.envelope_stage_trace("compile", window_id, {}, outcome.envelopes)
        if env.stages:
            stage_ctx = EnvelopeStageContext(
                namespace=ns, window_id=window_id, lines=lines, records=records, compile_ctx=ctx
            )
            outcome.envelopes = await run_envelope_stages(env.stages, outcome.envelopes, stage_ctx)
            outcome.notes.update(stage_ctx.notes)
            self._stage_notes.update(stage_ctx.notes)  # W2-06c: reach the window stats
        merged["facts"] = outcome
        if env.learned is not None:
            await env.learned.flush(ns)

    async def _run_groups(
        self,
        ns: str,
        groups: Sequence[tuple[str, ...]],
        variables: Mapping[str, object],
        transcript: str,
        member_ids: Sequence[str],
        window_id: str,
    ) -> tuple[dict[str, Any], bool]:
        """Run the model call of each section group; a failed group is counted and dropped alone."""
        merged: dict[str, Any] = {}
        failed = False
        for group in groups:
            try:
                with _cost_scope(ns, "+".join(group)):
                    raw = await self._call(group, variables, transcript, member_ids, window_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failed = True
                kind = "parse_failures" if "failed validation" in str(exc) else "call_errors"
                self._counts[kind] += 1
                for section in group:
                    self._dropped_by_layer[section] += 1
                    self._counts["sections_dropped"] += 1
                if self._env is not None and "facts" in group:
                    self._env.ledger.record(
                        ns,
                        window_id,
                        -1,
                        kind,
                        detail="facts call",
                        retry_allowed=True,
                        kind="window",
                    )
                _log.warning("window.call_failed", namespace=ns, kind=kind, error=str(exc)[:200])
                tap.event(
                    "write.extract.rejected"
                    if kind == "parse_failures"
                    else "write.extract.failed",
                    reason=kind,
                    sections=list(group),
                    error=type(exc).__name__,
                    id=window_id,
                )
                continue
            for section in group:
                merged[section] = raw.get(section, _MISSING)
        return merged, failed

    def _membership(self, ns: str, record_ids: Sequence[str]) -> dict[str, dict[str, Any]] | None:
        """The membership snapshots of ``record_ids`` (what the effect identity is built from);
        None without a durable outbox."""
        if self._outbox is None or not hasattr(self._outbox, "source_snapshots"):
            return None
        rows = self._outbox.source_snapshots(self._scope(ns), WINDOW_STAGE, list(record_ids))
        return {str(row["record_id"]): dict(row) for row in rows}

    async def _purge_window_cache(self, member_ids: Sequence[str]) -> None:
        if self._cache is None:
            return
        for rid in member_ids:
            for key in self._keys_by_record.pop(rid, set()):
                with contextlib.suppress(Exception):
                    await self._cache.delete(key)
