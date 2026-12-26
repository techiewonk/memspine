"""What a projection switch is: generations, manifests, routes and evidence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal, Protocol

from pydantic import Field, model_validator

from memspine.providers.settings import StrictSettings
from memspine.services.storage.graph_rebuild_port import GraphRouteCertificate
from memspine.services.storage.records_port import binding_source_name


class SwitchManifestStatus(StrEnum):
    PLANNED = "planned"
    BUILDING = "building"
    CATCHING_UP = "catching_up"
    VERIFYING = "verifying"
    ACTIVE = "active"
    RETAINED = "retained"
    CLEANUP_PENDING = "cleanup_pending"
    CLEANED = "cleaned"
    FAILED = "failed"


class GenerationStatus(StrEnum):
    BUILDING = "building"
    ACTIVE = "active"
    RETAINED = "retained"
    CLEANUP_PENDING = "cleanup_pending"
    CLEANED = "cleaned"
    FAILED = "failed"


class SwitchModel(StrictSettings):
    """Strict immutable switch metadata."""


class ProjectionGeneration(SwitchModel):
    deployment_id: str = Field(min_length=1)
    logical_service_id: str = Field(min_length=1)
    generation_id: str = Field(min_length=1, max_length=128)
    provider: str = Field(min_length=1)
    target_fingerprint: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    status: GenerationStatus
    revision: int = Field(default=1, ge=1)
    checkpoint_seq: int = Field(default=0, ge=0)
    erase_checkpoint_seq: int = Field(default=0, ge=0)
    frozen: bool = False
    updated_at: datetime

    def model_post_init(self, __context: object) -> None:
        super().model_post_init(__context)
        if self.updated_at.tzinfo is None:
            raise ValueError("generation timestamp must be timezone-aware")

    @property
    def physical_generation_id(self) -> str:
        from memspine.providers.placement import physical_generation_id

        return physical_generation_id(self.logical_service_id, self.generation_id)


class ProjectionSwitchManifest(SwitchModel):
    schema_version: Literal[1] = 1
    switch_id: str = Field(min_length=1)
    deployment_id: str = Field(min_length=1)
    source_provider: str = Field(min_length=1)
    target_provider: str = Field(min_length=1)
    source_generation: str = Field(min_length=1, max_length=128)
    target_generation: str = Field(min_length=1, max_length=128)
    source_target_fingerprint: str = Field(min_length=1)
    target_fingerprint: str = Field(min_length=1)
    config_fingerprint: str = Field(min_length=1)
    status: SwitchManifestStatus
    revision: int = Field(ge=1)
    snapshot_checkpoint_seq: int | None = Field(default=None, ge=0)
    target_checkpoint_seq: int = Field(default=0, ge=0)
    cutover_head_seq: int | None = Field(default=None, ge=0)
    erase_checkpoint_seq: int = Field(default=0, ge=0)
    created_at: datetime
    activated_at: datetime | None = None
    expires_at: datetime | None = None
    last_error_code: str | None = None


class SourceSnapshot(SwitchModel):
    snapshot_id: str = Field(min_length=1)
    checkpoint_seq: int = Field(ge=0)
    head_seq: int = Field(ge=0)
    complete: bool
    evidence_id: str = Field(min_length=1)
    missing_ranges: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_complete(self) -> SourceSnapshot:
        if self.complete and self.missing_ranges:
            raise ValueError("complete source snapshot cannot report missing ranges")
        if self.checkpoint_seq > self.head_seq:
            raise ValueError("snapshot checkpoint exceeds source head")
        return self

    def require_complete(self) -> SourceSnapshot:
        if not self.complete or self.missing_ranges:
            raise ValueError("authoritative source snapshot is incomplete")
        return self


class ReplayBatch(SwitchModel):
    source_checkpoint_seq: int = Field(ge=0)
    target_checkpoint_seq: int = Field(ge=0)
    done: bool


class ProjectionVerificationEvidence(SwitchModel):
    report_id: str = Field(min_length=1)
    source_head_seq: int = Field(ge=0)
    target_checkpoint_seq: int = Field(ge=0)
    erase_checkpoint_seq: int = Field(ge=0)
    owner_id: str = Field(min_length=1)
    target_fingerprint: str = Field(min_length=1)
    successful_probes: tuple[str, ...] = Field(min_length=1)
    failed_probes: tuple[str, ...] = ()


class CleanupEvidence(SwitchModel):
    report_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    generation_id: str = Field(min_length=1, max_length=128)
    target_fingerprint: str = Field(min_length=1)
    deleted: bool
    remaining_references: int = Field(ge=0)


@dataclass(frozen=True, slots=True)
class ActiveProjectionRoute:
    """A route backed by a completed and persisted projection activation."""

    operation_id: str
    deployment_id: str
    projector_name: str
    category: Literal["graph", "vector", "lexical"]
    logical_service_id: str
    provider: str
    target_fingerprint: str
    generation_id: str
    source_provider: str
    source_target_fingerprint: str
    source_generation_id: str
    target_checkpoint_seq: int
    verification_sha256: str

    @property
    def physical_generation_id(self) -> str:
        from memspine.providers.placement import physical_generation_id

        return physical_generation_id(self.logical_service_id, self.generation_id)


def graph_route_from_certificate(
    certificate: GraphRouteCertificate,
) -> ActiveProjectionRoute | None:
    """Resolve the selected graph route from the one binding certificate."""
    if certificate.proof_kind == "initial":
        return None
    provider_name = binding_source_name(certificate.provider)
    return ActiveProjectionRoute(
        operation_id=certificate.proof_id,
        deployment_id=certificate.deployment_id,
        projector_name="graph",
        category="graph",
        logical_service_id="graph.primary",
        provider=provider_name,
        target_fingerprint=certificate.target_fingerprint,
        generation_id=certificate.generation_id,
        source_provider=provider_name,
        source_target_fingerprint=certificate.target_fingerprint,
        source_generation_id=certificate.generation_id,
        target_checkpoint_seq=certificate.checkpoint_seq,
        verification_sha256=certificate.proof_sha256,
    )


def _projector_for_service(category: str, logical_service_id: str) -> str:
    canonical_projectors = {
        ("graph", "graph.primary"): "graph",
        ("vector", "vector"): "vectors",
        ("lexical", "lexical"): "lexical",
    }
    try:
        return canonical_projectors[(category, logical_service_id)]
    except KeyError:
        raise RuntimeError(
            f"projection switch logical service {logical_service_id!r} cannot route "
            f"category {category!r}"
        ) from None


def _detail_int(details: object, key: str) -> int:
    if not isinstance(details, dict):
        raise RuntimeError("persisted switch checkpoint details are invalid")
    value = details.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise RuntimeError(f"persisted switch checkpoint {key!r} is invalid")
    return value


class ProjectionSwitchBackend(Protocol):
    """Adapter hooks required for a safe projection-generation switch."""

    async def stop_admission(self, deployment_id: str, fence_epoch: int) -> None: ...

    async def capture_snapshot(self, deployment_id: str) -> SourceSnapshot: ...

    async def prepare_owned_target(self, generation: ProjectionGeneration) -> None: ...

    async def restore_snapshot(self, snapshot_id: str, generation: ProjectionGeneration) -> int: ...

    async def replay_batch(
        self,
        *,
        deployment_id: str,
        source_generation: str,
        target: ProjectionGeneration,
        after_seq: int,
        through_seq: int,
        max_events: int,
    ) -> ReplayBatch: ...

    async def complete_erasures(
        self,
        *,
        deployment_id: str,
        source_generation: str,
        target: ProjectionGeneration,
    ) -> int: ...

    async def verify(
        self,
        *,
        source: ProjectionGeneration,
        target: ProjectionGeneration,
        source_head_seq: int,
        erase_checkpoint_seq: int,
    ) -> ProjectionVerificationEvidence: ...

    async def activate_target(
        self,
        *,
        deployment_id: str,
        expected_source_revision: str,
        source: ProjectionGeneration,
        target: ProjectionGeneration,
        evidence: ProjectionVerificationEvidence,
    ) -> None: ...

    async def freeze_source(self, generation: ProjectionGeneration) -> None: ...

    async def has_live_references(self, generation: ProjectionGeneration) -> bool: ...

    async def delete_owned_generation(
        self, generation: ProjectionGeneration
    ) -> CleanupEvidence: ...


class ProjectionSwitchStore(Protocol):
    async def create_schema(self) -> None: ...

    async def get_generation(
        self, deployment_id: str, logical_service_id: str, generation_id: str
    ) -> ProjectionGeneration: ...

    async def save_generation(
        self, generation: ProjectionGeneration, *, expected_revision: int | None
    ) -> None: ...

    async def get_switch(self, switch_id: str) -> ProjectionSwitchManifest | None: ...

    async def save_switch(
        self, manifest: ProjectionSwitchManifest, *, expected_revision: int | None
    ) -> None: ...
