"""Task-owned deployment gate for every SQL records read and mutation."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Coroutine, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal
from uuid import uuid4

from memspine.exceptions import ConfigError
from memspine.services.storage.maintenance_port import (
    MaintenanceAdmissionToken,
    MaintenanceQuiescenceProof,
    MaintenanceRecoveryInventory,
    MaintenanceRecoveryRequest,
)
from memspine.services.storage.provider_maintenance_sql import MaintenanceBusy, SqlMaintenanceStore

_CURRENT: ContextVar[MaintenanceAdmissionToken | None] = ContextVar(
    "maintenance_token", default=None
)
_OWNER: ContextVar[object | None] = ContextVar("maintenance_owner", default=None)
_ACTIVE: dict[tuple[str, str], asyncio.Task[Any]] = {}


@dataclass(slots=True)
class _CandidateLifecycle:
    owner: asyncio.Task[Any]
    unsettled_native: bool = True


_LIFECYCLES: dict[tuple[str, str, str], _CandidateLifecycle] = {}
_GRAPH_SQL_DELEGATION: ContextVar[
    tuple[asyncio.Task[Any], MaintenanceAdmissionToken, str, str] | None
] = ContextVar("maintenance_graph_sql_delegation", default=None)


def current_maintenance_token() -> MaintenanceAdmissionToken | None:
    token = _CURRENT.get()
    if token is not None:
        token.require_live()
    return token if _OWNER.get() is asyncio.current_task() else None


def _clear_background_admission() -> None:
    """Clear copied holder bindings in a detached task's private Context."""
    _CURRENT.set(None)
    _OWNER.set(None)
    _GRAPH_SQL_DELEGATION.set(None)


def _lifecycle_key(token: MaintenanceAdmissionToken) -> tuple[str, str, str]:
    return token.deployment_id, token.holder_id, token.owner_nonce


def _reserve_candidate(token: MaintenanceAdmissionToken) -> None:
    owner = asyncio.current_task()
    assert owner is not None
    key = _lifecycle_key(token)
    if key in _LIFECYCLES:
        raise ConfigError("maintenance holder candidate identity is already active")
    _LIFECYCLES[key] = _CandidateLifecycle(owner)


def _retire_candidate(token: MaintenanceAdmissionToken) -> None:
    if token.released:
        _LIFECYCLES.pop(_lifecycle_key(token), None)


def _settled_candidate(token: MaintenanceAdmissionToken) -> None:
    lifecycle = _LIFECYCLES.get(_lifecycle_key(token))
    if lifecycle is not None:
        lifecycle.unsettled_native = False


def assert_recovery_local_quiescence(inventory: MaintenanceRecoveryInventory) -> None:
    """A trusted guard cannot reclaim a holder still active in this process."""
    prior = _ACTIVE.get((inventory.deployment_id, inventory.operation_id))
    if prior is not None and not prior.done():
        raise ConfigError("original in-place coordinator is still live")
    if any(
        (lifecycle := _LIFECYCLES.get((holder.deployment_id, holder.holder_id, holder.owner_nonce)))
        is not None
        and (lifecycle.unsettled_native or not lifecycle.owner.done())
        for holder in inventory.holders
    ):
        raise ConfigError("maintenance recovery has live local holder work")


def _retire_recovered_abandoned(inventory: MaintenanceRecoveryInventory) -> None:
    """Forget settled dead candidates only after the native recovery CAS commits."""
    for holder in inventory.holders:
        key = (holder.deployment_id, holder.holder_id, holder.owner_nonce)
        lifecycle = _LIFECYCLES.get(key)
        if lifecycle is not None and lifecycle.owner.done() and not lifecycle.unsettled_native:
            _LIFECYCLES.pop(key, None)


def reject_inherited_inplace_coordinator() -> None:
    """Do not let a raw child graph gate wait on its own parent drain."""
    token = _CURRENT.get()
    if (
        token is not None
        and token.kind == "coordinator"
        and _OWNER.get() is not asyncio.current_task()
        and (token.deployment_id, token.owner_nonce) in _ACTIVE
    ):
        raise ConfigError("a child task cannot inherit maintenance coordinator admission")


@contextmanager
def delegated_graph_sql_insert(
    token: MaintenanceAdmissionToken | None, holder_id: str, owner_nonce: str
) -> Iterator[None]:
    """Delegate one graph holder insert to its shielded acquisition task."""
    if token is None:
        yield
        return
    task = asyncio.current_task()
    assert task is not None
    reset = _GRAPH_SQL_DELEGATION.set((task, token, holder_id, owner_nonce))
    try:
        yield
    finally:
        _GRAPH_SQL_DELEGATION.reset(reset)


def graph_sql_maintenance_owner(
    holder_id: str, owner_nonce: str
) -> MaintenanceAdmissionToken | None:
    """A coordinator owned by this task or delegated for this exact insert."""
    owned = current_maintenance_token()
    if owned is not None:
        return owned
    delegation = _GRAPH_SQL_DELEGATION.get()
    if delegation is None:
        return None
    task, token, delegated_holder, delegated_nonce = delegation
    if task is not asyncio.current_task() or (holder_id, owner_nonce) != (
        delegated_holder,
        delegated_nonce,
    ):
        return None
    token.require_live()
    return token


async def _settle(task: asyncio.Task[Any]) -> None:
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except BaseException:
            break
    with suppress(BaseException):
        task.result()


