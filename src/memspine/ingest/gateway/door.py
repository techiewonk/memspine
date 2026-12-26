"""The door: accept, record, apply, and recover after a crash."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from memspine.config import constants
from memspine.exceptions import ConfigError, ConflictError
from memspine.ingest import intake_store as store
from memspine.ingest import write as ingest_write
from memspine.ingest.discovery import discover_committed_derivations
from memspine.ingest.gateway.applying import Applying
from memspine.ingest.gateway.helpers import (
    _digest,
    _is_memory_db,
    _policy_revision,
    _progress,
    _registry_digest,
    _required_layers,
    _scope_of,
    _turn_json,
    _write_args,
    capabilities_of,
)
from memspine.ingest.gateway.status import IntakeStatus
from memspine.ingest.gateway.types import _WRITE_RESULTS, GatewayResult
from memspine.ingest.intake import (
    IntakeBook,
    SourceState,
    ValidatedEnvelope,
    owner_scope,
    scope_key,
    validate_source,
)
from memspine.ingest.message_helpers import _turn_content
from memspine.ingest.message_schema import ValidatedMessageBatch
from memspine.memories.associative.entities import new_entity_id, subject_pin
from memspine.memories.associative.entity_index import capture_pin_witness
from memspine.observability import tap
from memspine.observability.logging import get_logger
from memspine.read.pipeline import scope_guard
from memspine.schemas.durable.ingestion import RequiredDerivation
from memspine.schemas.public import QuotaExceeded
from memspine.schemas.public.errors import QuotaExceededError
from memspine.schemas.public.receipt import CAPABILITIES, Readiness, Receipt
from memspine.schemas.steps.shared import AssetRef, Segment, SourceEnvelope
from memspine.services.storage.intake_port import IntakeLedger, intake_ledger_of
from memspine.store.entity_pin import PinPreconditionError, PinProjectionLag
from memspine.store.records import MemoryRecord, PiiTier, RecordStatus, SourceInfo, new_record_id
from memspine.store.scope import validate_namespace
from memspine.trust.visibility import visibility_tag
from memspine.workers.windows import WindowPipeline

_log = get_logger(__name__)


class IntakeGateway(Applying, IntakeStatus):
    """One per engine. ``fault`` (tests): called with a boundary name; raise to simulate a crash."""

    async def submit(
        self, env: SourceEnvelope, ns: str, adapter: str, args: dict[str, Any]
    ) -> GatewayResult:
        """Accept ``env`` and make its new segments records. ``adapter`` + ``args`` are what the apply
        needs besides the segments (persisted with the intent so a restart can finish it)."""
        eng = self.eng
        db = await self._ledger()
        self.last_new = set()
        validated = validate_source(env)
        venv = validated.envelope
        skey = scope_key(venv.scope)
        async with self._lock(skey):
            now = datetime.now(UTC)
            probe = IntakeBook()
            if venv.kind == "document":
                head = await store.load_overlay(db, skey, venv.source_id, [])
                prev = head.get_source(skey, venv.source_id)
                version = venv.version or ((prev.latest_version if prev else 0) + 1)
            else:
                version = 1
            wids = probe._ids(venv, skey, version)
            ov = await store.load_overlay(db, skey, venv.source_id, wids)
            known_intents = {
                lw.intent_id for w in wids if (lw := ov.get_write(skey, w)) is not None
            }
            before = ov.get_source(skey, venv.source_id)
            book = IntakeBook(ov, ephemeral=_is_memory_db(eng))
            self._boundary("pre_accept")
            out = book.accept_validated(validated, capabilities_of(eng), self.quota_check, now=now)
            if isinstance(out, QuotaExceeded):
                tap.event("write.intake.rejected", reason="quota", quota=out.quota)
                raise QuotaExceededError(out)
            if ov.change is None:  # replay or no-op: nothing new was decided
                await self._resume_many(known_intents | {out.receipt.intent_id})
                return await self._result(db, skey, out.receipt, replayed=True, noop=out.noop)
            change = ov.change
            payload = self._payload(validated, ns, adapter, args, out, before, wids, version)
            configured = capabilities_of(eng)
            manifest = RequiredDerivation(
                intent_id=change.receipt.intent_id,
                namespace=ns,
                scope=owner_scope(venv.scope),
                source_id=venv.source_id,
                source_version=change.version,
                source_write_ids=tuple(e.removeprefix("evt-") for e in change.receipt.event_ids),
                required_layers=_required_layers(eng, configured),  # type: ignore[arg-type]
                policy_revision=_policy_revision(eng),
                registry_digest=_registry_digest(),
                activated_at=now,
            )
            self._boundary("pre_commit")
            await store.commit(
                db,
                change,
                namespace=ns,
                apply_payload=json.dumps(payload, default=str),
                created_at=now.isoformat(),
                required_derivation=manifest,
            )
            tap.event(
                "write.intake.committed",
                intent_id=change.receipt.intent_id,
                fresh=len(payload["fresh"]),
                retried=len(change.receipt.retried),
                version=change.version,
            )
            self._boundary("post_commit")
            await self._resume_many(known_intents - {change.receipt.intent_id})
            receipt, landed = await self._finish(
                db, change.receipt.intent_id, payload, resume=False
            )
            self.last_new = set(landed.values())
            return await self._result(db, skey, receipt)

    def _payload(
        self,
        validated: ValidatedEnvelope,
        ns: str,
        adapter: str,
        args: dict[str, Any],
        out: Any,
        before: SourceState | None,
        wids: Sequence[str],
        version: int,
    ) -> dict[str, Any]:
        env = validated.envelope
        fresh_idx = [e.payload["seg_index"] for e in out.events if e.kind == "memory.write"]
        fresh_wid = {
            e.payload["seg_index"]: e.payload["write_id"]
            for e in out.events
            if e.kind == "memory.write"
        }
        order = [
            e[len("evt-") :] for e in out.receipt.event_ids
        ]  # LIB-30: event id = evt-<write id>
        retract_wids: list[str] = []
        if out.plan is not None and before is not None:
            gone = set(out.plan.retract_event_ids)
            retract_wids = [o.write_id for o in before.live if o.event_id in gone]
        body: dict[str, Any] = {
            "adapter": adapter,
            "namespace": ns,
            "skey": scope_key(env.scope),
            "source_id": env.source_id,
            "version": version,
            "order": order,
            "retract": retract_wids,
            "args": args,
            "fresh": [{"i": i, "wid": fresh_wid[i]} for i in fresh_idx],
        }
        if adapter == "messages":
            turns = args["turns"]
            for item in body["fresh"]:
                i = item["i"]
                turn = dict(turns[i])
                segment = env.segments[i]
                turn["role"] = segment.role
                turn["content"] = segment.content
                # The adapter already folded the caption into validated content.
                turn.pop("caption", None)
                turn["speaker"] = segment.speaker
                # ADR-090: ``timestamp`` is the resolved instant (None for civil source
                # text); ``created_at`` keeps the source spelling.
                turn["timestamp"] = segment.source_at
                item["turn"] = _turn_json(turn)
            body["args"] = {k: v for k, v in args.items() if k != "turns"}
            body["all_wids"] = {str(i): w for i, w in enumerate(wids)}
        elif adapter == "write":
            # The persisted args are the exact Engine.write call (JSON form); content is the
            # caller's text, not the envelope's normalised copy.
            for item in body["fresh"]:
                item["text"] = args["content"]
        else:
            for item in body["fresh"]:
                item["text"] = env.segments[item["i"]].content
            body["args"] = {k: v for k, v in args.items() if k != "chunks"}
        return body

    async def _resume_many(self, intent_ids: Sequence[str] | set[str]) -> None:
        db = await self._ledger()
        rows = await store.intents_by_id(db, intent_ids)
        for iid in sorted(rows, key=lambda i: (rows[i]["created_at"], i)):
            if rows[iid]["status"] == "accepted":
                await self._finish(db, iid, json.loads(rows[iid]["apply"]), resume=True)

    async def _finish(
        self, db: IntakeLedger, intent_id: str, payload: dict[str, Any], *, resume: bool
    ) -> tuple[Receipt, dict[str, str]]:
        skey = payload["skey"]
        try:
            landed = await self._apply(payload, resume=resume)
        except Exception as exc:
            from memspine.ingest.message_parent import ReplyParentUnavailable

            parent_unavailable = (
                isinstance(exc, ReplyParentUnavailable) and payload["adapter"] == "messages"
            )
            pin_unavailable = (
                isinstance(exc, PinPreconditionError) and payload["adapter"] == "write"
            )
            if not parent_unavailable and not pin_unavailable:
                raise
            # A previous apply attempt may have written a valid prefix before a
            # crash. Reconcile by immutable write IDs, then settle only this
            # permanently unavailable suffix; transient failures still replay.
            fresh_wids = [f["wid"] for f in payload["fresh"]]
            expected = (
                {f["wid"]: f["turn"]["_message_envelope"]["message_id"] for f in payload["fresh"]}
                if parent_unavailable
                else {f["wid"]: payload["args"]["record_id"] for f in payload["fresh"]}
            )
            namespace = payload["namespace"]
            accepted_pin = await self._landed_pin_outcome(payload) if pin_unavailable else None
            if accepted_pin is not None:
                return await self._finalize_pin(db, intent_id, payload, accepted_pin, resume=True)
            # Forget/quarantine take this same short namespace lock. Do not
            # reattach a prefix that became unavailable between the prefix
            # scan and the durable terminal transition.
            async with self.eng._write_locks.setdefault(namespace, asyncio.Lock()):
                known = await store.record_ids(db, skey, fresh_wids)
                scanned = await self._scan_landed(namespace, "episodic", fresh_wids)
                candidates = {**known, **scanned}
                storage = self.eng._require_started()
                real: dict[str, str] = {}
                for wid, rid in candidates.items():
                    record = await storage.get_record(rid)
                    source = record.source.message if record is not None else None
                    if (
                        record is not None
                        and record.namespace == namespace
                        and record.status is RecordStatus.ACTIVATED
                        and not record.quarantined
                        and (
                            (source is not None and source.get("message_id") == expected[wid])
                            if parent_unavailable
                            else record.record_id == expected[wid]
                        )
                    ):
                        real[wid] = rid
                row = (await store.intents_by_id(db, [intent_id]))[intent_id]
                receipt = Receipt.model_validate_json(row["receipt"])
                readiness = Readiness.model_validate_json(row["readiness"])
                readiness = readiness.model_copy(
                    update={
                        name: "failed" if readiness.get(name) != "unavailable" else "unavailable"
                        for name in CAPABILITIES
                    }
                )
                receipt = receipt.model_copy(
                    update={
                        "record_ids": [real[w] for w in payload["order"] if w in real],
                        "readiness": readiness,
                    }
                )
                manifest = RequiredDerivation.model_validate_json(row["required_derivation"])
                await store.failed_intent(
                    db,
                    intent_id=intent_id,
                    skey=skey,
                    source_id=payload["source_id"],
                    real_ids=real,
                    receipt=receipt,
                    readiness=readiness,
                    required_derivation=manifest.model_copy(
                        update={
                            "source_record_ids": tuple(
                                real[w] for w in manifest.source_write_ids if w in real
                            )
                        }
                    ),
                )
            self.last_receipt = receipt
            # The valid landed prefix remains derivation-eligible. The ledger
            # discovers only its retained source_record_ids; a failed intent
            # with no landed records queues nothing. Restart reconciliation
            # repeats this idempotently if discovery is interrupted here.
            pipeline = getattr(self.eng, "_windows", None)
            if pipeline is not None and getattr(pipeline, "_outbox", None) is not None:
                try:
                    await discover_committed_derivations(
                        db,
                        scope_key=skey,
                        stage="window.discovery",
                        discovered_at=datetime.now(UTC),
                        intent_ids=(intent_id,),
                    )
                except Exception as discovery_exc:
                    _log.warning(
                        "memory.write",
                        step="intake.discovery_deferred",
                        intent_id=intent_id,
                        error=type(discovery_exc).__name__,
                    )
            raise
        if payload["adapter"] == "write" and (
            payload["args"].get("_pin_witness") is not None
            or payload["args"].get("_pin_new_id") is not None
        ):
            outcome = await self._landed_pin_outcome(payload)
            if (
                outcome is None
                or landed.get(payload["fresh"][0]["wid"]) != outcome.record.record_id
            ):
                raise PinProjectionLag("resumed entity pin has no verified outcome")
            return await self._finalize_pin(db, intent_id, payload, outcome, resume=resume)
        settled = await self._mark_applied(db, intent_id, payload, landed, resume=resume)
        return settled

    async def _mark_applied(
        self,
        db: IntakeLedger,
        intent_id: str,
        payload: dict[str, Any],
        landed: dict[str, str],
        *,
        resume: bool,
    ) -> tuple[Receipt, dict[str, str]]:
        skey = payload["skey"]
        self._boundary("pre_mark")
        rows = await store.intents_by_id(db, [intent_id])
        row = rows[intent_id]
        known = await store.record_ids(db, skey, [w for w in payload["order"] if w not in landed])
        real = {**known, **landed}
        receipt = Receipt.model_validate_json(row["receipt"])
        readiness = Readiness.model_validate_json(row["readiness"])
        manifest = RequiredDerivation.model_validate_json(row["required_derivation"])
        readiness = _progress(intent_id, readiness, {"raw_search": "ready"})
        receipt = receipt.model_copy(
            update={
                "record_ids": [real[w] for w in payload["order"] if w in real],
                "readiness": readiness,
            }
        )
        pipeline = getattr(self.eng, "_windows", None)
        if (
            landed
            and payload["adapter"] in ("messages", "write")
            and pipeline is not None
            and getattr(pipeline, "_outbox", None) is not None
            and readiness.pending(["facts", "graph", "summaries"])
        ):
            await self._mark_receipt_exclusions(pipeline, manifest, landed)
        await store.applied_intent(
            db,
            intent_id=intent_id,
            skey=skey,
            source_id=payload["source_id"],
            real_ids=landed,
            receipt=receipt,
            readiness=readiness,
            required_derivation=manifest.model_copy(
                update={
                    "source_record_ids": tuple(
                        real[w] for w in manifest.source_write_ids if w in real
                    )
                }
            ),
        )
        # BI-03: reconcile the committed manifest into the existing durable
        # outbox.  The derivation handler feeds only missing sources through
        # WindowPipeline.observe, so its persisted segmentation remains the
        # single window authority.
        #
        # RM-137: only the intent just applied is scanned here (the full anti-join is
        # recover()'s). The records are durable and the intent is applied, so a discovery
        # failure must not fail the write (a caller retry would duplicate it): it is logged
        # and left to reconciliation, which finds the undiscovered intent at the next start.
        if pipeline is not None and getattr(pipeline, "_outbox", None) is not None:
            try:
                await discover_committed_derivations(
                    db,
                    scope_key=skey,
                    stage="window.discovery",
                    discovered_at=datetime.now(UTC),
                    intent_ids=(intent_id,),
                )
            except Exception as exc:
                _log.warning(
                    "memory.write",
                    step="intake.discovery_deferred",
                    intent_id=intent_id,
                    error=type(exc).__name__,
                )
                tap.event(
                    "write.intake.discovery_deferred",
                    intent_id=intent_id,
                    error=type(exc).__name__,
                )
        tap.event(
            "write.intake.applied",
            intent_id=intent_id,
            records=len(landed),
            resumed=resume,
            raw_search=readiness.raw_search,
        )
        self._boundary("post_mark")
        self.last_receipt = receipt
        return receipt, landed

    async def _mark_receipt_exclusions(
        self, pipeline: WindowPipeline, manifest: RequiredDerivation, landed: Mapping[str, str]
    ) -> None:
        """Bind a policy exclusion to records landed by this raw acceptance."""
        ns = manifest.namespace
        try:
            storage = self.eng._require_started()
            async with self.eng._write_locks.setdefault(ns, asyncio.Lock()):
                records = await storage.get_records(list(landed.values()))
                excluded = [
                    record
                    for wid, rid in landed.items()
                    if (record := records.get(rid)) is not None
                    and record.namespace == ns
                    and (record.instruction_flag or record.quarantined)
                    and f"{constants.IDEM_TAG_PREFIX}{wid}" in record.tags
                ]
                if excluded and _policy_revision(self.eng) == manifest.policy_revision:
                    hidden = await storage.hidden_or_erased_record_ids(
                        ns, [record.record_id for record in excluded]
                    )
                    await pipeline.mark_receipt_exclusions(
                        ns,
                        [record for record in excluded if record.record_id not in hidden],
                        manifest.policy_revision,
                    )
        except Exception as exc:
            # Raw acceptance survives a failed derivation handoff. Coverage requires the seal.
            _log.warning(
                "window.exclusion_seal_failed",
                intent_id=manifest.intent_id,
                error=type(exc).__name__,
            )


def gateway_of(eng: Any) -> IntakeGateway:
    gw = getattr(eng, "_intake_gateway", None)
    if gw is None:
        gw = IntakeGateway(eng)
        eng._intake_gateway = gw
    return gw


async def recover(eng: Any) -> int:
    """Finish every accepted-but-unapplied intent (called from ``start()``). Returns how many."""
    gw = gateway_of(eng)
    db = await gw._ledger()
    done = 0
    for row in await store.pending_intents(db):
        async with gw._lock(row["scope_key"]):
            now = await store.intents_by_id(db, [row["intent_id"]])
            if now[row["intent_id"]]["status"] != "accepted":
                continue
            try:
                await gw._finish(db, row["intent_id"], json.loads(row["apply"]), resume=True)
            except Exception as exc:
                from memspine.ingest.message_parent import ReplyParentUnavailable

                settled = (await store.intents_by_id(db, [row["intent_id"]]))[row["intent_id"]]
                if (
                    not isinstance(exc, (ReplyParentUnavailable, PinPreconditionError))
                    or settled["status"] != "failed"
                ):
                    raise
            done += 1
    # A crash after settling an applied intent or a failed intent with a landed
    # prefix, but before discovery, leaves no pending intent to resume. Scan
    # their scopes on every start; the durable cursor makes this idempotent.
    pipeline = getattr(eng, "_windows", None)
    if pipeline is not None and getattr(pipeline, "_outbox", None) is not None:
        for skey in await store.applied_scope_keys(db):
            await discover_committed_derivations(
                db,
                scope_key=skey,
                stage="window.discovery",
                discovered_at=datetime.now(UTC),
            )
    if done:
        tap.event("write.intake.recovered", intents=done)
    return done


def accepts_writes(eng: Any) -> bool:
    """Whether direct writes can go through the intake ledger (a records store that offers
    the ``intake_ledger`` capability)."""
    return intake_ledger_of(eng._require_started()) is not None


async def submit_write(eng: Any, kwargs: Mapping[str, Any]) -> MemoryRecord:
    """ADR-090 (DS-05): a direct episodic ``Engine.write`` through the same atomic raw intent +
    required-derivation manifest + outbox discovery path as ``ingest_messages``.

    The intent (with the exact call) commits before the record is written, so a crash between
    the two is finished by :func:`recover` at start; once applied, the manifest is discovered
    into the window outbox, so a failed ``window.observe`` is replayed instead of lost."""
    ns = validate_namespace(kwargs["namespace"])
    # The record id is fixed before the intent commits, so a resume can tell a landed write.
    args = _write_args({**kwargs, "namespace": ns, "record_id": new_record_id()})
    source = kwargs.get("source")
    raw_tags = list(kwargs.get("tags") or ())
    if kwargs.get("visibility") is not None:
        raw_tags.append(visibility_tag(kwargs["visibility"]))
    if kwargs.get("extraction_hint"):
        raw_tags.append(constants.EXTRACTION_HINT_PREFIX + str(kwargs["extraction_hint"]).strip())
    tags = ingest_write._caller_tags(raw_tags, ns)
    if any(tag == "entity_ref" or tag.startswith("entity_ref:") for tag in tags):
        prepared = MemoryRecord(
            record_id=args["record_id"],
            namespace=ns,
            memory_type="episodic",
            content=kwargs["content"],
            source=source or SourceInfo(role=kwargs.get("actor", "user")),
            pii_tier=kwargs.get("pii_tier", PiiTier.NONE),
            entity=kwargs.get("entity"),
            attribute=kwargs.get("attribute"),
            tags=tags,
        )
        prepared = await ingest_write._prescreen_subject_pin(eng, prepared)
        await ingest_write._preflight_subject_pin(eng, eng._require_started(), prepared, "write")
        if subject_pin(prepared, eng._entity_policy) is None:
            raise ConflictError("entity_ref was removed by write screening")
        witness = await capture_pin_witness(
            eng._require_started(),
            prepared,
            eng._entity_policy,
            viewer_required=scope_guard.viewer_required(eng),
        )
        if witness is not None:
            args["_pin_witness"] = witness.to_payload()
        elif subject_pin(prepared, eng._entity_policy) == "new":
            args["_pin_new_id"] = new_entity_id(ns)
    role = source.role if source is not None else kwargs.get("actor", "user")
    session = kwargs.get("ledger_id") or kwargs.get("session_id")
    env = SourceEnvelope(
        # Every direct write is its own source: identical text written twice is two writes,
        # as it always was; the write door's own ladder still decides merges.
        source_id=f"write:{uuid4().hex}",
        kind="conversation",
        scope=_scope_of(ns, session, kwargs.get("actor")),
        segments=[
            Segment(
                seg_index=0,
                role=role if role in _SEGMENT_ROLES else "user",
                source_at=kwargs.get("valid_from"),
                content=kwargs["content"],
            )
        ],
    )
    results: dict[str, tuple[MemoryRecord, str]] = {}
    token = _WRITE_RESULTS.set(results)
    try:
        res = await gateway_of(eng).submit(env, ns, "write", args)
    finally:
        _WRITE_RESULTS.reset(token)
    wid = res.receipt.event_ids[0].removeprefix("evt-")
    record, action = results[wid]
    eng._last_write_action = action  # G8: no await between this and the caller's read
    return record


_SEGMENT_ROLES = frozenset({"user", "assistant", "tool", "system", "operator"})


def _turn_text(turn: Mapping[str, Any]) -> str:
    return _turn_content(turn)


async def ingest_resolved_messages(
    eng: Any,
    batch: ValidatedMessageBatch,
    namespace: str,
    actor: str,
    session_id: str | None,
    channel: str,
    group_id: str | None,
    tags: list[str] | None,
    valid_from: datetime | None,
) -> list[MemoryRecord]:
    """Submit normalized messages only; the batch owns resolved message fields and content."""
    if not isinstance(batch, ValidatedMessageBatch):
        raise TypeError("ingest_resolved_messages requires a ValidatedMessageBatch")
    ns = validate_namespace(namespace)
    turns = batch.to_messages()
    segments: list[Segment] = []
    for i, turn in enumerate(turns):
        # ADR-090: only a resolved instant; civil source text never borrows a batch time.
        stamp = eng._event_time(turn.get("timestamp"))
        who = turn.get("speaker") or turn.get("name")
        segments.append(
            Segment(
                seg_index=i,
                role=turn["role"],
                speaker=who if isinstance(who, str) else None,
                source_at=stamp,
                content=_turn_text(turn),
            )
        )
    if not segments:
        return []
    source_digest = _digest([_turn_json(t) for t in turns])
    env = SourceEnvelope(
        source_id=f"{session_id or 'nosession'}#{source_digest}",
        kind="conversation",
        scope=_scope_of(ns, session_id, actor),
        segments=segments,
    )
    args = {
        "turns": turns,
        "actor": actor,
        "session_id": session_id,
        "channel": channel,
        "group_id": group_id,
        "tags": list(tags) if tags else None,
        "valid_from": valid_from.isoformat() if valid_from is not None else None,
    }
    gw = gateway_of(eng)
    res = await gw.submit(env, ns, "messages", args)
    storage = eng._require_started()
    out: list[MemoryRecord] = []
    for rid in res.record_ids:
        rec = await storage.get_record(rid)
        if rec is not None:
            out.append(rec)
    return out


async def ingest_data(
    eng: Any, path: str | Path, namespace: str = "default", pii_tier: PiiTier = PiiTier.NONE
) -> list[MemoryRecord]:
    """``ingest`` as an intake adapter: a document is a versioned source; chunks are segments.
    Returns the NEW records (an unchanged document or a retry returns none)."""
    from memspine.memories.resource.extraction import chunk_text, extract_text

    ns = validate_namespace(namespace)
    source = Path(path)
    text = await asyncio.to_thread(extract_text, source)
    text = ingest_write._screen_text(text, eng._config().firewall)[0]  # before the intake log
    chunks = await asyncio.to_thread(chunk_text, text)
    if not chunks:
        return []
    env = SourceEnvelope(
        source_id=str(await asyncio.to_thread(source.resolve)),
        kind="document",
        scope=_scope_of(ns, None, "user"),
        segments=[Segment(seg_index=i, role="document", content=c) for i, c in enumerate(chunks)],
    )
    gw = gateway_of(eng)
    res = await gw.submit(
        env,
        ns,
        "document",
        {
            "chunks": list(chunks),
            "path": str(source),
            "pii_tier": PiiTier(pii_tier).value,
            "actor": "user",
        },
    )
    storage = eng._require_started()
    out: list[MemoryRecord] = []
    for rid in res.record_ids:
        if rid in gw.last_new:
            rec = await storage.get_record(rid)
            if rec is not None:
                out.append(rec)
    return out


async def ingest_asset(
    eng: Any,
    path_or_uri: str | Path,
    namespace: str = "default",
    *,
    mime: str | None = None,
    size: int | None = None,
    content_hash: str | None = None,
    alt_text: str | None = None,
    pii_tier: PiiTier = PiiTier.NONE,
) -> MemoryRecord | None:
    """W2-11: store an asset reference (``asset`` envelope; ``write.asset_describer`` must not be
    ``off``). The same asset (content hash) in a namespace is stored
    once. Returns the asset record, or None when it was already stored."""
    from memspine.ingest import asset_describer as ad

    cfg = eng._config().write
    if cfg.asset_describer == "off":
        raise ConfigError("ingest_asset needs write.asset_describer: ingest | on_read")
    ns = validate_namespace(namespace)
    info = await asyncio.to_thread(
        ad.asset_info_from_file,
        path_or_uri,
        mime=mime,
        size=size,
        content_hash=content_hash,
        alt_text=alt_text,
    )
    env = SourceEnvelope(
        source_id=f"asset:{info.hash}",
        kind="asset",
        scope=_scope_of(ns, None, "user"),
        segments=[
            Segment(
                seg_index=0,
                role="document",
                content=ad.reference_text(info),
                assets=[
                    AssetRef(
                        asset_id=info.hash[:16],
                        hash=info.hash,
                        mime=info.mime,
                        url_or_path=info.uri,
                    )
                ],
            )
        ],
    )
    gw = gateway_of(eng)
    res = await gw.submit(
        env,
        ns,
        "asset",
        {
            "chunks": [ad.reference_text(info)],
            "path": info.uri,
            "pii_tier": PiiTier(pii_tier).value,
            "actor": "user",
            "asset": {
                "hash": info.hash,
                "uri": info.uri,
                "mime": info.mime,
                "size": info.size,
                "alt_text": info.alt_text,
                "meta": dict(info.meta),
            },
        },
    )
    storage = eng._require_started()
    for rid in res.record_ids:
        if rid in gw.last_new:
            return await storage.get_record(rid)  # type: ignore[no-any-return]  # CI-GREEN: pre-existing typing debt
    return None
