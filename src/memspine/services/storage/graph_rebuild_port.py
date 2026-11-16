"""Durable graph-generation route and admission contracts (RM-165).

The records database owns the route, mutation admission, and graph checkpoint.
Neo4j owns only rebuildable graph rows.  A lease expiry is never evidence that
a former writer has stopped: recovery of an abandoned holder needs an explicit
quiescence proof from the deployment controller.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _StrictGraphProof(BaseModel):
    """Current graph proof payloads reject coercion and unknown fields."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


__all__ = [
    "GraphAdmissionSnapshot",
    "GraphAdmissionState",
    "GraphAdmissionToken",
    "GraphRebuildOperation",
    "GraphRebuildQuiescenceGuard",
    "GraphRebuildQuiescenceProof",
    "GraphRebuildRecoveryReceipt",
    "GraphRebuildRecoveryRequest",
    "GraphRouteCertificate",
    "GraphRoutePort",
    "initial_graph_route",
    "validate_graph_recovery_proof",
]

GraphAdmissionState = Literal["open", "draining"]
GraphProofKind = Literal["initial", "provider_switch", "rebuild"]
GraphRebuildState = Literal[
    "preparing",
    "replaying",
    "draining",
    "verified",
    "active",
    "cleaned",
    "failed",
    "aborted",
    "target_cleaned",
]


@dataclass(frozen=True, slots=True)
class GraphRouteCertificate:
    """The one selected graph generation and the evidence that selected it."""

    deployment_id: str
    provider: str
    target_fingerprint: str
    generation_id: str
    checkpoint_seq: int
    epoch: int
    proof_kind: GraphProofKind
    proof_id: str
    proof_sha256: str
    schema_version: Literal[1] = 1

    def __post_init__(self) -> None:
        if (
            any(
                not isinstance(value, str)
                for value in (
                    self.deployment_id,
                    self.provider,
                    self.target_fingerprint,
                    self.generation_id,
                    self.proof_kind,
                    self.proof_id,
                    self.proof_sha256,
                )
            )
            or type(self.schema_version) is not int
            or not self.deployment_id
            or not self.provider
            or not self.target_fingerprint
            or not self.generation_id
            or not self.proof_id
            or len(self.proof_sha256) != 64
            or type(self.checkpoint_seq) is not int
            or type(self.epoch) is not int
            or self.checkpoint_seq < 0
            or self.epoch < 0
            or self.schema_version != 1
            or self.proof_kind not in {"initial", "provider_switch", "rebuild"}
            or not all(char in "0123456789abcdef" for char in self.proof_sha256)
        ):
            raise ValueError("invalid graph route certificate")

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> GraphRouteCertificate:
        if set(raw) != {field.name for field in fields(cls)}:
            raise ValueError("graph route certificate has a non-current schema")
        return cls(**raw)


def initial_graph_route(
    deployment_id: str,
    provider: str,
    target_fingerprint: str,
    generation_id: str,
    checkpoint_seq: int = 0,
) -> GraphRouteCertificate:
    """Build the deterministic certificate for a first-cycle initial binding."""
    identity = {
        "provider": provider,
        "target_fingerprint": target_fingerprint,
        "generation_id": generation_id,
        "checkpoint_seq": checkpoint_seq,
    }
    proof = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return GraphRouteCertificate(
        deployment_id,
        provider,
        target_fingerprint,
        generation_id,
        checkpoint_seq,
        0,
        "initial",
        "initial",
        proof,
    )


@dataclass(slots=True)
class GraphAdmissionToken:
    """One explicitly released holder; a copied context cannot reuse it after release."""

    deployment_id: str
    generation_id: str
    epoch: int
    holder_id: str
    kind: Literal["read", "mutation", "coordinator"]
    owner_nonce: str
    operation_id: str | None = None
    released: bool = False

    def require_live(self) -> None:
        if self.released:
            raise RuntimeError("graph admission token was released")
        if self.kind == "coordinator" and not self.operation_id:
            raise RuntimeError("graph coordinator token lacks its operation identity")


@dataclass(frozen=True, slots=True)
class GraphAdmissionSnapshot:
    deployment_id: str
    generation_id: str
    epoch: int
    state: GraphAdmissionState
    operation_id: str | None
    revision: int


