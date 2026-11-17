"""SQL records-store graph route, admission and activation (RM-165)."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from memspine.exceptions import ConfigError
from memspine.services.storage.graph_rebuild_port import (
    GraphAdmissionSnapshot,
    GraphAdmissionToken,
    GraphRebuildOperation,
    GraphRebuildQuiescenceProof,
    GraphRebuildRecoveryReceipt,
    GraphRebuildRecoveryRequest,
    GraphRouteCertificate,
    initial_graph_route,
    validate_graph_recovery_proof,
)
from memspine.services.storage.provider_tables import (
    _graph_admission,
    _graph_holders,
    _graph_rebuilds,
    _inplace_rebuild,
    _maintenance_holders,
)
from memspine.services.storage.sqlite.schema import (
    projector_offsets,
    provider_projector_bindings,
)

__all__ = ["SqlGraphRouteStore"]


class InplaceRebuildBusy(ConfigError):
    """A live destructive rebuild owns the records-side admission fence."""


class InplaceRebuildUnavailable(ConfigError):
    """An interrupted destructive rebuild needs explicit recovery."""


_ALLOWED_NEXT: dict[str, frozenset[str]] = {
    "preparing": frozenset({"replaying", "failed", "aborted"}),
    "replaying": frozenset({"replaying", "draining", "failed", "aborted"}),
    "draining": frozenset({"draining", "verified", "failed", "aborted"}),
    "verified": frozenset({"active", "failed", "aborted"}),
    "active": frozenset({"cleaned"}),
    "cleaned": frozenset(),
    "failed": frozenset({"target_cleaned"}),
    "aborted": frozenset({"target_cleaned"}),
    "target_cleaned": frozenset(),
}


async def _reserve_sqlite_writer(connection: AsyncConnection) -> None:
    """Acquire the actual SQLite write lock before a read-modify-write decision.

    sqlite3's legacy transaction mode does not BEGIN on SELECT.  FOR UPDATE is
    ignored by SQLite, so an admitted holder must reserve the writer slot
    before reading the admission row.
    """
    if connection.dialect.name == "sqlite":
        await connection.exec_driver_sql("BEGIN IMMEDIATE")


class SqlGraphRouteStore:
    """One route certificate in the graph binding row, on SQLite or PostgreSQL."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def admission_state(self, deployment_id: str) -> GraphAdmissionSnapshot | None:
        async with self._engine.connect() as connection:
            row = (
                (
                    await connection.execute(
                        select(_graph_admission).where(
                            _graph_admission.c.deployment_id == deployment_id
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            return None
        if row["state"] not in {"open", "draining"}:
            raise ConfigError("graph admission has an invalid current state")
        return GraphAdmissionSnapshot(
            deployment_id,
            str(row["generation_id"]),
            int(row["epoch"]),
            row["state"],
            row["operation_id"],
            int(row["revision"]),
        )

    async def get_rebuild(self, operation_id: str) -> GraphRebuildOperation | None:
        async with self._engine.connect() as connection:
            row = (
                (
                    await connection.execute(
                        select(_graph_rebuilds).where(
                            _graph_rebuilds.c.operation_id == operation_id
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            return None
        try:
            operation = GraphRebuildOperation.from_mapping(row["payload"])
        except (TypeError, ValueError) as exc:
            raise ConfigError("graph rebuild journal has a non-current payload") from exc
        if (
            row["schema_version"] != 1
            or row["revision"] != operation.revision
            or row["state"] != operation.state
            or row["deployment_id"] != operation.deployment_id
            or row["operation_id"] != operation.operation_id
        ):
            raise ConfigError("graph rebuild journal row disagrees with its typed payload")
        return operation

    async def list_rebuilds(
        self, deployment_id: str, *, after_operation_id: str | None = None, limit: int = 100
    ) -> tuple[GraphRebuildOperation, ...]:
        if limit < 1 or limit > 100:
            raise ValueError("graph rebuild journal page limit must be between one and 100")
        query = select(_graph_rebuilds).where(_graph_rebuilds.c.deployment_id == deployment_id)
        if after_operation_id is not None:
            query = query.where(_graph_rebuilds.c.operation_id > after_operation_id)
        async with self._engine.connect() as connection:
            rows = (
                (
                    await connection.execute(
                        query.order_by(_graph_rebuilds.c.operation_id).limit(limit)
                    )
                )
                .mappings()
                .all()
            )
        operations: list[GraphRebuildOperation] = []
        for row in rows:
            try:
                operation = GraphRebuildOperation.from_mapping(row["payload"])
            except (TypeError, ValueError) as exc:
                raise ConfigError("graph rebuild journal has a non-current payload") from exc
            if (
                row["schema_version"] != 1
                or row["revision"] != operation.revision
                or row["state"] != operation.state
                or row["deployment_id"] != operation.deployment_id
                or row["operation_id"] != operation.operation_id
            ):
                raise ConfigError("graph rebuild journal row disagrees with its typed payload")
            operations.append(operation)
        return tuple(operations)

    async def save_rebuild(
        self, operation: GraphRebuildOperation, *, expected_revision: int | None
    ) -> None:
        async with self._engine.begin() as connection:
            await _reserve_sqlite_writer(connection)
            row = (
                (
                    await connection.execute(
                        select(_graph_rebuilds)
                        .where(_graph_rebuilds.c.operation_id == operation.operation_id)
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                if (
                    expected_revision is not None
                    or operation.revision != 1
                    or operation.state != "preparing"
                ):
                    raise ConfigError(
                        "graph rebuild create requires preparing revision one and no predecessor"
                    )
                admission = (
                    (
                        await connection.execute(
                            select(_graph_admission)
                            .where(_graph_admission.c.deployment_id == operation.deployment_id)
                            .with_for_update()
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if (
                    admission is None
                    or admission["state"] != "open"
                    or admission["generation_id"] != operation.source.generation_id
                    or admission["epoch"] != operation.source.epoch
                ):
                    raise ConfigError("graph rebuild create has no matching open source admission")
                binding = (
                    await connection.execute(
                        select(provider_projector_bindings.c.route_certificate).where(
                            provider_projector_bindings.c.deployment_id == operation.deployment_id,
                            provider_projector_bindings.c.projector_name == "graph",
                        )
                    )
                ).scalar_one_or_none()
                if binding != asdict(operation.source):
                    raise ConfigError("graph rebuild create source certificate is not selected")
                if operation.recovery_parent_operation_id is not None:
                    parent_row = (
                        (
                            await connection.execute(
                                select(_graph_rebuilds).where(
                                    _graph_rebuilds.c.operation_id
                                    == operation.recovery_parent_operation_id,
                                    _graph_rebuilds.c.deployment_id == operation.deployment_id,
                                )
                            )
                        )
                        .mappings()
                        .one_or_none()
                    )
                    if parent_row is None:
                        raise ConfigError("graph recovery continuation parent is absent")
                    try:
                        parent = GraphRebuildOperation.from_mapping(parent_row["payload"])
                    except (TypeError, ValueError) as exc:
                        raise ConfigError(
                            "graph recovery parent has a non-current journal"
                        ) from exc
                    if (
                        parent.state != "target_cleaned"
                        or parent.recovery_proof_id is None
                        or operation.source != replace(parent.source, epoch=parent.source.epoch + 1)
                    ):
                        raise ConfigError("graph recovery continuation parent is not terminal")
                older = await connection.scalar(
                    select(_graph_rebuilds.c.operation_id)
                    .where(
                        _graph_rebuilds.c.deployment_id == operation.deployment_id,
                        _graph_rebuilds.c.state.notin_(["cleaned", "target_cleaned"]),
                    )
                    .limit(1)
                )
                if older is not None:
                    raise ConfigError("graph rebuild has a prior generation cleanup obligation")
                values = {
                    "operation_id": operation.operation_id,
                    "deployment_id": operation.deployment_id,
                    "schema_version": 1,
                    "revision": operation.revision,
                    "state": operation.state,
                    "payload": asdict(operation),
                }
                if connection.dialect.name == "sqlite":
                    inserted = await connection.execute(
                        sqlite_insert(_graph_rebuilds)
                        .values(**values)
                        .on_conflict_do_nothing(index_elements=["operation_id"])
                        .returning(_graph_rebuilds.c.operation_id)
                    )
                else:
                    inserted = await connection.execute(
                        pg_insert(_graph_rebuilds)
                        .values(**values)
                        .on_conflict_do_nothing(index_elements=["operation_id"])
                        .returning(_graph_rebuilds.c.operation_id)
                    )
                if inserted.scalar_one_or_none() != operation.operation_id:
                    raise ConfigError("graph rebuild operation identity was claimed concurrently")
                return
            try:
                current = GraphRebuildOperation.from_mapping(row["payload"])
            except (TypeError, ValueError) as exc:
                raise ConfigError("graph rebuild journal has a non-current payload") from exc
            if current == operation:
                return  # exact unknown-commit retry
            if (
                expected_revision is None
                or current.revision != expected_revision
                or operation.revision != expected_revision + 1
                or current.deployment_id != operation.deployment_id
                or current.source != operation.source
                or current.target_generation_id != operation.target_generation_id
                or current.recovery_parent_operation_id != operation.recovery_parent_operation_id
                or (
                    current.recovery_expected_revision is not None
                    and current.recovery_expected_revision != operation.recovery_expected_revision
                )
                or (
                    current.recovery_expected_epoch is not None
                    and current.recovery_expected_epoch != operation.recovery_expected_epoch
                )
                or (
                    current.recovery_actor is not None
                    and current.recovery_actor != operation.recovery_actor
                )
                or operation.target_cursor_seq < current.target_cursor_seq
                or (
                    current.captured_head_seq is not None
                    and current.captured_head_seq != operation.captured_head_seq
                )
                or (
                    current.source_head_seq is not None
                    and current.source_head_seq != operation.source_head_seq
                )
                or (
                    current.erase_checkpoint_seq is not None
                    and current.erase_checkpoint_seq != operation.erase_checkpoint_seq
                )
                or (current.target is not None and current.target != operation.target)
                or (
                    current.verification_sha256 is not None
                    and current.verification_sha256 != operation.verification_sha256
                )
                or (
                    current.verification_report_id is not None
                    and current.verification_report_id != operation.verification_report_id
                )
                or operation.state not in _ALLOWED_NEXT[current.state]
            ):
                raise ConfigError("graph rebuild journal CAS or immutable identity changed")
            changed = await connection.execute(
                update(_graph_rebuilds)
                .where(
                    _graph_rebuilds.c.operation_id == operation.operation_id,
                    _graph_rebuilds.c.revision == expected_revision,
                )
                .values(
                    revision=operation.revision,
                    state=operation.state,
                    payload=asdict(operation),
                )
            )
            if changed.rowcount != 1:
                raise ConfigError("graph rebuild journal revision raced")

    async def active_route(self, deployment_id: str) -> GraphRouteCertificate | None:
        async with self._engine.connect() as connection:
            binding = (
                (
                    await connection.execute(
                        select(provider_projector_bindings).where(
                            provider_projector_bindings.c.deployment_id == deployment_id,
                            provider_projector_bindings.c.projector_name == "graph",
                        )
                    )
                )
                .mappings()
                .first()
            )
            if binding is None:
                return None
            raw = binding["route_certificate"]
            if not isinstance(raw, dict):
                raise ConfigError("graph binding lacks a versioned route certificate")
            try:
                route = GraphRouteCertificate.from_mapping(raw)
            except (TypeError, ValueError) as exc:
                raise ConfigError("graph route certificate is invalid") from exc
            if (
                route.deployment_id != deployment_id
                or route.provider != binding["provider"]
                or route.target_fingerprint != binding["target_fingerprint"]
                or route.generation_id != binding["generation_id"]
            ):
                raise ConfigError("graph route certificate disagrees with its binding")
            if route.proof_kind == "initial":
                expected_initial = initial_graph_route(
                    route.deployment_id,
                    route.provider,
                    route.target_fingerprint,
                    route.generation_id,
                    route.checkpoint_seq,
                )
                if (
                    route.proof_id != "initial"
                    or route.proof_sha256 != expected_initial.proof_sha256
                ):
                    raise ConfigError("initial graph route proof is invalid")
            offset = await connection.scalar(
                select(projector_offsets.c.last_seq).where(
                    projector_offsets.c.projector_name == "graph"
                )
            )
            if int(offset or 0) < route.checkpoint_seq:
                raise ConfigError("graph offset predates the verified route checkpoint")
            admission = (
                (
                    await connection.execute(
                        select(_graph_admission).where(
                            _graph_admission.c.deployment_id == deployment_id
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            if (
                admission is None
                or admission["generation_id"] != route.generation_id
                or (admission["state"] == "open" and admission["epoch"] != route.epoch)
                or (
                    admission["state"] == "draining"
                    and (admission["epoch"] != route.epoch + 1 or not admission["operation_id"])
                )
                or admission["state"] not in {"open", "draining"}
            ):
                raise ConfigError("graph admission and route certificate disagree")
            if route.proof_kind == "rebuild":
                journal = (
                    (
                        await connection.execute(
                            select(_graph_rebuilds).where(
                                _graph_rebuilds.c.operation_id == route.proof_id,
                                _graph_rebuilds.c.deployment_id == deployment_id,
                            )
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if journal is None:
                    raise ConfigError("selected graph rebuild has no durable verification journal")
                try:
                    operation = GraphRebuildOperation.from_mapping(journal["payload"])
                except (TypeError, ValueError) as exc:
                    raise ConfigError("selected graph rebuild has a non-current journal") from exc
                if (
                    journal["schema_version"] != 1
                    or journal["revision"] != operation.revision
                    or journal["state"] != operation.state
                    or operation.state not in {"active", "cleaned"}
                    or operation.target != route
                    or operation.verification_sha256 != route.proof_sha256
                    or operation.source_head_seq != route.checkpoint_seq
                ):
                    raise ConfigError("selected graph rebuild proof differs from its journal")
            return route

    async def enter(
        self,
        deployment_id: str,
        generation_id: str,
        epoch: int,
        *,
        kind: Literal["read", "mutation"],
        holder_id: str,
        owner_nonce: str,
    ) -> GraphAdmissionToken:
        if kind not in {"read", "mutation"}:
            raise ValueError("invalid graph holder kind")
        if not holder_id or not owner_nonce:
            raise ValueError("graph holder identity and owner nonce are required")
        async with self._engine.begin() as connection:
            await _reserve_sqlite_writer(connection)
            maintenance = (
                (
                    await connection.execute(
                        select(_inplace_rebuild)
                        .where(_inplace_rebuild.c.deployment_id == deployment_id)
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if maintenance is not None and maintenance["state"] == "failed":
                raise InplaceRebuildUnavailable("destructive in-place rebuild requires recovery")
            if maintenance is not None and maintenance["state"] in {"exclusive", "destructive"}:
                from memspine.services.storage.maintenance_admission import (
                    graph_sql_maintenance_owner,
                )

                maintenance_owner = graph_sql_maintenance_owner(holder_id, owner_nonce)
                durable_holder = (
                    maintenance_owner is not None
                    and maintenance_owner.deployment_id == deployment_id
                    and await connection.scalar(
                        select(_maintenance_holders.c.holder_id).where(
                            _maintenance_holders.c.holder_id == maintenance_owner.holder_id,
                            _maintenance_holders.c.owner_nonce == maintenance_owner.owner_nonce,
                            _maintenance_holders.c.deployment_id == deployment_id,
                            _maintenance_holders.c.epoch == maintenance_owner.epoch,
                            _maintenance_holders.c.kind == maintenance_owner.kind,
                            _maintenance_holders.c.operation_id == maintenance_owner.operation_id,
                        )
                    )
                    is not None
                )
                coordinator = (
                    durable_holder
                    and maintenance_owner is not None
                    and maintenance_owner.kind == "coordinator"
                    and maintenance_owner.owner_nonce == maintenance["owner_nonce"]
                    and maintenance_owner.deployment_id == deployment_id
                    and maintenance_owner.epoch == maintenance["epoch"]
                )
                old_holder = (
                    durable_holder
                    and maintenance_owner is not None
                    and maintenance["state"] == "exclusive"
                    and maintenance_owner.deployment_id == deployment_id
                    and maintenance_owner.epoch < maintenance["epoch"]
                    and (
                        (kind == "read" and maintenance_owner.kind in {"read", "mutation"})
                        or (kind == "mutation" and maintenance_owner.kind == "mutation")
                    )
                )
                if not (coordinator or old_holder):
                    raise InplaceRebuildBusy("in-place rebuild admission is exclusive")
            state = (
                (
                    await connection.execute(
                        select(_graph_admission)
                        .where(_graph_admission.c.deployment_id == deployment_id)
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if (
                state is None
                or state["generation_id"] != generation_id
                or not (
                    (state["state"] == "open" and state["epoch"] == epoch)
                    or (
                        kind == "read"
                        and state["state"] == "draining"
                        and state["epoch"] == epoch + 1
                    )
                )
            ):
                raise ConfigError("graph generation admission is fenced or stale")
            await connection.execute(
                _graph_holders.insert().values(
                    holder_id=holder_id,
                    owner_nonce=owner_nonce,
                    deployment_id=deployment_id,
                    generation_id=generation_id,
                    epoch=epoch,
                    kind=kind,
                    operation_id=None,
                    created_at=datetime.now(UTC).isoformat(),
                )
            )
        return GraphAdmissionToken(
            deployment_id, generation_id, epoch, holder_id, kind, owner_nonce
        )

    async def fork_read(
        self, parent: GraphAdmissionToken, *, holder_id: str, owner_nonce: str
    ) -> GraphAdmissionToken:
        parent.require_live()
        if not holder_id or not owner_nonce:
            raise ValueError("graph child holder identity and owner nonce are required")
        async with self._engine.begin() as connection:
            await _reserve_sqlite_writer(connection)
            maintenance = (
                (
                    await connection.execute(
                        select(_inplace_rebuild)
                        .where(_inplace_rebuild.c.deployment_id == parent.deployment_id)
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if maintenance is not None and maintenance["state"] == "failed":
                raise InplaceRebuildUnavailable("destructive in-place rebuild requires recovery")
            # A supervised child may finish the parent's already admitted read
            # while exclusive is draining; reset still waits for both holders.
            if maintenance is not None and maintenance["state"] == "destructive":
                raise InplaceRebuildBusy("in-place rebuild admission is exclusive")
            if maintenance is not None and maintenance["state"] == "exclusive":
                from memspine.services.storage.maintenance_admission import (
                    graph_sql_maintenance_owner,
                )

                owned = graph_sql_maintenance_owner(holder_id, owner_nonce)
                if (
                    owned is None
                    or owned.deployment_id != parent.deployment_id
                    or owned.kind not in {"read", "mutation"}
                    or owned.epoch >= maintenance["epoch"]
                ):
                    raise InplaceRebuildBusy(
                        "in-place child read lacks a drained maintenance holder"
                    )
                old_holder = await connection.scalar(
                    select(_maintenance_holders.c.holder_id).where(
                        _maintenance_holders.c.holder_id == owned.holder_id,
                        _maintenance_holders.c.owner_nonce == owned.owner_nonce,
                        _maintenance_holders.c.deployment_id == owned.deployment_id,
                        _maintenance_holders.c.epoch == owned.epoch,
                        _maintenance_holders.c.kind == owned.kind,
                    )
                )
                if old_holder is None:
                    raise InplaceRebuildBusy("in-place child read parent has drained")
            admission = await connection.scalar(
                select(_graph_admission.c.deployment_id)
                .where(_graph_admission.c.deployment_id == parent.deployment_id)
                .with_for_update()
            )
            if admission is None:
                raise ConfigError("graph child holder has no admission state")
            existing = (
                await connection.execute(
                    select(_graph_holders.c.holder_id)
                    .where(
                        _graph_holders.c.holder_id == parent.holder_id,
                        _graph_holders.c.owner_nonce == parent.owner_nonce,
                        _graph_holders.c.deployment_id == parent.deployment_id,
                        _graph_holders.c.generation_id == parent.generation_id,
                        _graph_holders.c.epoch == parent.epoch,
                        _graph_holders.c.kind == parent.kind,
                        _graph_holders.c.operation_id == parent.operation_id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if existing is None:
                raise ConfigError("graph parent read holder has already drained")
            await connection.execute(
                _graph_holders.insert().values(
                    holder_id=holder_id,
                    owner_nonce=owner_nonce,
                    deployment_id=parent.deployment_id,
                    generation_id=parent.generation_id,
                    epoch=parent.epoch,
                    kind="read",
                    operation_id=None,
                    created_at=datetime.now(UTC).isoformat(),
                )
            )
        return GraphAdmissionToken(
            parent.deployment_id,
            parent.generation_id,
            parent.epoch,
            holder_id,
            "read",
            owner_nonce,
        )

    async def exit(self, token: GraphAdmissionToken) -> None:
        token.require_live()
        async with self._engine.begin() as connection:
            result = await connection.execute(
                delete(_graph_holders).where(
                    _graph_holders.c.holder_id == token.holder_id,
                    _graph_holders.c.owner_nonce == token.owner_nonce,
                    _graph_holders.c.deployment_id == token.deployment_id,
                    _graph_holders.c.generation_id == token.generation_id,
                    _graph_holders.c.epoch == token.epoch,
                    _graph_holders.c.kind == token.kind,
                    _graph_holders.c.operation_id == token.operation_id,
                )
            )
            if result.rowcount != 1:
                raise ConfigError("graph admission holder is missing or already released")
        token.released = True

    async def discard_acquisition(self, token: GraphAdmissionToken) -> None:
        """Delete an exact caller-owned ambiguous insert; absent means no commit."""
        async with self._engine.begin() as connection:
            await connection.execute(
                delete(_graph_holders).where(
                    _graph_holders.c.holder_id == token.holder_id,
                    _graph_holders.c.owner_nonce == token.owner_nonce,
                    _graph_holders.c.deployment_id == token.deployment_id,
                    _graph_holders.c.generation_id == token.generation_id,
                    _graph_holders.c.epoch == token.epoch,
                    _graph_holders.c.kind == token.kind,
                    _graph_holders.c.operation_id == token.operation_id,
                )
            )
        token.released = True

    async def validate_holder(self, token: GraphAdmissionToken) -> None:
        token.require_live()
        async with self._engine.connect() as connection:
            holder = (
                await connection.execute(
                    select(_graph_holders.c.holder_id).where(
                        _graph_holders.c.holder_id == token.holder_id,
                        _graph_holders.c.owner_nonce == token.owner_nonce,
                        _graph_holders.c.deployment_id == token.deployment_id,
                        _graph_holders.c.generation_id == token.generation_id,
                        _graph_holders.c.epoch == token.epoch,
                        _graph_holders.c.kind == token.kind,
                        _graph_holders.c.operation_id == token.operation_id,
                    )
                )
            ).scalar_one_or_none()
            if holder is None:
                raise ConfigError("graph admission holder no longer exists")

    async def fence(
        self, deployment_id: str, generation_id: str, epoch: int, operation_id: str
    ) -> int:
        if not operation_id:
            raise ValueError("graph rebuild operation id is required")
        async with self._engine.begin() as connection:
            await _reserve_sqlite_writer(connection)
            state = (
                (
                    await connection.execute(
                        select(_graph_admission)
                        .where(_graph_admission.c.deployment_id == deployment_id)
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if state is None or state["generation_id"] != generation_id:
                raise ConfigError("graph admission source generation is missing")
            if state["state"] == "draining" and state["operation_id"] == operation_id:
                return int(state["epoch"])
            if state["state"] != "open" or state["epoch"] != epoch:
                raise ConfigError("graph admission fence conflicts with another operation")
            next_epoch = epoch + 1
            await connection.execute(
                update(_graph_admission)
                .where(_graph_admission.c.deployment_id == deployment_id)
                .values(
                    state="draining",
                    epoch=next_epoch,
                    operation_id=operation_id,
                    revision=int(state["revision"]) + 1,
                )
            )
            return next_epoch

    async def abort(
        self, source: GraphRouteCertificate, operation_id: str
    ) -> GraphRouteCertificate:
        """Reopen the unchanged source after a failed target, retaining the new epoch."""
        reopened = replace(source, epoch=source.epoch + 1)
        async with self._engine.begin() as connection:
            await _reserve_sqlite_writer(connection)
            binding = (
                (
                    await connection.execute(
                        select(provider_projector_bindings)
                        .where(
                            provider_projector_bindings.c.deployment_id == source.deployment_id,
                            provider_projector_bindings.c.projector_name == "graph",
                        )
                        .with_for_update()
                    )
                )
                .mappings()
                .one()
            )
            admission = (
                (
                    await connection.execute(
                        select(_graph_admission)
                        .where(_graph_admission.c.deployment_id == source.deployment_id)
                        .with_for_update()
                    )
                )
                .mappings()
                .one()
            )
            if (
                binding["route_certificate"] == asdict(reopened)
                and admission["state"] == "open"
                and admission["generation_id"] == source.generation_id
                and admission["epoch"] == reopened.epoch
            ):
                return reopened
            operation = (
                (
                    await connection.execute(
                        select(_graph_rebuilds)
                        .where(
                            _graph_rebuilds.c.operation_id == operation_id,
                            _graph_rebuilds.c.deployment_id == source.deployment_id,
                        )
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if (
                binding["route_certificate"] != asdict(source)
                or admission["state"] != "draining"
                or admission["generation_id"] != source.generation_id
                or admission["operation_id"] != operation_id
                or admission["epoch"] != reopened.epoch
                or operation is None
                or operation["state"] not in {"failed", "aborted"}
            ):
                raise ConfigError("graph abort source, fence or failed operation changed")
            holders = int(
                await connection.scalar(
                    select(func.count())
                    .select_from(_graph_holders)
                    .where(
                        _graph_holders.c.deployment_id == source.deployment_id,
                        _graph_holders.c.kind.in_(["mutation", "coordinator"]),
                    )
                )
                or 0
            )
            if holders:
                raise ConfigError("graph abort still has active mutation holders")
            await connection.execute(
                update(provider_projector_bindings)
                .where(
                    provider_projector_bindings.c.deployment_id == source.deployment_id,
                    provider_projector_bindings.c.projector_name == "graph",
                )
                .values(route_certificate=asdict(reopened))
            )
            await connection.execute(
                update(_graph_admission)
                .where(_graph_admission.c.deployment_id == source.deployment_id)
                .values(
                    state="open",
                    operation_id=None,
                    revision=int(admission["revision"]) + 1,
                )
            )
        return reopened

    async def active_mutation_holders(self, deployment_id: str, operation_id: str) -> int:
        async with self._engine.connect() as connection:
            state = (
                await connection.execute(
                    select(_graph_admission.c.operation_id).where(
                        _graph_admission.c.deployment_id == deployment_id
                    )
                )
            ).scalar_one_or_none()
            if state != operation_id:
                raise ConfigError("graph drain operation is no longer current")
            return int(
                await connection.scalar(
                    select(func.count())
                    .select_from(_graph_holders)
                    .where(
                        _graph_holders.c.deployment_id == deployment_id,
                        _graph_holders.c.kind == "mutation",
                    )
                )
                or 0
            )

    async def live_holders(self, deployment_id: str, generation_id: str) -> int:
        async with self._engine.connect() as connection:
            return int(
                await connection.scalar(
                    select(func.count())
                    .select_from(_graph_holders)
                    .where(
                        _graph_holders.c.deployment_id == deployment_id,
                        _graph_holders.c.generation_id == generation_id,
                    )
                )
                or 0
            )

    async def enter_coordinator(
        self,
        deployment_id: str,
        operation_id: str,
        epoch: int,
        *,
        holder_id: str,
        owner_nonce: str,
    ) -> GraphAdmissionToken:
        if not holder_id or not owner_nonce:
            raise ValueError("graph coordinator holder identity and nonce are required")
        async with self._engine.begin() as connection:
            await _reserve_sqlite_writer(connection)
            state = (
                (
                    await connection.execute(
                        select(_graph_admission)
                        .where(_graph_admission.c.deployment_id == deployment_id)
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if (
                state is None
                or state["state"] != "draining"
                or state["operation_id"] != operation_id
                or state["epoch"] != epoch
            ):
                raise ConfigError("graph coordinator does not own the draining fence")
            generation_id = str(state["generation_id"])
            existing = (
                (
                    await connection.execute(
                        select(_graph_holders)
                        .where(_graph_holders.c.holder_id == holder_id)
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if existing is not None:
                if (
                    existing["deployment_id"] != deployment_id
                    or existing["owner_nonce"] != owner_nonce
                    or existing["generation_id"] != generation_id
                    or existing["epoch"] != epoch
                    or existing["kind"] != "coordinator"
                    or existing["operation_id"] != operation_id
                ):
                    raise ConfigError("graph coordinator holder identity collision")
                return GraphAdmissionToken(
                    deployment_id,
                    generation_id,
                    epoch,
                    holder_id,
                    "coordinator",
                    owner_nonce,
                    operation_id,
                )
            await connection.execute(
                _graph_holders.insert().values(
                    holder_id=holder_id,
                    owner_nonce=owner_nonce,
                    deployment_id=deployment_id,
                    generation_id=generation_id,
                    epoch=epoch,
                    kind="coordinator",
                    operation_id=operation_id,
                    created_at=datetime.now(UTC).isoformat(),
                )
            )
        return GraphAdmissionToken(
            deployment_id,
            generation_id,
            epoch,
            holder_id,
            "coordinator",
            owner_nonce,
            operation_id,
        )

    async def activate(
        self,
        source: GraphRouteCertificate,
        target: GraphRouteCertificate,
        operation_id: str,
    ) -> None:
        if (
            source.deployment_id != target.deployment_id
            or target.epoch != source.epoch + 1
            or target.proof_kind != "rebuild"
            or target.proof_id != operation_id
        ):
            raise ConfigError("graph activation certificate is inconsistent")
        async with self._engine.begin() as connection:
            await _reserve_sqlite_writer(connection)
            binding = (
                (
                    await connection.execute(
                        select(provider_projector_bindings)
                        .where(
                            provider_projector_bindings.c.deployment_id == source.deployment_id,
                            provider_projector_bindings.c.projector_name == "graph",
                        )
                        .with_for_update()
                    )
                )
                .mappings()
                .one()
            )
            admission = (
                (
                    await connection.execute(
                        select(_graph_admission)
                        .where(_graph_admission.c.deployment_id == source.deployment_id)
                        .with_for_update()
                    )
                )
                .mappings()
                .one()
            )
            operation = (
                (
                    await connection.execute(
                        select(_graph_rebuilds)
                        .where(
                            _graph_rebuilds.c.operation_id == operation_id,
                            _graph_rebuilds.c.deployment_id == source.deployment_id,
                        )
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            try:
                journal = (
                    None
                    if operation is None
                    else GraphRebuildOperation.from_mapping(operation["payload"])
                )
            except (TypeError, ValueError) as exc:
                raise ConfigError("graph activation journal has a non-current payload") from exc
            proof_matches = (
                journal is not None
                and journal.operation_id == operation_id
                and journal.deployment_id == source.deployment_id
                and journal.source == source
                and journal.target == target
                and journal.verification_sha256 == target.proof_sha256
                and journal.source_head_seq == target.checkpoint_seq
            )
            if (
                binding["route_certificate"] == asdict(target)
                and admission["state"] == "open"
                and admission["generation_id"] == target.generation_id
                and admission["epoch"] == target.epoch
                and operation is not None
                and operation["state"] in {"active", "cleaned"}
                and proof_matches
            ):
                offset = await connection.scalar(
                    select(projector_offsets.c.last_seq).where(
                        projector_offsets.c.projector_name == "graph"
                    )
                )
                if int(offset or 0) >= target.checkpoint_seq:
                    return
            if (
                binding["route_certificate"] != asdict(source)
                or admission["state"] != "draining"
                or admission["operation_id"] != operation_id
                or admission["epoch"] != target.epoch
                or operation is None
                or operation["state"] != "verified"
                or not proof_matches
            ):
                raise ConfigError("graph activation source, fence or proof changed")
            holders = int(
                await connection.scalar(
                    select(func.count())
                    .select_from(_graph_holders)
                    .where(
                        _graph_holders.c.deployment_id == source.deployment_id,
                        _graph_holders.c.kind.in_(["mutation", "coordinator"]),
                    )
                )
                or 0
            )
            if holders:
                raise ConfigError("graph activation still has active mutation holders")
            offset_before = await connection.scalar(
                select(projector_offsets.c.last_seq).where(
                    projector_offsets.c.projector_name == "graph"
                )
            )
            if offset_before is None or int(offset_before) != target.checkpoint_seq:
                raise ConfigError(
                    "graph activation requires the source checkpoint at the verified cut"
                )
            await connection.execute(
                update(provider_projector_bindings)
                .where(
                    provider_projector_bindings.c.deployment_id == source.deployment_id,
                    provider_projector_bindings.c.projector_name == "graph",
                )
                .values(
                    provider=target.provider,
                    target_fingerprint=target.target_fingerprint,
                    generation_id=target.generation_id,
                    route_certificate=asdict(target),
                    updated_at=datetime.now(UTC).isoformat(),
                )
            )
            offset = await connection.execute(
                update(projector_offsets)
                .where(projector_offsets.c.projector_name == "graph")
                .values(last_seq=target.checkpoint_seq, updated_at=datetime.now(UTC).isoformat())
            )
            if offset.rowcount != 1:
                raise ConfigError("graph activation has no durable projector offset")
            await connection.execute(
                update(_graph_admission)
                .where(_graph_admission.c.deployment_id == source.deployment_id)
                .values(
                    generation_id=target.generation_id,
                    state="open",
                    operation_id=None,
                    revision=int(admission["revision"]) + 1,
                )
            )
            assert journal is not None
            active = replace(journal, revision=journal.revision + 1, state="active")
            advanced = await connection.execute(
                update(_graph_rebuilds)
                .where(
                    _graph_rebuilds.c.operation_id == operation_id,
                    _graph_rebuilds.c.revision == journal.revision,
                    _graph_rebuilds.c.state == "verified",
                )
                .values(revision=active.revision, state="active", payload=asdict(active))
            )
            if advanced.rowcount != 1:
                raise ConfigError("graph activation journal changed before atomic cutover")

    async def recover_abandoned(
        self,
        request: GraphRebuildRecoveryRequest,
        proof: GraphRebuildQuiescenceProof,
    ) -> GraphRebuildRecoveryReceipt:
        validate_graph_recovery_proof(request, proof)
        async with self._engine.begin() as connection:
            await _reserve_sqlite_writer(connection)
            binding = (
                (
                    await connection.execute(
                        select(provider_projector_bindings)
                        .where(
                            provider_projector_bindings.c.deployment_id == request.deployment_id,
                            provider_projector_bindings.c.projector_name == "graph",
                        )
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            admission = (
                (
                    await connection.execute(
                        select(_graph_admission)
                        .where(_graph_admission.c.deployment_id == request.deployment_id)
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            row = (
                (
                    await connection.execute(
                        select(_graph_rebuilds)
                        .where(
                            _graph_rebuilds.c.operation_id == request.operation_id,
                            _graph_rebuilds.c.deployment_id == request.deployment_id,
                        )
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            validate_graph_recovery_proof(request, proof)
            if binding is None or admission is None or row is None:
                raise ConfigError("graph recovery source, admission or journal is absent")
            try:
                operation = GraphRebuildOperation.from_mapping(row["payload"])
            except (TypeError, ValueError) as exc:
                raise ConfigError("graph recovery journal has a non-current payload") from exc
            if (
                row["revision"] != operation.revision
                or row["state"] != operation.state
                or row["schema_version"] != 1
            ):
                raise ConfigError("graph recovery journal row disagrees with its payload")
            source = operation.source
            if (
                operation.target is not None
                and binding["route_certificate"] == asdict(operation.target)
                and operation.state in {"active", "cleaned"}
            ):
                if (
                    admission["state"] != "open"
                    or admission["generation_id"] != operation.target.generation_id
                    or admission["epoch"] != request.expected_epoch
                ):
                    raise ConfigError("graph recovery active target admission changed")
                if (
                    operation.recovery_proof_id == proof.proof_id
                    and operation.recovery_evidence_reference == request.evidence_reference
                    and operation.recovery_expected_revision == request.expected_operation_revision
                    and operation.recovery_expected_epoch == request.expected_epoch
                    and operation.recovery_actor == request.actor
                    and operation.recovered_at is not None
                    and operation.revision >= request.expected_operation_revision + 1
                ):
                    return GraphRebuildRecoveryReceipt(
                        request.deployment_id,
                        request.operation_id,
                        operation.revision,
                        request.expected_epoch,
                        int(admission["epoch"]),
                        proof.proof_id,
                        operation.recovered_at,
                        target_already_active=True,
                    )
                if operation.revision != request.expected_operation_revision:
                    raise ConfigError("graph recovery active journal changed; request fresh proof")
                recovered_at = datetime.now(UTC).isoformat()
                recorded = replace(
                    operation,
                    revision=operation.revision + 1,
                    recovery_proof_id=proof.proof_id,
                    recovery_evidence_reference=request.evidence_reference,
                    recovered_at=recovered_at,
                    recovery_expected_revision=request.expected_operation_revision,
                    recovery_expected_epoch=request.expected_epoch,
                    recovery_actor=request.actor,
                )
                await connection.execute(
                    delete(_graph_holders).where(
                        _graph_holders.c.deployment_id == request.deployment_id,
                        _graph_holders.c.generation_id == source.generation_id,
                        _graph_holders.c.epoch <= request.expected_epoch,
                    )
                )
                updated = await connection.execute(
                    update(_graph_rebuilds)
                    .where(
                        _graph_rebuilds.c.operation_id == request.operation_id,
                        _graph_rebuilds.c.revision == operation.revision,
                    )
                    .values(
                        revision=recorded.revision,
                        state=recorded.state,
                        payload=asdict(recorded),
                    )
                )
                if updated.rowcount != 1:
                    raise ConfigError("graph recovery active journal changed during proof commit")
                return GraphRebuildRecoveryReceipt(
                    request.deployment_id,
                    request.operation_id,
                    recorded.revision,
                    request.expected_epoch,
                    int(admission["epoch"]),
                    proof.proof_id,
                    recovered_at,
                    target_already_active=True,
                )
            reopened = replace(source, epoch=source.epoch + 1)
            if (
                operation.recovery_proof_id == proof.proof_id
                and operation.recovery_evidence_reference == request.evidence_reference
                and operation.recovery_expected_revision == request.expected_operation_revision
                and operation.recovery_expected_epoch == request.expected_epoch
                and operation.recovery_actor == request.actor
                and operation.recovered_at is not None
                and operation.state in {"failed", "target_cleaned"}
                and binding["route_certificate"] == asdict(reopened)
                and admission["state"] == "open"
                and admission["generation_id"] == source.generation_id
                and admission["epoch"] == reopened.epoch
                and operation.revision >= request.expected_operation_revision + 1
            ):
                return GraphRebuildRecoveryReceipt(
                    request.deployment_id,
                    request.operation_id,
                    operation.revision,
                    request.expected_epoch,
                    reopened.epoch,
                    proof.proof_id,
                    operation.recovered_at,
                )
            if (
                operation.revision != request.expected_operation_revision
                or operation.state not in {"preparing", "replaying", "draining", "verified"}
                or binding["route_certificate"] != asdict(source)
                or admission["generation_id"] != source.generation_id
                or admission["epoch"] != request.expected_epoch
                or (
                    admission["state"] == "draining"
                    and admission["operation_id"] != request.operation_id
                )
                or (admission["state"] == "open" and admission["operation_id"] is not None)
            ):
                raise ConfigError("graph recovery operation or fence changed; request fresh proof")
            recovered_at = datetime.now(UTC).isoformat()
            failed = replace(
                operation,
                revision=operation.revision + 1,
                state="failed",
                recovery_proof_id=proof.proof_id,
                recovery_evidence_reference=request.evidence_reference,
                recovered_at=recovered_at,
                recovery_expected_revision=request.expected_operation_revision,
                recovery_expected_epoch=request.expected_epoch,
                recovery_actor=request.actor,
            )
            await connection.execute(
                delete(_graph_holders).where(
                    _graph_holders.c.deployment_id == request.deployment_id,
                    _graph_holders.c.generation_id == source.generation_id,
                    _graph_holders.c.epoch <= request.expected_epoch,
                )
            )
            await connection.execute(
                update(provider_projector_bindings)
                .where(
                    provider_projector_bindings.c.deployment_id == request.deployment_id,
                    provider_projector_bindings.c.projector_name == "graph",
                )
                .values(route_certificate=asdict(reopened))
            )
            await connection.execute(
                update(_graph_admission)
                .where(_graph_admission.c.deployment_id == request.deployment_id)
                .values(
                    generation_id=source.generation_id,
                    epoch=reopened.epoch,
                    state="open",
                    operation_id=None,
                    revision=int(admission["revision"]) + 1,
                )
            )
            updated = await connection.execute(
                update(_graph_rebuilds)
                .where(
                    _graph_rebuilds.c.operation_id == request.operation_id,
                    _graph_rebuilds.c.revision == operation.revision,
                )
                .values(revision=failed.revision, state="failed", payload=asdict(failed))
            )
            if updated.rowcount != 1:
                raise ConfigError("graph recovery journal changed during proof commit")
            return GraphRebuildRecoveryReceipt(
                request.deployment_id,
                request.operation_id,
                failed.revision,
                request.expected_epoch,
                reopened.epoch,
                proof.proof_id,
                recovered_at,
            )
