"""Runs a planned change step by step, and recovers or cleans up after it."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from memspine.providers.changes.models import (
    _RESULT_ADAPTER,
    ChangeCategory,
    ChangeConflict,
    ChangePlan,
    ChangeRequest,
    ChangeResult,
    ChangeStatus,
    ChangeStore,
    ChangeStrategy,
    CleanupSweepReport,
    IncompleteChangeSource,
    OperationCheckpoint,
    OperationRecord,
    PlanStep,
    ProjectionRebuildResult,
    ResourceEstimate,
    RevisionGuard,
    StaleChangePlan,
    UnsupportedChangeStrategy,
)
from memspine.providers.recovery import (
    CleanupFenceRecoveryReceipt,
    CleanupFenceRecoveryRequest,
    CleanupQuiescenceGuard,
    CleanupQuiescenceProof,
)


class ChangeContextImpl:
    """Per-execution context that persists each strategy checkpoint."""

    def __init__(self, plan: ChangePlan, operation: OperationRecord, store: ChangeStore) -> None:
        self._plan = plan
        self._operation = operation
        self._store = store

    @property
    def plan(self) -> ChangePlan:
        return self._plan

    @property
    def operation(self) -> OperationRecord:
        return self._operation

    async def checkpoint(self, checkpoint: OperationCheckpoint) -> OperationRecord:
        old = self._operation.checkpoint
        if (
            old.source_checkpoint is not None
            and checkpoint.source_checkpoint is not None
            and checkpoint.source_checkpoint < old.source_checkpoint
        ):
            raise ChangeConflict("source checkpoint cannot move backwards")
        if (
            old.target_checkpoint is not None
            and checkpoint.target_checkpoint is not None
            and checkpoint.target_checkpoint < old.target_checkpoint
        ):
            raise ChangeConflict("target checkpoint cannot move backwards")
        if checkpoint.erase_checkpoint < old.erase_checkpoint:
            raise ChangeConflict("erase checkpoint cannot move backwards")
        self._operation = await self._store.update_operation(self._operation, checkpoint=checkpoint)
        return self._operation


class ChangeCoordinator:
    """Plans and runs registered strategies under durable revision/fence guards."""

    def __init__(
        self,
        *,
        store: ChangeStore,
        revision_guard: RevisionGuard,
        strategies: Mapping[tuple[ChangeCategory, str], ChangeStrategy],
        plan_ttl_s: float,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if isinstance(plan_ttl_s, bool) or not math.isfinite(plan_ttl_s) or plan_ttl_s <= 0:
            raise ValueError("plan_ttl_s must be finite and positive")
        self._store = store
        self._revision_guard = revision_guard
        self._strategies = dict(strategies)
        self._plan_ttl_s = plan_ttl_s
        self._now = now

    async def plan_change(
        self,
        request: ChangeRequest,
        *,
        steps: Sequence[PlanStep],
        required_capabilities: frozenset[str],
        estimate: ResourceEstimate | None = None,
        retention_s: int | None = None,
    ) -> ChangePlan:
        """Persist an immutable plan without acquiring a fence or doing migration work."""
        now = self._now()
        supported = (request.category, request.requested_strategy) in self._strategies
        plan = ChangePlan(
            plan_id=str(uuid4()),
            request=request,
            source_semantic_fingerprint=request.source_revision,
            target_semantic_fingerprint=request.target_config_ref.semantic_fingerprint,
            dependency_revisions=request.dependency_revisions,
            steps=tuple(steps),
            required_capabilities=required_capabilities,
            source_completeness=request.source_completeness,
            estimate=estimate or ResourceEstimate(),
            created_at=now,
            expires_at=now + timedelta(seconds=self._plan_ttl_s),
            retention_s=retention_s,
            supported=supported,
            unsupported_reason=None
            if supported
            else "no registered strategy supports this category and strategy",
        )
        await self._store.save_plan(plan)
        return plan

    async def execute_change(self, plan_id: str) -> OperationRecord:
        plan = await self._store.get_plan(plan_id)
        self._assert_supported(plan)
        await self._assert_fresh(plan)
        operation = await self._store.claim(plan)
        return await self._run(plan, operation)

    async def resume_change(self, operation_id: str) -> OperationRecord:
        before = await self._store.get_operation(operation_id)
        plan = await self._store.get_plan(before.plan_id)
        self._assert_supported(plan)
        await self._assert_fresh(plan, check_expiry=False)
        operation = await self._store.resume(operation_id)
        return await self._run(plan, operation)

    async def verify_change(self, operation_id: str) -> ChangeResult:
        operation = await self._store.get_operation(operation_id)
        plan = await self._store.get_plan(operation.plan_id)
        self._assert_supported(plan)
        if operation.status not in {ChangeStatus.RUNNING, ChangeStatus.VERIFYING}:
            raise ChangeConflict(f"operation in {operation.status.value} cannot be verified")
        strategy = self._strategy(plan)
        context = ChangeContextImpl(plan, operation, self._store)
        verifying = await self._store.update_operation(operation, status=ChangeStatus.VERIFYING)
        context._operation = verifying
        try:
            result = _RESULT_ADAPTER.validate_python(await strategy.verify(context))
            if result.operation_id != operation_id:
                raise ChangeConflict("verification result belongs to another operation")
            if result.status is not ChangeStatus.VERIFIED or result.errors:
                raise ChangeConflict("activation requires a verified result without errors")
            context._operation = await self._store.update_operation(
                context.operation,
                status=ChangeStatus.VERIFIED,
                result=result,
                checkpoint=context.operation.checkpoint,
            )
            context._operation = await self._store.update_operation(
                context.operation, status=ChangeStatus.ACTIVATING
            )
            await strategy.activate(context, result)
            result = _RESULT_ADAPTER.validate_python(
                result.model_copy(update={"status": ChangeStatus.ACTIVE})
            )
            context._operation = await self._store.update_operation(
                context.operation,
                status=ChangeStatus.ACTIVE,
                result=result,
                activated_at=self._now(),
            )
            await self._store.release(context.operation)
            return result
        except BaseException as exc:
            failed = await self._store.update_operation(
                context.operation,
                status=ChangeStatus.FAILED,
                error_code=getattr(exc, "code", "PROVIDER_CHANGE_FAILED"),
            )
            await self._store.release(failed)
            raise

    async def cleanup_change(self, operation_id: str) -> OperationRecord:
        operation = await self._store.get_operation(operation_id)
        plan = await self._store.get_plan(operation.plan_id)
        self._assert_supported(plan)
        self._assert_cleanup_scope(plan, operation)
        if operation.status not in {ChangeStatus.ACTIVE, ChangeStatus.CLEANUP_PENDING}:
            raise ChangeConflict("cleanup requires a verified active change")
        strategy = self._strategy(plan)
        if operation.result is None:
            raise ChangeConflict("cleanup requires persisted typed verification evidence")
        pending = await self._store.claim_cleanup(operation_id)
        context = ChangeContextImpl(plan, pending, self._store)
        try:
            result = _RESULT_ADAPTER.validate_python(
                await strategy.cleanup(context, operation.result)
            )
            cleaned = await self._store.update_operation(
                context.operation, status=ChangeStatus.CLEANED, result=result
            )
        except BaseException as exc:
            pending = await self._store.update_operation(
                context.operation,
                status=ChangeStatus.CLEANUP_PENDING,
                error_code=getattr(exc, "code", "PROVIDER_CLOSE_FAILED"),
            )
            await self._store.release(pending)
            raise
        await self._store.release(cleaned)
        return cleaned

    async def recover_abandoned_cleanup_fence(
        self,
        request: CleanupFenceRecoveryRequest,
        *,
        quiescence_guard: CleanupQuiescenceGuard,
    ) -> CleanupFenceRecoveryReceipt:
        """Recover only a proven-quiescent, exact cleanup-pending deployment fence."""
        operation = await self._store.get_operation(request.operation_id)
        if operation.deployment_id != request.deployment_id:
            raise ChangeConflict("cleanup recovery operation belongs to another deployment")
        if (
            operation.operation_revision != request.expected_operation_revision
            or operation.fence_epoch != request.expected_fence_epoch
            or operation.status is not ChangeStatus.CLEANUP_PENDING
        ):
            raise StaleChangePlan("cleanup recovery operation state changed")
        plan = await self._store.get_plan(operation.plan_id)
        scope = plan.request.scope
        self._assert_supported(plan)
        self._strategy(plan)
        self._assert_cleanup_scope(plan, operation)
        if (
            scope.deployment_id != request.deployment_id
            or scope.owner_id != request.deployment_id
            or scope.resource_class != "projection"
            or plan.request.category not in {"graph", "vector", "lexical"}
            or not isinstance(operation.result, ProjectionRebuildResult)
            or operation.result.status is not ChangeStatus.ACTIVE
            or operation.result.deployment_id != request.deployment_id
            or operation.result.source_generation != scope.source_generation
            or operation.result.target_generation != scope.target_generation
        ):
            raise ChangeConflict("cleanup recovery is limited to an owned projection operation")
        try:
            proof = CleanupQuiescenceProof.model_validate(
                await quiescence_guard.prove_quiescence(request)
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            raise ChangeConflict("application quiescence proof could not be validated") from None
        return await self._store.recover_cleanup_fence(request, proof, now=self._now())

    async def cleanup_expired_projections(
        self,
        deployment_id: str,
        *,
        limit: int,
        after_operation_id: str | None = None,
    ) -> CleanupSweepReport:
        """Clean one bounded, keyset-paginated batch of expired owned projections.

        Only supported graph/vector/lexical projection plans owned by the given
        deployment are considered. The durable cleanup claim still supplies the
        cross-process fence; this scan never deletes resources itself.
        """
        if not deployment_id.strip():
            raise ValueError("cleanup sweep deployment_id must be non-empty")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("cleanup sweep limit must be a positive integer")
        candidates, next_cursor = await self._store.list_cleanup_candidates(
            deployment_id, after_operation_id=after_operation_id, limit=limit
        )
        now = self._now()
        eligible = cleaned = deferred = 0
        failed_ids: list[str] = []
        for operation in candidates:
            plan = await self._store.get_plan(operation.plan_id)
            scope = plan.request.scope
            if (
                operation.deployment_id != deployment_id
                or scope.deployment_id != deployment_id
                or scope.owner_id != deployment_id
                or scope.resource_class != "projection"
                or plan.request.category not in {"graph", "vector", "lexical"}
                or not plan.supported
                or (plan.request.category, plan.request.requested_strategy) not in self._strategies
                or operation.result is None
                or not isinstance(operation.result, ProjectionRebuildResult)
                or operation.result.status is not ChangeStatus.ACTIVE
                or operation.result.deployment_id != deployment_id
                or operation.result.source_generation != scope.source_generation
                or operation.result.target_generation != scope.target_generation
                or operation.activated_at is None
                or plan.retention_s is None
                or now < operation.activated_at + timedelta(seconds=plan.retention_s)
            ):
                deferred += 1
                continue
            eligible += 1
            try:
                await self.cleanup_change(operation.operation_id)
                cleaned += 1
            except asyncio.CancelledError:
                raise
            except Exception:
                # Keep durable status/error_code as the actionable detail. Never
                # expose exception text, which can contain connection settings.
                failed_ids.append(operation.operation_id)
        return CleanupSweepReport(
            deployment_id=deployment_id,
            scanned=len(candidates),
            eligible=eligible,
            cleaned=cleaned,
            deferred=deferred,
            failed=len(failed_ids),
            failed_operation_ids=tuple(failed_ids),
            next_cursor=next_cursor,
        )

    async def _run(self, plan: ChangePlan, operation: OperationRecord) -> OperationRecord:
        strategy = self._strategy(plan)
        context = ChangeContextImpl(plan, operation, self._store)
        try:
            await strategy.execute(context)
        except BaseException as exc:
            failed = await self._store.update_operation(
                context.operation,
                status=ChangeStatus.FAILED,
                error_code=getattr(exc, "code", "PROVIDER_CHANGE_FAILED"),
            )
            await self._store.release(failed)
            raise
        return context.operation

    async def _assert_fresh(self, plan: ChangePlan, *, check_expiry: bool = True) -> None:
        current = await self._revision_guard.current_revision(plan.request.logical_service_id)
        if current != plan.request.source_revision:
            raise StaleChangePlan("source revision changed after planning; create a new plan")
        target = await self._revision_guard.current_target_fingerprint(
            plan.request.target_config_ref.config_id
        )
        if target != plan.target_semantic_fingerprint:
            raise StaleChangePlan("target config changed after planning; create a new plan")
        for dependency in plan.dependency_revisions:
            current_dependency = await self._revision_guard.current_revision(dependency.service_id)
            if current_dependency != dependency.revision:
                raise StaleChangePlan(
                    "a dependency revision changed after planning; create a new plan"
                )
        if check_expiry and plan.expires_at <= self._now():
            raise StaleChangePlan("change plan has expired")
        if not plan.source_completeness.complete:
            raise IncompleteChangeSource("source completeness evidence does not permit execution")

    def _assert_supported(self, plan: ChangePlan) -> None:
        if not plan.supported:
            raise UnsupportedChangeStrategy(
                plan.unsupported_reason or "unsupported change strategy"
            )

    def _strategy(self, plan: ChangePlan) -> ChangeStrategy:
        strategy = self._strategies.get((plan.request.category, plan.request.requested_strategy))
        if strategy is None:
            raise UnsupportedChangeStrategy(
                "no registered strategy supports this category and strategy"
            )
        return strategy

    def _assert_cleanup_scope(self, plan: ChangePlan, operation: OperationRecord) -> None:
        scope = plan.request.scope
        allowed = {
            "projection": {"graph", "vector", "lexical"},
            "embedding_space": {"embedding"},
            "cache": {"cache"},
            "worker": {"worker"},
        }
        if scope.resource_class not in allowed:
            raise ChangeConflict("automatic cleanup is unavailable for this resource class")
        if plan.request.category not in allowed[scope.resource_class]:
            raise ChangeConflict("cleanup is unavailable for this provider category")
        if (
            not scope.owner_id
            or not scope.target_generation
            or not scope.target_fingerprint
            or not scope.source_generation
            or scope.target_generation == scope.source_generation
        ):
            raise ChangeConflict("cleanup requires distinct explicit generations and ownership")
        if plan.retention_s is None:
            raise ChangeConflict("cleanup requires explicit resolved retention")
        if operation.activated_at is None:
            raise ChangeConflict("cleanup requires a persisted activation timestamp")
        if self._now() < operation.activated_at + timedelta(seconds=plan.retention_s):
            raise ChangeConflict("projection retention period has not expired")
