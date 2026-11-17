"""Typed, quote-free contracts for explicit goal fulfilment (RM60).

These types describe pinned source snapshots. They do not assert that a cited
natural-language span is true; that assertion belongs to the trusted host.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Contract(BaseModel):
    # Pydantic's strict tuple validation rejects the JSON arrays that the
    # ordinary WRITE projector round-trips as Python dicts. Public entry
    # points require these typed instances; scalar fields below remain typed.
    model_config = ConfigDict(frozen=True, extra="forbid")


class SourceSnapshotRef(_Contract):
    namespace: str = Field(min_length=1, strict=True)
    record_id: str = Field(min_length=1, strict=True)
    version: int = Field(ge=1, strict=True)
    source_binding_hash: str = Field(pattern=r"^[0-9a-f]{16}$", strict=True)
    envelope_sha256: str | None = Field(pattern=r"^[0-9a-f]{64}$", strict=True)


class ClaimEndpointRef(SourceSnapshotRef):
    occurrence_id: str = Field(min_length=1, strict=True)
    assertion_key_digest: str = Field(min_length=1, strict=True)

    @model_validator(mode="after")
    def _envelope_required(self) -> ClaimEndpointRef:
        if self.envelope_sha256 is None:
            raise ValueError("claim endpoint requires an envelope digest")
        return self


class RelationshipCitation(_Contract):
    source: SourceSnapshotRef
    seg_index: Literal[0] = 0
    start: int = Field(ge=0, strict=True)
    end: int = Field(gt=0, strict=True)

    @model_validator(mode="after")
    def _ordered(self) -> RelationshipCitation:
        if self.end <= self.start:
            raise ValueError("relationship citation needs a nonempty span")
        if self.source.envelope_sha256 is not None:
            raise ValueError("relationship citation must cite a raw source")
        return self


class GoalFulfilmentProof(_Contract):
    kind: Literal["explicit_goal_fulfilment"] = "explicit_goal_fulfilment"
    format_version: Literal[1] = 1
    goal: ClaimEndpointRef
    event: ClaimEndpointRef
    relationship_support: tuple[RelationshipCitation, ...] = Field(min_length=1)
    dependencies: tuple[SourceSnapshotRef, ...] = Field(min_length=1)
    asserted_by: str = Field(min_length=1, strict=True)
    request_digest: str = Field(pattern=r"^[0-9a-f]{64}$", strict=True)
    carrier_record_id: str = Field(min_length=1, strict=True)
    carrier_envelope_sha256: str = Field(pattern=r"^[0-9a-f]{64}$", strict=True)
    proof_digest: str = Field(pattern=r"^[0-9a-f]{64}$", strict=True)

    @model_validator(mode="after")
    def _canonical_collections(self) -> GoalFulfilmentProof:
        citations = sorted(
            self.relationship_support,
            key=lambda c: (
                c.source.namespace,
                c.source.record_id,
                c.source.version,
                c.start,
                c.end,
            ),
        )
        if list(self.relationship_support) != citations or len(set(citations)) != len(citations):
            raise ValueError("relationship citations must be unique and sorted")
        deps = sorted(self.dependencies, key=lambda d: (d.namespace, d.record_id))
        if list(self.dependencies) != deps:
            raise ValueError("dependencies must be sorted")
        keys = [(d.namespace, d.record_id) for d in deps]
        if len(keys) != len(set(keys)):
            raise ValueError("dependencies must have one pinned snapshot per record")
        return self


class GoalWatchTrigger(_Contract):
    kind: Literal["goal_fulfilment"] = "goal_fulfilment"
    format_version: Literal[1] = 1
    goal: ClaimEndpointRef
