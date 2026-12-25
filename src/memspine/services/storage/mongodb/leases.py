"""Namespace leases in MongoDB."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memspine.clients.mongodb.driver import DuplicateKeyError, ObjectId, ReturnDocument
from memspine.services.storage.mongodb.support import _NOW_S, Doc
from memspine.store.leases import NamespaceLease

if TYPE_CHECKING:
    from memspine.clients.mongodb.driver import Collection


class MongoLeaseTable:
    """The :class:`~memspine.services.storage.records_port.LeasePort` on MongoDB.

    Synchronous (lease holders run in threads and processes). Each operation is one atomic
    single-document update; expiry is judged by the server clock (``$$NOW``), never the
    host's, so clock skew between processes cannot hand a live lease to a second holder."""

    def __init__(self, collection: Collection[Doc]) -> None:
        self._leases = collection

    @staticmethod
    def _lease(doc: Doc) -> NamespaceLease:
        return NamespaceLease(
            ns=str(doc["_id"]),
            owner=str(doc["owner"]),
            epoch=int(doc["epoch"]),
            job_id=str(doc["job_id"]),
            lease_until=float(doc["lease_until"]),
            heartbeat_at=float(doc["heartbeat_at"]),
        )

    def claim(self, ns: str, owner: str, job_id: str, ttl: float) -> NamespaceLease | None:
        """Take the lease when absent or expired (epoch + 1); None while another holds it.

        One atomic upsert with a conditional pipeline (``$expr`` is not allowed in an upsert
        filter): the document takes this claim's token only when it had no live holder, and
        the claim won when the returned token is its own. Of concurrent claims exactly one
        token lands."""
        token = ObjectId()

        def take(value: Any, keep: Any) -> Doc:
            return {"$cond": ["$_free", value, keep]}

        pipeline: list[Doc] = [
            {
                "$set": {
                    "_free": {
                        "$or": [
                            {"$eq": [{"$type": "$lease_until"}, "missing"]},
                            {"$lte": ["$lease_until", _NOW_S]},
                        ]
                    }
                }
            },
            {
                "$set": {
                    "owner": take({"$literal": owner}, "$owner"),
                    "job_id": take({"$literal": job_id}, "$job_id"),
                    "epoch": take({"$add": [{"$ifNull": ["$epoch", 0]}, 1]}, "$epoch"),
                    "lease_until": take({"$add": [_NOW_S, float(ttl)]}, "$lease_until"),
                    "heartbeat_at": take(_NOW_S, "$heartbeat_at"),
                    "token": take(token, "$token"),
                }
            },
            {"$unset": "_free"},
        ]
        doc: Doc | None = None
        for attempt in range(2):
            try:
                doc = self._leases.find_one_and_update(
                    {"_id": ns}, pipeline, upsert=True, return_document=ReturnDocument.AFTER
                )
                break
            except DuplicateKeyError:  # two first claims raced the insert: re-run on the doc
                if attempt:
                    raise
        if doc is None or doc.get("token") != token:
            return None
        return self._lease(doc)

    def heartbeat(self, lease: NamespaceLease, ttl: float) -> NamespaceLease | None:
        """Extend a current lease; None when a takeover has fenced it."""
        doc = self._leases.find_one_and_update(
            {"_id": lease.ns, "epoch": lease.epoch},
            [{"$set": {"lease_until": {"$add": [_NOW_S, float(ttl)]}, "heartbeat_at": _NOW_S}}],
            return_document=ReturnDocument.AFTER,
        )
        return None if doc is None else self._lease(doc)

    def release(self, lease: NamespaceLease) -> bool:
        """Free a current lease (the epoch stays, so the next claim bumps it)."""
        result = self._leases.update_one(
            {"_id": lease.ns, "epoch": lease.epoch}, {"$set": {"lease_until": 0.0}}
        )
        return result.matched_count == 1

    def get_lease(self, ns: str) -> NamespaceLease | None:
        doc = self._leases.find_one({"_id": ns})
        return None if doc is None else self._lease(doc)

    def close(self) -> None:
        """Nothing to release: the connector owns the sync client."""
