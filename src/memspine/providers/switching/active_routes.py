"""Which verified projection generation serves reads now."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from memspine.providers.changes import (
    ChangePlan,
    ChangeStatus,
    OperationRecord,
    ProjectionRebuildResult,
)
from memspine.providers.switching.models import (
    ActiveProjectionRoute,
    GenerationStatus,
    ProjectionGeneration,
    ProjectionSwitchManifest,
    ProjectionVerificationEvidence,
    SwitchManifestStatus,
    _projector_for_service,
)
from memspine.services.storage.graph_rebuild_port import GraphRouteCertificate
from memspine.services.storage.provider_tables import (
    _generation_rows,
    _operations,
    _plans,
    _switch_rows,
)


async def verified_active_projection_routes(
    connection: AsyncConnection,
    deployment_id: str,
    graph_current: GraphRouteCertificate | None = None,
) -> Mapping[str, ActiveProjectionRoute]:
    """Resolve current routes only from activated operations with durable verification.

    The operation is the authority for category and logical service identity;
    the switch manifest and active generation must agree with its persisted
    plan/result before a caller may route a built-in provider to that target.
    Cleanup may advance operation and manifest state without changing which
    target generation is active, so those terminal states retain the evidence.
    """

    active_evidence_statuses = {
        ChangeStatus.ACTIVE.value,
        ChangeStatus.CLEANUP_PENDING.value,
        ChangeStatus.CLEANED.value,
    }
    operation_rows = (
        await connection.execute(
            select(_operations.c.payload).where(
                _operations.c.deployment_id == deployment_id,
                _operations.c.status.in_(active_evidence_statuses),
            )
        )
    ).all()
    routes: dict[str, ActiveProjectionRoute] = {}
    for (raw_operation,) in operation_rows:
        operation = OperationRecord.model_validate_json(json.dumps(raw_operation))
        if not isinstance(operation.result, ProjectionRebuildResult):
            continue
        if operation.result.status is not ChangeStatus.ACTIVE:
            continue
        if not operation.result.verification_report_id:
            raise RuntimeError("active projection operation lacks verification evidence")
        if operation.result.target_checkpoint is None:
            raise RuntimeError("active projection operation lacks its target checkpoint")
        plan_row = (
            await connection.execute(
                select(_plans.c.payload).where(_plans.c.plan_id == operation.plan_id)
            )
        ).first()
        if plan_row is None:
            raise RuntimeError("active projection operation has no persisted plan")
        plan = ChangePlan.model_validate_json(json.dumps(plan_row.payload))
        request, scope = plan.request, plan.request.scope
        if scope.resource_class != "projection" or request.category not in {
            "graph",
            "vector",
            "lexical",
        }:
            continue
        target_generation = scope.target_generation
        if request.category == "graph" and (
            graph_current is None
            or (
                target_generation != graph_current.generation_id
                and scope.source_generation != graph_current.generation_id
            )
        ):
            # Historical operations are proof, not competing active route authority.
            continue
        if (
            scope.deployment_id != deployment_id
            or operation.deployment_id != deployment_id
            or operation.result.deployment_id != deployment_id
            or operation.result.target_generation != target_generation
            or operation.result.source_generation != scope.source_generation
        ):
            raise RuntimeError(
                "active projection operation ownership or generation is inconsistent"
            )
        generation_row = (
            await connection.execute(
                select(_generation_rows.c.payload).where(
                    _generation_rows.c.deployment_id == deployment_id,
                    _generation_rows.c.logical_service_id == request.logical_service_id,
                    _generation_rows.c.generation_id == target_generation,
                )
            )
        ).first()
        if generation_row is None:
            raise RuntimeError("active projection operation has no target generation")
        generation = ProjectionGeneration.model_validate_json(json.dumps(generation_row.payload))
        if generation.status is not GenerationStatus.ACTIVE:
            # A later verified operation superseded this historical activation.
            continue
        manifest_row = (
            await connection.execute(
                select(_switch_rows.c.payload).where(
                    _switch_rows.c.switch_id == operation.operation_id,
                    _switch_rows.c.deployment_id == deployment_id,
                )
            )
        ).first()
        if manifest_row is None:
            raise RuntimeError("active projection operation has no switch manifest")
        manifest = ProjectionSwitchManifest.model_validate_json(json.dumps(manifest_row.payload))
        if manifest.status not in {
            SwitchManifestStatus.ACTIVE,
            SwitchManifestStatus.RETAINED,
            SwitchManifestStatus.CLEANUP_PENDING,
            SwitchManifestStatus.CLEANED,
        }:
            raise RuntimeError("active projection operation has no activated switch manifest")
        expected = (
            manifest.target_generation == target_generation
            and manifest.target_provider == scope.target_provider == generation.provider
            and manifest.target_fingerprint
            == scope.target_fingerprint
            == generation.target_fingerprint
            and manifest.deployment_id == deployment_id
            and generation.owner_id == scope.owner_id
            and generation.checkpoint_seq == operation.result.target_checkpoint
            and generation.erase_checkpoint_seq == operation.result.erase_checkpoint
        )
        if not expected:
            raise RuntimeError("active projection switch manifest and generation disagree")
        raw_verification = operation.checkpoint.details.get("verification_evidence")
        evidence = ProjectionVerificationEvidence.model_validate(raw_verification)
        if evidence.report_id != operation.result.verification_report_id:
            raise RuntimeError("active projection verification evidence disagrees with its result")
        evidence_sha = hashlib.sha256(
            json.dumps(evidence.model_dump(mode="json"), sort_keys=True).encode()
        ).hexdigest()
        projector_name = _projector_for_service(request.category, request.logical_service_id)
        route = ActiveProjectionRoute(
            operation_id=operation.operation_id,
            deployment_id=deployment_id,
            projector_name=projector_name,
            category=request.category,
            logical_service_id=request.logical_service_id,
            provider=scope.target_provider or request.target_config_ref.provider,
            target_fingerprint=scope.target_fingerprint or "",
            generation_id=target_generation or "",
            source_provider=scope.source_provider or "",
            source_target_fingerprint=scope.source_target_fingerprint or "",
            source_generation_id=scope.source_generation or "",
            target_checkpoint_seq=operation.result.target_checkpoint,
            verification_sha256=evidence_sha,
        )
        previous = routes.get(projector_name)
        if previous is not None and previous.generation_id != route.generation_id:
            raise RuntimeError(
                "multiple active verified projection generations target one projector"
            )
        routes[projector_name] = route
    return routes
