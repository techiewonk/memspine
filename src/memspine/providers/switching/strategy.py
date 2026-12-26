"""The steps of a rebuild and cutover, as a change strategy."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from memspine.providers.changes import (
    ChangeContext,
    ChangeResult,
    ChangeStatus,
    ProjectionRebuildResult,
)
from memspine.providers.switching.models import (
    GenerationStatus,
    ProjectionGeneration,
    ProjectionSwitchBackend,
    ProjectionSwitchManifest,
    ProjectionSwitchStore,
    ProjectionVerificationEvidence,
    SwitchManifestStatus,
    _detail_int,
)


class ProjectionSwitchStrategy:
    """Rebuild a fresh owned generation, verify it, then activate and retain source."""

    def __init__(
        self,
        *,
        backend: ProjectionSwitchBackend,
        store: ProjectionSwitchStore,
        owner_id: str,
        target_provider: str,
        target_fingerprint: str,
        batch_size: int,
    ) -> None:
        if not owner_id or not target_provider or not target_fingerprint:
            raise ValueError("projection switch ownership and target identity are required")
        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        self._backend = backend
        self._store = store
        self._owner_id = owner_id
        self._target_provider = target_provider
        self._target_fingerprint = target_fingerprint
        self._batch_size = batch_size

    async def execute(self, context: ChangeContext) -> None:
        plan = context.plan
        request = plan.request
        scope = request.scope
        if scope.owner_id != self._owner_id or scope.target_fingerprint != self._target_fingerprint:
            raise ValueError("plan ownership and target fingerprint must match the switch strategy")
        if scope.resource_class != "projection" or request.category not in {
            "graph",
            "vector",
            "lexical",
        }:
            raise ValueError("projection rebuild strategy requires graph, vector or lexical scope")
        if not plan.source_completeness.complete:
            raise ValueError("projection source completeness is not proven")
        await self._source_generation(context)
        target = self._target_generation(context, GenerationStatus.BUILDING)
        manifest = await self._manifest(context, SwitchManifestStatus.PLANNED)
        checkpoint = context.operation.checkpoint

        if checkpoint.phase == "planned":
            await self._backend.stop_admission(scope.deployment_id, context.operation.fence_epoch)
            snapshot = (
                await self._backend.capture_snapshot(scope.deployment_id)
            ).require_complete()
            checkpoint = checkpoint.model_copy(
                update={
                    "phase": "snapshot",
                    "source_checkpoint": snapshot.checkpoint_seq,
                    "target_checkpoint": 0,
                    "details": {
                        "snapshot_id": snapshot.snapshot_id,
                        "source_head_seq": snapshot.head_seq,
                    },
                }
            )
            await self._save_manifest(
                context,
                manifest.model_copy(
                    update={
                        "status": SwitchManifestStatus.BUILDING,
                        "snapshot_checkpoint_seq": snapshot.checkpoint_seq,
                        "cutover_head_seq": snapshot.head_seq,
                    }
                ),
            )
            await context.checkpoint(checkpoint)

        checkpoint = context.operation.checkpoint
        if checkpoint.phase == "snapshot":
            await self._backend.prepare_owned_target(target)
            snapshot_id = str(checkpoint.details["snapshot_id"])
            target_seq = await self._backend.restore_snapshot(snapshot_id, target)
            checkpoint = checkpoint.model_copy(
                update={"phase": "replaying", "target_checkpoint": target_seq}
            )
            await self._save_generation(target.model_copy(update={"checkpoint_seq": target_seq}))
            await self._save_manifest(
                context,
                (await self._manifest(context, SwitchManifestStatus.BUILDING)).model_copy(
                    update={"target_checkpoint_seq": target_seq}
                ),
            )
            await context.checkpoint(checkpoint)

        checkpoint = context.operation.checkpoint
        if checkpoint.phase == "replaying":
            head = _detail_int(checkpoint.details, "source_head_seq")
            if (checkpoint.source_checkpoint or 0) >= head:
                checkpoint = checkpoint.model_copy(update={"phase": "catching_up"})
                await context.checkpoint(checkpoint)
            while (checkpoint.source_checkpoint or 0) < head:
                batch = await self._backend.replay_batch(
                    deployment_id=scope.deployment_id,
                    source_generation=scope.source_generation or "",
                    target=target.model_copy(
                        update={"checkpoint_seq": checkpoint.target_checkpoint or 0}
                    ),
                    after_seq=checkpoint.source_checkpoint or 0,
                    through_seq=head,
                    max_events=self._batch_size,
                )
                if batch.source_checkpoint_seq > head:
                    raise RuntimeError("source replay advanced beyond the fenced head")
                if batch.source_checkpoint_seq < (checkpoint.source_checkpoint or 0):
                    raise RuntimeError("source replay checkpoint moved backwards")
                if batch.target_checkpoint_seq < (checkpoint.target_checkpoint or 0):
                    raise RuntimeError("target replay checkpoint moved backwards")
                if not batch.done and batch.source_checkpoint_seq == checkpoint.source_checkpoint:
                    raise RuntimeError("replay batch made no progress")
                if batch.done and batch.source_checkpoint_seq != head:
                    raise RuntimeError("replay completed before reaching the fenced source head")
                checkpoint = checkpoint.model_copy(
                    update={
                        "source_checkpoint": batch.source_checkpoint_seq,
                        "target_checkpoint": batch.target_checkpoint_seq,
                        "phase": "replaying" if not batch.done else "catching_up",
                    }
                )
                target = target.model_copy(update={"checkpoint_seq": batch.target_checkpoint_seq})
                await self._save_generation(target)
                await self._save_manifest(
                    context,
                    (await self._manifest(context, SwitchManifestStatus.CATCHING_UP)).model_copy(
                        update={"target_checkpoint_seq": batch.target_checkpoint_seq}
                    ),
                )
                await context.checkpoint(checkpoint)
                if batch.done:
                    break

        checkpoint = context.operation.checkpoint
        if checkpoint.phase == "catching_up":
            head = _detail_int(checkpoint.details, "source_head_seq")
            erase_seq = await self._backend.complete_erasures(
                deployment_id=scope.deployment_id,
                source_generation=scope.source_generation or "",
                target=target.model_copy(
                    update={"checkpoint_seq": checkpoint.target_checkpoint or 0}
                ),
            )
            checkpoint = checkpoint.model_copy(
                update={"phase": "ready_to_verify", "erase_checkpoint": erase_seq}
            )
            await self._save_generation(
                target.model_copy(
                    update={
                        "checkpoint_seq": checkpoint.target_checkpoint or 0,
                        "erase_checkpoint_seq": erase_seq,
                    }
                )
            )
            await self._save_manifest(
                context,
                (await self._manifest(context, SwitchManifestStatus.VERIFYING)).model_copy(
                    update={
                        "cutover_head_seq": head,
                        "target_checkpoint_seq": checkpoint.target_checkpoint or 0,
                        "erase_checkpoint_seq": erase_seq,
                    }
                ),
            )
            await context.checkpoint(checkpoint)

    async def verify(self, context: ChangeContext) -> ChangeResult:
        checkpoint = context.operation.checkpoint
        if checkpoint.phase != "ready_to_verify":
            raise RuntimeError("projection target has not completed replay and erasure catch-up")
        source = await self._source_generation(context)
        target = self._target_generation(context, GenerationStatus.BUILDING).model_copy(
            update={"checkpoint_seq": checkpoint.target_checkpoint or 0}
        )
        head = _detail_int(checkpoint.details, "source_head_seq")
        evidence = await self._backend.verify(
            source=source,
            target=target,
            source_head_seq=head,
            erase_checkpoint_seq=checkpoint.erase_checkpoint,
        )
        if evidence.failed_probes:
            raise RuntimeError("projection verification reported failed mandatory probes")
        if (
            evidence.source_head_seq != head
            or evidence.target_checkpoint_seq != checkpoint.target_checkpoint
        ):
            raise RuntimeError("projection verification checkpoint does not match the switch plan")
        if evidence.erase_checkpoint_seq < checkpoint.erase_checkpoint:
            raise RuntimeError("projection erasure verification is behind the required checkpoint")
        if (
            evidence.owner_id != target.owner_id
            or evidence.target_fingerprint != target.target_fingerprint
        ):
            raise RuntimeError("projection verification ownership does not match the target")
        await context.checkpoint(
            checkpoint.model_copy(
                update={
                    "phase": "ready_to_activate",
                    "details": {
                        **dict(checkpoint.details),
                        "verification_evidence": evidence.model_dump(mode="json"),
                    },
                }
            )
        )
        created = datetime.now(UTC)
        return ProjectionRebuildResult(
            operation_id=context.operation.operation_id,
            status=ChangeStatus.VERIFIED,
            created_at=created,
            updated_at=created,
            deployment_id=context.plan.request.scope.deployment_id,
            source_generation=context.plan.request.scope.source_generation or "",
            target_generation=context.plan.request.scope.target_generation or "",
            source_checkpoint=head,
            target_checkpoint=checkpoint.target_checkpoint,
            erase_checkpoint=evidence.erase_checkpoint_seq,
            verification_report_id=evidence.report_id,
        )

    async def activate(self, context: ChangeContext, result: ChangeResult) -> None:
        if not isinstance(result, ProjectionRebuildResult) or not result.verification_report_id:
            raise RuntimeError("projection activation requires typed verification evidence")
        source = await self._source_generation(context)
        target = self._target_generation(context, GenerationStatus.BUILDING).model_copy(
            update={
                "status": GenerationStatus.ACTIVE,
                "checkpoint_seq": result.target_checkpoint or 0,
                "erase_checkpoint_seq": result.erase_checkpoint,
            }
        )
        if context.operation.checkpoint.phase != "ready_to_activate":
            raise RuntimeError("projection activation requires a persisted verification checkpoint")
        evidence = ProjectionVerificationEvidence.model_validate_json(
            json.dumps(context.operation.checkpoint.details["verification_evidence"])
        )
        if evidence.report_id != result.verification_report_id:
            raise RuntimeError("persisted verification evidence does not match the result")
        await self._backend.activate_target(
            deployment_id=target.deployment_id,
            expected_source_revision=context.plan.request.source_revision,
            source=source,
            target=target,
            evidence=evidence,
        )
        await self._backend.freeze_source(source)
        retained = source.model_copy(update={"status": GenerationStatus.RETAINED, "frozen": True})
        await self._save_generation(target)
        await self._save_generation(retained)
        manifest = await self._manifest(context, SwitchManifestStatus.ACTIVE)
        await self._save_manifest(
            context,
            manifest.model_copy(
                update={
                    "status": SwitchManifestStatus.RETAINED,
                    "activated_at": datetime.now(UTC),
                    "expires_at": datetime.now(UTC)
                    + timedelta(seconds=context.plan.retention_s or 0),
                }
            ),
        )

    async def cleanup(self, context: ChangeContext, result: ChangeResult) -> ChangeResult:
        if not isinstance(result, ProjectionRebuildResult):
            raise RuntimeError("projection cleanup requires a projection rebuild result")
        source = await self._source_generation(context)
        if not source.frozen or source.status != GenerationStatus.RETAINED:
            raise RuntimeError("source generation is not frozen and retained")
        if await self._backend.has_live_references(source):
            raise RuntimeError("source generation still has active request or rollback references")
        await self._save_generation(
            source.model_copy(update={"status": GenerationStatus.CLEANUP_PENDING})
        )
        manifest = await self._manifest(context, SwitchManifestStatus.CLEANUP_PENDING)
        if manifest.status not in {
            SwitchManifestStatus.CLEANUP_PENDING,
            SwitchManifestStatus.CLEANED,
        }:
            await self._save_manifest(
                context,
                manifest.model_copy(update={"status": SwitchManifestStatus.CLEANUP_PENDING}),
            )
        evidence = await self._backend.delete_owned_generation(source)
        if (
            not evidence.deleted
            or evidence.remaining_references
            or evidence.owner_id != source.owner_id
            or evidence.generation_id != source.generation_id
            or evidence.target_fingerprint != source.target_fingerprint
        ):
            raise RuntimeError("owned generation cleanup is incomplete or has mismatched ownership")
        await self._save_generation(source.model_copy(update={"status": GenerationStatus.CLEANED}))
        manifest = await self._manifest(context, SwitchManifestStatus.CLEANUP_PENDING)
        await self._save_manifest(
            context, manifest.model_copy(update={"status": SwitchManifestStatus.CLEANED})
        )
        return result

    async def _source_generation(self, context: ChangeContext) -> ProjectionGeneration:
        scope = context.plan.request.scope
        try:
            return await self._store.get_generation(
                scope.deployment_id,
                context.plan.request.logical_service_id,
                scope.source_generation or "",
            )
        except KeyError:
            if not scope.source_target_fingerprint:
                raise RuntimeError("source generation ownership fingerprint is required") from None
            source = ProjectionGeneration(
                deployment_id=scope.deployment_id,
                logical_service_id=context.plan.request.logical_service_id,
                generation_id=scope.source_generation or "",
                provider=scope.source_provider or context.plan.request.source_revision,
                target_fingerprint=scope.source_target_fingerprint,
                owner_id=scope.owner_id,
                status=GenerationStatus.ACTIVE,
                updated_at=datetime.now(UTC),
            )
            await self._store.save_generation(source, expected_revision=None)
            return source

    def _target_generation(
        self, context: ChangeContext, status: GenerationStatus
    ) -> ProjectionGeneration:
        scope = context.plan.request.scope
        return ProjectionGeneration(
            deployment_id=scope.deployment_id,
            logical_service_id=context.plan.request.logical_service_id,
            generation_id=scope.target_generation or "",
            provider=scope.target_provider or self._target_provider,
            target_fingerprint=self._target_fingerprint,
            owner_id=self._owner_id,
            status=status,
            updated_at=datetime.now(UTC),
        )

    async def _manifest(
        self, context: ChangeContext, fallback_status: SwitchManifestStatus
    ) -> ProjectionSwitchManifest:
        found = await self._store.get_switch(context.operation.operation_id)
        if found is not None:
            return found
        plan = context.plan
        scope = plan.request.scope
        return ProjectionSwitchManifest(
            switch_id=context.operation.operation_id,
            deployment_id=scope.deployment_id,
            source_provider=scope.source_provider or plan.request.source_revision,
            target_provider=scope.target_provider or self._target_provider,
            source_generation=scope.source_generation or "",
            target_generation=scope.target_generation or "",
            source_target_fingerprint=scope.source_target_fingerprint or "",
            target_fingerprint=self._target_fingerprint,
            config_fingerprint=plan.target_semantic_fingerprint,
            status=fallback_status,
            revision=1,
            created_at=context.operation.created_at,
        )

    async def _save_manifest(
        self, context: ChangeContext, manifest: ProjectionSwitchManifest
    ) -> None:
        current = await self._store.get_switch(manifest.switch_id)
        await self._store.save_switch(
            manifest,
            expected_revision=current.revision if current is not None else None,
        )

    async def _save_generation(self, generation: ProjectionGeneration) -> None:
        try:
            current = await self._store.get_generation(
                generation.deployment_id,
                generation.logical_service_id,
                generation.generation_id,
            )
        except KeyError:
            expected_revision = None
        else:
            expected_revision = current.revision
        await self._store.save_generation(generation, expected_revision=expected_revision)
