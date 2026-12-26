"""What a provider change is: its plan, results, status and errors."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Protocol

from pydantic import Field, TypeAdapter, model_validator

from memspine.providers.contracts import Category
from memspine.providers.recovery import (
    CleanupFenceRecoveryReceipt,
    CleanupFenceRecoveryRequest,
    CleanupQuiescenceProof,
)
from memspine.providers.settings import StrictSettings


class ChangeError(RuntimeError):
    """Base class for controlled-change errors safe to expose to callers."""

    code = "PROVIDER_CHANGE_FAILED"


# Worker ownership handover is a controlled service change rather than a
# constructible provider category, so keep it local to this API's domain.
type ChangeCategory = Category | Literal["worker"]


class UnsupportedChangeStrategy(ChangeError):
    code = "PROVIDER_CHANGE_UNSUPPORTED"


class StaleChangePlan(ChangeError):
    code = "PROVIDER_CHANGE_PLAN_STALE"


class IncompleteChangeSource(ChangeError):
    code = "PROJECTION_REBUILD_SOURCE_INCOMPLETE"


class ActiveChangeExists(ChangeError):
    code = "PROVIDER_CHANGE_ALREADY_ACTIVE"


class ChangeConflict(ChangeError):
    code = "PROVIDER_CHANGE_CONFLICT"


class ChangeStatus(StrEnum):
    PLANNED = "planned"
    RUNNING = "running"
    VERIFYING = "verifying"
    VERIFIED = "verified"
    ACTIVATING = "activating"
    ACTIVE = "active"
    CLEANUP_PENDING = "cleanup_pending"
    CLEANED = "cleaned"
    FAILED = "failed"


class ChangeModel(StrictSettings):
    """Immutable strict model for persisted provider-change records."""


class ChangeScope(ChangeModel):
    deployment_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    resource_class: Literal[
        "projection", "embedding_space", "model_config", "authoritative_database", "cache", "worker"
    ]
    source_provider: str | None = None
    target_provider: str | None = None
    source_generation: str | None = Field(default=None, max_length=128)
    target_generation: str | None = Field(default=None, max_length=128)
    source_target_fingerprint: str | None = None
    target_fingerprint: str | None = None

    @model_validator(mode="after")
    def validate_scope(self) -> ChangeScope:
        if self.resource_class == "projection":
            if not self.source_generation or not self.target_generation:
                raise ValueError("projection scope requires source and target generations")
            if self.source_generation == self.target_generation:
                raise ValueError("source and target generations must differ")
        if (
            self.resource_class in {"authoritative_database", "cache", "worker"}
            and not self.target_generation
        ):
            raise ValueError("this resource scope requires a target generation")
        return self


class TargetConfigRef(ChangeModel):
    """Credential-free pointer to validated target config and secret references."""

    provider: str = Field(min_length=1)
    config_id: str = Field(min_length=1)
    semantic_fingerprint: str = Field(min_length=1)
    secret_refs: tuple[str, ...] = ()


class DependencyRevision(ChangeModel):
    service_id: str = Field(min_length=1)
    revision: str = Field(min_length=1)


class SourceCompleteness(ChangeModel):
    """Evidence that the source can be reconstructed through a fixed head."""

    complete: bool
    evidence_id: str | None = None
    source_checkpoint: int | None = Field(default=None, ge=0)
    source_head_seq: int | None = Field(default=None, ge=0)
    missing_ranges: tuple[str, ...] = ()
    snapshot_id: str | None = None

    @model_validator(mode="after")
    def coherent_evidence(self) -> SourceCompleteness:
        if self.complete and (not self.evidence_id or self.missing_ranges):
            raise ValueError(
                "complete source evidence needs an id and cannot contain missing ranges"
            )
        if (
            self.source_checkpoint is not None
            and self.source_head_seq is not None
            and self.source_checkpoint > self.source_head_seq
        ):
            raise ValueError("source checkpoint cannot exceed source head")
        return self


class ResourceEstimate(ChangeModel):
    bytes: int | None = Field(default=None, ge=0)
    estimated_cost: float | None = Field(default=None, ge=0)
    model_calls: int | None = Field(default=None, ge=0)


class PlanStep(ChangeModel):
    step_id: str = Field(min_length=1)
    phase: Literal[
        "quiesce", "snapshot", "prepare", "migrate", "verify", "activate", "retain", "cleanup"
    ]
    description: str = Field(min_length=1)


class ChangeRequest(ChangeModel):
    category: ChangeCategory
    logical_service_id: str = Field(min_length=1)
    source_revision: str = Field(min_length=1)
    target_revision: str = Field(min_length=1)
    scope: ChangeScope
    target_config_ref: TargetConfigRef
    requested_strategy: str = Field(min_length=1)
    actor: str = Field(min_length=1)
    dependency_revisions: tuple[DependencyRevision, ...] = ()
    source_completeness: SourceCompleteness


class ChangePlan(ChangeModel):
    plan_id: str = Field(min_length=1)
    plan_version: Literal[1] = 1
    request: ChangeRequest
    source_semantic_fingerprint: str = Field(min_length=1)
    target_semantic_fingerprint: str = Field(min_length=1)
    dependency_revisions: tuple[DependencyRevision, ...]
    steps: tuple[PlanStep, ...]
    required_capabilities: frozenset[str]
    source_completeness: SourceCompleteness
    estimate: ResourceEstimate
    created_at: datetime
    expires_at: datetime
    retention_s: int | None = Field(default=None, ge=0)
    supported: bool
    unsupported_reason: str | None = None

    @model_validator(mode="after")
    def validate_plan(self) -> ChangePlan:
        if self.created_at.tzinfo is None or self.expires_at.tzinfo is None:
            raise ValueError("plan timestamps must be timezone-aware")
        if self.expires_at <= self.created_at:
            raise ValueError("plan expiry must follow creation")
        if self.supported == bool(self.unsupported_reason):
            raise ValueError(
                "supported plans omit unsupported_reason; unsupported plans require it"
            )
        if self.request.source_completeness != self.source_completeness:
            raise ValueError("plan source evidence must match its request")
        if self.request.target_config_ref.semantic_fingerprint != self.target_semantic_fingerprint:
            raise ValueError("target semantic fingerprint must match its config reference")
        if self.request.scope.resource_class == "projection" and self.retention_s is None:
            raise ValueError("projection plans require a resolved retention period")
        return self


_TRANSITIONS: dict[ChangeStatus, frozenset[ChangeStatus]] = {
    ChangeStatus.RUNNING: frozenset(
        {ChangeStatus.RUNNING, ChangeStatus.VERIFYING, ChangeStatus.FAILED}
    ),
    ChangeStatus.VERIFYING: frozenset(
        {ChangeStatus.VERIFYING, ChangeStatus.VERIFIED, ChangeStatus.FAILED}
    ),
    ChangeStatus.VERIFIED: frozenset({ChangeStatus.ACTIVATING, ChangeStatus.FAILED}),
    ChangeStatus.ACTIVATING: frozenset(
        {ChangeStatus.ACTIVATING, ChangeStatus.ACTIVE, ChangeStatus.FAILED}
    ),
    ChangeStatus.CLEANUP_PENDING: frozenset({ChangeStatus.CLEANUP_PENDING, ChangeStatus.CLEANED}),
}


class OperationCheckpoint(ChangeModel):
    phase: str = "planned"
    source_checkpoint: int | None = Field(default=None, ge=0)
    target_checkpoint: int | None = Field(default=None, ge=0)
    erase_checkpoint: int = Field(default=0, ge=0)
    cursor: str | None = None
    details: Mapping[str, object] = Field(default_factory=dict)


class ChangeResultBase(ChangeModel):
    operation_id: str = Field(min_length=1)
    status: ChangeStatus
    errors: tuple[str, ...] = ()
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def aware_timestamps(self) -> ChangeResultBase:
        if self.created_at.tzinfo is None or self.updated_at.tzinfo is None:
            raise ValueError("result timestamps must be timezone-aware")
        return self


class ProjectionRebuildResult(ChangeResultBase):
    kind: Literal["projection_rebuild"] = "projection_rebuild"
    deployment_id: str
    source_generation: str
    target_generation: str
    source_checkpoint: int | None = Field(default=None, ge=0)
    target_checkpoint: int | None = Field(default=None, ge=0)
    erase_checkpoint: int = Field(ge=0)
    verification_report_id: str | None = None


class EmbeddingMigrationResult(ChangeResultBase):
    kind: Literal["embedding_migration"] = "embedding_migration"
    old_space_id: str
    new_space_id: str
    query_encoder_revision: str
    document_encoder_revision: str
    target_generation: str
    indexed_record_count: int | None = Field(default=None, ge=0)
    pending_record_count: int | None = Field(default=None, ge=0)
    verification_report_id: str | None = None
    cleanup_report_id: str | None = None


class ModelRevisionResult(ChangeResultBase):
    kind: Literal["model_revision"] = "model_revision"
    logical_role: str
    old_revision: str
    new_revision: str
    producer_revision: str
    prompt_schema_revision: str
    in_flight_policy: Literal["drain", "preserve_revision", "stop"]
    validation_report_id: str | None = None


class DatabaseMigrationResult(ChangeResultBase):
    kind: Literal["database_migration"] = "database_migration"
    source_target_fingerprint: str
    target_fingerprint: str
    source_fence_epoch: int = Field(ge=0)
    source_intent_id: str
    target_receipt_id: str
    schema_revision: str
    copy_checkpoint: int | None = Field(default=None, ge=0)
    verification_report_id: str | None = None
    cutover_ack_state: Literal["pending", "acknowledged", "ambiguous"]


class CacheResetResult(ChangeResultBase):
    kind: Literal["cache_reset"] = "cache_reset"
    old_key_generation: str
    new_key_generation: str
    owned_prefix: str
    ttl_policy_revision: str
    purge_status: Literal["pending", "complete", "incomplete"]
    purge_report_id: str | None = None


class WorkerHandoverResult(ChangeResultBase):
    kind: Literal["worker_handover"] = "worker_handover"
    source_generation: str = Field(min_length=1, max_length=128)
    target_generation: str = Field(min_length=1, max_length=128)
    old_owner_epoch: int = Field(ge=0)
    new_owner_epoch: int = Field(ge=0)
    payload_contract_version: int = Field(ge=1)
    pending_job_count: int | None = Field(default=None, ge=0)
    lease_transfer_status: Literal["pending", "complete", "incomplete"]
    ack_reconciliation_status: Literal["pending", "complete", "incomplete"]
    old_owner_release_report_id: str | None = None


type ChangeResult = Annotated[
    ProjectionRebuildResult
    | EmbeddingMigrationResult
    | ModelRevisionResult
    | DatabaseMigrationResult
    | CacheResetResult
    | WorkerHandoverResult,
    Field(discriminator="kind"),
]


_RESULT_ADAPTER = TypeAdapter(ChangeResult)


class OperationRecord(ChangeModel):
    operation_id: str = Field(min_length=1)
    plan_id: str = Field(min_length=1)
    deployment_id: str = Field(min_length=1)
    status: ChangeStatus
    operation_revision: int = Field(ge=1)
    fence_epoch: int = Field(ge=1)
    checkpoint: OperationCheckpoint
    result: ChangeResult | None = None
    error_code: str | None = None
    created_at: datetime
    updated_at: datetime
    activated_at: datetime | None = None


class CleanupSweepReport(ChangeModel):
    """Sanitized bounded result of one automatic projection-cleanup batch."""

    deployment_id: str = Field(min_length=1)
    scanned: int = Field(ge=0)
    eligible: int = Field(ge=0)
    cleaned: int = Field(ge=0)
    deferred: int = Field(ge=0)
    failed: int = Field(ge=0)
    failed_operation_ids: tuple[str, ...] = ()
    next_cursor: str | None = None


class ChangeContext(Protocol):
    """Strategy hooks receive immutable plan plus durable progress callbacks."""

    @property
    def plan(self) -> ChangePlan: ...

    @property
    def operation(self) -> OperationRecord: ...

    async def checkpoint(self, checkpoint: OperationCheckpoint) -> OperationRecord: ...


class ChangeStrategy(Protocol):
    """Category strategy for preparation, verification and scoped retirement."""

    async def execute(self, context: ChangeContext) -> None: ...

    async def verify(self, context: ChangeContext) -> ChangeResult: ...

    async def activate(self, context: ChangeContext, result: ChangeResult) -> None: ...

    async def cleanup(self, context: ChangeContext, result: ChangeResult) -> ChangeResult: ...


class RevisionGuard(Protocol):
    async def current_revision(self, logical_service_id: str) -> str: ...

    async def current_target_fingerprint(self, config_id: str) -> str: ...


class ChangeStore(Protocol):
    async def create_schema(self) -> None: ...

    async def save_plan(self, plan: ChangePlan) -> None: ...

    async def get_plan(self, plan_id: str) -> ChangePlan: ...

    async def claim(self, plan: ChangePlan) -> OperationRecord: ...

    async def resume(self, operation_id: str) -> OperationRecord: ...

    async def claim_cleanup(self, operation_id: str) -> OperationRecord: ...

    async def recover_cleanup_fence(
        self,
        request: CleanupFenceRecoveryRequest,
        proof: CleanupQuiescenceProof,
        *,
        now: datetime,
    ) -> CleanupFenceRecoveryReceipt: ...

    async def get_operation(self, operation_id: str) -> OperationRecord: ...

    async def get_operation_for_plan(self, plan_id: str) -> OperationRecord: ...

    async def list_cleanup_candidates(
        self, deployment_id: str, *, after_operation_id: str | None, limit: int
    ) -> tuple[tuple[OperationRecord, ...], str | None]: ...

    async def update_operation(
        self,
        operation: OperationRecord,
        *,
        status: ChangeStatus | None = None,
        checkpoint: OperationCheckpoint | None = None,
        result: ChangeResult | None = None,
        error_code: str | None = None,
        activated_at: datetime | None = None,
    ) -> OperationRecord: ...

    async def release(self, operation: OperationRecord) -> None: ...
