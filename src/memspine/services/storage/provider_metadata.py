"""Provider metadata of a SQL records store (ADR-081, RM-112): deployment identity and
projector target bindings.

Both live in the authoritative database because they gate what a projector checkpoint may be
reused for. The records port exposes them as :meth:`RecordsStore.claim_deployment_id` and
:meth:`RecordsStore.projection_bindings` (``services/storage/records_port.py``); this module is
the SQL implementation (SQLite and Postgres). The MongoDB store implements the same contract in
:mod:`memspine.services.storage.mongodb`.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Column, Integer, String, Table, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncEngine

from memspine.exceptions import ConfigError
from memspine.observability.logging import get_logger
from memspine.services.storage.graph_rebuild_port import (
    GraphRouteCertificate,
    initial_graph_route,
)
from memspine.services.storage.provider_tables import (
    _graph_admission,
    _graph_holders,
    _graph_rebuilds,
)
from memspine.services.storage.records_port import (
    ProjectionTargetBinding,
    binding_source_name,
    require_binding_match,
)
from memspine.services.storage.sqlite.schema import (
    metadata,
    projector_offsets,
    provider_projector_bindings,
)

__all__ = ["DEPLOYMENT_METADATA", "SqlProjectionBindingStore", "sql_claim_deployment_id"]

_log = get_logger(__name__)

DEPLOYMENT_METADATA = Table(
    "provider_deployment_identity",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("deployment_id", String(256), nullable=False),
)


def _insert_ignore(dialect: str, table: Table, index: list[str], **values: Any) -> Any:
    if dialect == "sqlite":
        return sqlite_insert(table).values(**values).on_conflict_do_nothing(index_elements=index)
    if dialect == "postgresql":
        return pg_insert(table).values(**values).on_conflict_do_nothing(index_elements=index)
    raise ConfigError(f"storage SQL dialect {dialect!r} cannot persist provider metadata")


async def sql_claim_deployment_id(engine: AsyncEngine, candidate: str) -> str:
    """Store ``candidate`` as the deployment identity unless one exists; return the stored one."""
    async with engine.begin() as conn:
        await conn.execute(
            _insert_ignore(
                conn.dialect.name, DEPLOYMENT_METADATA, ["id"], id=1, deployment_id=candidate
            )
        )
        existing: str = (
            await conn.execute(
                select(DEPLOYMENT_METADATA.c.deployment_id).where(DEPLOYMENT_METADATA.c.id == 1)
            )
        ).scalar_one()
    return str(existing)


class SqlProjectionBindingStore:
    """Atomically bind a projector checkpoint to its provider target (one transaction each)."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def bound_provider(self, deployment_id: str, projector_name: str) -> str | None:
        """The provider NAME a projector is bound to (``graph:ladybug:v1`` -> ``ladybug``),
        or None when it has no binding yet. ADR-081 pins ``auto`` selections to it."""
        async with self._engine.connect() as conn:
            provider = await conn.scalar(
                select(provider_projector_bindings.c.provider).where(
                    provider_projector_bindings.c.deployment_id == deployment_id,
                    provider_projector_bindings.c.projector_name == projector_name,
                )
            )
        return None if provider is None else binding_source_name(str(provider))

    async def ensure(self, target: ProjectionTargetBinding) -> str:
        """Bind a target generation, allowing only a verified compare-and-swap.

        A non-zero unbound offset without a binding is ambiguous: the target may
        have been changed while keeping the same projector name. It must be
        rebuilt or moved through a verified switch before startup can continue.
        """
        bindings = provider_projector_bindings
        key = (
            bindings.c.deployment_id == target.deployment_id,
            bindings.c.projector_name == target.projector_name,
        )
        columns = (
            bindings.c.provider,
            bindings.c.target_fingerprint,
            bindings.c.generation_id,
            bindings.c.route_certificate,
        )
        offset_of = select(projector_offsets.c.last_seq).where(
            projector_offsets.c.projector_name == target.projector_name
        )
        async with self._engine.begin() as conn:
            if conn.dialect.name == "sqlite":
                await conn.exec_driver_sql("BEGIN IMMEDIATE")
            row = (await conn.execute(select(*columns).where(*key).with_for_update())).first()
            if row is not None:
                if target.projector_name == "graph" and row.route_certificate is None:
                    raise ConfigError("graph binding lacks a current route certificate")
                if target.projector_name == "graph":
                    try:
                        saved_route = GraphRouteCertificate.from_mapping(row.route_certificate)
                    except (TypeError, ValueError) as exc:
                        raise ConfigError(
                            "graph binding has a non-current route certificate"
                        ) from exc
                    if (
                        saved_route.deployment_id != target.deployment_id
                        or saved_route.provider != row.provider
                        or saved_route.target_fingerprint != row.target_fingerprint
                        or saved_route.generation_id != row.generation_id
                    ):
                        raise ConfigError("graph binding certificate disagrees with its target")
                if (
                    row.provider == target.provider
                    and row.target_fingerprint == target.target_fingerprint
                    and row.generation_id == target.generation_id
                ):
                    return str(row.generation_id)
                if target.source_provider is None:
                    require_binding_match(target, row.provider, row.target_fingerprint)
                    raise ConfigError(
                        f"projector {target.projector_name!r} is bound to generation "
                        f"{row.generation_id!r}, but the selected generation is "
                        f"{target.generation_id!r}; a verified projection switch is required"
                    )
                source_matches = (
                    binding_source_name(row.provider) == target.source_provider
                    and row.target_fingerprint == target.source_target_fingerprint
                    and row.generation_id == target.source_generation_id
                )
                if not source_matches:
                    raise ConfigError(
                        f"projector {target.projector_name!r} no longer matches the verified "
                        "switch source; refusing to reuse or replace its offset"
                    )
                current_offset = int(await conn.scalar(offset_of) or 0)
                if current_offset != target.verified_checkpoint_seq:
                    raise ConfigError(
                        f"projector {target.projector_name!r} offset does not match the "
                        "verified target checkpoint; startup is blocked"
                    )
                route_certificate = row.route_certificate
                if target.projector_name == "graph":
                    if not target.verified_operation_id or not target.verification_sha256:
                        raise ConfigError("verified graph switch lacks its durable proof identity")
                    try:
                        source_route = GraphRouteCertificate.from_mapping(route_certificate)
                    except (TypeError, ValueError) as exc:
                        raise ConfigError(
                            "verified graph switch source certificate is invalid"
                        ) from exc
                    if (
                        source_route.deployment_id != target.deployment_id
                        or source_route.provider != row.provider
                        or source_route.target_fingerprint != row.target_fingerprint
                        or source_route.generation_id != row.generation_id
                    ):
                        raise ConfigError("verified graph switch source certificate disagrees")
                    admission = (
                        (
                            await conn.execute(
                                select(_graph_admission)
                                .where(_graph_admission.c.deployment_id == target.deployment_id)
                                .with_for_update()
                            )
                        )
                        .mappings()
                        .one_or_none()
                    )
                    if (
                        admission is None
                        or admission["state"] != "open"
                        or admission["generation_id"] != row.generation_id
                        or admission["epoch"] != source_route.epoch
                    ):
                        raise ConfigError("verified graph switch has no matching admission state")
                    assert admission is not None
                    pending_copy = await conn.scalar(
                        select(_graph_rebuilds.c.operation_id)
                        .where(
                            _graph_rebuilds.c.deployment_id == target.deployment_id,
                            _graph_rebuilds.c.state.notin_(["cleaned", "target_cleaned"]),
                        )
                        .limit(1)
                    )
                    if pending_copy is not None:
                        raise ConfigError(
                            "verified graph switch has a prior generation cleanup obligation"
                        )
                    holders = int(
                        await conn.scalar(
                            select(func.count())
                            .select_from(_graph_holders)
                            .where(
                                _graph_holders.c.deployment_id == target.deployment_id,
                                _graph_holders.c.kind.in_(["mutation", "coordinator"]),
                            )
                        )
                        or 0
                    )
                    if holders:
                        raise ConfigError("verified graph switch has active mutation holders")
                    route_certificate = asdict(
                        GraphRouteCertificate(
                            target.deployment_id,
                            target.provider,
                            target.target_fingerprint,
                            target.generation_id,
                            current_offset,
                            source_route.epoch + 1,
                            "provider_switch",
                            target.verified_operation_id,
                            target.verification_sha256,
                        )
                    )
                result = await conn.execute(
                    update(bindings)
                    .where(
                        *key,
                        bindings.c.provider == row.provider,
                        bindings.c.target_fingerprint == row.target_fingerprint,
                        bindings.c.generation_id == row.generation_id,
                    )
                    .values(
                        provider=target.provider,
                        target_fingerprint=target.target_fingerprint,
                        generation_id=target.generation_id,
                        route_certificate=route_certificate,
                        updated_at=datetime.now(UTC).isoformat(),
                    )
                )
                if result.rowcount != 1:
                    raise ConfigError("projector binding changed during verified activation")
                if target.projector_name == "graph":
                    assert admission is not None
                    await conn.execute(
                        update(_graph_admission)
                        .where(_graph_admission.c.deployment_id == target.deployment_id)
                        .values(
                            generation_id=target.generation_id,
                            epoch=source_route.epoch + 1,
                            revision=int(admission["revision"]) + 1,
                        )
                    )
                return target.generation_id

            offset = await conn.scalar(offset_of)
            if offset is not None and int(offset) > 0:
                raise ConfigError(
                    f"projector {target.projector_name!r} has a non-zero unbound offset "
                    "without a provider target binding; a verified projection rebuild or "
                    "switch is required before startup"
                )
            if target.source_provider is not None:
                raise ConfigError(
                    f"projector {target.projector_name!r} has no source binding for the verified "
                    "switch; refusing to create a target binding"
                )
            await conn.execute(
                _insert_ignore(
                    conn.dialect.name,
                    bindings,
                    ["deployment_id", "projector_name"],
                    deployment_id=target.deployment_id,
                    projector_name=target.projector_name,
                    provider=target.provider,
                    target_fingerprint=target.target_fingerprint,
                    generation_id=target.generation_id,
                    route_certificate=(
                        asdict(
                            initial_graph_route(
                                target.deployment_id,
                                target.provider,
                                target.target_fingerprint,
                                target.generation_id,
                            )
                        )
                        if target.projector_name == "graph"
                        else None
                    ),
                    updated_at=datetime.now(UTC).isoformat(),
                )
            )
            saved = (await conn.execute(select(*columns).where(*key))).one()
            require_binding_match(target, saved.provider, saved.target_fingerprint)
            if target.projector_name == "graph":
                if saved.route_certificate is None:
                    raise ConfigError("concurrent graph binder lacks a route certificate")
                await conn.execute(
                    _insert_ignore(
                        conn.dialect.name,
                        _graph_admission,
                        ["deployment_id"],
                        deployment_id=target.deployment_id,
                        generation_id=saved.generation_id,
                        epoch=0,
                        state="open",
                        operation_id=None,
                        revision=1,
                    )
                )
                admission = (
                    await conn.execute(
                        select(_graph_admission.c.generation_id).where(
                            _graph_admission.c.deployment_id == target.deployment_id
                        )
                    )
                ).scalar_one()
                if admission != saved.generation_id:
                    raise ConfigError("graph admission and initial binding disagree")
            return str(saved.generation_id)
