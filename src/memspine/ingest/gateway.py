"""Intake gateway (W2-01; W-01, W-02, W-03, W-24): the one door in front of the old write doors.

``ingest_messages``, ``write_episode`` and ``ingest`` become adapters (canonical intake): each call
is turned into a :class:`~memspine.schemas.steps.shared.SourceEnvelope`, run through the pure
``IntakeBook`` (LIB-30: validation, S3-3 write ids, idempotent retry, document version diff,
receipt), and the segments that are new go through the old write path unchanged.

Commit order (every arrow is a crash boundary, tested):

    validate -> [pre_commit] -> ledger commit (one SQL transaction) -> [post_commit] ->
    apply (old door, one record per segment, tagged ``idem:<write id>``) -> [pre_mark] ->
    ledger mark applied (real record ids, readiness, apply payload dropped) -> [post_mark]

* Before the ledger commit nothing is stored, so a retry writes everything.
* After it the apply payload is durable: ``start()`` calls :func:`recover`, which finds the records
  that already landed by their ``idem:`` tag and writes only the rest. A retry of the same call
  before a restart finishes the pending apply in-line, then returns the original receipt.
* After the mark a retry is a pure replay: the original receipt, no new record.

Receipt readiness is honest: ``raw_search`` becomes ``ready`` only once the records exist. ``facts``,
``graph`` and ``summaries`` are ``pending`` when their configured window pipeline has derivation to
prove. They become ``ready`` when the outbox barrier covers the completed effects for eligible turns
and discovery has settled any sources with a durable policy exclusion. Without the outbox they
stay ``pending``. ``profile`` is ``unavailable``: no per-write step produces it.

Names from the plan: ``IdempotencyKey`` and ``SourceVersioner`` are defined here;
``DerivationIntent`` is ``memspine.derive.run.intent``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from memspine.config import constants
from memspine.derive.information.check import role_filter
from memspine.derive.run.intent import DerivationIntent
from memspine.exceptions import ConfigError, ConflictError
from memspine.ingest import intake_store as store
from memspine.ingest import role_wiring
from memspine.ingest import write as ingest_write
from memspine.ingest.discovery import discover_committed_derivations
from memspine.ingest.intake import (
    IntakeBook,
    IntakeCost,
    SourceState,
    ValidatedEnvelope,
    owner_scope,
    scope_key,
    validate_source,
    write_id,
)
from memspine.ingest.message_helpers import (
    INTAKE_LANDED,
    _turn_content,
    deterministic_skip_reason,
)
from memspine.ingest.message_schema import ValidatedMessageBatch
from memspine.memories.associative.entities import new_entity_id, subject_pin
from memspine.memories.associative.entity_index import capture_pin_witness
from memspine.memories.procedural.skills import make_skill_record
from memspine.observability import tap
from memspine.observability.logging import get_logger
from memspine.read.pipeline import scope_guard
from memspine.schemas.durable.ingestion import RequiredDerivation
from memspine.schemas.public import QuotaExceeded, WaitResult
from memspine.schemas.public.errors import QuotaExceededError
from memspine.schemas.public.receipt import CAPABILITIES, Readiness, Receipt
from memspine.schemas.steps.shared import AssetRef, Scope, Segment, SourceEnvelope
from memspine.services.storage.entity_index_tables import EntityIndexRow, entity_index_store_of
from memspine.services.storage.intake_port import (
    INTAKE_LEDGER_CAPABILITY,
    IntakeLedger,
    PinnedIntakeApplied,
    intake_ledger_of,
)
from memspine.services.storage.records_port import RecordsStore
from memspine.store.entity_pin import (
    PIN_INTENT_NEW_ID,
    PIN_INTENT_WITNESS,
    PinPreconditionError,
    PinProjectionLag,
    PinProof,
    PinWitness,
    canonical_entity,
    entity_source_eligible,
    multi_party_record,
    name_fingerprint,
    parse_entity_node,
    record_digest,
    subject_type,
)
from memspine.store.events import EventKind, EventLogMode
from memspine.store.pin_intake import PinnedSourceLink, PinnedSourcePrecondition
from memspine.store.records import (
    MemoryRecord,
    PiiTier,
    RecordStatus,
    SourceInfo,
    new_record_id,
)
from memspine.store.replay import catch_up
from memspine.store.scope import validate_namespace
from memspine.trust.visibility import visibility_tag, visible_to
from memspine.workers.windows import DISCOVERY_STAGE, WindowPipeline

__all__ = [
    "GatewayResult",
    "IdempotencyKey",
    "IntakeGateway",
    "SimulatedCrash",
    "SourceVersioner",
    "capabilities_of",
    "gateway_of",
    "ingest_data",
    "ingest_resolved_messages",
    "recover",
    "submit_write",
]

_log = get_logger(__name__)

#: ADR-090 (DS-05): the record (and ladder action) each ``write`` adapter apply produced, by
#: write id, for the ``Engine.write`` call waiting on it in this task.
_WRITE_RESULTS: ContextVar[dict[str, tuple[MemoryRecord, str]] | None] = ContextVar(
    "memspine_write_results", default=None
)


@dataclass(frozen=True)
class _LandedPinOutcome:
    record: MemoryRecord
    action: str = "added"
    subject_link: EntityIndexRow | None = None
    entity_revision: tuple[int, int] | None = None
    write_event_id: str | None = None
    accepted_seq: int | None = None
    accepted_proof: PinProof | None = None
    viewer: str | None = None


class SimulatedCrash(BaseException):
    """Raised by a test's ``IntakeGateway.fault`` hook at a named boundary."""


