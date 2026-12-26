"""Turning an accepted intent into records."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from memspine.config import constants
from memspine.derive.information.check import role_filter
from memspine.ingest import intake_store as store
from memspine.ingest import role_wiring
from memspine.ingest import write as ingest_write
from memspine.ingest.gateway.helpers import (
    _name_of,
    _observe_document_chunks,
    _with_wid,
    _write_kwargs,
)
from memspine.ingest.gateway.pins import PinSettlement
from memspine.ingest.gateway.types import _WRITE_RESULTS
from memspine.ingest.message_helpers import INTAKE_LANDED, deterministic_skip_reason
from memspine.memories.procedural.skills import make_skill_record
from memspine.observability import tap
from memspine.services.storage.entity_index_tables import entity_index_store_of
from memspine.store.entity_pin import (
    PIN_INTENT_NEW_ID,
    PIN_INTENT_WITNESS,
    PinProjectionLag,
    PinWitness,
)
from memspine.store.records import PiiTier, SourceInfo


class Applying(PinSettlement):
    """Turns an accepted intent into records, by kind of input."""

    async def _apply(self, payload: dict[str, Any], *, resume: bool) -> dict[str, str]:
        if payload["adapter"] == "messages":
            return await self._apply_messages(payload, resume)
        if payload["adapter"] == "asset":
            return await self._apply_asset(payload, resume)
        if payload["adapter"] == "write":
            return await self._apply_write(payload, resume)
        return await self._apply_document(payload, resume)

    async def _apply_messages(self, p: dict[str, Any], resume: bool) -> dict[str, str]:
        eng = self.eng
        ns = p["namespace"]
        a = p["args"]
        fresh = p["fresh"]
        landed: dict[str, str] = {}
        if resume:
            landed = await self._scan_landed(ns, "episodic", [f["wid"] for f in fresh])
            tap.event(
                "write.intake.resume", intent=p["source_id"], landed=len(landed), fresh=len(fresh)
            )
        fw = eng._config().firewall
        todo = []
        for f in fresh:
            if f["wid"] in landed:
                continue
            turn = f["turn"]
            if (
                resume
                and deterministic_skip_reason(
                    turn,
                    skip_roles=fw.skip_message_roles,
                    skip_injected_recall=fw.skip_injected_recall,
                    role_policy=bool(eng._config().write.role_policy),
                )
                is not None
            ):
                continue  # the first apply wrote no record for these; do not replay their audit marker
            todo.append(f)
        sink: dict[str, str] = {}
        if todo:
            from memspine.ingest.message_parent import (
                ReplyParentUnavailable,
                require_stored_parent,
            )

            position = {f["i"]: n for n, f in enumerate(todo)}
            by_index = {int(i): w for i, w in p["all_wids"].items()}
            message_ids = {f["i"]: f["turn"]["_message_envelope"]["message_id"] for f in fresh}
            turns: list[dict[str, Any]] = []
            for f in todo:
                turn = _with_wid(f["turn"], f["wid"])
                ref = turn.get("reply_to")
                if isinstance(ref, int) and not isinstance(ref, bool):
                    if ref in position:
                        turn["reply_to"] = position[ref]
                    else:
                        rid = landed.get(by_index.get(ref, ""))
                        if rid is None:
                            rid = (
                                await store.record_ids(
                                    await self._ledger(), p["skey"], [by_index.get(ref, "")]
                                )
                            ).get(by_index.get(ref, ""))
                        if rid is not None:
                            turn["reply_to"] = rid
                        else:
                            raise ReplyParentUnavailable("reply parent is unavailable")
                        await require_stored_parent(
                            eng._require_started(), ns, message_ids[ref], rid, a["actor"]
                        )
                elif isinstance(ref, str):
                    source_id = turn.get("_message_envelope", {}).get("reply_to")
                    if not isinstance(source_id, str):
                        raise ReplyParentUnavailable("reply parent is unavailable")
                    await require_stored_parent(
                        eng._require_started(), ns, source_id, ref, a["actor"]
                    )
                turns.append(turn)
            token = INTAKE_LANDED.set(sink)
            try:
                await ingest_write.apply_messages(
                    eng,
                    turns,
                    ns,
                    a["actor"],
                    a["session_id"],
                    a["channel"],
                    a["group_id"],
                    a["tags"],
                    datetime.fromisoformat(a["valid_from"]) if a["valid_from"] else None,
                )
            finally:
                INTAKE_LANDED.reset(token)
        if eng._config().write.role_policy:  # W2-03: keyed turns also get a typed record
            await self._route_typed(p, fresh, {**landed, **sink})
        return {**landed, **sink}

    async def _apply_write(self, p: dict[str, Any], resume: bool) -> dict[str, str]:
        """ADR-090 (DS-05): a direct episodic ``Engine.write``, applied through the one write
        door under the record id fixed in its intent. A resume finds a landed record by that id
        (the caller's tags stay exactly as given)."""
        eng = self.eng
        landed: dict[str, str] = {}
        results = _WRITE_RESULTS.get()
        storage = eng._require_started()
        pinned = (
            p["args"].get("_pin_witness") is not None or p["args"].get("_pin_new_id") is not None
        )
        for f in p["fresh"]:
            kwargs = _write_kwargs(p["args"])
            if resume and pinned:
                outcome = await self._landed_pin_outcome(p)
                if outcome is not None:
                    landed[f["wid"]] = outcome.record.record_id
                    continue
                if await storage.get_record(
                    kwargs["record_id"]
                ) is not None or await entity_index_store_of(storage).select(
                    p["namespace"], "link", key=kwargs["record_id"]
                ):
                    raise PinProjectionLag("resumed entity pin has an unverified current source")
            if resume and not pinned and await storage.get_record(kwargs["record_id"]) is not None:
                landed[f["wid"]] = kwargs["record_id"]
                continue
            token = INTAKE_LANDED.set({})
            witness_raw = p["args"].get("_pin_witness")
            witness_token = PIN_INTENT_WITNESS.set(
                PinWitness.from_payload(witness_raw) if witness_raw is not None else None
            )
            new_id_token = PIN_INTENT_NEW_ID.set(p["args"].get("_pin_new_id"))
            try:
                record = await ingest_write.write(eng, **kwargs)
            finally:
                PIN_INTENT_NEW_ID.reset(new_id_token)
                PIN_INTENT_WITNESS.reset(witness_token)
                INTAKE_LANDED.reset(token)
            if results is not None and not pinned:
                results[f["wid"]] = (record, eng._last_write_action)
            landed[f["wid"]] = record.record_id
        return landed

    async def _route_typed(
        self, p: dict[str, Any], fresh: list[dict[str, Any]], raw_ids: dict[str, str]
    ) -> None:
        """W-09: a keyed entity/attribute turn, a skill or a plan is also written as a typed record whose
        parent is its raw turn (``derived_from``). Unkeyed turns stay raw. Best effort: the raw write is
        durable, so a typed failure is counted and tapped, never raised. Idempotent on resume: the typed
        record carries the turn's write id, and one that already landed is not written twice."""
        eng = self.eng
        ns = p["namespace"]
        a = p["args"]
        router = role_wiring.TypeRouter()
        routed = [(f, router.route(f["turn"])) for f in fresh]
        keyed = [(f, r) for f, r in routed if r.typed]
        tap.event(
            "write.route.decision",
            turns=len(routed),
            keyed=len(keyed),
            unkeyed=len(routed) - len(keyed),
        )
        metrics = role_wiring.metrics_of(eng)
        metrics["route.unkeyed"] += len(routed) - len(keyed)
        if not keyed:
            return
        storage = eng._require_started()
        done: dict[str, str] = {}
        for kind in {r.typed for _, r in keyed if r.typed}:
            done.update(await self._scan_landed(ns, kind, [f["wid"] for f, _ in keyed]))
        for f, r in keyed:
            assert r.typed is not None
            wid = f["wid"]
            if wid in done:
                continue
            raw_id = raw_ids.get(wid)
            raw = await storage.get_record(raw_id) if raw_id else None
            if raw is None or raw.quarantined or role_filter.block_reason(raw.tags) is not None:
                metrics["route.skipped"] += 1
                tap.event("write.route.skipped", reason="raw_unusable", type=r.typed, wid=wid)
                continue
            try:
                tags = [f"{constants.IDEM_TAG_PREFIX}{wid}", constants.ROUTED_TAG]
                if r.typed in ("skill", "plan"):  # procedural: kind rides as the attribute
                    name = _name_of(f["turn"], r.text or raw.content)
                    rec = make_skill_record(
                        ns,
                        name,
                        r.text or raw.content,
                        kind=r.typed,  # type: ignore[arg-type]
                        source=SourceInfo(
                            role=raw.source.role,
                            channel=a["channel"],
                            message_id=a["session_id"],
                            parents=[raw.record_id],
                        ),
                    )
                    rec = rec.model_copy(update={"tags": tags})
                    typed = await eng._write_procedural(rec, a["actor"])
                else:
                    typed = await eng.write(
                        r.text or raw.content,
                        namespace=ns,
                        memory_type=r.typed,
                        source=SourceInfo(
                            role=raw.source.role, channel=a["channel"], message_id=a["session_id"]
                        ),
                        actor=a["actor"],
                        entity=r.entity,
                        attribute=r.attribute,
                        group_id=a["group_id"],
                        tags=tags,
                        derived_from=[raw.record_id],
                        valid_from=raw.valid_from,
                    )
            except Exception as exc:  # the raw turn is already durable
                metrics["route.failed"] += 1
                tap.event("write.route.failed", type=r.typed, wid=wid, error=type(exc).__name__)
                continue
            metrics[f"route.{r.typed}"] += 1
            tap.event(
                "write.route.typed",
                type=r.typed,
                reason=r.reason,
                id=typed.record_id,
                parent=raw.record_id,
            )

    async def _apply_document(self, p: dict[str, Any], resume: bool) -> dict[str, str]:
        eng = self.eng
        ns = p["namespace"]
        a = p["args"]
        fresh = p["fresh"]
        landed: dict[str, str] = {}
        if resume:
            landed = await self._scan_landed(ns, "resource", [f["wid"] for f in fresh])
            tap.event(
                "write.intake.resume", intent=p["source_id"], landed=len(landed), fresh=len(fresh)
            )
        todo = [(f["i"], f["wid"], f["text"]) for f in fresh if f["wid"] not in landed]
        if todo:
            async with eng._write_locks.setdefault(ns, asyncio.Lock()):
                recs = await eng._resource.ingest_chunks(
                    ns,
                    a["path"],
                    todo,
                    version=p["version"],
                    pii_tier=PiiTier(a["pii_tier"]),
                    actor=a["actor"],
                )
            landed.update({w: r.record_id for w, r in recs.items()})
            await _observe_document_chunks(eng, list(recs.values()))
        if p["retract"]:
            db = await self._ledger()
            gone = await store.record_ids(db, p["skey"], p["retract"])
            self._boundary("pre_retire")
            await self.versioner.retire(
                ns,
                [gone[w] for w in p["retract"] if w in gone],
                [landed[f["wid"]] for f in fresh if f["wid"] in landed],
                version=p["version"],
            )
        return landed

    async def _apply_asset(self, p: dict[str, Any], resume: bool) -> dict[str, str]:
        """W2-11: an ``asset`` envelope. The record is the REFERENCE (hash, URI, mime, size; never
        the bytes). Under ``write.asset_describer: ingest`` the description follows as a derived record."""
        from memspine.ingest import asset_describer as ad

        eng = self.eng
        ns = p["namespace"]
        a = p["args"]
        fresh = p["fresh"]
        landed: dict[str, str] = {}
        if resume:
            landed = await self._scan_landed(ns, "resource", [f["wid"] for f in fresh])
        todo = [(f["i"], f["wid"], f["text"]) for f in fresh if f["wid"] not in landed]
        info = ad.AssetInfo(**a["asset"])
        if todo:
            async with eng._write_locks.setdefault(ns, asyncio.Lock()):
                recs = await eng._resource.ingest_chunks(
                    ns,
                    info.uri,
                    todo,
                    version=p["version"],
                    pii_tier=PiiTier(a["pii_tier"]),
                    actor=a["actor"],
                    extra_tags=ad.asset_tags(info),
                )
            landed.update({w: r.record_id for w, r in recs.items()})
            tap.event("write.asset.stored", assets=len(recs), hash=info.hash, mime=info.mime)
        if eng._config().write.asset_describer == "ingest":
            storage = eng._require_started()
            for rid in landed.values():
                rec = await storage.get_record(rid)
                if rec is None:
                    continue
                try:
                    await ad.describe_and_deposit(eng, ns, rec, trigger="ingest")
                except Exception as exc:
                    tap.event("write.asset.failed", asset=rid, error=type(exc).__name__)
        return landed
