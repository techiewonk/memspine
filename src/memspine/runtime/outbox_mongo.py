"""MongoDB durable outbox job book over a borrowed synchronous records database.

The canonical item stream is the records adapter's existing outbox collection.
Every compound write uses a majority-acknowledged snapshot transaction.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from memspine.clients.mongodb.driver import (
    DuplicateKeyError,
    ReadConcern,
    ReadPreference,
    ReturnDocument,
    WriteConcern,
)
from memspine.observability import tap
from memspine.runtime.jobs import (
    LIVE,
    TERMINAL,
    Clock,
    ExcludeKeys,
    FenceEvent,
    Job,
    ScopeKey,
    advanced_progress,
    ready_candidates,
    scope_key,
    updated_holes,
)
from memspine.runtime.outbox import (
    _compacted_window_payload,
    _completed_effect_receipt,
    _effect_artifact_json,
    _window_context_value,
)
from memspine.runtime.outbox_port import EffectFence
from memspine.schemas.durable.common import OwnerScope
from memspine.schemas.durable.jobs import Hole, Progress

if TYPE_CHECKING:
    from pymongo.synchronous.client_session import ClientSession
    from pymongo.synchronous.database import Database

__all__ = ["MongoOutboxStore"]


def _ts(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


def _dt(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def _scope(scope: OwnerScope) -> dict[str, str]:
    return {"tenant": scope.tenant, "owner": scope.owner, "owner_kind": scope.owner_kind}


def _key(scope: OwnerScope, stage: str) -> dict[str, str]:
    return {**_scope(scope), "stage": stage}


def _job_doc(job: Job) -> dict[str, Any]:
    return {
        "_id": job.job_id,
        "job_id": job.job_id,
        "seq": job.seq,
        **_key(job.scope, job.stage),
        "target_offset": job.target_offset,
        "state": job.state,
        "created_at": _ts(job.created_at),
        "payload": job.payload,
        "frozen": job.frozen,
        "epoch": job.epoch,
        "lease_owner": job.lease_owner,
        "lease_acquired_at": _ts(job.lease_acquired_at),
        "lease_heartbeat_at": _ts(job.lease_heartbeat_at),
        "lease_until": _ts(job.lease_until),
        "attempts": job.attempts,
        "not_before": _ts(job.not_before),
        "error": job.error,
        "failure_class": job.failure_class,
        "coalesced_into": job.coalesced_into,
    }


def _doc_job(row: dict[str, Any]) -> Job:
    created = _dt(row["created_at"])
    assert created is not None
    return Job(
        job_id=row["job_id"],
        seq=int(row["seq"]),
        scope=OwnerScope(tenant=row["tenant"], owner=row["owner"], owner_kind=row["owner_kind"]),
        stage=row["stage"],
        target_offset=int(row["target_offset"]),
        state=row["state"],
        created_at=created,
        payload=row.get("payload"),
        frozen=bool(row.get("frozen", False)),
        epoch=int(row.get("epoch", 0)),
        lease_owner=row.get("lease_owner"),
        lease_acquired_at=_dt(row.get("lease_acquired_at")),
        lease_heartbeat_at=_dt(row.get("lease_heartbeat_at")),
        lease_until=_dt(row.get("lease_until")),
        attempts=int(row.get("attempts", 0)),
        not_before=_dt(row.get("not_before")),
        error=row.get("error"),
        failure_class=row.get("failure_class"),
        coalesced_into=row.get("coalesced_into"),
    )


class MongoOutboxStore:
    """JobStore and item/effect port using connector-owned Mongo collections."""

    def __init__(self, database: Database[dict[str, Any]], prefix: str = "") -> None:
        self._db = database
        self._prefix = prefix
        self._jobs = self._c("outbox_job")
        self._progress = self._c("outbox_progress")
        self._items = self._c("outbox")
        self._log = self._c("outbox_log")
        self._draft = self._c("outbox_draft")
        self._effects = self._c("outbox_effect")
        self._sources = self._c("outbox_source_membership")
        self._counters = self._c("counters")

    def _c(self, name: str) -> Any:
        return self._db[self._prefix + name]

    def _transaction[T](self, body: Callable[[ClientSession], T]) -> T:
        for attempt in range(3):
            try:
                with self._db.client.start_session() as session:
                    return session.with_transaction(
                        body,
                        read_concern=ReadConcern("snapshot"),
                        write_concern=WriteConcern("majority"),
                        read_preference=ReadPreference.PRIMARY,
                    )
            except DuplicateKeyError:
                if attempt == 2:
                    raise
        raise AssertionError("unreachable")

    def close(self) -> None:
        """The records connector owns the sync client."""
        return

    def next_seq(self) -> int:
        row = self._counters.find_one_and_update(
            {"_id": "outbox_jobs"},
            {"$inc": {"value": 1}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        assert row is not None
        return int(row["value"])

    def put_job(self, job: Job) -> None:
        if self._jobs.find_one({"_id": job.job_id}, {"_id": 1}) is not None:
            raise ValueError("job transition lost its current lease")
        self._jobs.insert_one(_job_doc(job))

    def enqueue_trigger(
        self,
        scope: OwnerScope,
        stage: str,
        target_offset: int,
        payload: str | None,
        now: datetime,
    ) -> Job:
        """Fence admission, coalescing, and handle creation against claims."""
        pkey = {**_scope(scope), "job_kind": stage}

        def body(session: ClientSession) -> Job:
            # Claim and terminal progress writes touch this same document. Its write
            # conflict forces the losing transaction to reroute from fresh state.
            self._progress.update_one(
                pkey,
                {
                    "$inc": {"enqueue_revision": 1},
                    "$setOnInsert": {"watermark": -1, "target_offset": None, "holes": []},
                },
                upsert=True,
                session=session,
            )
            live = [
                _doc_job(row)
                for row in self._jobs.find(
                    {**_key(scope, stage), "state": {"$in": sorted(LIVE)}},
                    sort=[("seq", 1)],
                    session=session,
                )
            ]
            follow = next((j for j in live if j.state == "queued" and not j.frozen), None)
            into: Job | None = None
            if follow is not None:
                if target_offset > follow.target_offset:
                    follow = replace(follow, target_offset=target_offset)
                into = follow
            else:
                active = [j for j in live if j.frozen]
                cover = max(active, key=lambda j: j.target_offset) if active else None
                if cover is not None and cover.target_offset >= target_offset:
                    into = cover
            if into is not None:
                update: dict[str, Any] = {"$inc": {"enqueue_revision": 1}}
                if into.state == "queued" and not into.frozen:
                    update["$max"] = {"target_offset": into.target_offset}
                changed = self._jobs.update_one(
                    {
                        "_id": into.job_id,
                        "state": into.state,
                        "epoch": into.epoch,
                        "frozen": into.frozen,
                    },
                    update,
                    session=session,
                )
                if changed.matched_count != 1:
                    raise ValueError("covered job changed during admission")
            counter = self._counters.find_one_and_update(
                {"_id": "outbox_jobs"},
                {"$inc": {"value": 1}},
                upsert=True,
                return_document=ReturnDocument.AFTER,
                session=session,
            )
            assert counter is not None
            seq = int(counter["value"])
            if into is None:
                job = Job(
                    f"job-{seq}", seq, scope, stage, target_offset, "queued", now, payload=payload
                )
            else:
                job = Job(
                    f"job-{seq}",
                    seq,
                    scope,
                    stage,
                    into.target_offset,
                    "coalesced",
                    now,
                    coalesced_into=into.job_id,
                )
            self._jobs.insert_one(_job_doc(job), session=session)
            return job

        return self._transaction(body)

    def get_job(self, job_id: str) -> Job | None:
        row = self._jobs.find_one({"_id": job_id})
        return None if row is None else _doc_job(row)

    def put_job_if(
        self,
        job: Job,
        *,
        state: str,
        epoch: int,
        lease_live_at: Clock | None = None,
        lease_expired_at: Clock | None = None,
        lease_owner: str | None = None,
    ) -> bool:
        query: dict[str, Any] = {
            "_id": job.job_id,
            "state": state,
            "epoch": epoch,
            "target_offset": job.target_offset,
        }
        if lease_live_at is not None:
            query["lease_until"] = {"$gt": _ts(lease_live_at())}
        if lease_expired_at is not None:
            query["lease_until"] = {"$ne": None, "$lte": _ts(lease_expired_at())}
        if lease_owner is not None:
            query["lease_owner"] = lease_owner
        changed = self._jobs.replace_one(query, _job_doc(job))
        return bool(changed.matched_count == 1)

    def renew_if(self, job: Job, now: Clock, ttl: timedelta) -> Job | None:
        at = now()
        row = self._jobs.find_one_and_update(
            {
                "_id": job.job_id,
                "state": "running",
                "epoch": job.epoch,
                "lease_until": {"$gt": _ts(at)},
            },
            {"$max": {"lease_heartbeat_at": _ts(at), "lease_until": _ts(at + ttl)}},
            return_document=ReturnDocument.AFTER,
        )
        return (
            None
            if row is None
            else replace(
                job,
                lease_heartbeat_at=_dt(row["lease_heartbeat_at"]),
                lease_until=_dt(row["lease_until"]),
            )
        )

    def jobs(self) -> list[Job]:
        return [_doc_job(row) for row in self._jobs.find({}, sort=[("seq", 1)])]

    def live_jobs(self, scope: ScopeKey | None = None, stage: str | None = None) -> list[Job]:
        query: dict[str, Any] = {"state": {"$in": sorted(LIVE)}}
        if scope is not None:
            query.update(zip(("tenant", "owner", "owner_kind"), scope, strict=True))
        if stage is not None:
            query["stage"] = stage
        return [_doc_job(row) for row in self._jobs.find(query, sort=[("seq", 1)])]

    def expired_leases(self, now: datetime) -> list[Job]:
        return [
            _doc_job(row)
            for row in self._jobs.find(
                {"state": "running", "lease_until": {"$ne": None, "$lte": _ts(now)}},
                sort=[("seq", 1)],
            )
        ]

    def claimable(
        self,
        now: datetime,
        *,
        scope: ScopeKey | None = None,
        stage: str | None = None,
        exclude: ExcludeKeys = (),
    ) -> list[Job]:
        return ready_candidates(
            self.live_jobs(scope, stage), now, scope=scope, stage=stage, exclude=exclude
        )

    def claim_job(
        self,
        owner: str,
        now: datetime,
        until: datetime,
        *,
        scope: ScopeKey | None = None,
        stage: str | None = None,
        exclude: ExcludeKeys = (),
        job_id: str | None = None,
    ) -> Job | None:
        exclude_set = set(exclude)

        def body(session: ClientSession) -> Job | None:
            query: dict[str, Any] = {
                "state": "queued",
                "$or": [{"not_before": None}, {"not_before": {"$lte": _ts(now)}}],
            }
            if scope is not None:
                query.update(zip(("tenant", "owner", "owner_kind"), scope, strict=True))
            if stage is not None:
                query["stage"] = stage
            if job_id is not None:
                query["_id"] = job_id
            for row in self._jobs.find(query, sort=[("seq", 1)], session=session):
                job = _doc_job(row)
                if job.key in exclude_set:
                    continue
                if (
                    self._jobs.find_one(
                        {**_key(job.scope, job.stage), "state": "running"},
                        {"_id": 1},
                        session=session,
                    )
                    is not None
                ):
                    continue
                changed = self._jobs.find_one_and_update(
                    {"_id": job.job_id, "state": "queued", "epoch": job.epoch},
                    {
                        "$set": {
                            "state": "running",
                            "frozen": True,
                            "lease_owner": owner,
                            "lease_acquired_at": _ts(now),
                            "lease_heartbeat_at": _ts(now),
                            "lease_until": _ts(until),
                            "not_before": None,
                        },
                        "$inc": {"epoch": 1},
                    },
                    return_document=ReturnDocument.AFTER,
                    session=session,
                )
                if changed is None:
                    continue
                pkey = {**_scope(job.scope), "job_kind": job.stage}
                progress = self._progress.find_one(pkey, session=session)
                watermark = -1 if progress is None else int(progress["watermark"])
                target = max(
                    job.target_offset,
                    watermark,
                    -1
                    if progress is None or progress.get("target_offset") is None
                    else int(progress["target_offset"]),
                )
                self._progress.update_one(
                    pkey,
                    {
                        "$set": {"target_offset": target},
                        "$setOnInsert": {"watermark": -1, "holes": []},
                    },
                    upsert=True,
                    session=session,
                )
                return _doc_job(changed)
            return None

        for attempt in range(3):
            try:
                return self._transaction(body)
            except DuplicateKeyError:
                if attempt == 2:
                    return None
        return None

    def get_progress(self, key: tuple[ScopeKey, str]) -> Progress | None:
        scope, stage = key
        query = dict(zip(("tenant", "owner", "owner_kind"), scope, strict=True))
        row = self._progress.find_one({**query, "job_kind": stage})
        if row is None:
            return None
        return Progress(
            scope=OwnerScope.model_validate(query),
            job_kind=stage,
            watermark=int(row["watermark"]),
            target_offset=row.get("target_offset"),
            holes=[Hole.model_validate(h) for h in row.get("holes", [])],
        )

    def raise_target(self, scope: OwnerScope, stage: str, target: int) -> None:
        key = {**_scope(scope), "job_kind": stage}

        def body(session: ClientSession) -> None:
            row = self._progress.find_one(key, session=session)
            watermark = -1 if row is None else int(row["watermark"])
            self._progress.update_one(
                key,
                {
                    "$max": {"target_offset": max(target, watermark)},
                    "$setOnInsert": {"watermark": -1, "holes": []},
                },
                upsert=True,
                session=session,
            )

        self._transaction(body)

    def advance_if(
        self,
        job: Job,
        through: int,
        failed: Mapping[int, tuple[str, str | None]],
        *,
        finish: bool,
        now: Clock,
        replacement: Job | None = None,
        expired: bool = False,
        failure_range: tuple[str, str] | None = None,
    ) -> Progress | None:
        def body(session: ClientSession) -> Progress | None:
            row = self._jobs.find_one({"_id": job.job_id}, session=session)
            if row is None:
                return None
            current = _doc_job(row)
            if current.state != "running" or current.epoch != job.epoch:
                return None
            if current.lease_until is None or ((current.lease_until > now()) == expired):
                return None
            pkey = {**_scope(current.scope), "job_kind": current.stage}
            p_row = self._progress.find_one(pkey, session=session)
            prog = (
                Progress(scope=current.scope, job_kind=current.stage, watermark=-1)
                if p_row is None
                else Progress(
                    scope=current.scope,
                    job_kind=current.stage,
                    watermark=int(p_row["watermark"]),
                    target_offset=p_row.get("target_offset"),
                    holes=[Hole.model_validate(h) for h in p_row.get("holes", [])],
                )
            )
            additions = failed
            if failure_range is not None:
                reason, error = failure_range
                additions = {
                    off: (reason, error)
                    for off in range(prog.watermark + 1, current.target_offset + 1)
                }
            result = advanced_progress(
                prog,
                current,
                max(through, prog.watermark) if finish else through,
                additions,
                finish=finish,
            )
            query: dict[str, Any] = {
                "_id": current.job_id,
                "state": "running",
                "epoch": current.epoch,
                "lease_until": {"$ne": None, "$lte" if expired else "$gt": _ts(now())},
            }
            if replacement is None:
                changed = self._jobs.update_one(
                    query, {"$inc": {"fence_revision": 1}}, session=session
                )
            else:
                changed = self._jobs.replace_one(query, _job_doc(replacement), session=session)
            if changed.matched_count != 1:
                return None
            self._progress.update_one(
                pkey,
                {
                    "$set": {
                        "watermark": result.watermark,
                        "target_offset": result.target_offset,
                        "holes": [h.model_dump(mode="json") for h in result.holes],
                    }
                },
                upsert=True,
                session=session,
            )
            return result

        return self._transaction(body)

    def update_hole(
        self,
        scope: OwnerScope,
        stage: str,
        offset: int,
        fn: Callable[[Hole], Hole | None],
    ) -> None:
        key = {**_scope(scope), "job_kind": stage}

        def body(session: ClientSession) -> None:
            row = self._progress.find_one(key, session=session)
            if row is None:
                raise KeyError(f"no hole at offset {offset}")
            prog = Progress(
                scope=scope,
                job_kind=stage,
                watermark=int(row["watermark"]),
                target_offset=row.get("target_offset"),
                holes=[Hole.model_validate(h) for h in row.get("holes", [])],
            )
            result = updated_holes(prog, offset, fn)
            self._progress.update_one(
                key,
                {"$set": {"holes": [h.model_dump(mode="json") for h in result.holes]}},
                session=session,
            )

        self._transaction(body)

    def append_log(self, event: FenceEvent) -> None:
        self._log.insert_one(
            {
                "at": _ts(event.at),
                "job_id": event.job_id,
                "op": event.op,
                "presented_epoch": event.presented_epoch,
                "current_epoch": event.current_epoch,
                "state": event.state,
                "reason": event.reason,
            }
        )
        tap.event(
            "runtime.outbox.fence_refused",
            job_id=event.job_id,
            op=event.op,
            presented_epoch=event.presented_epoch,
            current_epoch=event.current_epoch,
            state=event.state,
            reason=event.reason.replace(" ", "_"),
        )

    def log(self) -> list[FenceEvent]:
        return [
            FenceEvent(
                at=_dt(row["at"]) or datetime.now(UTC),
                job_id=row["job_id"],
                op=row["op"],
                presented_epoch=int(row["presented_epoch"]),
                current_epoch=row.get("current_epoch"),
                state=row.get("state"),
                reason=row["reason"],
            )
            for row in self._log.find({}, sort=[("_id", 1)])
        ]

    def _item_counter(self, scope: OwnerScope, stage: str) -> dict[str, Any]:
        return {"outbox": True, **_key(scope, stage)}

    def _fence(self, session: ClientSession, scope: OwnerScope, stage: str) -> None:
        """Reserve a shared write document before source, item, and effect reads."""
        self._counters.update_one(
            {"_id": {"outbox_fence": True, **_key(scope, stage)}},
            {"$inc": {"revision": 1}},
            upsert=True,
            session=session,
        )

    def _put_item_tx(
        self,
        session: ClientSession,
        scope: OwnerScope,
        stage: str,
        payload: dict[str, Any],
        at: datetime,
        *,
        floor: int = -1,
        staging_id: str | None = None,
    ) -> int:
        counter_key = self._item_counter(scope, stage)
        if floor >= 0:
            self._counters.update_one(
                {"_id": counter_key},
                {"$max": {"value": floor + 1}},
                upsert=True,
                session=session,
            )
        counter = self._counters.find_one_and_update(
            {"_id": counter_key},
            {"$inc": {"value": 1}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
            session=session,
        )
        assert counter is not None
        offset = int(counter["value"]) - 1
        row: dict[str, Any] = {
            **_key(scope, stage),
            "offset": offset,
            "payload": json.dumps(payload, default=str),
            "created_at": _ts(at),
        }
        if staging_id is not None:
            row["staging_id"] = staging_id
        self._items.insert_one(row, session=session)
        return offset

    def put_item(self, scope: OwnerScope, stage: str, payload: dict[str, Any], at: datetime) -> int:
        return self._transaction(
            lambda session: self._put_item_tx(session, scope, stage, payload, at)
        )

    def _sanitize_staged(
        self, session: ClientSession, scope: OwnerScope, stage: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        ids = payload.get("record_ids")
        if not isinstance(ids, list) or not ids:
            return payload
        erased = {
            row["record_id"]
            for row in self._sources.find(
                {**_key(scope, stage), "record_id": {"$in": ids}, "active": False},
                {"record_id": 1},
                session=session,
            )
        }
        if not erased:
            return payload
        kept = {**payload, "record_ids": [rid for rid in ids if rid not in erased]}
        for field in ("source_snapshots", "survivor_sources"):
            sources = payload.get(field)
            if isinstance(sources, list):
                kept[field] = [
                    source
                    for source in sources
                    if isinstance(source, dict) and source.get("record_id") not in erased
                ]
        if not kept["record_ids"]:
            kept["kind"] = "empty"
        return kept

    def stage_items(
        self, scope: OwnerScope, stage: str, payloads: Sequence[dict[str, Any]], at: datetime
    ) -> None:
        held_stage = f"{stage}.staged"

        def body(session: ClientSession) -> None:
            self._fence(session, scope, stage)
            for payload in payloads:
                staging_id = str(payload["_staging_id"])
                existing = self._items.find_one(
                    {**_key(scope, held_stage), "staging_id": staging_id},
                    {"_id": 1},
                    session=session,
                )
                if existing is not None:
                    continue
                safe = self._sanitize_staged(session, scope, stage, payload)
                self._put_item_tx(session, scope, held_stage, safe, at, staging_id=staging_id)

        self._transaction(body)

    def promote_staged(
        self,
        scope: OwnerScope,
        stage: str,
        staged_offset: int,
        at: datetime,
        underived: bool = False,
    ) -> int | None:
        held_stage = f"{stage}.staged"
        key = {**_key(scope, held_stage), "offset": staged_offset}

        def body(session: ClientSession) -> int | None:
            self._fence(session, scope, stage)
            row = self._items.find_one(key, session=session)
            if row is None:
                return None
            payload = dict(json.loads(row["payload"]))
            if "_promoted_offset" in payload:
                return int(payload["_promoted_offset"])
            payload = self._sanitize_staged(session, scope, stage, payload)
            if underived:
                payload["_underived"] = True
            if payload.get("kind") == "empty":
                offset = -1
            else:
                latest_item = self._items.find_one(
                    _key(scope, stage),
                    {"offset": 1},
                    sort=[("offset", -1)],
                    session=session,
                )
                progress = self._progress.find_one(
                    {**_scope(scope), "job_kind": stage},
                    session=session,
                )
                latest_job = self._jobs.find_one(
                    _key(scope, stage),
                    {"target_offset": 1},
                    sort=[("target_offset", -1)],
                    session=session,
                )
                floor = max(
                    -1 if latest_item is None else int(latest_item["offset"]),
                    -1 if progress is None else int(progress["watermark"]),
                    -1
                    if progress is None or progress.get("target_offset") is None
                    else int(progress["target_offset"]),
                    -1 if latest_job is None else int(latest_job["target_offset"]),
                )
                offset = self._put_item_tx(session, scope, stage, payload, at, floor=floor)
            payload["_promoted_offset"] = offset
            self._items.update_one(
                key, {"$set": {"payload": json.dumps(payload, default=str)}}, session=session
            )
            return offset

        return self._transaction(body)

    def prune_promoted_staged(self, scope: OwnerScope, stage: str, through: int) -> int:
        held_stage = f"{stage}.staged"

        def body(session: ClientSession) -> int:
            removed = 0
            for row in self._items.find(_key(scope, held_stage), session=session):
                payload = json.loads(row["payload"])
                promoted = payload.get("_promoted_offset")
                if promoted is None or int(promoted) > through:
                    continue
                ids = payload.get("record_ids")
                if (
                    isinstance(ids, list)
                    and ids
                    and self._draft.find_one(
                        {**_key(scope, stage), "record_id": {"$in": ids}},
                        {"_id": 1},
                        session=session,
                    )
                    is not None
                ):
                    continue
                removed += self._items.delete_one(
                    {"_id": row["_id"]}, session=session
                ).deleted_count
            return removed

        return self._transaction(body)

    def get_item(self, scope: OwnerScope, stage: str, offset: int) -> dict[str, Any] | None:
        row = self._items.find_one({**_key(scope, stage), "offset": offset})
        return None if row is None else dict(json.loads(row["payload"]))

    def last_offset(self, scope: OwnerScope, stage: str) -> int:
        row = self._items.find_one(_key(scope, stage), {"offset": 1}, sort=[("offset", -1)])
        return -1 if row is None else int(row["offset"])

    def items_after(
        self, scope: OwnerScope, stage: str, after: int
    ) -> list[tuple[int, dict[str, Any]]]:
        return [
            (int(row["offset"]), dict(json.loads(row["payload"])))
            for row in self._items.find(
                {**_key(scope, stage), "offset": {"$gt": after}},
                sort=[("offset", 1)],
            )
        ]

    def item_scopes(self, stage: str) -> list[OwnerScope]:
        return [
            OwnerScope(
                tenant=row["_id"]["tenant"],
                owner=row["_id"]["owner"],
                owner_kind=row["_id"]["owner_kind"],
            )
            for row in self._items.aggregate(
                [
                    {"$match": {"stage": stage}},
                    {
                        "$group": {
                            "_id": {
                                "tenant": "$tenant",
                                "owner": "$owner",
                                "owner_kind": "$owner_kind",
                            }
                        }
                    },
                ]
            )
        ]

    def set_item(self, scope: OwnerScope, stage: str, offset: int, payload: dict[str, Any]) -> None:
        self._items.update_one(
            {**_key(scope, stage), "offset": offset},
            {"$set": {"payload": json.dumps(payload, default=str)}},
        )

    def put_draft(
        self, scope: OwnerScope, stage: str, payload: dict[str, Any] | None, at: datetime
    ) -> None:
        def body(session: ClientSession) -> None:
            self._draft.delete_many(_key(scope, stage), session=session)
            if not payload:
                return
            shared = {k: v for k, v in payload.items() if k != "turns"}
            for turn in payload.get("turns", []):
                row = {**shared, **turn}
                self._draft.insert_one(
                    {
                        **_key(scope, stage),
                        "window_key": str(row["window_key"]),
                        "record_id": str(row["record_id"]),
                        "payload": json.dumps(row, default=str),
                        "updated_at": _ts(at),
                    },
                    session=session,
                )

        self._transaction(body)

    def update_draft(
        self,
        scope: OwnerScope,
        stage: str,
        upsert: Sequence[dict[str, Any]],
        remove: Sequence[tuple[str, str]],
        at: datetime,
    ) -> int:
        def body(session: ClientSession) -> int:
            written = 0
            for window_key, record_id in remove:
                self._draft.delete_one(
                    {**_key(scope, stage), "window_key": window_key, "record_id": record_id},
                    session=session,
                )
            for row in upsert:
                encoded = json.dumps(row, default=str)
                written += len(encoded)
                self._draft.update_one(
                    {
                        **_key(scope, stage),
                        "window_key": str(row["window_key"]),
                        "record_id": str(row["record_id"]),
                    },
                    {"$set": {"payload": encoded, "updated_at": _ts(at)}},
                    upsert=True,
                    session=session,
                )
            return written

        return self._transaction(body)

    def delete_draft_record(self, scope: OwnerScope, stage: str, record_id: str) -> int:
        return int(
            self._draft.delete_many({**_key(scope, stage), "record_id": record_id}).deleted_count
        )

    def draft_has_record(self, scope: OwnerScope, stage: str, record_id: str) -> bool:
        return (
            self._draft.find_one({**_key(scope, stage), "record_id": record_id}, {"_id": 1})
            is not None
        )

    def get_draft(self, scope: OwnerScope, stage: str) -> dict[str, Any] | None:
        rows = list(self._draft.find(_key(scope, stage), sort=[("updated_at", 1)]))
        if not rows:
            return None
        turns = [dict(json.loads(row["payload"])) for row in rows]
        turns.sort(key=lambda turn: int(turn.get("seq") or 0))
        revisions = {turn.pop("policy_revision", None) for turn in turns}
        return {
            "policy_revision": revisions.pop() if len(revisions) == 1 else None,
            "turns": turns,
        }

    def _source_query(self, scope: OwnerScope, stage: str, record_id: str) -> dict[str, Any]:
        return {**_key(scope, stage), "record_id": record_id}

    @staticmethod
    def _source_matches(
        row: dict[str, Any] | None, source: dict[str, Any], scope: OwnerScope
    ) -> bool:
        return bool(
            row is not None
            and source.get("namespace") == scope.owner
            and row.get("active") is True
            and row.get("source_id") == source.get("source_id")
            and int(row.get("source_version", -1)) == int(source.get("source_version", -2))
            and row.get("content_hash") == source.get("content_hash")
            and int(row.get("erasure_generation", -1)) == int(source.get("erasure_generation", 0))
        )

    def _sources_current(
        self,
        session: ClientSession,
        scope: OwnerScope,
        stage: str,
        sources: Sequence[dict[str, Any]],
    ) -> bool:
        for source in sorted(sources, key=lambda item: str(item.get("record_id"))):
            row = self._sources.find_one(
                self._source_query(scope, stage, str(source.get("record_id"))),
                session=session,
            )
            if not self._source_matches(row, source, scope):
                return False
        return True

    def _lease_live(self, session: ClientSession, job_id: str, epoch: int, at: datetime) -> bool:
        # A snapshot read alone can race a job completion or lease steal. This
        # conditional write conflicts with every competing job transition, like
        # SQL's SELECT FOR UPDATE on the lease row.
        row = self._jobs.find_one_and_update(
            {"_id": job_id, "state": "running", "epoch": epoch, "lease_until": {"$gt": _ts(at)}},
            {"$inc": {"fence_revision": 1}},
            return_document=ReturnDocument.AFTER,
            session=session,
        )
        return row is not None

    @staticmethod
    def _identity_sources(row: dict[str, Any]) -> list[dict[str, Any]] | None:
        try:
            identity = json.loads(row["identity"])
            sources = identity.get("sources", [])
        except (KeyError, AttributeError, TypeError, ValueError):
            return None
        if not isinstance(sources, list):
            return None
        return [source for source in sources if isinstance(source, dict) and "record_id" in source]

    def _delete_source_effects(
        self, session: ClientSession, scope: OwnerScope, stage: str, record_id: str
    ) -> None:
        stale: list[Any] = []
        for effect in self._effects.find(_key(scope, stage), session=session):
            sources = self._identity_sources(effect)
            if sources is None or any(source.get("record_id") == record_id for source in sources):
                stale.append(effect["_id"])
        if stale:
            self._effects.delete_many({"_id": {"$in": stale}}, session=session)

    def mark_sources(
        self, scope: OwnerScope, stage: str, sources: Sequence[dict[str, Any]], at: datetime
    ) -> list[str]:
        def body(session: ClientSession) -> list[str]:
            self._fence(session, scope, stage)
            refused: list[str] = []
            for source in sorted(sources, key=lambda item: str(item["record_id"])):
                record_id = str(source["record_id"])
                key = self._source_query(scope, stage, record_id)
                old = self._sources.find_one(key, session=session)
                values = {
                    "source_id": str(source.get("source_id") or record_id),
                    "source_version": int(source["source_version"]),
                    "content_hash": str(source["content_hash"]),
                    "active": True,
                    "accepted_at": _ts(at),
                }
                if old is None:
                    self._sources.insert_one(
                        {**key, "erasure_generation": 0, **values}, session=session
                    )
                    continue
                presented = source.get("erasure_generation")
                generation = int(old["erasure_generation"])
                if (not old["active"] and presented is None) or (
                    presented is not None and int(presented) != generation
                ):
                    refused.append(record_id)
                    continue
                if (
                    int(old["source_version"]) != values["source_version"]
                    or old["content_hash"] != values["content_hash"]
                    or not old["active"]
                ):
                    self._delete_source_effects(session, scope, stage, record_id)
                self._sources.update_one(key, {"$set": values}, session=session)
            return refused

        refused = self._transaction(body)
        if refused:
            tap.event("runtime.outbox.source_refused", stage=stage, refused=len(refused))
        return refused

    def source_snapshots(
        self, scope: OwnerScope, stage: str, record_ids: Sequence[str]
    ) -> list[dict[str, Any]]:
        def body(session: ClientSession) -> list[dict[str, Any]]:
            snapshots: list[dict[str, Any]] = []
            for record_id in dict.fromkeys(record_ids):
                row = self._sources.find_one(
                    self._source_query(scope, stage, record_id), session=session
                )
                if row is None or not row["active"]:
                    return []
                snapshots.append(
                    {
                        "namespace": scope.owner,
                        "record_id": row["record_id"],
                        "source_id": row["source_id"],
                        "source_version": row["source_version"],
                        "content_hash": row["content_hash"],
                        "erasure_generation": row["erasure_generation"],
                    }
                )
            return snapshots

        return self._transaction(body)

    def erased_sources(self, scope: OwnerScope, stage: str, record_ids: Sequence[str]) -> list[str]:
        return [
            record_id
            for record_id in dict.fromkeys(record_ids)
            if self._sources.find_one(
                {**self._source_query(scope, stage, record_id), "active": False}
            )
            is not None
        ]

    def has_source(self, scope: OwnerScope, stage: str, record_id: str) -> bool:
        return (
            self._sources.find_one(
                {**self._source_query(scope, stage, record_id), "active": True}, {"_id": 1}
            )
            is not None
        )

    def _scrub_window_items(
        self, session: ClientSession, scope: OwnerScope, record_id: str
    ) -> set[int]:
        rewritten: set[int] = set()
        for row in self._items.find(
            {**_scope(scope), "stage": {"$in": ["window", "window.staged"]}}, session=session
        ):
            try:
                payload = dict(json.loads(row["payload"]))
            except (TypeError, ValueError):
                payload = {"kind": "empty", "record_ids": []}
                self._items.update_one(
                    {"_id": row["_id"]}, {"$set": {"payload": json.dumps(payload)}}, session=session
                )
                if row["stage"] == "window":
                    rewritten.add(int(row["offset"]))
                continue
            ids = payload.get("record_ids")
            survivors = payload.get("survivor_sources")
            survivor_ids = (
                [source.get("record_id") for source in survivors if isinstance(source, dict)]
                if isinstance(survivors, list)
                else []
            )
            if (
                record_id not in (ids if isinstance(ids, list) else ())
                and record_id not in survivor_ids
            ):
                continue
            kept = [value for value in ids if value != record_id] if isinstance(ids, list) else []
            if not kept:
                payload = {**payload, "kind": "empty", "record_ids": [], "source_snapshots": []}
            else:
                payload["record_ids"] = kept
                for field in ("survivor_sources", "source_snapshots"):
                    field_sources = payload.get(field)
                    if isinstance(field_sources, list):
                        payload[field] = [
                            source
                            for source in field_sources
                            if isinstance(source, dict) and source.get("record_id") != record_id
                        ]
            self._items.update_one(
                {"_id": row["_id"]},
                {"$set": {"payload": json.dumps(payload, default=str)}},
                session=session,
            )
            if row["stage"] == "window":
                rewritten.add(int(row["offset"]))
        return rewritten

    def _reopen_source_missing_holes(
        self, session: ClientSession, scope: OwnerScope, rewritten: set[int]
    ) -> None:
        if not rewritten:
            return
        key = {**_scope(scope), "job_kind": "window"}
        row = self._progress.find_one(key, session=session)
        if row is None:
            return
        holes = row.get("holes", [])
        changed = False
        for hole in holes:
            if (
                int(hole.get("offset", -1)) in rewritten
                and hole.get("reason") == "source_missing"
                and not hole.get("waived", False)
            ):
                hole.update(reason="raised", attempts=0, last_error="reopened: item rewritten")
                changed = True
        if changed:
            self._progress.update_one(
                {"_id": row["_id"]}, {"$set": {"holes": holes}}, session=session
            )

    def _queue_window_survivors(
        self, session: ClientSession, scope: OwnerScope, record_id: str
    ) -> None:
        groups: dict[
            tuple[int, str], tuple[list[str], list[dict[str, Any]], dict[str, Any] | None]
        ] = {}
        for effect in self._effects.find(_key(scope, "window"), session=session):
            try:
                identity = json.loads(effect["identity"])
                sources = identity.get("sources", [])
            except (AttributeError, TypeError, ValueError):
                continue
            if not isinstance(sources, list):
                continue
            source_key = json.dumps(sources, sort_keys=True, separators=(",", ":"))
            key = (int(effect["item_offset"]), source_key)
            try:
                artifact = (
                    json.loads(effect["artifact"]) if effect.get("artifact") is not None else None
                )
            except (TypeError, ValueError):
                artifact = None
            context = artifact.get("window_context") if isinstance(artifact, dict) else None
            states, grouped, old_context = groups.setdefault(
                key, ([], sources, context if isinstance(context, dict) else None)
            )
            states.append(str(effect["state"]))
            if old_context is None and isinstance(context, dict):
                groups[key] = (states, grouped, context)
        pending: list[tuple[int, dict[str, Any]]] = []
        for (offset, _), (states, sources, context) in groups.items():
            if not states or any(state != "complete" for state in states):
                continue
            if not any(
                isinstance(source, dict) and source.get("record_id") == record_id
                for source in sources
            ):
                continue
            item = self._items.find_one(
                {**_key(scope, "window"), "offset": offset}, session=session
            )
            try:
                payload = (
                    dict(json.loads(item["payload"]))
                    if item is not None
                    else _compacted_window_payload(context)
                )
            except (TypeError, ValueError):
                payload = _compacted_window_payload(context)
            if payload.get("kind") == "window":
                values = {
                    key: payload.get(key)
                    for key in ("window_key", "reason", "session", "conversation_id")
                }
                if _window_context_value(values) is None:
                    payload = _compacted_window_payload(context)
            if payload.get("kind") not in ("window", "window_context_missing"):
                continue
            ids = payload.get("record_ids")
            original = (
                [item for item in ids if isinstance(item, str)]
                if isinstance(ids, list)
                else [source.get("record_id") for source in sources if isinstance(source, dict)]
            )
            live: dict[str, dict[str, Any]] = {}
            for source in sources:
                if not isinstance(source, dict):
                    continue
                source_id = source.get("record_id")
                if not isinstance(source_id, str) or source_id == record_id:
                    continue
                row = self._sources.find_one(
                    {**self._source_query(scope, "window", source_id), "active": True},
                    session=session,
                )
                if row is not None:
                    live[source_id] = {
                        "record_id": source_id,
                        "source_id": row["source_id"],
                        "source_version": int(row["source_version"]),
                        "content_hash": row["content_hash"],
                        "erasure_generation": int(row["erasure_generation"]),
                    }
            ordered = [live[source_id] for source_id in original if source_id in live]
            if ordered:
                pending.append(
                    (
                        offset,
                        {
                            **payload,
                            "record_ids": [source["record_id"] for source in ordered],
                            "survivor_sources": ordered,
                        },
                    )
                )
        if not pending:
            return
        latest = self._items.find_one(
            _key(scope, "window"), {"offset": 1}, sort=[("offset", -1)], session=session
        )
        progress = self._progress.find_one({**_scope(scope), "job_kind": "window"}, session=session)
        job = self._jobs.find_one(
            _key(scope, "window"),
            {"target_offset": 1},
            sort=[("target_offset", -1)],
            session=session,
        )
        floor = max(
            -1 if latest is None else int(latest["offset"]),
            -1 if progress is None else int(progress["watermark"]),
            -1
            if progress is None or progress.get("target_offset") is None
            else int(progress["target_offset"]),
            -1 if job is None else int(job["target_offset"]),
        )
        for _, payload in sorted(pending, key=lambda pair: pair[0]):
            floor = self._put_item_tx(
                session, scope, "window", payload, datetime.now(UTC), floor=floor
            )

    def erase_source(self, scope: OwnerScope, stage: str, record_id: str) -> bool:
        key = self._source_query(scope, stage, record_id)

        def body(session: ClientSession) -> bool:
            self._fence(session, scope, stage)
            row = self._sources.find_one(key, session=session)
            if row is None:
                if stage == "window":
                    self._sources.insert_one(
                        {
                            **key,
                            "source_id": record_id,
                            "source_version": 0,
                            "content_hash": "",
                            "erasure_generation": 1,
                            "active": False,
                            "accepted_at": _ts(datetime.now(UTC)),
                        },
                        session=session,
                    )
                    rewritten = self._scrub_window_items(session, scope, record_id)
                    self._reopen_source_missing_holes(session, scope, rewritten)
                return False
            if stage == "window":
                self._queue_window_survivors(session, scope, record_id)
            self._sources.update_one(
                {"_id": row["_id"]},
                {"$inc": {"erasure_generation": 1}, "$set": {"active": False}},
                session=session,
            )
            if stage == "window":
                rewritten = self._scrub_window_items(session, scope, record_id)
                self._reopen_source_missing_holes(session, scope, rewritten)
            self._delete_source_effects(session, scope, stage, record_id)
            return True

        return self._transaction(body)

    def authorize_effects(
        self,
        *,
        job_id: str,
        epoch: int,
        scope: OwnerScope,
        stage: str,
        offset: int,
        effects: Sequence[dict[str, Any]],
        sources: Sequence[dict[str, Any]],
        at: datetime,
    ) -> EffectFence:
        def body(session: ClientSession) -> EffectFence:
            self._fence(session, scope, stage)
            lease_ok = self._lease_live(session, job_id, epoch, at)
            if not self._sources_current(session, scope, stage, sources):
                return EffectFence.STALE_SOURCE
            if not lease_ok:
                return EffectFence.STALE_LEASE
            existing: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
            for effect in effects:
                row = self._effects.find_one({"effect_id": effect["effect_id"]}, session=session)
                if row is not None:
                    identity = json.dumps(effect["identity"], sort_keys=True, default=str)
                    if row["identity"] != identity:
                        raise ValueError("effect replay identity differs from persisted identity")
                    if (
                        row["state"] == "authorized"
                        and row["job_id"] == job_id
                        and int(row["epoch"]) == epoch
                    ):
                        return EffectFence.BUSY
                existing.append((effect, row))
            done = [row is not None and row["state"] == "complete" for _, row in existing]
            if all(done):
                return EffectFence.COMPLETE
            if any(done):
                return EffectFence.REPLAY_DIVERGED
            for effect, row in existing:
                fields = {
                    "job_id": job_id,
                    "epoch": epoch,
                    "state": "authorized",
                    "failure": None,
                    "committed_at": _ts(at),
                }
                if row is None:
                    self._effects.insert_one(
                        {
                            "effect_id": effect["effect_id"],
                            **fields,
                            **_key(scope, stage),
                            "item_offset": offset,
                            "layer": effect["layer"],
                            "result_count": 0,
                            "artifact": None,
                            "identity": json.dumps(effect["identity"], sort_keys=True, default=str),
                        },
                        session=session,
                    )
                else:
                    self._effects.update_one({"_id": row["_id"]}, {"$set": fields}, session=session)
            return EffectFence.AUTHORIZED

        return self._transaction(body)

    def finalize_effects(
        self,
        *,
        job_id: str,
        epoch: int,
        effects: Sequence[dict[str, Any]],
        failure: dict[str, Any] | None,
        at: datetime,
    ) -> EffectFence:
        artifacts = {str(effect["effect_id"]): _effect_artifact_json(effect) for effect in effects}

        def body(session: ClientSession) -> EffectFence:
            if effects:
                first = self._effects.find_one(
                    {"effect_id": effects[0]["effect_id"]}, session=session
                )
                if first is None:
                    return EffectFence.STALE_SOURCE
                first_scope = OwnerScope(
                    tenant=first["tenant"], owner=first["owner"], owner_kind=first["owner_kind"]
                )
                self._fence(session, first_scope, first["stage"])
            lease_ok = self._lease_live(session, job_id, epoch, at)
            rows: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for effect in effects:
                row = self._effects.find_one({"effect_id": effect["effect_id"]}, session=session)
                if row is None:
                    return EffectFence.STALE_SOURCE
                sources = self._identity_sources(row)
                if sources is None:
                    return EffectFence.STALE_SOURCE
                scope = OwnerScope(
                    tenant=row["tenant"], owner=row["owner"], owner_kind=row["owner_kind"]
                )
                if not self._sources_current(session, scope, row["stage"], sources):
                    return EffectFence.STALE_SOURCE
                rows.append((effect, row))
            if not lease_ok:
                return EffectFence.STALE_LEASE
            for effect, row in rows:
                if (
                    row["job_id"] != job_id
                    or int(row["epoch"]) != epoch
                    or row["identity"]
                    != json.dumps(effect["identity"], sort_keys=True, default=str)
                ):
                    return EffectFence.STALE_LEASE
                artifact = artifacts[str(effect["effect_id"])]
                if row["state"] == "complete" and (
                    int(row["result_count"]) != int(effect["count"]) or row["artifact"] != artifact
                ):
                    return EffectFence.REPLAY_DIVERGED
            for effect, row in rows:
                if row["state"] != "complete":
                    self._effects.update_one(
                        {"_id": row["_id"]},
                        {
                            "$set": {
                                "job_id": job_id,
                                "epoch": epoch,
                                "state": "failed" if failure is not None else "complete",
                                "result_count": int(effect["count"]),
                                "failure": None
                                if failure is None
                                else json.dumps(failure, sort_keys=True),
                                "artifact": artifacts[str(effect["effect_id"])],
                                "committed_at": _ts(at),
                            }
                        },
                        session=session,
                    )
            return EffectFence.OK

        return self._transaction(body)

    def effect_status(self, scope: OwnerScope) -> list[dict[str, Any]]:
        return [
            {
                "effect_id": row["effect_id"],
                "job_id": row["job_id"],
                "epoch": row["epoch"],
                "stage": row["stage"],
                "offset": row["item_offset"],
                "layer": row["layer"],
                "state": row["state"],
                "count": row["result_count"],
                "failure": None if row.get("failure") is None else json.loads(row["failure"]),
                "artifact": None if row.get("artifact") is None else json.loads(row["artifact"]),
                "identity": json.loads(row["identity"]),
                "committed_at": row["committed_at"],
            }
            for row in self._effects.find(
                _scope(scope), sort=[("committed_at", 1), ("effect_id", 1)]
            )
        ]

    def completed_effects_for_item(
        self,
        scope: OwnerScope,
        stage: str,
        offset: int,
        sources: Sequence[dict[str, Any]],
    ) -> list[dict[str, Any]] | None:
        """Read a wholly COMPLETE receipt under the current Mongo source fence."""

        def body(session: ClientSession) -> list[dict[str, Any]] | None:
            if not self._sources_current(session, scope, stage, sources):
                return None
            rows = list(
                self._effects.find({**_key(scope, stage), "item_offset": offset}, session=session)
            )
            values = [
                {
                    "effect_id": row["effect_id"],
                    "job_id": row["job_id"],
                    "epoch": int(row["epoch"]),
                    "stage": row["stage"],
                    "offset": row["item_offset"],
                    "layer": row["layer"],
                    "state": row["state"],
                    "count": row["result_count"],
                    "artifact": None
                    if row.get("artifact") is None
                    else json.loads(row["artifact"]),
                    "identity": json.loads(row["identity"]),
                    "committed_at": row["committed_at"],
                }
                for row in rows
            ]
            return _completed_effect_receipt(values, sources)

        return self._transaction(body)

    def item_created_at(self, scope: OwnerScope, stage: str, offset: int) -> datetime | None:
        row = self._items.find_one({**_key(scope, stage), "offset": offset}, {"created_at": 1})
        return None if row is None else _dt(row["created_at"])

    def backlog(
        self, scope: OwnerScope | None = None, stage: str | None = None
    ) -> tuple[int, datetime | None]:
        match: dict[str, Any] = {} if scope is None else _scope(scope)
        if stage is not None:
            match["stage"] = stage
        pipeline: list[dict[str, Any]] = [
            {"$match": match},
            {
                "$lookup": {
                    "from": self._prefix + "outbox_progress",
                    "let": {
                        "tenant": "$tenant",
                        "owner": "$owner",
                        "kind": "$owner_kind",
                        "stage": "$stage",
                    },
                    "pipeline": [
                        {
                            "$match": {
                                "$expr": {
                                    "$and": [
                                        {"$eq": ["$tenant", "$$tenant"]},
                                        {"$eq": ["$owner", "$$owner"]},
                                        {"$eq": ["$owner_kind", "$$kind"]},
                                        {"$eq": ["$job_kind", "$$stage"]},
                                    ]
                                }
                            }
                        },
                        {"$project": {"watermark": 1}},
                    ],
                    "as": "progress",
                }
            },
            {
                "$set": {
                    "mark": {
                        "$ifNull": [
                            {"$arrayElemAt": ["$progress.watermark", 0]},
                            -1,
                        ]
                    }
                }
            },
            {"$match": {"$expr": {"$gt": ["$offset", "$mark"]}}},
            {"$group": {"_id": None, "count": {"$sum": 1}, "oldest": {"$min": "$created_at"}}},
        ]
        rows = list(self._items.aggregate(pipeline))
        return (0, None) if not rows else (int(rows[0]["count"]), _dt(rows[0]["oldest"]))

    def live_scopes(self) -> list[tuple[OwnerScope, str]]:
        seen: dict[tuple[ScopeKey, str], tuple[OwnerScope, str]] = {}
        for job in self.live_jobs():
            seen.setdefault((scope_key(job.scope), job.stage), (job.scope, job.stage))
        return list(seen.values())

    def prune_items(self, scope: OwnerScope, stage: str, through: int) -> int:
        return int(
            self._items.delete_many(
                {**_key(scope, stage), "offset": {"$lte": through}}
            ).deleted_count
        )

    def hole_scopes(self, stage: str) -> list[OwnerScope]:
        return [
            OwnerScope(tenant=row["tenant"], owner=row["owner"], owner_kind=row["owner_kind"])
            for row in self._progress.find({"job_kind": stage, "holes": {"$ne": []}})
        ]

    def prune_finished(self, scope: OwnerScope, stage: str, keep: int) -> int:
        if keep < 0:
            raise ValueError("keep must be >= 0")

        def body(session: ClientSession) -> int:
            progress = self._progress.find_one(
                {**_scope(scope), "job_kind": stage}, session=session
            )
            if progress is None:
                return 0
            finished = list(
                self._jobs.find(
                    {**_key(scope, stage), "state": {"$in": list(TERMINAL)}},
                    session=session,
                    sort=[("seq", -1)],
                )
            )
            if len(finished) <= keep:
                return 0
            cutoff = int(finished[keep]["seq"])
            top = self._jobs.find_one({}, {"seq": 1}, session=session, sort=[("seq", -1)])
            held: set[int] = set()
            for hole in progress.get("holes", []):
                if hole.get("waived"):
                    continue
                covering = [
                    int(job["target_offset"])
                    for job in finished
                    if job["state"] != "coalesced"
                    and int(job["target_offset"]) >= int(hole["offset"])
                ]
                if covering:
                    held.add(min(covering))
            ids = [
                job["_id"]
                for job in finished
                if int(job["seq"]) <= cutoff
                and (top is None or int(job["seq"]) < int(top["seq"]))
                and int(job["target_offset"]) <= int(progress["watermark"])
                and int(job["target_offset"]) not in held
            ]
            if not ids:
                return 0
            return int(self._jobs.delete_many({"_id": {"$in": ids}}, session=session).deleted_count)

        return self._transaction(body)