@dataclass(frozen=True, slots=True)
class GraphRebuildOperation:
    """Current-only durable rebuild journal; source and target identity never change."""

    operation_id: str
    deployment_id: str
    source: GraphRouteCertificate
    target_generation_id: str
    state: GraphRebuildState
    revision: int
    target_cursor_seq: int = 0
    captured_head_seq: int | None = None
    source_head_seq: int | None = None
    erase_checkpoint_seq: int | None = None
    target: GraphRouteCertificate | None = None
    verification_report_id: str | None = None
    verification_sha256: str | None = None
    recovery_proof_id: str | None = None
    recovery_evidence_reference: str | None = None
    recovered_at: str | None = None
    recovery_expected_revision: int | None = None
    recovery_expected_epoch: int | None = None
    recovery_actor: str | None = None
    recovery_parent_operation_id: str | None = None
    schema_version: Literal[1] = 1

    def __post_init__(self) -> None:
        if (
            type(self.schema_version) is not int
            or self.schema_version != 1
            or not self.operation_id
            or self.deployment_id != self.source.deployment_id
            or not self.target_generation_id
            or self.target_generation_id == self.source.generation_id
            or self.state
            not in {
                "preparing",
                "replaying",
                "draining",
                "verified",
                "active",
                "cleaned",
                "failed",
                "aborted",
                "target_cleaned",
            }
            or type(self.revision) is not int
            or self.revision < 1
            or type(self.target_cursor_seq) is not int
            or self.target_cursor_seq < 0
        ):
            raise ValueError("invalid graph rebuild operation")
        for value in (
            self.captured_head_seq,
            self.source_head_seq,
            self.erase_checkpoint_seq,
        ):
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError("invalid graph rebuild checkpoint")
        if self.target is not None and (
            self.target.deployment_id != self.deployment_id
            or self.target.provider != self.source.provider
            or self.target.target_fingerprint != self.source.target_fingerprint
            or self.target.generation_id != self.target_generation_id
            or self.target.epoch != self.source.epoch + 1
            or self.target.proof_kind != "rebuild"
            or self.target.proof_id != self.operation_id
        ):
            raise ValueError("graph rebuild target certificate does not belong to this operation")
        if self.state in {"verified", "active", "cleaned"} and (
            self.target is None
            or self.source_head_seq != self.target.checkpoint_seq
            or self.target_cursor_seq != self.source_head_seq
            or self.verification_report_id is None
            or self.verification_sha256 != self.target.proof_sha256
            or self.erase_checkpoint_seq is None
            or self.erase_checkpoint_seq < self.source_head_seq
        ):
            raise ValueError("verified graph rebuild lacks complete target evidence")
        if any(
            value is not None
            for value in (
                self.recovery_proof_id,
                self.recovery_evidence_reference,
                self.recovered_at,
                self.recovery_expected_revision,
                self.recovery_expected_epoch,
                self.recovery_actor,
            )
        ) and not all(
            value is not None
            for value in (
                self.recovery_proof_id,
                self.recovery_evidence_reference,
                self.recovered_at,
                self.recovery_expected_revision,
                self.recovery_expected_epoch,
                self.recovery_actor,
            )
        ):
            raise ValueError("graph rebuild recovery receipt fields are incomplete")
        if self.recovery_expected_revision is not None and (
            type(self.recovery_expected_revision) is not int
            or self.recovery_expected_revision < 1
            or type(self.recovery_expected_epoch) is not int
            or self.recovery_expected_epoch < 0
        ):
            raise ValueError("graph rebuild recovery receipt has invalid expected state")
        if self.recovery_actor is not None and (
            not isinstance(self.recovery_actor, str) or not self.recovery_actor
        ):
            raise ValueError("graph rebuild recovery actor is invalid")

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> GraphRebuildOperation:
        if set(raw) != {field.name for field in fields(cls)}:
            raise ValueError("graph rebuild operation has a non-current schema")
        source = raw["source"]
        target = raw["target"]
        if not isinstance(source, dict) or (target is not None and not isinstance(target, dict)):
            raise ValueError("graph rebuild operation certificates are invalid")
        return cls(
            **{
                **raw,
                "source": GraphRouteCertificate.from_mapping(source),
                "target": None if target is None else GraphRouteCertificate.from_mapping(target),
            }
        )


class GraphRebuildRecoveryRequest(_StrictGraphProof):
    """Exact abandoned rebuild and durable epoch proposed for recovery."""

    deployment_id: str = Field(min_length=1, max_length=256)
    operation_id: str = Field(min_length=1, max_length=128)
    expected_operation_revision: int = Field(ge=1, strict=True)
    expected_epoch: int = Field(ge=0, strict=True)
    evidence_reference: str = Field(min_length=1, max_length=256)
    actor: str = Field(min_length=1, max_length=128)


class GraphRebuildQuiescenceProof(_StrictGraphProof):
    """Application-issued proof that every original graph writer stopped."""

    deployment_id: str = Field(min_length=1, max_length=256)
    operation_id: str = Field(min_length=1, max_length=128)
    operation_revision: int = Field(ge=1, strict=True)
    epoch: int = Field(ge=0, strict=True)
    evidence_reference: str = Field(min_length=1, max_length=256)
    proof_id: str = Field(min_length=1, max_length=128)
    issued_at: datetime
    expires_at: datetime

    @model_validator(mode="after")
    def validate_window(self) -> GraphRebuildQuiescenceProof:
        if self.issued_at.tzinfo is None or self.expires_at.tzinfo is None:
            raise ValueError("graph recovery proof timestamps must be timezone-aware")
        if self.expires_at <= self.issued_at:
            raise ValueError("graph recovery proof expiry must follow issue time")
        return self


