"""MongoDB dead-letter ledger over a borrowed records connector.

Writes use one worker thread so an async window never blocks the event loop on a
synchronous Mongo client. Reads and close settle that queue before returning.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from memspine.clients.mongodb.driver import (
    ReadConcern,
    ReadPreference,
    ReturnDocument,
    WriteConcern,
)
from memspine.derive.run.failure_ledger import DeadLetter, item_hash
from memspine.exceptions import StorageError
from memspine.observability import tap

if TYPE_CHECKING:
    from memspine.clients.mongodb import MongoConnector

__all__ = ["MongoFailureLedger"]


class MongoFailureLedger:
    """Append-only, records-owned failure evidence on the Mongo replica set."""

    def __init__(
        self,
        connector: MongoConnector,
        prefix: str,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._db = connector.sync_database()
        self._rows = self._db[prefix + "dead_letters"]
        self._counters = self._db[prefix + "counters"]
        self._clock = clock
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mongo-dead-letters")
        self._pending: list[Future[None]] = []
        self._lock = threading.Lock()
        self._closed = False

    def _insert(self, row: dict[str, Any]) -> None:
        def body(session: Any) -> None:
            counter = self._counters.find_one_and_update(
                {"_id": "dead_letters"},
                {"$inc": {"value": 1}},
                return_document=ReturnDocument.AFTER,
                session=session,
            )
            if counter is None:
                raise StorageError("Mongo dead-letter counter is not initialized")
            self._rows.insert_one({"_id": int(counter["value"]), **row}, session=session)

        with self._db.client.start_session() as session:
            session.with_transaction(
                body,
                read_concern=ReadConcern("snapshot"),
                write_concern=WriteConcern("majority"),
                read_preference=ReadPreference.PRIMARY,
            )

    def _settle(self) -> None:
        with self._lock:
            pending, self._pending = self._pending, []
        for future in pending:
            future.result()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._settle()
        finally:
            self._pool.shutdown(wait=True)

    def record(
        self,
        ns: str,
        window_id: str,
        index: int,
        code: str,
        *,
        detail: str = "",
        attempts: int = 1,
        retry_allowed: bool = False,
        item: Any = None,
        kind: str = "item",
    ) -> None:
        content: str | None = None
        digest: str | None = None
        if item is not None:
            digest = item_hash(item)
            if tap.content_enabled():
                kept = tap.content(json.dumps(item, ensure_ascii=False, default=str))
                content = str(kept) if getattr(kept, "kept", False) else None
        row = {
            "at": self._clock(),
            "ns": ns,
            "window_id": window_id,
            "kind": kind,
            "item_index": index,
            "code": code,
            "detail": detail[:300],
            "attempts": attempts,
            "retry_allowed": bool(retry_allowed),
            "item_hash": digest,
            "content": content,
        }
        with self._lock:
            if self._closed:
                return
            self._pending.append(self._pool.submit(self._insert, row))

    def list(self, ns: str | None = None, *, limit: int = 1000) -> list[DeadLetter]:
        self._settle()
        query: dict[str, Any] = {} if ns is None else {"ns": ns}
        rows = self._rows.find(query, sort=[("_id", 1)], limit=limit)
        return [
            DeadLetter(
                id=int(row["_id"]),
                at=float(row["at"]),
                ns=str(row["ns"]),
                window_id=str(row["window_id"]),
                kind=str(row["kind"]),
                item_index=int(row["item_index"]),
                code=str(row["code"]),
                detail=str(row["detail"]),
                attempts=int(row["attempts"]),
                retry_allowed=bool(row["retry_allowed"]),
                item_hash=row.get("item_hash"),
                content=row.get("content"),
            )
            for row in rows
        ]

    def count(self, ns: str | None = None) -> int:
        self._settle()
        query: dict[str, Any] = {} if ns is None else {"ns": ns}
        return int(self._rows.count_documents(query))

    def by_code(self, ns: str | None = None) -> dict[str, int]:
        self._settle()
        query: dict[str, Any] = {} if ns is None else {"ns": ns}
        out: dict[str, int] = {}
        for row in self._rows.find(query, projection={"code": 1}):
            code = str(row["code"])
            out[code] = out.get(code, 0) + 1
        return out
