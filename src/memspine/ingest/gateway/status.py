"""The progress of an accepted intent."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any

from memspine.derive.run.intent import DerivationIntent
from memspine.ingest import intake_store as store
from memspine.ingest.gateway.helpers import _policy_revision, _progress
from memspine.ingest.gateway.state import GatewayState
from memspine.ingest.gateway.types import GatewayResult
from memspine.observability import tap
from memspine.schemas.durable.ingestion import RequiredDerivation
from memspine.schemas.public import WaitResult
from memspine.schemas.public.receipt import CAPABILITIES, Readiness, Receipt
from memspine.services.storage.intake_port import IntakeLedger
from memspine.workers.windows import DISCOVERY_STAGE


class IntakeStatus(GatewayState):
    """What an accepted intent has reached so far."""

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
