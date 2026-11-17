"""Durable records-deployment admission for in-place projector maintenance."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from memspine.exceptions import ConfigError
from memspine.services.storage.maintenance_port import (
    MaintenanceAdmissionToken,
    MaintenanceHolderSnapshot,
    MaintenanceQuiescenceProof,
    MaintenanceRecoveryInventory,
    MaintenanceRecoveryRequest,
    validate_maintenance_recovery_proof,
)
from memspine.services.storage.provider_tables import _inplace_rebuild, _maintenance_holders


class MaintenanceBusy(ConfigError):
    """A live in-place coordinator is excluding new external operations."""


class MaintenanceUnavailable(ConfigError):
    """A destructive pass failed and requires explicit recovery."""


class SqlMaintenanceStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def _reserve(self, connection: AsyncConnection) -> None:
        if connection.dialect.name == "sqlite":
            await connection.exec_driver_sql("BEGIN IMMEDIATE")

    async def initialize(self, deployment_id: str) -> None:
        async with self._engine.begin() as connection:
            await self._reserve(connection)
            insert = (
                sqlite_insert(_inplace_rebuild)
                if connection.dialect.name == "sqlite"
                else pg_insert(_inplace_rebuild)
            )
            await connection.execute(
                insert.values(
                    deployment_id=deployment_id,
                    owner_nonce=None,
                    epoch=0,
                    revision=1,
                    state="open",
                ).on_conflict_do_nothing(index_elements=["deployment_id"])
            )
            state = await connection.scalar(
                select(_inplace_rebuild.c.state).where(
                    _inplace_rebuild.c.deployment_id == deployment_id
                )
            )
            if state not in {"open", "exclusive", "destructive", "failed"}:
                raise ConfigError("maintenance admission has a non-current state")

    async def snapshot(self, deployment_id: str) -> dict[str, object] | None:
        async with self._engine.connect() as connection:
            row = (
                (
                    await connection.execute(
                        select(_inplace_rebuild).where(
                            _inplace_rebuild.c.deployment_id == deployment_id
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
        return dict(row) if row is not None else None

    async def _recovery_inventory_on(
        self, connection: AsyncConnection, deployment_id: str
    ) -> tuple[Any, MaintenanceRecoveryInventory]:
        row = (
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
        if (
            row is None
            or row["state"] not in {"exclusive", "destructive", "failed"}
            or not row["owner_nonce"]
        ):
            raise ConfigError("maintenance recovery inventory has no fenced owner")
        rows = (
            (
                await connection.execute(
                    select(_maintenance_holders)
                    .where(_maintenance_holders.c.deployment_id == deployment_id)
                    .order_by(_maintenance_holders.c.holder_id)
                    .with_for_update()
                )
            )
            .mappings()
            .all()
        )
        try:
            inventory = MaintenanceRecoveryInventory(
                deployment_id=deployment_id,
                operation_id=row["owner_nonce"],
                operation_revision=row["revision"],
                epoch=row["epoch"],
                state=row["state"],
                holders=tuple(
                    MaintenanceHolderSnapshot.model_validate(dict(holder)) for holder in rows
                ),
            )
        except ValueError as exc:
            raise ConfigError("maintenance recovery inventory has malformed durable rows") from exc
        return row, inventory

    async def recovery_inventory(
        self, deployment_id: str | None = None
    ) -> MaintenanceRecoveryInventory:
        """Observe an exact fenced row set without Engine startup or workers.

        A cold operator may construct this port with
        ``SqlMaintenanceStore(create_async_engine(configured_sqlite_url))``,
        call this method, and dispose the SQL engine. With no deployment ID,
        the file must contain exactly one deployment. Observation grants no
        recovery authority and performs no initialization or adoption.
        """
        async with self._engine.begin() as connection:
            await self._reserve(connection)
            if deployment_id is None:
                deployments = (
                    (
                        await connection.execute(
                            select(_inplace_rebuild.c.deployment_id).order_by(
                                _inplace_rebuild.c.deployment_id
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                if len(deployments) != 1:
                    raise ConfigError(
                        "cold maintenance recovery inventory requires exactly one deployment"
                    )
                deployment_id = deployments[0]
            _, inventory = await self._recovery_inventory_on(connection, deployment_id)
            return inventory

    async def state(self, deployment_id: str) -> str:
        snapshot = await self.snapshot(deployment_id)
        if snapshot is None:
            raise ConfigError("maintenance admission row is absent")
        return str(snapshot["state"])

    async def live_holders(self, deployment_id: str) -> int:
        async with self._engine.connect() as connection:
            return int(
                await connection.scalar(
                    select(func.count())
                    .select_from(_maintenance_holders)
                    .where(_maintenance_holders.c.deployment_id == deployment_id)
                )
                or 0
            )

    async def enter(
        self,
        deployment_id: str,
        *,
        kind: Literal["read", "mutation"],
        holder_id: str,
        owner_nonce: str,
    ) -> MaintenanceAdmissionToken:
        async with self._engine.begin() as connection:
            await self._reserve(connection)
            row = (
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
            if row is None:
                raise ConfigError("maintenance admission row is absent")
            if row["state"] == "failed":
                raise MaintenanceUnavailable("destructive in-place rebuild requires recovery")
            if row["state"] != "open":
                raise MaintenanceBusy("in-place rebuild admission is exclusive")
            epoch = int(row["epoch"])
            await connection.execute(
                _maintenance_holders.insert().values(
                    holder_id=holder_id,
                    deployment_id=deployment_id,
                    owner_nonce=owner_nonce,
                    epoch=epoch,
                    kind=kind,
                    operation_id=None,
                    created_at=datetime.now(UTC).isoformat(),
                )
            )
        return MaintenanceAdmissionToken(deployment_id, holder_id, owner_nonce, epoch, kind)

    async def fork_read(
        self, parent: MaintenanceAdmissionToken, *, holder_id: str, owner_nonce: str
    ) -> MaintenanceAdmissionToken:
        parent.require_live()
        async with self._engine.begin() as connection:
            await self._reserve(connection)
            row = (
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
            if row is None or row["state"] in {"destructive", "failed"}:
                raise MaintenanceUnavailable("maintenance parent cannot fork during destruction")
            if parent.kind not in {"read", "mutation"} or parent.epoch > row["epoch"] - (
                1 if row["state"] == "exclusive" else 0
            ):
                raise ConfigError("maintenance parent holder belongs to another epoch")
            existing = await connection.scalar(
                select(_maintenance_holders.c.holder_id)
                .where(
                    _maintenance_holders.c.holder_id == parent.holder_id,
                    _maintenance_holders.c.owner_nonce == parent.owner_nonce,
                    _maintenance_holders.c.deployment_id == parent.deployment_id,
                    _maintenance_holders.c.epoch == parent.epoch,
                    _maintenance_holders.c.kind == parent.kind,
                    _maintenance_holders.c.operation_id == parent.operation_id,
                )
                .with_for_update()
            )
            if existing is None:
                raise ConfigError("maintenance parent holder has drained")
            await connection.execute(
                _maintenance_holders.insert().values(
                    holder_id=holder_id,
                    deployment_id=parent.deployment_id,
                    owner_nonce=owner_nonce,
                    epoch=parent.epoch,
                    kind="read",
                    operation_id=None,
                    created_at=datetime.now(UTC).isoformat(),
                )
            )
        return MaintenanceAdmissionToken(
            parent.deployment_id, holder_id, owner_nonce, parent.epoch, "read"
        )

    async def fork_mutation(
        self, parent: MaintenanceAdmissionToken, *, holder_id: str, owner_nonce: str
    ) -> MaintenanceAdmissionToken:
        """Give an admitted writer's child its own counted holder during drain."""
        parent.require_live()
        if parent.kind != "mutation":
            raise ConfigError("a read holder cannot fork mutation admission")
        async with self._engine.begin() as connection:
            await self._reserve(connection)
            row = (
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
            if row is None or row["state"] in {"destructive", "failed"}:
                raise MaintenanceUnavailable("maintenance parent cannot fork during destruction")
            if parent.epoch > row["epoch"] - (1 if row["state"] == "exclusive" else 0):
                raise ConfigError("maintenance parent holder belongs to another epoch")
            existing = await connection.scalar(
                select(_maintenance_holders.c.holder_id)
                .where(
                    _maintenance_holders.c.holder_id == parent.holder_id,
                    _maintenance_holders.c.owner_nonce == parent.owner_nonce,
                    _maintenance_holders.c.deployment_id == parent.deployment_id,
                    _maintenance_holders.c.epoch == parent.epoch,
                    _maintenance_holders.c.kind == "mutation",
                    _maintenance_holders.c.operation_id == parent.operation_id,
                )
                .with_for_update()
            )
            if existing is None:
                raise ConfigError("maintenance mutation parent has already drained")
            await connection.execute(
                _maintenance_holders.insert().values(
                    holder_id=holder_id,
                    deployment_id=parent.deployment_id,
                    owner_nonce=owner_nonce,
                    epoch=parent.epoch,
                    kind="mutation",
                    operation_id=None,
                    created_at=datetime.now(UTC).isoformat(),
                )
            )
        return MaintenanceAdmissionToken(
            parent.deployment_id, holder_id, owner_nonce, parent.epoch, "mutation"
        )

    async def validate_holder(self, token: MaintenanceAdmissionToken) -> None:
        token.require_live()
        async with self._engine.connect() as connection:
            holder = await connection.scalar(
                select(_maintenance_holders.c.holder_id).where(
                    _maintenance_holders.c.holder_id == token.holder_id,
                    _maintenance_holders.c.deployment_id == token.deployment_id,
                    _maintenance_holders.c.owner_nonce == token.owner_nonce,
                    _maintenance_holders.c.epoch == token.epoch,
                    _maintenance_holders.c.kind == token.kind,
                    _maintenance_holders.c.operation_id == token.operation_id,
                )
            )
        if holder is None:
            raise ConfigError("maintenance holder no longer exists")

    async def discard(self, token: MaintenanceAdmissionToken) -> None:
        async with self._engine.begin() as connection:
            await connection.execute(
                delete(_maintenance_holders).where(
                    _maintenance_holders.c.holder_id == token.holder_id,
                    _maintenance_holders.c.deployment_id == token.deployment_id,
                    _maintenance_holders.c.owner_nonce == token.owner_nonce,
                )
            )
        token.released = True

    async def exit(self, token: MaintenanceAdmissionToken) -> None:
        token.require_live()
        async with self._engine.begin() as connection:
            result = await connection.execute(
                delete(_maintenance_holders).where(
                    _maintenance_holders.c.holder_id == token.holder_id,
                    _maintenance_holders.c.deployment_id == token.deployment_id,
                    _maintenance_holders.c.owner_nonce == token.owner_nonce,
                    _maintenance_holders.c.epoch == token.epoch,
                    _maintenance_holders.c.kind == token.kind,
                    _maintenance_holders.c.operation_id == token.operation_id,
                )
            )
            if result.rowcount != 1:
                raise ConfigError("maintenance holder is missing or already released")
        token.released = True

    async def begin(
        self, deployment_id: str, *, holder_id: str, owner_nonce: str
    ) -> MaintenanceAdmissionToken:
        async with self._engine.begin() as connection:
            await self._reserve(connection)
            row = (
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
            if row is None or row["state"] != "open":
                raise MaintenanceUnavailable(
                    "in-place rebuild already owns admission or needs recovery"
                )
            epoch = int(row["epoch"]) + 1
            changed = await connection.execute(
                update(_inplace_rebuild)
                .where(
                    _inplace_rebuild.c.deployment_id == deployment_id,
                    _inplace_rebuild.c.state == "open",
                    _inplace_rebuild.c.epoch == row["epoch"],
                    _inplace_rebuild.c.revision == row["revision"],
                )
                .values(
                    state="exclusive",
                    owner_nonce=owner_nonce,
                    epoch=epoch,
                    revision=int(row["revision"]) + 1,
                )
            )
            if changed.rowcount != 1:
                raise ConfigError("maintenance begin CAS raced")
            await connection.execute(
                _maintenance_holders.insert().values(
                    holder_id=holder_id,
                    deployment_id=deployment_id,
                    owner_nonce=owner_nonce,
                    epoch=epoch,
                    kind="coordinator",
                    operation_id=owner_nonce,
                    created_at=datetime.now(UTC).isoformat(),
                )
            )
        return MaintenanceAdmissionToken(
            deployment_id, holder_id, owner_nonce, epoch, "coordinator", owner_nonce
        )

    async def other_holders(self, token: MaintenanceAdmissionToken) -> int:
        async with self._engine.connect() as connection:
            row = (
                (
                    await connection.execute(
                        select(_inplace_rebuild).where(
                            _inplace_rebuild.c.deployment_id == token.deployment_id
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            if (
                row is None
                or row["owner_nonce"] != token.owner_nonce
                or row["state"] not in {"exclusive", "destructive"}
            ):
                raise ConfigError("maintenance owner changed while draining")
            return int(
                await connection.scalar(
                    select(func.count())
                    .select_from(_maintenance_holders)
                    .where(
                        _maintenance_holders.c.deployment_id == token.deployment_id,
                        _maintenance_holders.c.holder_id != token.holder_id,
                    )
                )
                or 0
            )

    async def mark_destructive(self, token: MaintenanceAdmissionToken) -> None:
        async with self._engine.begin() as connection:
            await self._reserve(connection)
            row = (
                (
                    await connection.execute(
                        select(_inplace_rebuild)
                        .where(_inplace_rebuild.c.deployment_id == token.deployment_id)
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if (
                row is None
                or row["owner_nonce"] != token.owner_nonce
                or row["epoch"] != token.epoch
            ):
                raise ConfigError("maintenance exact owner changed")
            if row["state"] == "destructive":
                return  # Explicit recovery entered this phase in the CAS.
            if row["state"] != "exclusive":
                raise ConfigError("maintenance is not exclusively admitted")
            remaining = int(
                await connection.scalar(
                    select(func.count())
                    .select_from(_maintenance_holders)
                    .where(
                        _maintenance_holders.c.deployment_id == token.deployment_id,
                        _maintenance_holders.c.holder_id != token.holder_id,
                    )
                )
                or 0
            )
            if remaining:
                raise MaintenanceBusy("admitted readers still hold the source projection")
            changed = await connection.execute(
                update(_inplace_rebuild)
                .where(
                    _inplace_rebuild.c.deployment_id == token.deployment_id,
                    _inplace_rebuild.c.revision == row["revision"],
                )
                .values(state="destructive", revision=int(row["revision"]) + 1)
            )
            if changed.rowcount != 1:
                raise ConfigError("maintenance destructive transition raced")

    async def end(self, token: MaintenanceAdmissionToken, *, success: bool) -> None:
        async with self._engine.begin() as connection:
            await self._reserve(connection)
            row = (
                (
                    await connection.execute(
                        select(_inplace_rebuild)
                        .where(_inplace_rebuild.c.deployment_id == token.deployment_id)
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if (
                row is None
                or row["owner_nonce"] != token.owner_nonce
                or row["epoch"] != token.epoch
                or row["state"] not in {"exclusive", "destructive"}
            ):
                raise ConfigError("maintenance exact owner is absent")
            if success and row["state"] != "destructive":
                raise ConfigError("maintenance cannot finish before replay")
            next_state = "open" if success or row["state"] == "exclusive" else "failed"
            changed = await connection.execute(
                update(_inplace_rebuild)
                .where(
                    _inplace_rebuild.c.deployment_id == token.deployment_id,
                    _inplace_rebuild.c.revision == row["revision"],
                    _inplace_rebuild.c.epoch == token.epoch,
                    _inplace_rebuild.c.owner_nonce == token.owner_nonce,
                )
                .values(
                    state=next_state,
                    owner_nonce=None if next_state == "open" else token.owner_nonce,
                    revision=int(row["revision"]) + 1,
                )
            )
            if changed.rowcount != 1:
                raise ConfigError("maintenance final transition raced")

    async def recover(
        self,
        request: MaintenanceRecoveryRequest,
        proof: MaintenanceQuiescenceProof,
        *,
        holder_id: str,
        owner_nonce: str,
    ) -> MaintenanceAdmissionToken:
        validate_maintenance_recovery_proof(request, proof)
        async with self._engine.begin() as connection:
            await self._reserve(connection)
            validate_maintenance_recovery_proof(request, proof)
            row, inventory = await self._recovery_inventory_on(connection, request.deployment_id)
            if (
                row["owner_nonce"] != request.operation_id
                or row["epoch"] != request.expected_epoch
                or row["revision"] != request.expected_operation_revision
                or row["state"] != request.inventory.state
            ):
                raise ConfigError(
                    "maintenance recovery exact owner, epoch, revision or state changed"
                )
            if inventory != request.inventory:
                raise ConfigError("maintenance recovery holder inventory changed")
            coordinators = 0
            for holder in inventory.holders:
                if holder.kind == "coordinator":
                    coordinators += 1
                    if (
                        holder.owner_nonce != request.operation_id
                        or holder.operation_id != request.operation_id
                        or holder.epoch != request.expected_epoch
                    ):
                        raise ConfigError("maintenance recovery has a foreign coordinator")
                elif (
                    inventory.state != "exclusive"
                    or holder.kind not in {"read", "mutation"}
                    or holder.operation_id is not None
                    or holder.epoch >= request.expected_epoch
                ):
                    raise ConfigError("maintenance recovery has ineligible old holders")
            if coordinators > 1:
                raise ConfigError("maintenance recovery has multiple coordinators")
            from memspine.services.storage.maintenance_admission import (
                assert_recovery_local_quiescence,
            )

            validate_maintenance_recovery_proof(request, proof)
            assert_recovery_local_quiescence(request.inventory)
            for old in inventory.holders:
                deleted = await connection.execute(
                    delete(_maintenance_holders).where(
                        _maintenance_holders.c.deployment_id == old.deployment_id,
                        _maintenance_holders.c.holder_id == old.holder_id,
                        _maintenance_holders.c.owner_nonce == old.owner_nonce,
                        _maintenance_holders.c.epoch == old.epoch,
                        _maintenance_holders.c.kind == old.kind,
                        _maintenance_holders.c.operation_id == old.operation_id,
                        _maintenance_holders.c.created_at == old.created_at,
                    )
                )
                if deleted.rowcount != 1:
                    raise ConfigError("maintenance recovery holder delete raced")
            epoch = request.expected_epoch + 1
            changed = await connection.execute(
                update(_inplace_rebuild)
                .where(
                    _inplace_rebuild.c.deployment_id == request.deployment_id,
                    _inplace_rebuild.c.owner_nonce == request.operation_id,
                    _inplace_rebuild.c.epoch == request.expected_epoch,
                    _inplace_rebuild.c.revision == request.expected_operation_revision,
                )
                .values(
                    state="destructive",
                    owner_nonce=owner_nonce,
                    epoch=epoch,
                    revision=request.expected_operation_revision + 1,
                )
            )
            if changed.rowcount != 1:
                raise ConfigError("maintenance recovery CAS raced")
            await connection.execute(
                _maintenance_holders.insert().values(
                    holder_id=holder_id,
                    deployment_id=request.deployment_id,
                    owner_nonce=owner_nonce,
                    epoch=epoch,
                    kind="coordinator",
                    operation_id=owner_nonce,
                    created_at=datetime.now(UTC).isoformat(),
                )
            )
        return MaintenanceAdmissionToken(
            request.deployment_id, holder_id, owner_nonce, epoch, "coordinator", owner_nonce
        )

    async def source_guard(self, connection: AsyncConnection, deployment_id: str | None) -> None:
        """Fence raw SQL source mutation in the same records transaction."""
        from memspine.services.storage.maintenance_admission import current_maintenance_token

        row = (
            (await connection.execute(select(_inplace_rebuild).with_for_update()))
            .mappings()
            .one_or_none()
        )
        if row is None:
            return  # Store has not yet resolved a deployment identity.
        if deployment_id is not None and row["deployment_id"] != deployment_id:
            raise ConfigError("maintenance source deployment changed")
        token = current_maintenance_token()
        if row["state"] == "open":
            return
        if token is None or token.deployment_id != row["deployment_id"]:
            raise MaintenanceUnavailable("in-place source mutation is fenced")
        holder = await connection.scalar(
            select(_maintenance_holders.c.holder_id).where(
                _maintenance_holders.c.holder_id == token.holder_id,
                _maintenance_holders.c.owner_nonce == token.owner_nonce,
                _maintenance_holders.c.deployment_id == token.deployment_id,
                _maintenance_holders.c.epoch == token.epoch,
                _maintenance_holders.c.kind == token.kind,
                _maintenance_holders.c.operation_id == token.operation_id,
            )
        )
        allowed = holder is not None and (
            (
                row["state"] == "exclusive"
                and token.kind in {"read", "mutation"}
                and token.epoch < row["epoch"]
            )
            or (
                row["state"] in {"exclusive", "destructive"}
                and token.kind == "coordinator"
                and token.owner_nonce == row["owner_nonce"]
                and token.epoch == row["epoch"]
            )
        )
        if not allowed:
            raise MaintenanceUnavailable("in-place source mutation is fenced")
