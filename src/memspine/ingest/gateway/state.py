"""What every part of the gateway shares."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from typing import Any

from memspine.config import constants
from memspine.exceptions import ConfigError
from memspine.ingest import intake_store as store
from memspine.ingest.gateway.versions import SourceVersioner
from memspine.ingest.intake import IntakeCost
from memspine.schemas.public import QuotaExceeded
from memspine.schemas.public.receipt import Receipt
from memspine.services.storage.intake_port import (
    INTAKE_LEDGER_CAPABILITY,
    IntakeLedger,
    intake_ledger_of,
)


class GatewayState:
    """What every part of the gateway shares: the engine, the intake book and its locks."""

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