async def _acquire(
    port: SqlMaintenanceStore,
    candidate: MaintenanceAdmissionToken,
    pending: Coroutine[Any, Any, MaintenanceAdmissionToken],
) -> MaintenanceAdmissionToken:
    _reserve_candidate(candidate)
    task = asyncio.create_task(pending)
    try:
        result = await asyncio.shield(task)
        _settled_candidate(candidate)
        return result
    except BaseException:
        try:
            await _settle(task)
            await _shielded(port.discard(candidate))
        finally:
            _settled_candidate(candidate)
            if candidate.kind != "coordinator":
                _retire_candidate(candidate)
        raise


async def _shielded(pending: Coroutine[Any, Any, Any]) -> Any:
    task = asyncio.create_task(pending)
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            cancelled = True
            if task.done():
                result = await task
                break
    if cancelled:
        raise asyncio.CancelledError
    return result


async def _release(port: SqlMaintenanceStore, token: MaintenanceAdmissionToken) -> None:
    lifecycle = _LIFECYCLES.get(_lifecycle_key(token))
    if lifecycle is not None:
        lifecycle.unsettled_native = True
    try:
        await _shielded(port.exit(token))
    except BaseException:
        if not token.released:
            await _shielded(port.discard(token))
        raise
    finally:
        _settled_candidate(token)


class MaintenanceAdmissionGate:
    def __init__(self, port: SqlMaintenanceStore, deployment_id: str) -> None:
        self.port = port
        self.deployment_id = deployment_id

    @asynccontextmanager
    async def hold(
        self, kind: Literal["read", "mutation"]
    ) -> AsyncIterator[MaintenanceAdmissionToken]:
        inherited = _CURRENT.get()
        owner = asyncio.current_task()
        if inherited is not None:
            inherited.require_live()
            if inherited.deployment_id != self.deployment_id:
                raise ConfigError("maintenance holder belongs to another deployment")
            reject_inherited_inplace_coordinator()
            await self.port.validate_holder(inherited)
            if _OWNER.get() is owner and inherited.kind in {kind, "mutation", "coordinator"}:
                yield inherited
                return
        candidate = MaintenanceAdmissionToken(self.deployment_id, uuid4().hex, uuid4().hex, 0, kind)
        while True:
            if inherited is not None and _OWNER.get() is not owner and kind == "read":
                pending = self.port.fork_read(
                    inherited, holder_id=candidate.holder_id, owner_nonce=candidate.owner_nonce
                )
            elif (
                inherited is not None and _OWNER.get() is not owner and inherited.kind == "mutation"
            ):
                pending = self.port.fork_mutation(
                    inherited, holder_id=candidate.holder_id, owner_nonce=candidate.owner_nonce
                )
            else:
                pending = self.port.enter(
                    self.deployment_id,
                    kind=kind,
                    holder_id=candidate.holder_id,
                    owner_nonce=candidate.owner_nonce,
                )
            try:
                token = await _acquire(self.port, candidate, pending)
                break
            except MaintenanceBusy:
                if inherited is not None:
                    # The original task may be awaiting this child while its
                    # holder keeps the exclusive drainer open. Never wait here.
                    raise
                await asyncio.sleep(0.02)
        reset = _CURRENT.set(token)
        owner_reset = _OWNER.set(owner)
        try:
            yield token
        finally:
            try:
                await _release(self.port, token)
            finally:
                _retire_candidate(token)
                _CURRENT.reset(reset)
                _OWNER.reset(owner_reset)

    @asynccontextmanager
    async def inplace(
        self,
        recovery: tuple[MaintenanceRecoveryRequest, MaintenanceQuiescenceProof] | None = None,
    ) -> AsyncIterator[MaintenanceAdmissionToken]:
        if current_maintenance_token() is not None:
            raise ConfigError("in-place rebuild cannot start inside another operation")
        if recovery is not None:
            assert_recovery_local_quiescence(recovery[0].inventory)
        nonce = uuid4().hex
        candidate = MaintenanceAdmissionToken(
            self.deployment_id, uuid4().hex, nonce, 0, "coordinator", nonce
        )
        pending = (
            self.port.begin(self.deployment_id, holder_id=candidate.holder_id, owner_nonce=nonce)
            if recovery is None
            else self.port.recover(
                recovery[0], recovery[1], holder_id=candidate.holder_id, owner_nonce=nonce
            )
        )
        try:
            token = await _acquire(self.port, candidate, pending)
        except BaseException as primary:
            try:
                snapshot = await self.port.snapshot(self.deployment_id)
                if snapshot is not None and snapshot["owner_nonce"] == nonce:
                    snapshot_epoch = snapshot["epoch"]
                    if type(snapshot_epoch) is not int:
                        raise ConfigError("maintenance recovery epoch is invalid") from primary
                    candidate.epoch = snapshot_epoch
                    await _shielded(self.port.end(candidate, success=False))
            finally:
                _settled_candidate(candidate)
                _retire_candidate(candidate)
            raise
        if recovery is not None:
            _retire_recovered_abandoned(recovery[0].inventory)
        reset = _CURRENT.set(token)
        owner_reset = _OWNER.set(asyncio.current_task())
        owner_task = asyncio.current_task()
        assert owner_task is not None
        _ACTIVE[(token.deployment_id, token.owner_nonce)] = owner_task
        success = False
        try:
            while await self.port.other_holders(token):  # noqa: ASYNC110 - cross-process wait
                await asyncio.sleep(0.02)
            yield token
            success = True
        finally:
            try:
                release_error: BaseException | None = None
                try:
                    await _release(self.port, token)
                except BaseException as exc:
                    release_error = exc
                if token.released:
                    await _shielded(self.port.end(token, success=success))
                    _retire_candidate(token)
                if release_error is not None:
                    raise release_error
            finally:
                _ACTIVE.pop((token.deployment_id, token.owner_nonce), None)
                _CURRENT.reset(reset)
                _OWNER.reset(owner_reset)
