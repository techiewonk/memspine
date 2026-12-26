"""Change plans, operations and fences in the SQL database."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from memspine.providers.changes.models import (
    _TRANSITIONS,
    ActiveChangeExists,
    ChangeConflict,
    ChangePlan,
    ChangeResult,
    ChangeStatus,
    IncompleteChangeSource,
    OperationCheckpoint,
    OperationRecord,
    StaleChangePlan,
    UnsupportedChangeStrategy,
)
from memspine.providers.recovery import (
    CleanupFenceRecoveryReceipt,
    CleanupFenceRecoveryRequest,
    CleanupQuiescenceProof,
)
from memspine.services.storage.provider_tables import (
    _cleanup_fence_recoveries,
    _fences,
    _operations,
    _plans,
)
from memspine.services.storage.sqlite.schema import metadata as _metadata


def _assert_recovery_proof(
    request: CleanupFenceRecoveryRequest,
    proof: CleanupQuiescenceProof,
    now: datetime,
) -> None:
    if now.tzinfo is None:
        raise ValueError("recovery clock must return a timezone-aware timestamp")
    if (
        proof.deployment_id != request.deployment_id
        or proof.operation_id != request.operation_id
        or proof.operation_revision != request.expected_operation_revision
        or proof.fence_epoch != request.expected_fence_epoch
        or proof.evidence_reference != request.evidence_reference
    ):
        raise ChangeConflict("application quiescence proof does not bind the requested state")
    if proof.issued_at > now or proof.expires_at <= now:
        raise StaleChangePlan("application quiescence proof is not currently valid")


class SqlChangeStore:
    """SQLAlchemy Core repository for plans, operations and deployment fences.

    ``create_schema`` is explicit for isolated environments and tests. Production
    installs these tables through its reviewed SQL migration before use.
    """

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def create_schema(self) -> None:
        async with self._engine.begin() as connection:
            await connection.run_sync(_metadata.create_all)

    async def save_plan(self, plan: ChangePlan) -> None:
        async with self._engine.begin() as connection:
            exists = await connection.scalar(
                select(_plans.c.plan_id).where(_plans.c.plan_id == plan.plan_id)
            )
            if exists is not None:
                raise ChangeConflict(f"plan {plan.plan_id!r} already exists")
            await connection.execute(
                _plans.insert().values(
                    plan_id=plan.plan_id,
                    deployment_id=plan.request.scope.deployment_id,
                    payload=plan.model_dump(mode="json"),
                )
            )

    async def get_plan(self, plan_id: str) -> ChangePlan:
        async with self._engine.connect() as connection:
            row = (
                await connection.execute(
                    select(_plans.c.payload).where(_plans.c.plan_id == plan_id)
                )
            ).first()
        if row is None:
            raise ChangeConflict(f"unknown change plan {plan_id!r}")
        return ChangePlan.model_validate_json(json.dumps(row.payload))

    async def claim(self, plan: ChangePlan) -> OperationRecord:
        if not plan.supported:
            raise UnsupportedChangeStrategy(
                plan.unsupported_reason or "no strategy supports this category"
            )
        if plan.expires_at <= datetime.now(UTC):
            raise StaleChangePlan("change plan has expired")
        if not plan.source_completeness.complete:
            raise IncompleteChangeSource("source completeness evidence does not permit execution")
        operation_id = str(uuid4())
        now = datetime.now(UTC)
        async with self._engine.begin() as connection:
            existing = await connection.scalar(
                select(_operations.c.operation_id).where(_operations.c.plan_id == plan.plan_id)
            )
            if existing is not None:
                raise ChangeConflict("this plan already has an operation; use resume_change")
            await self._ensure_fence(connection, plan.request.scope.deployment_id)
            result = await connection.execute(
                update(_fences)
                .where(
                    _fences.c.deployment_id == plan.request.scope.deployment_id,
                    _fences.c.active_operation_id.is_(None),
                )
                .values(
                    epoch=_fences.c.epoch + 1,
                    active_operation_id=operation_id,
                )
                .returning(_fences.c.epoch)
            )
            epoch = result.scalar_one_or_none()
            if epoch is None:
                raise ActiveChangeExists("another change holds the deployment fence")
            operation = OperationRecord(
                operation_id=operation_id,
                plan_id=plan.plan_id,
                deployment_id=plan.request.scope.deployment_id,
                status=ChangeStatus.RUNNING,
                operation_revision=1,
                fence_epoch=epoch,
                checkpoint=OperationCheckpoint(),
                created_at=now,
                updated_at=now,
            )
            await connection.execute(
                _operations.insert().values(
                    operation_id=operation.operation_id,
                    plan_id=operation.plan_id,
                    deployment_id=operation.deployment_id,
                    status=operation.status.value,
                    operation_revision=operation.operation_revision,
                    fence_epoch=operation.fence_epoch,
                    payload=operation.model_dump(mode="json"),
                )
            )
        return operation

    async def resume(self, operation_id: str) -> OperationRecord:
        async with self._engine.begin() as connection:
            row = (
                await connection.execute(
                    select(_operations.c.payload).where(_operations.c.operation_id == operation_id)
                )
            ).first()
            if row is None:
                raise ChangeConflict(f"unknown operation {operation_id!r}")
            previous = OperationRecord.model_validate_json(json.dumps(row.payload))
            if previous.status in {ChangeStatus.ACTIVE, ChangeStatus.CLEANED}:
                raise ChangeConflict(f"operation is already {previous.status.value}")
            await self._ensure_fence(connection, previous.deployment_id)
            claimed = await connection.execute(
                update(_fences)
                .where(
                    _fences.c.deployment_id == previous.deployment_id,
                    _fences.c.active_operation_id.is_(None),
                )
                .values(
                    epoch=_fences.c.epoch + 1,
                    active_operation_id=operation_id,
                )
                .returning(_fences.c.epoch)
            )
            epoch = claimed.scalar_one_or_none()
            if epoch is None:
                raise ActiveChangeExists("another change holds the deployment fence")
            resumed = previous.model_copy(
                update={
                    "status": ChangeStatus.RUNNING,
                    "operation_revision": previous.operation_revision + 1,
                    "fence_epoch": epoch,
                    "error_code": None,
                    "updated_at": datetime.now(UTC),
                }
            )
            updated_row = await connection.execute(
                update(_operations)
                .where(
                    _operations.c.operation_id == operation_id,
                    _operations.c.operation_revision == previous.operation_revision,
                )
                .values(
                    status=resumed.status.value,
                    operation_revision=resumed.operation_revision,
                    fence_epoch=resumed.fence_epoch,
                    payload=resumed.model_dump(mode="json"),
                )
            )
            if updated_row.rowcount != 1:
                raise StaleChangePlan("operation revision changed during resume")
        return resumed

    async def claim_cleanup(self, operation_id: str) -> OperationRecord:
        async with self._engine.begin() as connection:
            row = (
                await connection.execute(
                    select(_operations.c.payload).where(_operations.c.operation_id == operation_id)
                )
            ).first()
            if row is None:
                raise ChangeConflict(f"unknown operation {operation_id!r}")
            previous = OperationRecord.model_validate_json(json.dumps(row.payload))
            if previous.status not in {ChangeStatus.ACTIVE, ChangeStatus.CLEANUP_PENDING}:
                raise ChangeConflict(
                    "cleanup claim requires an active or cleanup-pending operation"
                )
            await self._ensure_fence(connection, previous.deployment_id)
            claimed = await connection.execute(
                update(_fences)
                .where(
                    _fences.c.deployment_id == previous.deployment_id,
                    _fences.c.active_operation_id.is_(None),
                )
                .values(epoch=_fences.c.epoch + 1, active_operation_id=operation_id)
                .returning(_fences.c.epoch)
            )
            epoch = claimed.scalar_one_or_none()
            if epoch is None:
                raise ActiveChangeExists("another change holds the deployment fence")
            claimed_operation = previous.model_copy(
                update={
                    "status": ChangeStatus.CLEANUP_PENDING,
                    "operation_revision": previous.operation_revision + 1,
                    "fence_epoch": epoch,
                    "updated_at": datetime.now(UTC),
                }
            )
            updated_row = await connection.execute(
                update(_operations)
                .where(
                    _operations.c.operation_id == operation_id,
                    _operations.c.operation_revision == previous.operation_revision,
                )
                .values(
                    status=claimed_operation.status.value,
                    operation_revision=claimed_operation.operation_revision,
                    fence_epoch=claimed_operation.fence_epoch,
                    payload=claimed_operation.model_dump(mode="json"),
                )
            )
            if updated_row.rowcount != 1:
                raise StaleChangePlan("operation revision changed during cleanup claim")
        return claimed_operation

    async def recover_cleanup_fence(
        self,
        request: CleanupFenceRecoveryRequest,
        proof: CleanupQuiescenceProof,
        *,
        now: datetime,
    ) -> CleanupFenceRecoveryReceipt:
        """CAS-clear one cleanup fence and persist its proof in the same transaction."""
        _assert_recovery_proof(request, proof, now)
        async with self._engine.begin() as connection:
            fence_row = await self._lock_owned_fence(
                connection,
                request.deployment_id,
                operation_id=request.operation_id,
                expected_epoch=request.expected_fence_epoch,
            )
            if fence_row is None:
                raise ChangeConflict("cleanup fence is no longer held by the requested operation")
            operation_row = (
                await connection.execute(
                    select(
                        _operations.c.deployment_id,
                        _operations.c.status,
                        _operations.c.operation_revision,
                        _operations.c.fence_epoch,
                        _operations.c.payload,
                    ).where(_operations.c.operation_id == request.operation_id)
                )
            ).first()
            if operation_row is None:
                raise ChangeConflict("cleanup recovery operation does not exist")
            if operation_row.deployment_id != request.deployment_id:
                raise ChangeConflict("cleanup recovery operation belongs to another deployment")
            operation = OperationRecord.model_validate_json(json.dumps(operation_row.payload))
            if (
                operation_row.status != ChangeStatus.CLEANUP_PENDING.value
                or operation.status is not ChangeStatus.CLEANUP_PENDING
            ):
                raise ChangeConflict("cleanup recovery requires a cleanup-pending operation")
            if (
                operation_row.operation_revision != request.expected_operation_revision
                or operation.operation_revision != request.expected_operation_revision
                or operation_row.fence_epoch != request.expected_fence_epoch
                or operation.fence_epoch != request.expected_fence_epoch
            ):
                raise StaleChangePlan(
                    "cleanup recovery state changed; inspect and request fresh proof"
                )
            released_epoch = request.expected_fence_epoch + 1
            recovered_at = now.astimezone(UTC)
            recovered_operation = operation.model_copy(
                update={
                    "operation_revision": operation.operation_revision + 1,
                    "fence_epoch": released_epoch,
                    "updated_at": recovered_at,
                }
            )
            receipt = CleanupFenceRecoveryReceipt(
                deployment_id=request.deployment_id,
                operation_id=request.operation_id,
                operation_revision=recovered_operation.operation_revision,
                previous_fence_epoch=request.expected_fence_epoch,
                released_fence_epoch=released_epoch,
                proof_id=proof.proof_id,
                recovered_at=recovered_at,
            )
            updated = await connection.execute(
                update(_fences)
                .where(
                    _fences.c.deployment_id == request.deployment_id,
                    _fences.c.epoch == request.expected_fence_epoch,
                    _fences.c.active_operation_id == request.operation_id,
                )
                .values(epoch=released_epoch, active_operation_id=None)
            )
            if updated.rowcount != 1:
                raise StaleChangePlan("cleanup fence changed during recovery")
            operation_update = await connection.execute(
                update(_operations)
                .where(
                    _operations.c.operation_id == request.operation_id,
                    _operations.c.deployment_id == request.deployment_id,
                    _operations.c.status == ChangeStatus.CLEANUP_PENDING.value,
                    _operations.c.operation_revision == request.expected_operation_revision,
                    _operations.c.fence_epoch == request.expected_fence_epoch,
                )
                .values(
                    operation_revision=recovered_operation.operation_revision,
                    fence_epoch=recovered_operation.fence_epoch,
                    payload=recovered_operation.model_dump(mode="json"),
                )
            )
            if operation_update.rowcount != 1:
                raise StaleChangePlan("cleanup operation changed during recovery")
            await connection.execute(
                _cleanup_fence_recoveries.insert().values(
                    recovery_id=f"cfr_{uuid4().hex}",
                    deployment_id=request.deployment_id,
                    operation_id=request.operation_id,
                    proof_id=proof.proof_id,
                    recovered_at=recovered_at.isoformat(),
                    payload={
                        "request": request.model_dump(mode="json"),
                        "proof": proof.model_dump(mode="json"),
                        "receipt": receipt.model_dump(mode="json"),
                    },
                )
            )
            return receipt

    async def get_operation(self, operation_id: str) -> OperationRecord:
        async with self._engine.connect() as connection:
            row = (
                await connection.execute(
                    select(_operations.c.payload).where(_operations.c.operation_id == operation_id)
                )
            ).first()
        if row is None:
            raise ChangeConflict(f"unknown operation {operation_id!r}")
        return OperationRecord.model_validate_json(json.dumps(row.payload))

    async def audit_cleanup_fence_recoveries(
        self, deployment_id: str, operation_id: str
    ) -> tuple[CleanupFenceRecoveryReceipt, ...]:
        """Return sanitized recovery receipts for one exact operation scope."""
        async with self._engine.connect() as connection:
            rows = (
                await connection.execute(
                    select(_cleanup_fence_recoveries.c.payload)
                    .where(
                        _cleanup_fence_recoveries.c.deployment_id == deployment_id,
                        _cleanup_fence_recoveries.c.operation_id == operation_id,
                    )
                    .order_by(_cleanup_fence_recoveries.c.recovered_at)
                )
            ).all()
        receipts: list[CleanupFenceRecoveryReceipt] = []
        for row in rows:
            payload = row.payload
            receipts.append(
                CleanupFenceRecoveryReceipt.model_validate_json(json.dumps(payload["receipt"]))
            )
        return tuple(receipts)

    async def get_operation_for_plan(self, plan_id: str) -> OperationRecord:
        async with self._engine.connect() as connection:
            row = (
                await connection.execute(
                    select(_operations.c.payload).where(_operations.c.plan_id == plan_id)
                )
            ).first()
        if row is None:
            raise ChangeConflict(f"plan {plan_id!r} has no operation")
        return OperationRecord.model_validate_json(json.dumps(row.payload))

    async def list_cleanup_candidates(
        self,
        deployment_id: str,
        *,
        after_operation_id: str | None,
        limit: int,
    ) -> tuple[tuple[OperationRecord, ...], str | None]:
        if not deployment_id.strip():
            raise ValueError("cleanup sweep deployment_id must be non-empty")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("cleanup sweep limit must be a positive integer")
        predicates = [
            _operations.c.deployment_id == deployment_id,
            _operations.c.status.in_(
                [ChangeStatus.ACTIVE.value, ChangeStatus.CLEANUP_PENDING.value]
            ),
        ]
        if after_operation_id is not None:
            predicates.append(_operations.c.operation_id > after_operation_id)
        async with self._engine.connect() as connection:
            rows = (
                await connection.execute(
                    select(_operations.c.operation_id, _operations.c.payload)
                    .where(*predicates)
                    .order_by(_operations.c.operation_id)
                    .limit(limit)
                )
            ).all()
        operations = tuple(
            OperationRecord.model_validate_json(json.dumps(row.payload)) for row in rows
        )
        next_cursor = rows[-1].operation_id if len(rows) == limit else None
        return operations, next_cursor

    async def update_operation(
        self,
        operation: OperationRecord,
        *,
        status: ChangeStatus | None = None,
        checkpoint: OperationCheckpoint | None = None,
        result: ChangeResult | None = None,
        error_code: str | None = None,
        activated_at: datetime | None = None,
    ) -> OperationRecord:
        updated = operation.model_copy(
            update={
                "status": status or operation.status,
                "operation_revision": operation.operation_revision + 1,
                "checkpoint": checkpoint or operation.checkpoint,
                "result": result if result is not None else operation.result,
                "error_code": error_code,
                "updated_at": datetime.now(UTC),
                "activated_at": activated_at
                if activated_at is not None
                else operation.activated_at,
            }
        )
        if updated.status not in _TRANSITIONS.get(operation.status, frozenset()):
            raise ChangeConflict(
                f"invalid operation transition {operation.status.value} -> {updated.status.value}"
            )
        async with self._engine.begin() as connection:
            fence_row = await self._lock_owned_fence(
                connection,
                operation.deployment_id,
                operation_id=operation.operation_id,
                expected_epoch=operation.fence_epoch,
            )
            if fence_row is None:
                raise StaleChangePlan("operation no longer owns the deployment fence")
            result_db = await connection.execute(
                update(_operations)
                .where(
                    _operations.c.operation_id == operation.operation_id,
                    _operations.c.operation_revision == operation.operation_revision,
                    _operations.c.fence_epoch == operation.fence_epoch,
                )
                .values(
                    status=updated.status.value,
                    operation_revision=updated.operation_revision,
                    payload=updated.model_dump(mode="json"),
                )
            )
            if result_db.rowcount != 1:
                raise ChangeConflict("operation revision changed concurrently")
        return updated

    async def _lock_owned_fence(
        self,
        connection: AsyncConnection,
        deployment_id: str,
        *,
        operation_id: str,
        expected_epoch: int,
    ) -> tuple[int, str | None] | None:
        """Serialize operation writes and recovery on one deployment fence row.

        PostgreSQL uses a row lock. SQLite has no ``FOR UPDATE``; a guarded
        no-op UPDATE obtains its write reservation and validates the same
        owner/epoch before the operation row is read or changed.
        """
        predicate = (
            (_fences.c.deployment_id == deployment_id)
            & (_fences.c.epoch == expected_epoch)
            & (_fences.c.active_operation_id == operation_id)
        )
        if self._engine.dialect.name == "sqlite":
            locked = await connection.execute(
                update(_fences).where(predicate).values(epoch=_fences.c.epoch)
            )
            if locked.rowcount != 1:
                return None
            row = (
                await connection.execute(
                    select(_fences.c.epoch, _fences.c.active_operation_id).where(
                        _fences.c.deployment_id == deployment_id
                    )
                )
            ).first()
            return None if row is None else (int(row.epoch), row.active_operation_id)
        if self._engine.dialect.name == "postgresql":
            row = (
                await connection.execute(
                    select(_fences.c.epoch, _fences.c.active_operation_id)
                    .where(predicate)
                    .with_for_update()
                )
            ).first()
            return None if row is None else (int(row.epoch), row.active_operation_id)
        raise RuntimeError(
            f"durable provider change fences are unsupported for {self._engine.dialect.name}"
        )

    async def release(self, operation: OperationRecord) -> None:
        async with self._engine.begin() as connection:
            await connection.execute(
                update(_fences)
                .where(
                    _fences.c.deployment_id == operation.deployment_id,
                    _fences.c.active_operation_id == operation.operation_id,
                    _fences.c.epoch == operation.fence_epoch,
                )
                .values(active_operation_id=None)
            )

    async def _ensure_fence(self, connection: AsyncConnection, deployment_id: str) -> None:
        dialect_name = self._engine.dialect.name
        values = {"deployment_id": deployment_id, "epoch": 0, "active_operation_id": None}
        if dialect_name == "sqlite":
            await connection.execute(
                sqlite_insert(_fences)
                .values(**values)
                .on_conflict_do_nothing(index_elements=[_fences.c.deployment_id])
            )
        elif dialect_name == "postgresql":
            await connection.execute(
                pg_insert(_fences)
                .values(**values)
                .on_conflict_do_nothing(index_elements=[_fences.c.deployment_id])
            )
        else:
            raise RuntimeError(f"durable provider change fences are unsupported for {dialect_name}")
