"""Task-owned records deployment admission for destructive in-place rebuilds."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from memspine.services.storage.provider_maintenance_sql import SqlMaintenanceStore


@runtime_checkable
class MaintenanceProvider(Protocol):
    """Optional records-store capability; Mongo's contract is unchanged."""

    def maintenance_admission(self) -> SqlMaintenanceStore: ...


@dataclass(slots=True)
class MaintenanceAdmissionToken:
    deployment_id: str
    holder_id: str
    owner_nonce: str
    epoch: int
    kind: Literal["read", "mutation", "coordinator"]
    operation_id: str | None = None
    released: bool = False

    def require_live(self) -> None:
        if self.released:
            raise RuntimeError("maintenance holder was released")
        if self.kind == "coordinator" and self.operation_id != self.owner_nonce:
            raise RuntimeError("maintenance coordinator identity is invalid")


class _StrictMaintenanceProof(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class MaintenanceHolderSnapshot(_StrictMaintenanceProof):
    """Exact persisted holder identity; no field is inferred or filtered."""

    deployment_id: str = Field(min_length=1, max_length=256)
    holder_id: str = Field(min_length=1, max_length=128)
    owner_nonce: str = Field(min_length=1, max_length=128)
    epoch: int = Field(ge=0)
    kind: Literal["read", "mutation", "coordinator"]
    operation_id: str | None
    created_at: str = Field(min_length=1, max_length=64)


class MaintenanceRecoveryInventory(_StrictMaintenanceProof):
    """Canonical observed row set tied to one fenced operation revision."""

    deployment_id: str = Field(min_length=1, max_length=256)
    operation_id: str = Field(min_length=1, max_length=128)
    operation_revision: int = Field(ge=1)
    epoch: int = Field(ge=0)
    state: Literal["exclusive", "destructive", "failed"]
    holders: tuple[MaintenanceHolderSnapshot, ...]

    @model_validator(mode="after")
    def validate_holder_order(self) -> MaintenanceRecoveryInventory:
        ids = tuple(holder.holder_id for holder in self.holders)
        if ids != tuple(sorted(set(ids))):
            raise ValueError("maintenance recovery inventory holder IDs must be unique and sorted")
        if any(holder.deployment_id != self.deployment_id for holder in self.holders):
            raise ValueError("maintenance recovery inventory crosses deployments")
        return self


class MaintenanceRecoveryRequest(_StrictMaintenanceProof):
    """Exact prior owner and the records deployment scope being recovered."""

    deployment_id: str = Field(min_length=1, max_length=256)
    operation_id: str = Field(min_length=1, max_length=128)
    expected_operation_revision: int = Field(ge=1)
    expected_epoch: int = Field(ge=0)
    evidence_reference: str = Field(min_length=1, max_length=256)
    actor: str = Field(min_length=1, max_length=128)
    quiescence_scope: Literal["records_deployment_all_projectors"]
    inventory: MaintenanceRecoveryInventory

    @model_validator(mode="after")
    def validate_inventory_binding(self) -> MaintenanceRecoveryRequest:
        if (
            self.inventory.deployment_id != self.deployment_id
            or self.inventory.operation_id != self.operation_id
            or self.inventory.operation_revision != self.expected_operation_revision
            or self.inventory.epoch != self.expected_epoch
        ):
            raise ValueError("maintenance recovery request inventory is misbound")
        return self


class MaintenanceQuiescenceProof(_StrictMaintenanceProof):
    """Application attestation that all original deployment work stopped.

    These required declarations are a guard contract, not an automatic proof
    of process quiescence. The trusted application guard must verify them.
    """

    deployment_id: str = Field(min_length=1, max_length=256)
    operation_id: str = Field(min_length=1, max_length=128)
    operation_revision: int = Field(ge=1)
    epoch: int = Field(ge=0)
    evidence_reference: str = Field(min_length=1, max_length=256)
    proof_id: str = Field(min_length=1, max_length=128)
    issued_at: datetime
    expires_at: datetime
    quiescence_scope: Literal["records_deployment_all_projectors"]
    records_scope: Literal["all_records"]
    projector_scope: Literal["all_projectors"]
    reader_scope: Literal["all_readers"]
    writer_scope: Literal["all_writers"]
    worker_scope: Literal["all_workers"]
    descendant_scope: Literal["coordinator_and_descendants"]
    holder_attestation: Literal["listed_holders_and_coordinator_stopped_cannot_resume"]
    inventory: MaintenanceRecoveryInventory

    @model_validator(mode="after")
    def validate_window(self) -> MaintenanceQuiescenceProof:
        if self.issued_at.tzinfo is None or self.expires_at.tzinfo is None:
            raise ValueError("maintenance recovery proof timestamps must be timezone-aware")
        if self.expires_at <= self.issued_at:
            raise ValueError("maintenance recovery proof expiry must follow issue time")
        if (
            self.inventory.deployment_id != self.deployment_id
            or self.inventory.operation_id != self.operation_id
            or self.inventory.operation_revision != self.operation_revision
            or self.inventory.epoch != self.epoch
        ):
            raise ValueError("maintenance recovery proof inventory is misbound")
        return self


def validate_maintenance_recovery_proof(
    request: MaintenanceRecoveryRequest,
    proof: MaintenanceQuiescenceProof,
    *,
    now: datetime | None = None,
) -> None:
    """Validate full deployment scope and exact owner state before and inside CAS."""
    instant = datetime.now(UTC) if now is None else now
    if instant.tzinfo is None:
        raise ValueError("maintenance recovery clock must be timezone-aware")
    # model_copy/model_construct bypass Pydantic's normal field validation.
    # Reconstruct both exact types at every trust boundary before using fields.
    try:
        if (
            type(request) is not MaintenanceRecoveryRequest
            or type(proof) is not MaintenanceQuiescenceProof
        ):
            raise ValueError("maintenance recovery types are non-current")
        MaintenanceRecoveryRequest.model_validate(request.model_dump(mode="python"))
        MaintenanceQuiescenceProof.model_validate(proof.model_dump(mode="python"))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("application maintenance quiescence proof is malformed") from exc
    if (
        request.quiescence_scope != "records_deployment_all_projectors"
        or proof.quiescence_scope != request.quiescence_scope
        or proof.records_scope != "all_records"
        or proof.projector_scope != "all_projectors"
        or proof.reader_scope != "all_readers"
        or proof.writer_scope != "all_writers"
        or proof.worker_scope != "all_workers"
        or proof.descendant_scope != "coordinator_and_descendants"
        or proof.holder_attestation != "listed_holders_and_coordinator_stopped_cannot_resume"
        or proof.inventory != request.inventory
        or proof.deployment_id != request.deployment_id
        or proof.operation_id != request.operation_id
        or proof.operation_revision != request.expected_operation_revision
        or proof.epoch != request.expected_epoch
        or proof.evidence_reference != request.evidence_reference
        or proof.issued_at > instant
        or proof.expires_at <= instant
    ):
        raise ValueError(
            "application maintenance quiescence proof is stale, misbound or incomplete"
        )


class MaintenanceQuiescenceGuard(Protocol):
    async def prove_quiescence(
        self, request: MaintenanceRecoveryRequest
    ) -> MaintenanceQuiescenceProof: ...