# --------------------------------------------------------------------------------------------- names
@dataclass(frozen=True)
class IdempotencyKey:
    """The identity of one segment write (W-03, S3-3).

    ``value`` is ``hash(owner scope, source id, version, position, content)``; position is the source
    time when the segment has one, else its index. The caller's own id (``caller_id``) is kept as a
    hint and never decides identity (S3-3: a client key must not let one caller's retry collide with
    another's write). The same words in a later source are a new write.
    """

    value: str
    caller_id: str | None = None

    @classmethod
    def of(
        cls, scope: Scope, source_id: str, version: int, seg: Segment, occurrence: int = 0
    ) -> IdempotencyKey:
        return cls(write_id(scope_key(scope), source_id, version, seg, occurrence), seg.caller_id)


@dataclass(frozen=True)
class SourceVersioner:
    """Chunk diff plus version events (W-24): a changed source re-points or retires its derived items.

    The diff itself is ``IntakeBook``'s (``VersionPlan``): unchanged chunks keep their record, changed
    ones are new records, vanished ones are retracted. :meth:`retire` is the second half: it archives
    the retracted chunk records and, through lineage, every derived record whose parents are all
    retired; a derived record that keeps a live parent is re-pointed (its edges to the retired parents
    are dropped from the lineage table). Idempotent: running it twice changes nothing more.
    """

    eng: Any

    async def retire(
        self,
        ns: str,
        retracted: Sequence[str],
        fresh: Sequence[str] = (),
        *,
        version: int = 1,
    ) -> dict[str, list[str]]:
        eng = self.eng
        storage = eng._require_started()
        records = await storage.list_records(ns)
        by_id = {r.record_id: r for r in records}
        live_status = (RecordStatus.ARCHIVED, RecordStatus.DELETED)
        retiring: set[str] = {
            r for r in retracted if r in by_id and by_id[r].status not in live_status
        }
        archived_before = {r for r in retracted if r in by_id and by_id[r].status in live_status}
        repointed: dict[str, set[str]] = {}
        frontier = set(retiring)
        while frontier:
            nxt: set[str] = set()
            for rec in records:
                if rec.record_id in retiring or rec.status in live_status:
                    continue
                parents = set(rec.source.parents)
                gone = parents & (retiring | archived_before)
                if not gone:
                    continue
                if parents - (retiring | archived_before):
                    repointed.setdefault(rec.record_id, set()).update(gone)
                else:
                    nxt.add(rec.record_id)
            retiring |= nxt
            frontier = nxt
        # a record whose last live parent went in a later round is retired, not re-pointed
        repointed = {k: v for k, v in repointed.items() if k not in retiring}
        if retiring:
            from memspine.derive.pipeline.stages.offline_common import archive_records

            async with eng._write_locks.setdefault(ns, asyncio.Lock()):
                await archive_records(
                    eng._append_and_project, ns, sorted(retiring), "intake_version", "source_edited"
                )
        edges_removed = 0
        if eng._config().write.lineage_table:
            from memspine.schemas.durable.lineage import LineageEdge

            drop = [
                LineageEdge(child=c, parent=p, role="support")
                for c, ps in repointed.items()
                for p in ps
            ]
            if drop:
                edges_removed = await storage.delete_lineage(drop)
            old = sorted(retracted)
            links = [
                LineageEdge(
                    child=new, parent=o, role="version_of", parent_version=max(1, version - 1)
                )
                for new, o in zip(fresh, old, strict=False)
            ]
            if links:
                await storage.add_lineage(links, ns)
        tap.event(
            "write.intake.retire",
            retracted=len(retracted),
            archived=len(retiring),
            repointed=len(repointed),
            edges_removed=edges_removed,
        )
        return {"archived": sorted(retiring), "repointed": sorted(repointed)}


@dataclass(frozen=True)
class GatewayResult:
    receipt: Receipt
    record_ids: tuple[str, ...]  # one per segment that became a record, in segment order
    replayed: bool = False
    noop: bool = False


