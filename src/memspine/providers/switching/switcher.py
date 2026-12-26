"""The entry point that plans and runs a projection switch."""

from __future__ import annotations

from typing import Literal

from memspine.providers.changes import (
    ChangeCoordinator,
    ChangePlan,
    ChangeRequest,
    ChangeResult,
    ChangeScope,
    OperationRecord,
    PlanStep,
    ResourceEstimate,
    SourceCompleteness,
    TargetConfigRef,
)


class ProjectionSwitcher:
    """Small facade for planned projection changes; no config-triggered work."""

    def __init__(self, coordinator: ChangeCoordinator) -> None:
        self._coordinator = coordinator

    async def plan_switch(
        self,
        *,
        category: Literal["graph", "vector", "lexical"],
        logical_service_id: str,
        source_revision: str,
        target_revision: str,
        deployment_id: str,
        owner_id: str,
        source_generation: str,
        target_generation: str,
        source_target_fingerprint: str,
        target_fingerprint: str,
        source_provider: str,
        target_provider: str,
        config_id: str,
        source_completeness: SourceCompleteness,
        retention_s: int,
        actor: str,
    ) -> ChangePlan:
        request = ChangeRequest(
            category=category,
            logical_service_id=logical_service_id,
            source_revision=source_revision,
            target_revision=target_revision,
            scope=ChangeScope(
                deployment_id=deployment_id,
                owner_id=owner_id,
                resource_class="projection",
                source_provider=source_provider,
                target_provider=target_provider,
                source_generation=source_generation,
                target_generation=target_generation,
                source_target_fingerprint=source_target_fingerprint,
                target_fingerprint=target_fingerprint,
            ),
            target_config_ref=TargetConfigRef(
                provider=target_provider,
                config_id=config_id,
                semantic_fingerprint=target_fingerprint,
            ),
            requested_strategy="projection_rebuild",
            actor=actor,
            source_completeness=source_completeness,
        )
        return await self._coordinator.plan_change(
            request,
            steps=(
                PlanStep(
                    step_id="rebuild",
                    phase="migrate",
                    description="Rebuild an owned projection generation",
                ),
                PlanStep(
                    step_id="verify",
                    phase="verify",
                    description="Verify projection parity, ownership and erasures",
                ),
                PlanStep(
                    step_id="activate",
                    phase="activate",
                    description="Activate the verified target generation",
                ),
                PlanStep(
                    step_id="cleanup",
                    phase="cleanup",
                    description="Retire the old owned generation after retention",
                ),
            ),
            required_capabilities=frozenset({"checkpoint", "scoped_delete", "erasure"}),
            estimate=ResourceEstimate(),
            retention_s=retention_s,
        )

    async def execute_switch(self, plan_id: str) -> OperationRecord:
        return await self._coordinator.execute_change(plan_id)

    async def resume_switch(self, operation_id: str) -> OperationRecord:
        return await self._coordinator.resume_change(operation_id)

    async def verify_switch(self, operation_id: str) -> ChangeResult:
        return await self._coordinator.verify_change(operation_id)

    async def cleanup_switch(self, operation_id: str) -> OperationRecord:
        return await self._coordinator.cleanup_change(operation_id)
