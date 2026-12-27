"""Deposit: store a prepared window's facts, claims and episode."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from memspine.config import constants
from memspine.derive.information.check import role_filter
from memspine.derive.information.check.temporal_stage import happened_label_for, said_day
from memspine.derive.information.envelope.envelope_compiler import storage_kind
from memspine.derive.information.envelope.items import ItemsOutcome
from memspine.derive.knowledge.integration_stage import deposit_attribute as integration_attribute
from memspine.derive.knowledge.integration_stage import deposit_tags as integration_deposit_tags
from memspine.derive.pipeline.stages.context import WindowEdgeBatch
from memspine.derive.pipeline.stages.information.mining import _fact_date
from memspine.observability import inspect as insp
from memspine.observability import tap
from memspine.observability.logging import get_logger
from memspine.schemas.durable import SemanticEnvelope
from memspine.store.events import fingerprint_payload
from memspine.store.records import MemoryRecord
from memspine.store.visibility_policy import CORRECTS_PREFIX, REPLACES_PREFIX
from memspine.trust.person_erasure import REMOVED_PERSON
from memspine.workers.windows.sections import EpisodeOutcome, validate_edges, validate_episode
from memspine.workers.windows.sources import _claim_object_tags, _evidence_sources, _generation
from memspine.workers.windows.state import WindowState
from memspine.workers.windows.types import _MISSING, _Job, _Prepared, _Store

_log = get_logger(__name__)


class DepositPart(WindowState):
    """Deposit: store a prepared window's facts, claims and episode."""

    async def _commit_job(self, ns: str, store: _Store, prepared: _Prepared) -> None:
        """The deposit half: each deposit takes the namespace lock itself (``_write_locked``)."""
        with insp.inspect_scope(window_id=prepared.window_id):  # TI-1: keys on every deposit event
            await self._deposit_sections(
                ns,
                store,
                prepared.job,
                prepared.records,
                prepared.merged,
                prepared.line_texts,
                prepared.window_id,
                prepared.rule_deposits,
            )
            if prepared.rule_facts:
                await self._store_rule_facts(ns, prepared)
            if prepared.unresolved and insp.inspect_enabled():  # RM-42: visible, never facts
                for annotation in prepared.unresolved:
                    insp.unresolved_annotation(prepared.window_id, annotation)

    async def _store_rule_facts(self, ns: str, prepared: _Prepared) -> None:
        """Deposit canonical envelopes compiled from deterministic candidates."""
        if self._deposit_fact is None:
            return
        by_id = {record.record_id: record for record in prepared.records}
        deposited: dict[str, str] = {}  # write id -> record id, for same-window targets
        for envelope in prepared.rule_facts:
            source_ids = _evidence_sources(envelope)
            sources = [by_id[source_id] for source_id in source_ids if source_id in by_id]
            if not sources or prepared.job.cancelled:
                continue
            if REMOVED_PERSON in envelope.text:  # ADR-106: nothing more is learned about them
                continue
            raw_proofs: list[dict[str, Any]] = []
            if self._resolver_enabled:
                cited = sorted(
                    {
                        (item.turn.source_id, item.turn.source_version)
                        for item in envelope.evidence
                        if item.turn is not None
                    }
                )
                memberships = self._membership(ns, [rid for rid, _ in cited])
                for rid, version in cited:
                    raw = await self._get(rid)
                    if raw is None or raw.version != version or raw.namespace != ns:
                        raise ValueError("resolver claim raw source changed before deposit")
                    raw_proofs.append(
                        {
                            "namespace": ns,
                            "record_id": rid,
                            "version": version,
                            "content_hash": raw.content_fingerprint,
                            "erasure_generation": _generation(memberships, rid),
                        }
                    )
            said = envelope.time.source_time or sources[0].source_at or sources[0].valid_from
            # Both dates are kept: ``when`` it happened (else the day it was said) and ``said``.
            event = envelope.time.event
            start = event.start if event is not None else None
            happened = happened_label_for(start)
            # the civil date, as on the model path: "September" stays September in every zone
            when = (_fact_date(happened.partition("..")[0], said) if happened else None) or said
            happened = happened if when is not said else None
            entity = envelope.subject.surface if envelope.subject is not None else envelope.speaker
            typing = envelope.registry
            predicate = typing.predicate if typing is not None else envelope.attribute
            target = prepared.rule_targets.get(envelope.write_id)
            change: dict[str, str] = {}
            notes: list[str] = []
            noted_on: list[tuple[str, str]] = []
            if target is not None:  # ADR-108
                for prefix, keys, by in (
                    (REPLACES_PREFIX, target.replaced, target.replaced_by),
                    (CORRECTS_PREFIX, target.never_held, target.never_held_by),
                ):
                    notes += [f"{prefix}{deposited.get(key, key)}" for key in keys]
                    noted_on += [(deposited.get(key, key), prefix) for key in by]
            if target is not None and target.action != "readers":
                prior = target.record_id or deposited.get(target.window_write_id)
                if prior is not None:
                    door = {"end": "ends", "history": "ended_by", "contest": "contests"}
                    change = {door.get(target.action, "supersedes"): prior}
            fewer: list[tuple[str, bool]] = []
            unsure: list[str] = []
            if target is not None:
                fewer += [(deposited.get(key, key), False) for key in target.ended_fewer]
                fewer += [(deposited.get(key, key), True) for key in target.corrected_fewer]
                unsure += [deposited.get(key, key) for key in target.unsure]
            also = [deposited.get(key, key) for key in target.also] if target is not None else []
            stored_envelope = envelope
            if target is not None and target.action in ("end", "history", "contest"):
                # ADR-101: every choice is kept with the option taken and who chose it
                envelope = envelope.model_copy(
                    update={
                        "extras": {
                            **envelope.extras,
                            "claim_change": {
                                "action": target.action,
                                "decided_by": target.decided_by,
                                "confidence": target.confidence,
                                **({"wrong": True} if target.wrong else {}),
                            },
                        }
                    }
                )
                stored_envelope = envelope
            if (
                self._resolver_enabled
                and self._outbox is None
                and not self._resolver.volatile_projection
            ):
                from memspine.store.resolver_projection import RawSourceProof, inline_source_rows

                selectors = ["subject"] if envelope.subject is not None else []
                if envelope.object is not None and (
                    typing is None or typing.object_kind == "entity"
                ):
                    selectors.append("object")
                stored_envelope = envelope.model_copy(
                    update={
                        "extras": {
                            **envelope.extras,
                            "resolver_projection_inline": {
                                "schema_version": 1,
                                "resolver_revision": "rm51-v1",
                                "selectors": selectors,
                                "raw_sources": inline_source_rows(
                                    tuple(RawSourceProof.model_validate(p) for p in raw_proofs)
                                ),
                            },
                        }
                    }
                )
            stored = await self._deposit_fact(
                ns,
                envelope.text,
                entity,
                str(predicate) if predicate is not None else integration_attribute(envelope),
                source_ids,
                when,
                f"rule:{prepared.window_id}",
                kind=storage_kind(envelope.kind),
                happened=happened,
                said=said_day(said, sources[0].source_tz),
                extra_tags=[
                    "window_fact",
                    f"window:{prepared.window_id}",
                    "non_generative",
                    f"predicate:{predicate}",
                    *_claim_object_tags(envelope),
                ],
                reader_notes=notes,
                noted_on=noted_on,
                ends_fewer=fewer,
                unsure=unsure,
                visibility_only=target.seen_via if target is not None else (),
                require_live=source_ids,
                trust_cap=envelope.assessment.source_trust,
                envelope=stored_envelope.model_dump(mode="json"),
                also_ends=also,
                wrong=target is not None and target.wrong,
                **change,
            )
            if stored is None:
                prepared.job.cancelled = True
                return
            if isinstance(stored, MemoryRecord):
                deposited[envelope.write_id] = stored.record_id
            if self._resolver_enabled:
                if not isinstance(stored, MemoryRecord) or not isinstance(
                    stored.fingerprint.envelope, dict
                ):
                    raise ValueError("resolver claim deposit has no canonical record envelope")
                receipt = {
                    "record_id": stored.record_id,
                    "version": stored.version,
                    "envelope_digest": fingerprint_payload(stored.fingerprint.envelope),
                    "raw_sources": raw_proofs,
                }
                prepared.rule_deposits.append(receipt)
            self._counts["facts_deposited"] += 1
            if self._resolver_enabled and self._outbox is None:
                if self._resolver.volatile_projection:
                    await self._resolver.project_volatile_claim(ns, stored, raw_proofs)
                else:
                    await self._resolver.project_inline_claim(ns, stored)

    def _drop(self, section: str) -> None:
        tap.event("write.extract.rejected", reason="section_malformed", section=section)
        self._dropped_by_layer[section] += 1
        self._counts["sections_dropped"] += 1

    async def _deposit_sections(
        self,
        ns: str,
        store: _Store,
        job: _Job,
        records: list[MemoryRecord],
        merged: Mapping[str, Any],
        line_texts: list[str],
        window_id: str,
        resolver_deposits: list[dict[str, Any]],
    ) -> bool:
        """Validate and deposit each section on its own. True when a section was malformed."""
        broken = False
        member_ids = [r.record_id for r in records]
        count = len(records)
        for section in self.sections:
            if section not in merged:
                continue  # its call failed; already counted
            raw = merged[section]
            if raw is _MISSING:
                self._drop(section)
                broken = True
                continue
            if job.cancelled:
                break
            if section == "facts" and isinstance(raw, ItemsOutcome):
                self._counts["facts_returned"] += raw.returned
                self._counts["items_valid"] += raw.valid
                self._counts["items_repaired"] += raw.repaired
                self._counts["items_dead"] += raw.dead
                self._counts["items_duplicate"] += raw.duplicates
                self._counts["repair_calls"] += raw.repair_calls
                self._counts["facts_invalid"] += raw.dead
                for code, n in raw.dead_by_code.items():
                    self._dead_by_code[code] += n
                tap.event(
                    "write.extract.facts",
                    returned=raw.returned,
                    accepted=len(raw.envelopes),
                    invalid=raw.dead,
                    repaired=raw.repaired,
                    envelope=True,
                )
                await self._store_envelopes(
                    ns, job, records, raw, window_id, member_ids, resolver_deposits
                )
            elif section == "facts":
                self._drop(section)
                broken = True
            elif section == "edges":
                edge_out = validate_edges(raw, count)
                if edge_out is None:
                    self._drop(section)
                    broken = True
                    continue
                self._counts["edges_returned"] += edge_out.returned
                self._counts["edges_invalid"] += edge_out.invalid
                self._counts["edges_ungrounded"] += edge_out.ungrounded
                tap.event(
                    "write.extract.edges",
                    returned=edge_out.returned,
                    accepted=len(edge_out.edges),
                    invalid=edge_out.invalid,
                    ungrounded=edge_out.ungrounded,
                )
                batch = WindowEdgeBatch(
                    window_id=window_id,
                    covered=list(member_ids),
                    edges=[
                        ([records[n - 1].record_id for n in lines], edge)
                        for edge, lines in edge_out.edges
                    ],
                )
                store.pending.append(batch)
                self._counts["edges_pending"] += len(batch.edges)
                evicted: str | None = None
                while len(store.pending) > constants.WINDOW_PENDING_EDGES_MAX:
                    gone = store.pending.pop(0)
                    evicted = gone.window_id
                    self._counts["edge_batches_dropped"] += 1
                if insp.inspect_enabled():
                    insp.edges_pending(
                        window_id=window_id,
                        edges=len(batch.edges),
                        covered=member_ids,
                        queued_batches=len(store.pending),
                        evicted=evicted,
                    )
            elif section == "episode":
                ep_out = validate_episode(raw, count)
                if ep_out is None:
                    self._drop(section)
                    broken = True
                    continue
                self._counts["episodes_invalid"] += ep_out.invalid
                self._counts["episodes_uncited"] += ep_out.uncited
                self._counts["episodes_truncated"] += ep_out.truncated
                tap.event(
                    "write.extract.episode",
                    invalid=ep_out.invalid,
                    uncited=ep_out.uncited,
                    truncated=ep_out.truncated,
                    present=ep_out.episode is not None,
                )
                if ep_out.episode is not None and self._deposit_episode is not None:
                    await self._store_episode(ns, job, records, ep_out, window_id, member_ids)
        if job.cancelled:
            self._counts["windows_cancelled_forget"] += 1
            await self._purge_window_cache(member_ids)
        return broken

    async def _store_envelopes(
        self,
        ns: str,
        job: _Job,
        records: list[MemoryRecord],
        outcome: ItemsOutcome,
        window_id: str,
        member_ids: list[str],
        resolver_deposits: list[dict[str, Any]],
    ) -> None:
        """Deposit the compiled envelopes through the mined-fact door (the firewall, the trust cap
        and the liveness check all apply). Parents are the records the evidence names."""
        if self._deposit_fact is None:
            return
        by_id = {r.record_id: r for r in records}
        latest = records[-1].valid_from
        for env in outcome.envelopes:
            if job.cancelled:
                return
            if REMOVED_PERSON in env.text:
                continue
            parents = list(dict.fromkeys(e.turn.source_id for e in env.evidence))  # type: ignore[union-attr]  # CI-GREEN: pre-existing typing debt
            parents = [p for p in parents if p in by_id]
            raw_proofs: list[dict[str, Any]] = []
            stored_env = env
            if self._resolver_enabled:
                from memspine.store.resolver_projection import RawSourceProof, inline_source_rows

                memberships = self._membership(ns, parents)
                for parent in parents:
                    source = await self._get(parent)
                    expected = by_id[parent]
                    if (
                        source is None
                        or source.namespace != ns
                        or source.version != expected.version
                    ):
                        raise ValueError("resolver model fact source changed before deposit")
                    raw_proofs.append(
                        {
                            "namespace": ns,
                            "record_id": parent,
                            "version": expected.version,
                            "content_hash": source.content_fingerprint,
                            "erasure_generation": _generation(memberships, parent),
                        }
                    )
                if self._outbox is None and raw_proofs and not self._resolver.volatile_projection:
                    selectors = ["subject"] if env.subject is not None else []
                    if env.object is not None and (
                        env.registry is None or env.registry.object_kind == "entity"
                    ):
                        selectors.append("object")
                    stored_env = env.model_copy(
                        update={
                            "extras": {
                                **env.extras,
                                "resolver_projection_inline": {
                                    "schema_version": 1,
                                    "resolver_revision": "rm51-v1",
                                    "selectors": selectors,
                                    "raw_sources": inline_source_rows(
                                        tuple(RawSourceProof.model_validate(p) for p in raw_proofs)
                                    ),
                                },
                            }
                        }
                    )
            speakers = {
                t for p in parents for t in by_id[p].tags if t.startswith("spk:") and t != "spk:"
            }
            tags = ["window_fact", f"window:{window_id}", "envelope", f"src:{env.src_class}"]
            if self._role_policy:
                basis = role_filter.basis_of(by_id[p].tags for p in parents)
                if basis in ("evidence", "proposal"):
                    tags.append(f"{constants.ROLE_USE_TAG_PREFIX}{basis}")
                    tap.event("write.role.fact_basis", basis=basis, parents=len(parents))
            tags.extend(t for t in integration_deposit_tags(env) if t not in tags)  # W2-10
            if len(speakers) == 1:
                tags.append(next(iter(speakers)))
            start = env.time.event.start if env.time.event is not None else None
            happened = _fact_date(start.text, latest) if start is not None and start.text else None
            happened_label: str | None = None
            if start is not None and start.at is not None:
                # W2-14: the stage anchored the time; the label carries the written precision
                label = happened_label_for(start, env.time.event.end if env.time.event else None)
                happened = _fact_date(label.partition("..")[0], latest) if label else None
                happened_label = label if happened is not None else None
            elif happened is not None:
                happened_label = happened.date().isoformat()
            said = env.time.source_time
            when = happened or said or records[0].valid_from
            entity = env.subject.surface if env.subject is not None else env.speaker
            try:
                stored = await self._deposit_fact(
                    ns,
                    env.text,
                    entity or None,
                    integration_attribute(env),
                    parents,
                    when,
                    f"win:{window_id}",
                    kind=storage_kind(env.kind),
                    happened=happened_label,
                    said=said_day(said, by_id[parents[0]].source_tz)
                    if happened is not None and said
                    else None,
                    extra_tags=tags,
                    require_live=member_ids,
                    trust_cap=env.assessment.source_trust,
                    envelope=stored_env.model_dump(mode="json"),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # one bad fact must not lose the rest
                self._counts["facts_deposit_errors"] += 1
                tap.event(
                    "write.extract.rejected", reason="fact_deposit_error", error=type(exc).__name__
                )
                if insp.inspect_enabled():
                    insp.envelope_deposit(
                        window_id, env, rid=None, status="dropped", reason="deposit_error"
                    )
                _log.warning("window.fact_deposit_failed", error=str(exc)[:200])
                continue
            if stored is None:
                self._counts["facts_skipped_parent_gone"] += 1
                tap.event("write.extract.rejected", reason="parent_gone", layer="facts")
                if insp.inspect_enabled():
                    insp.envelope_deposit(
                        window_id, env, rid=None, status="dropped", reason="parent_gone"
                    )
                job.cancelled = True
                return
            if self._resolver_enabled:
                if not isinstance(stored, MemoryRecord) or not isinstance(
                    stored.fingerprint.envelope, dict
                ):
                    raise ValueError("resolver model claim deposit has no canonical envelope")
                resolver_deposits.append(
                    {
                        "record_id": stored.record_id,
                        "version": stored.version,
                        "envelope_digest": fingerprint_payload(stored.fingerprint.envelope),
                        "raw_sources": raw_proofs,
                    }
                )
                if self._outbox is None:
                    if self._resolver.volatile_projection:
                        await self._resolver.project_volatile_claim(ns, stored, raw_proofs)
                    else:
                        await self._resolver.project_inline_claim(ns, stored)
            self._counts["facts_deposited"] += 1
            tap.event(
                "write.extract.deposit",
                id=getattr(stored, "record_id", None),
                layer="facts",
                parents=len(parents),
            )
            if insp.inspect_enabled():  # TI-1: occ -> rid; sets env.record_id in memory
                insp.envelope_deposit(
                    window_id, env, rid=getattr(stored, "record_id", None), status="kept"
                )
            await self._dispute_peers(ns, env, getattr(stored, "record_id", None))

    async def _dispute_peers(self, ns: str, env: SemanticEnvelope, new_id: str | None) -> None:
        """FU-GAPS: a contest keeps both values live, so the older peer carries ``disputed`` too
        (the new record got the tag at deposit). Only with ``write.integration``."""
        if self._mark_disputed is None or env.verdict is None or env.verdict.op != "contest":
            return
        peers = env.extras.get("integrate_affected") or []
        for peer in dict.fromkeys(str(p) for p in peers):
            if peer == new_id:
                continue
            try:
                done = await self._mark_disputed(ns, peer)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # the new record is stored; a peer mark must not lose the rest
                _log.warning("window.dispute_peer_failed", error=str(exc)[:200])
                continue
            if done:
                self._counts["contest_peers_marked"] += 1
                tap.event("write.integrate.peer_disputed", id=peer, new=new_id)

    async def _store_episode(
        self,
        ns: str,
        job: _Job,
        records: list[MemoryRecord],
        outcome: EpisodeOutcome,
        window_id: str,
        member_ids: list[str],
    ) -> None:
        assert outcome.episode is not None and self._deposit_episode is not None
        episode = outcome.episode
        text = f"{episode.title}: {episode.narrative}" if episode.title else episode.narrative
        parents = [records[n - 1].record_id for n in outcome.lines]
        try:
            stored = await self._deposit_episode(
                ns, text, parents, records[0].valid_from, window_id, require_live=member_ids
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._counts["episodes_deposit_errors"] += 1
            tap.event(
                "write.extract.rejected", reason="episode_deposit_error", error=type(exc).__name__
            )
            _log.warning("window.episode_deposit_failed", error=str(exc)[:200])
            return
        if stored is None:
            self._counts["episodes_skipped_parent_gone"] += 1
            tap.event("write.extract.rejected", reason="parent_gone", layer="episode")
            job.cancelled = True
            return
        self._counts["episodes_deposited"] += 1
        tap.event("write.extract.deposit", id=getattr(stored, "record_id", None), layer="episode")