# ------------------------------------------------------------------------------------------ helpers
async def _observe_document_chunks(eng: Any, records: Sequence[MemoryRecord]) -> None:
    """RM-54: under the rules-only window path, each new document chunk joins the windows like
    a turn, so the rules read the document's own statements (``reported``, attributed to the
    document; never a user fact). The model path does not derive documents here. Never fails
    the ingest: with the durable outbox, discovery replays a chunk whose observe failed."""
    windows = getattr(eng, "_windows", None)
    if windows is None or not getattr(windows, "rule_only", False):
        return
    for record in records:
        try:
            await windows.observe(record, None)
        except Exception as exc:
            _log.warning("window.observe_failed", namespace=record.namespace, error=str(exc))


def _digest(*parts: Any) -> str:
    blob = json.dumps(parts, ensure_ascii=True, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]


def _scope_of(ns: str, session: str | None, principal: str | None) -> Scope:
    tenant, _, owner = ns.partition("/")
    return Scope(tenant=tenant, user=owner or "~", session=session, principal=principal)


def _is_memory_db(eng: Any) -> bool:
    sql = eng._sql
    return bool(sql is not None and sql.is_memory)


def capabilities_of(eng: Any) -> dict[str, bool]:
    """Which receipt capabilities this engine will actually produce for a write (S7).

    ``raw_search``: always (the raw record is searchable at return). ``facts`` needs the window
    pipeline; ``graph`` its edge section; ``summaries`` its episode section. ``profile`` has no
    per-write step, so it is never claimed."""
    mode = eng._config().write.window_extract
    windows = getattr(eng, "_windows", None) is not None
    return {
        "raw_search": True,
        "facts": windows,
        "graph": windows and mode in ("facts_graph", "all"),
        "summaries": windows and mode == "all",
        "profile": False,
    }


def _required_layers(eng: Any, capabilities: Mapping[str, bool]) -> tuple[str, ...]:
    """Translate configured producers into the logical layers frozen at acceptance."""
    layers = ["raw_store"]
    if getattr(eng, "_vector", None) is not None and getattr(eng, "_embedder", None) is not None:
        layers.append("vector")
    if getattr(eng, "_lexical", None) is not None:
        layers.append("lexical")
    config = eng._config()
    semantic_cfg = config.memories.get("semantic")
    semantic = (
        semantic_cfg.policies.get("entity_extraction", "off") if semantic_cfg is not None else "off"
    )
    if semantic != "off" or config.write.prepass == "gliner":
        layers.append("annotations")
    if capabilities["facts"]:
        layers.append("facts")
    if capabilities["graph"]:
        layers.append("graph_mentions")
    if capabilities["summaries"]:
        layers.append("summaries")
    return tuple(layers)


def _policy_revision(eng: Any) -> str:
    """Digest the effective current configuration; edits are inert until a new acceptance."""
    payload = eng._config().model_dump(mode="json", exclude_none=False)
    return (
        "policy:"
        + hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
        ).hexdigest()[:24]
    )


def _registry_digest() -> str:
    from memspine.semantics import load_builtin_registry

    return load_builtin_registry().digest


def _progress(intent_id: str, current: Readiness, progress: Mapping[str, Any]) -> Readiness:
    """Apply readiness progress with the book's monotone rules."""
    ov = store.Overlay()
    ov._readiness[intent_id] = current
    return IntakeBook(ov).readiness(intent_id, progress)


