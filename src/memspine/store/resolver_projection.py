"""Quote-free receipts for post-finalization resolver contributions.

The manifest names deposited canonical claim records and exact raw source
snapshots. It never carries a mention surface, context, or inferred type.
Those are read from the guarded current claim only after the effect is COMPLETE.
"""

from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from memspine.schemas.durable.semantic import SemanticEnvelope


class RawSourceProof(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    namespace: str = Field(min_length=1)
    record_id: str = Field(min_length=1)
    version: int = Field(ge=1)
    content_hash: str = Field(min_length=16)
    erasure_generation: int = Field(ge=0)


class ResolverClaimReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    record_id: str = Field(min_length=1)
    version: int = Field(ge=1)
    envelope_digest: str = Field(min_length=16)
    raw_sources: tuple[RawSourceProof, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_sources(self) -> ResolverClaimReceipt:
        ids = [source.record_id for source in self.raw_sources]
        if len(ids) != len(set(ids)):
            raise ValueError("resolver claim repeats a raw source")
        return self


class ResolverProjectionManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    claims: tuple[ResolverClaimReceipt, ...] = ()

    @model_validator(mode="after")
    def _unique_claims(self) -> ResolverProjectionManifest:
        ids = [claim.record_id for claim in self.claims]
        if len(ids) != len(set(ids)):
            raise ValueError("resolver manifest repeats a claim")
        return self


class ResolverProjectionProof(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["outbox", "inline"]
    authorization_key: str = Field(min_length=1)
    claim: ResolverClaimReceipt
    selector: Literal["subject", "object"]
    input_digest: str = Field(min_length=64, max_length=64)

    @model_validator(mode="after")
    def _stable_digest(self) -> ResolverProjectionProof:
        if self.input_digest != projection_input_digest(
            self.authorization_key, self.claim, self.selector
        ):
            raise ValueError("resolver projection input digest differs")
        return self


def projection_event_id(effect_id: str, claim_id: str, selector: str) -> str:
    """Stable event key; a retry must recover the original resolution."""
    raw = json.dumps([effect_id, claim_id, selector], separators=(",", ":")).encode()
    return "rproj_" + hashlib.sha256(raw).hexdigest()


def projection_input_digest(effect_id: str, claim: ResolverClaimReceipt, selector: str) -> str:
    """Reject reuse of the same projection key with changed canonical input."""
    raw = json.dumps(
        {
            "effect_id": effect_id,
            "claim": claim.model_dump(mode="json"),
            "selector": selector,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(raw).hexdigest()


def inline_authorization_key(claim: ResolverClaimReceipt) -> str:
    """Accepted canonical WRITE identity, distinct from an outbox effect ID."""
    return f"inline:rm51-v1:{claim.record_id}:{claim.version}:{claim.envelope_digest}"


def inline_source_rows(sources: tuple[RawSourceProof, ...]) -> list[list[str | int]]:
    """Schema-safe positional proof: canonical envelope extras reserve *_id keys."""
    return [
        [
            source.namespace,
            source.record_id,
            source.version,
            source.content_hash,
            source.erasure_generation,
        ]
        for source in sources
    ]


def parse_inline_source_rows(raw: object) -> tuple[RawSourceProof, ...]:
    if not isinstance(raw, list):
        raise ValueError("inline resolver sources are malformed")
    out: list[RawSourceProof] = []
    for row in raw:
        if not isinstance(row, list) or len(row) != 5:
            raise ValueError("inline resolver source row is malformed")
        out.append(
            RawSourceProof(
                namespace=row[0],
                record_id=row[1],
                version=row[2],
                content_hash=row[3],
                erasure_generation=row[4],
            )
        )
    return tuple(out)


def validate_projection_marker(
    event_id: str, namespace: str, payload: dict[str, object], envelope: dict[str, object]
) -> ResolverProjectionProof:
    """Bind one marker to the explicit type and citations of its current claim."""
    proof = ResolverProjectionProof.model_validate(payload.get("projection"))
    if event_id != projection_event_id(
        proof.authorization_key, proof.claim.record_id, proof.selector
    ):
        raise ValueError("resolver projection event key differs")
    env = SemanticEnvelope.model_validate(envelope)
    if env.status == "hidden":
        raise ValueError("resolver projection claim is hidden")
    mention = getattr(env, proof.selector)
    entity_type = (
        env.registry.subject_type
        if proof.selector == "subject" and env.registry is not None
        else env.registry.object_entity_type
        if proof.selector == "object"
        and env.registry is not None
        and env.registry.object_kind == "entity"
        else None
    )
    if (
        mention is None
        or (
            proof.selector == "object"
            and env.registry is not None
            and env.registry.object_kind != "entity"
        )
        or payload.get("type") != (entity_type or "")
    ):
        raise ValueError("resolver marker type differs from canonical entity mention")
    if payload.get("marker") == "entity.create":
        surface = payload.get("name")
    elif payload.get("marker") == "entity.alias":
        surface = payload.get("surface")
    else:
        raise ValueError("resolver projection requires a sourced mention marker")
    if surface != mention.surface or payload.get("scope") != [env.scope.tenant, env.scope.owner]:
        raise ValueError("resolver marker surface or scope differs from canonical claim")
    refs = sorted(
        (item.turn.source_id, item.turn.source_version)
        for item in env.evidence
        if item.turn is not None
    )
    cited = sorted((source.record_id, source.version) for source in proof.claim.raw_sources)
    source_ids, source_versions = payload.get("source_ids"), payload.get("source_versions")
    if not isinstance(source_ids, list) or not isinstance(source_versions, list):
        raise ValueError("resolver marker has no raw source references")
    marker = sorted(zip(source_ids, source_versions, strict=True))
    if not refs or refs != cited or marker != cited:
        raise ValueError("resolver marker raw citations differ from canonical claim")
    if any(source.namespace != namespace for source in proof.claim.raw_sources):
        raise ValueError("resolver marker raw source belongs to another namespace")
    return proof
