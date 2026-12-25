"""Which provider each projector is bound to."""

from __future__ import annotations

import contextlib
from dataclasses import asdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from memspine.clients.mongodb.driver import DuplicateKeyError
from memspine.exceptions import ConfigError
from memspine.services.storage.graph_rebuild_port import GraphRouteCertificate, initial_graph_route
from memspine.services.storage.mongodb.support import Doc, _iso
from memspine.services.storage.records_port import (
    ProjectionTargetBinding,
    binding_source_name,
    require_binding_match,
)

if TYPE_CHECKING:
    from memspine.clients.mongodb.driver import AsyncClientSession
    from memspine.services.storage.mongodb import MongoRecordsStore


class MongoProjectionBindingStore:
    """The :class:`~memspine.services.storage.records_port.ProjectionBindingPort` on MongoDB.

    One document per ``(deployment, projector)``; creation is an insert that loses to a
    concurrent first writer (the winner's binding is then checked), and a verified switch is
    a compare-and-swap on the old provider, target and generation. The offset it checks is the
    store's own ``offsets`` document, as on SQL."""

    def __init__(self, store: MongoRecordsStore) -> None:
        self._store = store
        self._bindings = store._c("projector_bindings")
        self._offsets = store._c("offsets")

    @staticmethod
    def _key(deployment_id: str, projector_name: str) -> Doc:
        return {"_id": {"deployment": deployment_id, "projector": projector_name}}

    async def _offset(self, projector_name: str) -> int:
        doc = await self._offsets.find_one({"_id": projector_name})
        return int(doc["last_seq"]) if doc is not None else 0

    async def bound_provider(self, deployment_id: str, projector_name: str) -> str | None:
        doc = await self._bindings.find_one(self._key(deployment_id, projector_name))
        return None if doc is None else binding_source_name(str(doc["provider"]))

    async def ensure(self, target: ProjectionTargetBinding) -> str:
        """As :meth:`SqlProjectionBindingStore.ensure` (same refusals, same messages)."""
        if target.projector_name == "graph":
            return await self._ensure_graph(target)
        key = self._key(target.deployment_id, target.projector_name)
        row = await self._bindings.find_one(key)
        if row is not None:
            provider, fingerprint, generation = (
                str(row["provider"]),
                str(row["target_fingerprint"]),
                str(row["generation_id"]),
            )
            if (provider, fingerprint, generation) == (
                target.provider,
                target.target_fingerprint,
                target.generation_id,
            ):
                return generation
            if target.source_provider is None:
                require_binding_match(target, provider, fingerprint)
                raise ConfigError(
                    f"projector {target.projector_name!r} is bound to generation "
                    f"{generation!r}, but the selected generation is "
                    f"{target.generation_id!r}; a verified projection switch is required"
                )
            source_matches = (
                binding_source_name(provider) == target.source_provider
                and fingerprint == target.source_target_fingerprint
                and generation == target.source_generation_id
            )
            if not source_matches:
                raise ConfigError(
                    f"projector {target.projector_name!r} no longer matches the verified "
                    "switch source; refusing to reuse or replace its offset"
                )
            if await self._offset(target.projector_name) != target.verified_checkpoint_seq:
                raise ConfigError(
                    f"projector {target.projector_name!r} offset does not match the "
                    "verified target checkpoint; startup is blocked"
                )
            result = await self._bindings.update_one(
                {
                    **key,
                    "provider": provider,
                    "target_fingerprint": fingerprint,
                    "generation_id": generation,
                },
                {
                    "$set": {
                        "provider": target.provider,
                        "target_fingerprint": target.target_fingerprint,
                        "generation_id": target.generation_id,
                        "updated_at": _iso(datetime.now(UTC)),
                    }
                },
            )
            if result.modified_count != 1:
                raise ConfigError("projector binding changed during verified activation")
            return target.generation_id

        if await self._offset(target.projector_name) > 0:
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
        with contextlib.suppress(DuplicateKeyError):  # a concurrent first binder won
            await self._bindings.insert_one(
                {
                    **key,
                    "provider": target.provider,
                    "target_fingerprint": target.target_fingerprint,
                    "generation_id": target.generation_id,
                    "updated_at": _iso(datetime.now(UTC)),
                }
            )
        saved = await self._bindings.find_one(key)
        assert saved is not None  # inserted above or by the concurrent winner
        require_binding_match(target, str(saved["provider"]), str(saved["target_fingerprint"]))
        return str(saved["generation_id"])

    async def _ensure_graph(self, target: ProjectionTargetBinding) -> str:
        """The graph binding, certificate, admission and checkpoint share one commit."""
        key = self._key(target.deployment_id, "graph")

        async def body(session: AsyncClientSession) -> str:
            row = await self._bindings.find_one(key, session=session)
            offset = await self._offsets.find_one({"_id": "graph"}, session=session)
            checkpoint = int(offset["last_seq"]) if offset is not None else 0
            if row is None:
                if checkpoint > 0:
                    raise ConfigError(
                        "projector 'graph' has a non-zero unbound offset without a provider "
                        "target binding; a verified projection rebuild or switch is required"
                    )
                if target.source_provider is not None:
                    raise ConfigError(
                        "projector 'graph' has no source binding for the verified switch"
                    )
                certificate = initial_graph_route(
                    target.deployment_id,
                    target.provider,
                    target.target_fingerprint,
                    target.generation_id,
                )
                await self._bindings.insert_one(
                    {
                        **key,
                        "provider": target.provider,
                        "target_fingerprint": target.target_fingerprint,
                        "generation_id": target.generation_id,
                        "route_certificate": asdict(certificate),
                        "updated_at": _iso(datetime.now(UTC)),
                    },
                    session=session,
                )
                await self._store._c("graph_admission").insert_one(
                    {
                        "_id": target.deployment_id,
                        "generation_id": target.generation_id,
                        "epoch": 0,
                        "state": "open",
                        "operation_id": None,
                        "revision": 1,
                    },
                    session=session,
                )
                if offset is None:
                    await self._offsets.insert_one({"_id": "graph", "last_seq": 0}, session=session)
                return target.generation_id
            raw = row.get("route_certificate")
            if not isinstance(raw, dict):
                raise ConfigError("graph binding lacks a versioned route certificate")
            try:
                route = GraphRouteCertificate.from_mapping(raw)
            except (TypeError, ValueError) as exc:
                raise ConfigError("graph route certificate is invalid") from exc
            if (
                route.deployment_id != target.deployment_id
                or route.provider != row["provider"]
                or route.target_fingerprint != row["target_fingerprint"]
                or route.generation_id != row["generation_id"]
                or checkpoint < route.checkpoint_seq
            ):
                raise ConfigError("graph route certificate disagrees with its binding or offset")
            admission = await self._store._c("graph_admission").find_one(
                {"_id": target.deployment_id}, session=session
            )
            if (
                admission is None
                or admission["generation_id"] != route.generation_id
                or admission["epoch"] != route.epoch
                or admission["state"] != "open"
            ):
                raise ConfigError("graph admission and binding disagree")
            if (
                row["provider"] == target.provider
                and row["target_fingerprint"] == target.target_fingerprint
                and row["generation_id"] == target.generation_id
            ):
                return target.generation_id
            if target.source_provider is None:
                require_binding_match(target, str(row["provider"]), str(row["target_fingerprint"]))
                raise ConfigError(
                    f"projector 'graph' is bound to generation {row['generation_id']!r}, "
                    f"but the selected generation is {target.generation_id!r}; "
                    "a verified projection switch is required"
                )
            # Mongo records do not yet persist the verified graph-switch
            # operation/manifest. A caller-supplied proof hash alone cannot
            # create a route certificate that restart can verify.
            raise ConfigError("Mongo graph provider switch lacks a durable verified operation")

        return await self._store._transaction(body)