class GraphRebuildQuiescenceGuard(Protocol):
    """No default implementation: the application proves real worker quiescence."""

    async def prove_quiescence(
        self, request: GraphRebuildRecoveryRequest
    ) -> GraphRebuildQuiescenceProof: ...


@dataclass(frozen=True, slots=True)
class GraphRebuildRecoveryReceipt:
    deployment_id: str
    operation_id: str
    operation_revision: int
    previous_epoch: int
    reopened_epoch: int
    proof_id: str
    recovered_at: str
    target_already_active: bool = False


def validate_graph_recovery_proof(
    request: GraphRebuildRecoveryRequest,
    proof: GraphRebuildQuiescenceProof,
    *,
    now: datetime | None = None,
) -> None:
    """Reject a stale or misbound application proof, including after lock waits."""
    instant = datetime.now(UTC) if now is None else now
    if instant.tzinfo is None:
        raise ValueError("graph recovery clock must be timezone-aware")
    if (
        proof.deployment_id != request.deployment_id
        or proof.operation_id != request.operation_id
        or proof.operation_revision != request.expected_operation_revision
        or proof.epoch != request.expected_epoch
        or proof.evidence_reference != request.evidence_reference
        or proof.issued_at > instant
        or proof.expires_at <= instant
    ):
        raise ValueError("application graph quiescence proof is stale or misbound")


@runtime_checkable
class GraphRoutePort(Protocol):
    """Atomic route/fence operations beside the records log and projector offset.

    ``fence`` refuses new holders and drains already admitted mutation holders.
    A coordinator token can work while draining only for the same operation.
    ``activate`` commits the verified route, binding, and graph offset together.
    Neither a timed-out holder nor a stale expected epoch may be silently stolen.
    """

    async def active_route(self, deployment_id: str) -> GraphRouteCertificate | None: ...

    async def admission_state(self, deployment_id: str) -> GraphAdmissionSnapshot | None: ...

    async def enter(
        self,
        deployment_id: str,
        generation_id: str,
        epoch: int,
        *,
        kind: Literal["read", "mutation"],
        holder_id: str,
        owner_nonce: str,
    ) -> GraphAdmissionToken: ...

    async def fork_read(
        self, parent: GraphAdmissionToken, *, holder_id: str, owner_nonce: str
    ) -> GraphAdmissionToken:
        """Pin a supervised child read to a still-live parent, even after cutover."""
        ...

    async def exit(self, token: GraphAdmissionToken) -> None: ...

    async def discard_acquisition(self, token: GraphAdmissionToken) -> None:
        """Idempotently release only an exact caller-owned ambiguous acquisition."""
        ...

    async def validate_holder(self, token: GraphAdmissionToken) -> None: ...

    async def fence(
        self, deployment_id: str, generation_id: str, epoch: int, operation_id: str
    ) -> int: ...

    async def active_mutation_holders(self, deployment_id: str, operation_id: str) -> int: ...

    async def live_holders(self, deployment_id: str, generation_id: str) -> int:
        """Count every durable read, mutation and coordinator pin before retirement."""
        ...

    async def enter_coordinator(
        self,
        deployment_id: str,
        operation_id: str,
        epoch: int,
        *,
        holder_id: str,
        owner_nonce: str,
    ) -> GraphAdmissionToken: ...

    async def activate(
        self,
        source: GraphRouteCertificate,
        target: GraphRouteCertificate,
        operation_id: str,
    ) -> None: ...

    async def abort(
        self, source: GraphRouteCertificate, operation_id: str
    ) -> GraphRouteCertificate:
        """Reopen the unchanged source only after failed work and all writers drain."""
        ...

    async def get_rebuild(self, operation_id: str) -> GraphRebuildOperation | None: ...

    async def list_rebuilds(
        self, deployment_id: str, *, after_operation_id: str | None = None, limit: int = 100
    ) -> tuple[GraphRebuildOperation, ...]:
        """Keyset page of typed rebuilds, including terminal rows for schema validation."""
        ...

    async def save_rebuild(
        self, operation: GraphRebuildOperation, *, expected_revision: int | None
    ) -> None:
        """Create if absent, or CAS the next revision; exact retries are idempotent."""
        ...

    async def recover_abandoned(
        self,
        request: GraphRebuildRecoveryRequest,
        proof: GraphRebuildQuiescenceProof,
    ) -> GraphRebuildRecoveryReceipt:
        """CAS invalidation and source reopen with proof in one transaction."""
        ...