def _turn_json(turn: Mapping[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(dict(turn), default=str))  # type: ignore[no-any-return]  # CI-GREEN: pre-existing typing debt


def _name_of(turn: Mapping[str, Any], text: str) -> str:
    for key in ("name", "entity"):
        v = turn.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return " ".join(text.split()[:6]) or "unnamed"


def _with_wid(turn: Mapping[str, Any], wid: str) -> dict[str, Any]:
    return {**dict(turn), "_idem": wid}


# ------------------------------------------------------------------------------------------ gateway
class IntakeGateway:
    """One per engine. ``fault`` (tests): called with a boundary name; raise to simulate a crash."""

    def __init__(self, eng: Any) -> None:
        self.eng = eng
        self.fault: Callable[[str], None] | None = None
        self.last_receipt: Receipt | None = None
        self.last_new: set[str] = set()  # record ids this gateway call wrote (not replayed or kept)
        self.quota_check: Callable[[IntakeCost], QuotaExceeded | None] | None = None
        self._ledger_seen: IntakeLedger | None = None
        self._message_recovery_needed = False
        self._locks: dict[str, asyncio.Lock] = {}
        self.versioner = SourceVersioner(eng)

    # -- plumbing -------------------------------------------------------------------------------
    def _boundary(self, name: str) -> None:
        if self.fault is not None:
            self.fault(name)

    async def _ledger(self) -> IntakeLedger:
        storage = self.eng._require_started()
        ledger = intake_ledger_of(storage)
        if ledger is None:
            # RM-112/RM-137: the intake book and message index live beside records.
            provider = self.eng._config().storage.records.provider
            raise ConfigError(
                "ingestion through the intake gateway (ingest_messages, ingest_data, "
                f"ingest_asset) needs the {INTAKE_LEDGER_CAPABILITY!r} capability of "
                f"storage.records: provider {provider!r} keeps no intake book or message index"
            )
        if ledger is not self._ledger_seen:
            await store.ensure_schema(ledger)
            self._ledger_seen = ledger
        return ledger

    def _lock(self, skey: str) -> asyncio.Lock:
        return self._locks.setdefault(skey, asyncio.Lock())

    # -- the door ---------------------------------------------------------------------------------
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

    # -- apply ------------------------------------------------------------------------------------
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

    async def _finalize_pin(
        self,
        db: IntakeLedger,
        intent_id: str,
        payload: dict[str, Any],
        outcome: _LandedPinOutcome,
        *,
        resume: bool,
    ) -> tuple[Receipt, dict[str, str]]:
        """Settle one accepted pin with its current source in the native owner."""
        if (
            len(payload["fresh"]) != 1
            or outcome.subject_link is None
            or outcome.entity_revision is None
        ):
            raise PinProjectionLag("accepted entity pin has no complete current certificate")
        wid = payload["fresh"][0]["wid"]
        record = outcome.record
        link = outcome.subject_link
        mode = self.eng._config().event_log.mode
        retained = mode is not EventLogMode.EPHEMERAL
        if retained and (
            outcome.accepted_proof is None
            or outcome.accepted_seq is None
            or outcome.write_event_id is None
        ):
            raise PinProjectionLag("accepted entity pin has no retained seal")
        target = (
            payload["args"].get("_pin_new_id")
            or PinWitness.from_payload(payload["args"]["_pin_witness"]).entity_id
        )
        source = PinnedSourcePrecondition(
            namespace=payload["namespace"],
            record_id=record.record_id,
            write_event_id=outcome.write_event_id or f"evt-{wid}",
            target_entity_id=target,
            subject_fp=name_fingerprint(canonical_entity(record.entity or "")),
            subject_type=subject_type(record),
            mode=mode,
            record_version=record.version,
            current_digest=record_digest(record),
            viewer=outcome.viewer,
            viewer_required=multi_party_record(record),
            proof_kind="retained" if retained else "ephemeral",
            pin_mode="new" if payload["args"].get("_pin_new_id") is not None else "existing",
            accepted_seq=outcome.accepted_seq,
            accepted_proof=outcome.accepted_proof,
            reset_epoch=outcome.entity_revision[0],
            namespace_revision=outcome.entity_revision[1],
            certified_cursor=outcome.accepted_seq if retained else link.seq,
            subject_link=PinnedSourceLink.from_fields(
                namespace=link.namespace,
                kind=link.kind,
                key=link.key,
                entity_id=link.entity_id,
                ref=link.ref,
                match=link.match,
                seq=link.seq,
                data=link.data,
            ),
        )
        skey = payload["skey"]
        row = (await store.intents_by_id(db, [intent_id]))[intent_id]
        known = await store.record_ids(db, skey, [w for w in payload["order"] if w != wid])
        real = {**known, wid: record.record_id}
        receipt = Receipt.model_validate_json(row["receipt"])
        readiness = _progress(
            intent_id, Readiness.model_validate_json(row["readiness"]), {"raw_search": "ready"}
        )
        manifest = RequiredDerivation.model_validate_json(row["required_derivation"])
        receipt = receipt.model_copy(
            update={
                "record_ids": [real[w] for w in payload["order"] if w in real],
                "readiness": readiness,
            }
        )
        manifest = manifest.model_copy(
            update={
                "source_record_ids": tuple(real[w] for w in manifest.source_write_ids if w in real)
            }
        )
        self._boundary("pre_mark")
        async with self.eng._write_locks.setdefault(payload["namespace"], asyncio.Lock()):
            applied = await store.applied_pinned_intent(
                db,
                intent_id=intent_id,
                skey=skey,
                source_id=payload["source_id"],
                real_ids={wid: record.record_id},
                sources={wid: source},
                receipt=receipt,
                readiness=readiness,
                required_derivation=manifest,
            )
            current = dict(applied.records).get(wid)
            if current is None or current.record_id != record.record_id:
                raise PinPreconditionError("pinned settlement returned a different source")
            self._publish_pin_result(wid, _LandedPinOutcome(current))
            self.last_receipt = applied.receipt
        await self._after_pin_applied(db, intent_id, skey, resume, applied)
        return applied.receipt, {wid: current.record_id}

    async def _after_pin_applied(
        self,
        db: IntakeLedger,
        intent_id: str,
        skey: str,
        resume: bool,
        applied: PinnedIntakeApplied,
    ) -> None:
        """Run retryable discovery only after the native commit and lifecycle lock."""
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
            except Exception as exc:
                _log.warning(
                    "memory.write",
                    step="intake.discovery_deferred",
                    intent_id=intent_id,
                    error=type(exc).__name__,
                )
        tap.event(
            "write.intake.applied",
            intent_id=intent_id,
            records=len(applied.records),
            resumed=resume,
            raw_search=applied.receipt.readiness.raw_search,
        )
        self._boundary("post_mark")

    async def _scan_landed(self, ns: str, memory_type: str, wids: Sequence[str]) -> dict[str, str]:
        storage = self.eng._require_started()
        want = set(wids)
        found: dict[str, str] = {}
        prefix = constants.IDEM_TAG_PREFIX
        for rec in await storage.list_records(ns, memory_type):
            for tag in rec.tags:
                if tag.startswith(prefix) and tag[len(prefix) :] in want:
                    found[tag[len(prefix) :]] = rec.record_id
        return found

    @staticmethod
    def _publish_pin_result(wid: str, outcome: _LandedPinOutcome) -> None:
        results = _WRITE_RESULTS.get()
        if results is not None:
            results[wid] = (outcome.record, outcome.action)

    async def _landed_pin_outcome(self, payload: dict[str, Any]) -> _LandedPinOutcome | None:
        """Verify one fixed direct-write pin against its accepted intent and current source."""
        if payload["adapter"] != "write" or len(payload["fresh"]) != 1:
            return None
        args = payload["args"]
        namespace = payload["namespace"]
        record_id = args["record_id"]
        witness_raw = args.get("_pin_witness")
        new_id = args.get("_pin_new_id")
        if (witness_raw is None) == (new_id is None):
            return None
        witness = PinWitness.from_payload(witness_raw) if witness_raw is not None else None
        target = witness.entity_id if witness is not None else new_id
        storage = self.eng._require_started()
        if self.eng._config().event_log.mode is EventLogMode.EPHEMERAL:
            return await self._ephemeral_pin_outcome(storage, payload, target)
        revision_before = await storage.entity_index_revision(namespace)
        current_before = await storage.get_record(record_id)

        # Capture the source-owned canonical WRITE, never a request clone or a
        # projection row alone. A rolling-pruned seal cannot prove acceptance.
        after = 0
        source: MemoryRecord | None = None
        accepted_viewer: str | None = None
        accepted_event_id: str | None = None
        accepted_seq: int | None = None
        accepted_proof: PinProof | None = None
        fixed_head: int | None = None
        while True:
            events, head = await storage.read_scoped_events(
                namespace, (EventKind.WRITE,), after_seq=after, limit=256
            )
            if fixed_head is None:
                fixed_head = head
            for event in events:
                if int(event.seq or 0) > fixed_head:
                    break
                raw = event.payload.get("record")
                if not isinstance(raw, dict) or raw.get("record_id") != record_id:
                    continue
                if event.payload.get("redacted"):
                    raise PinPreconditionError("accepted entity pin source was redacted")
                proof = PinProof.from_event(event, accepted=True)
                if proof is None:
                    raise PinPreconditionError("accepted entity pin seal is missing")
                candidate = proof.check_event(event)
                if (
                    proof.mode != ("existing" if witness is not None else "new")
                    or proof.entity_id != target
                    or proof.namespace != namespace
                    or proof.record_id != record_id
                    or proof.subject_fp
                    != name_fingerprint(canonical_entity(args.get("entity") or ""))
                    or candidate.memory_type != "episodic"
                    or candidate.content != args["content"]
                    or candidate.entity != args.get("entity")
                    or candidate.attribute != args.get("attribute")
                    or candidate.group_id != args.get("group_id")
                    or candidate.pii_tier.value != args["pii_tier"]
                    or any(tag not in candidate.tags for tag in args.get("tags") or ())
                    or (
                        witness is not None
                        and (
                            proof.witness_id != witness.record_id
                            or proof.witness_version != witness.version
                            or proof.witness_digest != witness.digest
                            or proof.witness_link_seq != witness.link_seq
                        )
                    )
                ):
                    raise PinPreconditionError("accepted entity pin differs from intent")
                if source is not None:
                    raise PinPreconditionError("duplicate accepted entity pin source")
                source = candidate
                accepted_viewer = proof.viewer
                accepted_event_id = event.event_id
                accepted_seq = event.seq
                accepted_proof = proof
            if not events or int(events[-1].seq or 0) >= fixed_head:
                break
            after = int(events[-1].seq or after)
        if source is None:
            if current_before is not None:
                raise PinPreconditionError("entity pin source has no retained seal")
            if self.eng._config().event_log.mode is EventLogMode.ROLLING:
                await storage.assert_full_event_history()
            return None
        if current_before is None:
            await catch_up(storage, list(self.eng._projectors))
            current_before = await storage.get_record(record_id)
            revision_before = await storage.entity_index_revision(namespace)
        outcome = await self._current_pin_outcome(
            storage, namespace, record_id, source, current_before, revision_before, accepted_viewer
        )
        if accepted_proof is None:
            raise PinPreconditionError("accepted entity pin seal is unavailable")
        links = await entity_index_store_of(storage).select(namespace, "link", key=record_id)
        revision_after = await storage.entity_index_revision(namespace)
        subject_links = [link for link in links if link.ref == accepted_proof.subject_fp]
        if (
            len(subject_links) != 1
            or any(
                link.ref != accepted_proof.subject_fp and link.data.get("basis") == "explicit"
                for link in links
            )
            or revision_after != revision_before
        ):
            raise PinProjectionLag("accepted entity pin link changed during recovery")
        link = subject_links[0]
        if (
            link.entity_id != target
            or accepted_proof is None
            or link.ref != accepted_proof.subject_fp
            or link.data.get("basis") != "explicit"
            or link.data.get("status") != "confirmed"
            or link.data.get("type") != subject_type(outcome.record)
        ):
            raise PinPreconditionError("accepted entity pin subject link is unavailable")
        return _LandedPinOutcome(
            outcome.record,
            subject_link=link,
            entity_revision=revision_before,
            write_event_id=accepted_event_id,
            accepted_seq=accepted_seq,
            accepted_proof=accepted_proof,
            viewer=accepted_viewer,
        )

    async def _current_pin_outcome(
        self,
        storage: RecordsStore,
        namespace: str,
        record_id: str,
        source: MemoryRecord,
        current: MemoryRecord | None,
        revision_before: tuple[int, int],
        viewer: str | None,
    ) -> _LandedPinOutcome:
        if (
            current is None
            or current.record_id != record_id
            or current.namespace != namespace
            or current.memory_type != "episodic"
            or current.status is not RecordStatus.ACTIVATED
            or current.quarantined
            or not entity_source_eligible(current)
            or current.model_dump(mode="json", exclude={"fingerprint"})
            != source.model_dump(mode="json", exclude={"fingerprint"})
            or subject_type(current) != subject_type(source)
            or not visible_to(current, viewer or "")
            or record_id in await storage.hidden_or_erased_record_ids(namespace, [record_id])
        ):
            raise PinPreconditionError("accepted entity pin source is no longer eligible")
        current_after = await storage.get_record(record_id)
        revision_after = await storage.entity_index_revision(namespace)
        if current_after != current or revision_after != revision_before:
            raise PinProjectionLag("accepted entity pin source changed during recovery")
        return _LandedPinOutcome(current)

    async def _ephemeral_pin_outcome(
        self,
        storage: RecordsStore,
        payload: dict[str, Any],
        target: str,
    ) -> _LandedPinOutcome | None:
        """Certify the current atomic records/link fold without inventing an event seal."""
        args = payload["args"]
        namespace = payload["namespace"]
        record_id = args["record_id"]
        subject_fp = name_fingerprint(canonical_entity(args.get("entity") or ""))
        witness_raw = args.get("_pin_witness")
        expected_tag = f"entity_ref:{target}" if witness_raw is not None else "entity_ref:new"
        projector = self.eng._entity_index
        if projector is None:
            raise PinProjectionLag("ephemeral entity index certificate unavailable")
        parsed_target = parse_entity_node(target) if isinstance(target, str) else None
        if parsed_target is None or parsed_target[0] != namespace:
            raise PinProjectionLag("ephemeral entity pin target is invalid")
        expected_source = args.get("source")
        for _attempt in range(2):
            revision_before = await storage.entity_index_revision(namespace)
            current = await storage.get_record(record_id)
            links = await entity_index_store_of(storage).select(namespace, "link", key=record_id)
            subject_links = [link for link in links if link.ref == subject_fp]
            hidden_before = record_id in await storage.hidden_or_erased_record_ids(
                namespace, [record_id]
            )
            if current is None and not links and not hidden_before:
                return None
            if (
                current is None
                or current.record_id != record_id
                or current.namespace != namespace
                or current.memory_type != "episodic"
                or current.status is not RecordStatus.ACTIVATED
                or current.quarantined
                or not entity_source_eligible(current)
                or hidden_before
                or current.content != args["content"]
                or current.entity != args.get("entity")
                or current.attribute != args.get("attribute")
                or current.group_id != args.get("group_id")
                or current.pii_tier.value != args["pii_tier"]
                or any(tag not in current.tags for tag in args.get("tags") or ())
                or current.source.role
                != (expected_source["role"] if expected_source is not None else args["actor"])
                or (
                    expected_source is not None
                    and current.source.model_dump(mode="json") != expected_source
                )
                or expected_tag not in current.tags
                or not visible_to(current, current.source.principal or "")
                or len(subject_links) != 1
                or any(
                    link.ref != subject_fp and link.data.get("basis") == "explicit"
                    for link in links
                )
            ):
                raise PinProjectionLag("ephemeral entity pin current source is unverified")
            link = subject_links[0]
            if (
                link.ref != subject_fp
                or link.entity_id != target
                or link.data.get("basis") != "explicit"
                or link.data.get("status") != "confirmed"
                or link.data.get("type") != subject_type(current)
                or type(link.seq) is not int
                or link.seq <= 0
            ):
                raise PinProjectionLag("ephemeral entity pin subject link is unverified")
            digest = record_digest(current)
            receipt = await projector.advance_to(namespace, link.seq)
            if (
                not receipt.complete
                or receipt.namespace_cursor < link.seq
                or (receipt.epoch, receipt.namespace_mutation_revision) != revision_before
            ):
                continue
            current_after = await storage.get_record(record_id)
            links_after = await entity_index_store_of(storage).select(
                namespace, "link", key=record_id
            )
            hidden_after = record_id in await storage.hidden_or_erased_record_ids(
                namespace, [record_id]
            )
            revision_after = await storage.entity_index_revision(namespace)
            if (
                current_after is not None
                and record_digest(current_after) == digest
                and current_after.version == current.version
                and links_after == links
                and not hidden_after
                and revision_after == revision_before
            ):
                # Native append_ephemeral_records folded record and link in one
                # transaction; its certified link seq covers that current pair.
                return _LandedPinOutcome(
                    current_after,
                    subject_link=link,
                    entity_revision=revision_before,
                    viewer=current_after.source.principal,
                )
        raise PinProjectionLag("ephemeral entity pin changed during recovery")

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

    async def _result(
        self,
        db: IntakeLedger,
        skey: str,
        receipt: Receipt,
        *,
        replayed: bool = False,
        noop: bool = False,
    ) -> GatewayResult:
        """The caller's answer: real record ids per segment, and the current readiness."""
        wids = [e[len("evt-") :] for e in receipt.event_ids]
        real = await store.record_ids(db, skey, wids)
        row = (await store.intents_by_id(db, [receipt.intent_id])).get(receipt.intent_id)
        update: dict[str, Any] = {"record_ids": [real[w] for w in wids if w in real]}
        if row is not None:
            update["readiness"] = Readiness.model_validate_json(row["readiness"])
        receipt = receipt.model_copy(update=update)
        self.last_receipt = receipt
        return GatewayResult(receipt, tuple(receipt.record_ids), replayed=replayed, noop=noop)

    # -- status -----------------------------------------------------------------------------------
    async def receipt(self, intent_id: str) -> Receipt | None:
        db = await self._ledger()
        row = (await store.intents_by_id(db, [intent_id])).get(intent_id)
        if row is None:
            return None
        return Receipt.model_validate_json(row["receipt"]).model_copy(
            update={"readiness": Readiness.model_validate_json(row["readiness"])}
        )

    async def required_derivation(self, intent_id: str) -> RequiredDerivation | None:
        """Return the policy manifest pinned in the raw-acceptance transaction."""
        db = await self._ledger()
        row = (await store.intents_by_id(db, [intent_id])).get(intent_id)
        if row is None:
            return None
        return RequiredDerivation.model_validate_json(row["required_derivation"])

    async def status(self, intent_id: str, timeout: float = 0.0) -> DerivationIntent:  # noqa: ASYNC109
        """Refresh the intent's readiness from the engine and report it per layer (W-02)."""
        db = await self._ledger()
        row = (await store.intents_by_id(db, [intent_id]))[intent_id]
        readiness = Readiness.model_validate_json(row["readiness"])
        receipt = Receipt.model_validate_json(row["receipt"])
        applied = row["status"] != "accepted"  # terminal failures are settled, never pending
        if applied:
            manifest = RequiredDerivation.model_validate_json(row["required_derivation"])
            progress = await self._window_progress(
                row["namespace"], receipt, manifest, readiness, timeout, db
            )
            if progress:
                readiness = _progress(intent_id, readiness, progress)
                await store.set_readiness(db, intent_id, readiness)
                tap.event(
                    "write.intake.readiness",
                    intent_id=intent_id,
                    **{k: v for k, v in progress.items()},
                )
        pipeline = getattr(self.eng, "_windows", None)
        effects = (
            pipeline.derivation_effect_status(row["namespace"])
            if pipeline is not None and hasattr(pipeline, "derivation_effect_status")
            else ()
        )
        return DerivationIntent(
            intent_id,
            row["source_id"],
            receipt.source_version,
            readiness,
            applied=applied,
            effects=effects,
        )

    async def wait(
        self,
        intent_id: str,
        capabilities: Sequence[str],
        timeout: float = 0.0,  # noqa: ASYNC109
    ) -> WaitResult:
        """The readiness reached for ``capabilities`` within ``timeout`` (never raises on timeout)."""
        started = time.monotonic()
        intent = await self.status(intent_id, timeout)
        req = list(dict.fromkeys(capabilities))
        bad = [c for c in req if c not in CAPABILITIES]
        if bad:
            raise KeyError(bad[0])
        return WaitResult(
            requested=req,  # type: ignore[arg-type]
            readiness=intent.readiness,
            timed_out=bool(intent.readiness.pending(req)),
            waited_ms=max(0, round((time.monotonic() - started) * 1000)),
        )

    async def _receipt_exclusions_current(
        self, namespace: str, exclusions: Mapping[str, str], policy_revision: str
    ) -> bool:
        if not exclusions:
            return True
        hidden = await self.eng._require_started().hidden_or_erased_record_ids(
            namespace, list(exclusions)
        )
        return not hidden and policy_revision == _policy_revision(self.eng)

    async def _window_progress(
        self,
        ns: str,
        receipt: Receipt,
        manifest: RequiredDerivation,
        readiness: Readiness,
        timeout: float,  # noqa: ASYNC109
        db: IntakeLedger,
    ) -> dict[str, str]:
        pending = [c for c in ("facts", "graph", "summaries") if readiness.get(c) == "pending"]
        if not pending:
            return {}
        pipeline = getattr(self.eng, "_windows", None)
        if pipeline is None or getattr(pipeline, "_outbox", None) is None:
            return {}  # no durable queue: derivation cannot be proved, so it stays pending
        if (
            manifest.intent_id != receipt.intent_id
            or manifest.namespace != ns
            or manifest.source_version != receipt.source_version
            or tuple(manifest.source_record_ids) != tuple(receipt.record_ids)
        ):
            return {}
        discovery_offset = await store.discovery_offset(db, receipt.intent_id, DISCOVERY_STAGE)
        if type(discovery_offset) is not int or discovery_offset < 0:
            return {}  # absent is undiscovered; -1 is only valid for an empty manifest
        before = await pipeline.receipt_coverage(
            ns, receipt.record_ids, discovery_offset, pending, manifest.policy_revision
        )
        if before is None:
            return {}
        if not await self._receipt_exclusions_current(
            ns, before["exclusions"], manifest.policy_revision
        ):
            return {}
        targets = before["targets"]
        out = await pipeline.readiness(ns, tuple(targets), timeout, targets=targets)
        if out is None or not targets.keys() <= set(out.ready):
            return {}
        if any(out.holes.get(stage) for stage in targets):
            return {}  # a failed durable item is settled, but never successful derivation
        row_after = (await store.intents_by_id(db, [receipt.intent_id])).get(receipt.intent_id)
        if (
            row_after is None
            or RequiredDerivation.model_validate_json(row_after["required_derivation"]) != manifest
        ):
            return {}
        after_offset = await store.discovery_offset(db, receipt.intent_id, DISCOVERY_STAGE)
        if after_offset != discovery_offset:
            return {}  # policy activation requeued this accepted obligation during the wait
        after = await pipeline.receipt_coverage(
            ns,
            receipt.record_ids,
            discovery_offset,
            pending,
            manifest.policy_revision,
            prior=before,
        )
        if after is None:
            return {}
        if not await self._receipt_exclusions_current(
            ns, after["exclusions"], manifest.policy_revision
        ):
            return {}
        return dict.fromkeys(pending, "ready")


# ------------------------------------------------------------------------------------------ module API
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


def _write_args(kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """The JSON form of one ``Engine.write`` call, persisted with its intent."""
    out = dict(kwargs)
    source = out.get("source")
    out["source"] = source.model_dump(mode="json") if source is not None else None
    out["pii_tier"] = PiiTier(out["pii_tier"]).value
    valid_from = out.get("valid_from")
    out["valid_from"] = valid_from.isoformat() if valid_from is not None else None
    for key in ("tags", "derived_from", "purposes", "participants"):
        if out.get(key) is not None:
            out[key] = list(out[key])
    if out.get("parent_weights") is not None:
        out["parent_weights"] = {str(k): float(v) for k, v in out["parent_weights"].items()}
    return out


def _write_kwargs(args: Mapping[str, Any]) -> dict[str, Any]:
    """Rebuild the ``Engine.write`` keyword arguments from :func:`_write_args`."""
    out = dict(args)
    out.pop("_pin_witness", None)
    out.pop("_pin_new_id", None)
    out["source"] = (
        SourceInfo.model_validate(out["source"]) if out.get("source") is not None else None
    )
    out["pii_tier"] = PiiTier(out["pii_tier"])
    out["valid_from"] = datetime.fromisoformat(out["valid_from"]) if out.get("valid_from") else None
    return out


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
    from memspine.exceptions import ConfigError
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
