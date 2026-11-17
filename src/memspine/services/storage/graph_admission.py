"""Task-scoped graph route admission with durable holder validation (RM-165)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from typing import Any, Literal
from uuid import uuid4

from memspine.exceptions import ConfigError
from memspine.services.storage.graph_rebuild_port import (
    GraphAdmissionToken,
    GraphRebuildOperation,
    GraphRouteCertificate,
    GraphRoutePort,
)
from memspine.services.storage.provider_graph_route_sql import InplaceRebuildBusy

__all__ = ["GraphAdmissionGate", "current_graph_token"]

_CURRENT: ContextVar[GraphAdmissionToken | None] = ContextVar("graph_admission_token", default=None)
_OWNER: ContextVar[object | None] = ContextVar("graph_admission_owner", default=None)


def current_graph_token() -> GraphAdmissionToken | None:
    """Return this task's holder; reject released copies inherited by child tasks."""
    token = _CURRENT.get()
    if token is not None:
        token.require_live()
    return token if _OWNER.get() is asyncio.current_task() else None


def _clear_background_admission() -> None:
    """Clear copied graph holder bindings in a detached task's private Context."""
    _CURRENT.set(None)
    _OWNER.set(None)


async def _release(port: GraphRoutePort, token: GraphAdmissionToken) -> None:
    """Finish durable release even if the caller is cancelled during commit."""
    release = asyncio.create_task(port.exit(token))
    cancelled = False
    while True:
        try:
            await asyncio.shield(release)
            break
        except asyncio.CancelledError:
            cancelled = True
            if release.done():
                break
        except BaseException:
            break  # inspect the settled exit below, then exact-discard on failure
    try:
        await release
    except BaseException as primary:
        # A failed response can follow a committed DELETE, while a transient
        # pre-commit error leaves the row behind. The exact nonce-bound discard
        # settles either outcome without touching another holder.
        try:
            await _discard_acquisition(port, token)
        except BaseException as cleanup:
            raise BaseExceptionGroup(
                "graph holder release and exact discard both failed", [primary, cleanup]
            ) from primary
        raise
    if cancelled:
        raise asyncio.CancelledError


async def _discard_acquisition(port: GraphRoutePort, token: GraphAdmissionToken) -> None:
    """Resolve an ambiguous commit without touching another holder's identity."""
    discard = asyncio.create_task(port.discard_acquisition(token))
    while True:
        try:
            await asyncio.shield(discard)
            break
        except asyncio.CancelledError:
            if discard.done():
                break
    await discard


async def _settle_acquisition(acquire: asyncio.Task[GraphAdmissionToken]) -> None:
    """Wait for a shielded insert to commit or roll back before discarding it."""
    while not acquire.done():
        try:
            await asyncio.shield(acquire)
        except asyncio.CancelledError:
            continue
        except BaseException:
            break
    # Retrieve an eventual backend exception without replacing the caller's
    # original cancellation or lost-response error.
    with suppress(BaseException):
        acquire.result()


async def _acquire_owned(
    port: GraphRoutePort,
    candidate: GraphAdmissionToken,
    pending: Coroutine[Any, Any, GraphAdmissionToken],
) -> GraphAdmissionToken:
    """Shield an insert, then resolve any ambiguous outcome by exact owner nonce."""
    from memspine.services.storage.maintenance_admission import (
        current_maintenance_token,
        delegated_graph_sql_insert,
    )

    maintenance_owner = current_maintenance_token()

    async def insert_once() -> GraphAdmissionToken:
        with delegated_graph_sql_insert(
            maintenance_owner, candidate.holder_id, candidate.owner_nonce
        ):
            return await pending

    acquire = asyncio.create_task(insert_once())
    try:
        return await asyncio.shield(acquire)
    except BaseException as primary:
        try:
            await _settle_acquisition(acquire)
            await _discard_acquisition(port, candidate)
        except BaseException as cleanup:
            raise BaseExceptionGroup(
                "graph admission and acquisition cleanup both failed", [primary, cleanup]
            ) from primary
        raise


class GraphAdmissionGate:
    """Pin a verified generation across a whole read or event+projection write."""

    def __init__(self, port: GraphRoutePort, route: GraphRouteCertificate) -> None:
        self.port = port
        self.route = route

    @asynccontextmanager
    async def hold(self, kind: Literal["read", "mutation"]) -> AsyncIterator[GraphAdmissionToken]:
        from memspine.services.storage.maintenance_admission import (
            reject_inherited_inplace_coordinator,
        )

        reject_inherited_inplace_coordinator()
        inherited = _CURRENT.get()
        if inherited is not None:
            inherited.require_live()
            if inherited.deployment_id != self.route.deployment_id:
                raise ConfigError("graph admission holder belongs to another deployment")
            if inherited.generation_id != self.route.generation_id:
                raise ConfigError("graph admission holder belongs to another generation")
            await self.port.validate_holder(inherited)
            if _OWNER.get() is asyncio.current_task() and inherited.kind in {
                kind,
                "coordinator",
                "mutation",
            }:
                yield inherited
                return
        candidate = GraphAdmissionToken(
            self.route.deployment_id,
            self.route.generation_id,
            self.route.epoch,
            uuid4().hex,
            kind,
            uuid4().hex,
        )
        if inherited is not None and kind == "read" and _OWNER.get() is not asyncio.current_task():
            pending = self.port.fork_read(
                inherited,
                holder_id=candidate.holder_id,
                owner_nonce=candidate.owner_nonce,
            )
        else:
            pending = self.port.enter(
                self.route.deployment_id,
                self.route.generation_id,
                self.route.epoch,
                kind=kind,
                holder_id=candidate.holder_id,
                owner_nonce=candidate.owner_nonce,
            )
        while True:
            try:
                token = await _acquire_owned(self.port, candidate, pending)
                break
            except InplaceRebuildBusy:
                from memspine.services.storage.maintenance_admission import (
                    current_maintenance_token,
                )

                if inherited is not None and _OWNER.get() is asyncio.current_task():
                    # Waiting for an upgrade while retaining a read holder would
                    # deadlock the exclusive drainer. The caller may retry later.
                    raise
                if inherited is not None and current_maintenance_token() is None:
                    # A raw graph-only child has no records holder for the
                    # in-place drainer to count. It cannot fork through the fence.
                    raise
                # The SQL transaction makes the refusal atomic with the fence.
                # Re-entering after a cancellable wait checks the durable state.
                await asyncio.sleep(0.02)
                pending = (
                    self.port.enter(
                        self.route.deployment_id,
                        self.route.generation_id,
                        self.route.epoch,
                        kind=kind,
                        holder_id=candidate.holder_id,
                        owner_nonce=candidate.owner_nonce,
                    )
                    if inherited is None or kind != "read" or _OWNER.get() is asyncio.current_task()
                    else self.port.fork_read(
                        inherited,
                        holder_id=candidate.holder_id,
                        owner_nonce=candidate.owner_nonce,
                    )
                )
        reset = _CURRENT.set(token)
        owner_reset = _OWNER.set(asyncio.current_task())
        try:
            try:
                yield token
            except BaseException as primary:
                try:
                    await _release(self.port, token)
                except BaseException as cleanup:
                    raise BaseExceptionGroup(
                        "graph operation and holder release both failed", [primary, cleanup]
                    ) from primary
                raise
            else:
                await _release(self.port, token)
        finally:
            _CURRENT.reset(reset)
            _OWNER.reset(owner_reset)

    @asynccontextmanager
    async def coordinator(
        self, token: GraphAdmissionToken, operation: GraphRebuildOperation
    ) -> AsyncIterator[None]:
        if (
            token.kind != "coordinator"
            or token.operation_id != operation.operation_id
            or token.deployment_id != self.route.deployment_id
            or token.generation_id != self.route.generation_id
            or operation.source != self.route
        ):
            raise ConfigError("graph coordinator token does not belong to this deployment")
        reset = None
        owner_reset = None
        try:
            await self.port.validate_holder(token)
            persisted = await self.port.get_rebuild(operation.operation_id)
            if (
                persisted is None
                or persisted.source != self.route
                or persisted.target_generation_id != operation.target_generation_id
                or persisted.state not in {"draining", "verified"}
            ):
                raise ConfigError("graph coordinator target is not the persisted operation")
            reset = _CURRENT.set(token)
            owner_reset = _OWNER.set(asyncio.current_task())
            yield
        except BaseException as primary:
            try:
                await _release(self.port, token)
            except BaseException as cleanup:
                raise BaseExceptionGroup(
                    "graph coordinator and holder release both failed", [primary, cleanup]
                ) from primary
            raise
        else:
            await _release(self.port, token)
        finally:
            if reset is not None:
                _CURRENT.reset(reset)
            if owner_reset is not None:
                _OWNER.reset(owner_reset)
