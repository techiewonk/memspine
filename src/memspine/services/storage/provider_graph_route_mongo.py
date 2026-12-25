"""MongoDB graph route and admission in the authoritative records transaction."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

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

if TYPE_CHECKING:
    from memspine.services.storage.mongodb import MongoRecordsStore

AsyncClientSession = Any

__all__ = ["MongoGraphRouteStore"]


class MongoGraphRouteStore:
    """One certificate in the graph binding, with holders and offset in one DB."""

    def __init__(self, store: MongoRecordsStore) -> None:
        self._store = store

    @staticmethod
    def _key(deployment_id: str) -> dict[str, object]:
        return {"_id": {"deployment": deployment_id, "projector": "graph"}}

    async def admission_state(self, deployment_id: str) -> GraphAdmissionSnapshot | None:
        row = await self._store._c("graph_admission").find_one({"_id": deployment_id})
        if row is None:
            return None
        if (
            not isinstance(row.get("generation_id"), str)
            or not row["generation_id"]
            or type(row.get("epoch")) is not int
            or row["epoch"] < 0
            or row.get("state") not in {"open", "draining"}
            or type(row.get("revision")) is not int
            or row["revision"] < 1
            or (row["state"] == "open" and row.get("operation_id") is not None)
            or (
                row["state"] == "draining"
                and (not isinstance(row.get("operation_id"), str) or not row["operation_id"])
            )
        ):
            raise ConfigError("graph admission state is invalid")
        return GraphAdmissionSnapshot(
            deployment_id=deployment_id,
            generation_id=row["generation_id"],
            epoch=row["epoch"],
            state=row["state"],
            operation_id=row["operation_id"],
            revision=row["revision"],
        )

    @staticmethod
    def _decode_operation(row: dict[str, object]) -> GraphRebuildOperation:
        raw = row.get("payload")
        if not isinstance(raw, dict):
            raise ConfigError("graph rebuild journal lacks current schema payload")
        try:
            operation = GraphRebuildOperation.from_mapping(raw)
        except (TypeError, ValueError) as exc:
            raise ConfigError("graph rebuild journal payload is invalid") from exc
        if (
            row.get("_id") != operation.operation_id
            or row.get("schema_version") != 1
            or row.get("deployment_id") != operation.deployment_id
            or row.get("state") != operation.state
            or row.get("revision") != operation.revision
        ):
            raise ConfigError("graph rebuild journal metadata disagrees with payload")
        return operation

    async def get_rebuild(self, operation_id: str) -> GraphRebuildOperation | None:
        row = await self._store._c("graph_rebuilds").find_one({"_id": operation_id})
        return None if row is None else self._decode_operation(row)

    async def list_rebuilds(
        self, deployment_id: str, *, after_operation_id: str | None = None, limit: int = 100
    ) -> tuple[GraphRebuildOperation, ...]:
        if limit < 1 or limit > 100:
            raise ValueError("graph rebuild journal page limit must be between one and 100")
        query: dict[str, object] = {"deployment_id": deployment_id}
        if after_operation_id is not None:
            query["_id"] = {"$gt": after_operation_id}
        rows = self._store._c("graph_rebuilds").find(query).sort("_id", 1).limit(limit)
        operations = tuple([self._decode_operation(row) async for row in rows])
        if any(operation.deployment_id != deployment_id for operation in operations):
            raise ConfigError("graph rebuild journal deployment disagrees with payload")
        return operations

    async def save_rebuild(
        self, operation: GraphRebuildOperation, *, expected_revision: int | None
    ) -> None:
        collection = self._store._c("graph_rebuilds")
        payload = asdict(operation)

        async def body(session: AsyncClientSession) -> None:
            row = await collection.find_one({"_id": operation.operation_id}, session=session)
            if row is not None and row.get("payload") == payload:
                self._decode_operation(row)
                return  # exact unknown-commit retry
            if expected_revision is None:
                if row is not None or operation.revision != 1 or operation.state != "preparing":
                    raise ConfigError(
                        "graph rebuild journal create conflicts with existing operation"
                    )
                admission = await self._store._c("graph_admission").find_one(
                    {"_id": operation.deployment_id}, session=session
                )
                binding = await self._store._c("projector_bindings").find_one(
                    self._key(operation.deployment_id), session=session
                )
                if (
                    admission is None
                    or admission.get("state") != "open"
                    or admission.get("generation_id") != operation.source.generation_id
                    or admission.get("epoch") != operation.source.epoch
                    or binding is None
                    or binding.get("route_certificate") != asdict(operation.source)
                ):
                    raise ConfigError("graph rebuild journal source is not the selected open route")
                reserved = await self._store._c("graph_admission").update_one(
                    {"_id": operation.deployment_id, "revision": admission["revision"]},
                    {"$inc": {"revision": 1}},
                    session=session,
                )
                if reserved.modified_count != 1:
                    raise ConfigError("graph admission changed during rebuild journal create")
                if operation.recovery_parent_operation_id is not None:
                    parent_row = await collection.find_one(
                        {
                            "_id": operation.recovery_parent_operation_id,
                            "deployment_id": operation.deployment_id,
                        },
                        session=session,
                    )
                    if parent_row is None:
                        raise ConfigError("graph recovery continuation parent is absent")
                    parent = self._decode_operation(parent_row)
                    if (
                        parent.state != "target_cleaned"
                        or parent.recovery_proof_id is None
                        or operation.source != replace(parent.source, epoch=parent.source.epoch + 1)
                    ):
                        raise ConfigError("graph recovery continuation parent is not terminal")
                pending = await collection.find_one(
                    {
                        "deployment_id": operation.deployment_id,
                        "state": {"$nin": ["cleaned", "target_cleaned"]},
                    },
                    {"_id": 1},
                    session=session,
                )
                if pending is not None:
                    raise ConfigError("graph rebuild has a pending generation obligation")
                await collection.insert_one(
                    {
                        "_id": operation.operation_id,
                        "schema_version": 1,
                        "deployment_id": operation.deployment_id,
                        "state": operation.state,
                        "revision": operation.revision,
                        "payload": payload,
                    },
                    session=session,
                )
                return
            if row is None or row.get("revision") != expected_revision:
                raise ConfigError("graph rebuild journal revision is stale")
            current = self._decode_operation(row)
            if (
                operation.revision != expected_revision + 1
                or operation.deployment_id != current.deployment_id
                or operation.source != current.source
                or operation.target_generation_id != current.target_generation_id
                or operation.recovery_parent_operation_id != current.recovery_parent_operation_id
                or operation.target_cursor_seq < current.target_cursor_seq
            ):
                raise ConfigError("graph rebuild journal immutable identity or cursor changed")
            allowed = {
                "preparing": {"replaying", "failed", "aborted"},
                "replaying": {"replaying", "draining", "failed", "aborted"},
                "draining": {"draining", "verified", "failed", "aborted"},
                "verified": {"active", "failed", "aborted"},
                "active": {"cleaned"},
                "failed": {"target_cleaned"},
                "aborted": {"target_cleaned"},
                "cleaned": set(),
                "target_cleaned": set(),
            }
            if operation.state not in allowed[current.state]:
                raise ConfigError("graph rebuild journal state transition is invalid")
            if any(
                old is not None and old != new
                for old, new in (
                    (current.captured_head_seq, operation.captured_head_seq),
                    (current.source_head_seq, operation.source_head_seq),
                    (current.erase_checkpoint_seq, operation.erase_checkpoint_seq),
                    (current.target, operation.target),
                    (current.verification_sha256, operation.verification_sha256),
                    (current.verification_report_id, operation.verification_report_id),
                    (current.recovery_proof_id, operation.recovery_proof_id),
                    (
                        current.recovery_evidence_reference,
                        operation.recovery_evidence_reference,
                    ),
                    (current.recovered_at, operation.recovered_at),
                    (
                        current.recovery_expected_revision,
                        operation.recovery_expected_revision,
                    ),
                    (current.recovery_expected_epoch, operation.recovery_expected_epoch),
                    (current.recovery_actor, operation.recovery_actor),
                )
            ):
                raise ConfigError("graph rebuild journal immutable evidence changed")
            changed = await collection.update_one(
                {"_id": operation.operation_id, "revision": expected_revision},
                {
                    "$set": {
                        "state": operation.state,
                        "revision": operation.revision,
                        "payload": payload,
                    }
                },
                session=session,
            )
            if changed.modified_count != 1:
                raise ConfigError("graph rebuild journal changed during update")

        await self._store._transaction(body)

    async def active_route(self, deployment_id: str) -> GraphRouteCertificate | None:
        async def body(session: AsyncClientSession) -> GraphRouteCertificate | None:
            binding = await self._store._c("projector_bindings").find_one(
                self._key(deployment_id), session=session
            )
            if binding is None:
                return None
            raw = binding.get("route_certificate")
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
            offset = await self._store._c("offsets").find_one({"_id": "graph"}, session=session)
            if int(offset["last_seq"] if offset else 0) < route.checkpoint_seq:
                raise ConfigError("graph offset predates the verified route checkpoint")
            admission = await self._store._c("graph_admission").find_one(
                {"_id": deployment_id}, session=session
            )
            if (
                admission is None
                or admission.get("generation_id") != route.generation_id
                or (admission.get("state") == "open" and admission.get("epoch") != route.epoch)
                or (
                    admission.get("state") == "draining"
                    and (
                        admission.get("epoch") != route.epoch + 1
                        or not admission.get("operation_id")
                    )
                )
                or admission.get("state") not in {"open", "draining"}
            ):
                raise ConfigError("graph admission and route certificate disagree")
            if route.proof_kind == "rebuild":
                row = await self._store._c("graph_rebuilds").find_one(
                    {"_id": route.proof_id, "deployment_id": deployment_id}, session=session
                )
                if row is None:
                    raise ConfigError("selected graph rebuild has no durable verification journal")
                operation = self._decode_operation(row)
                if (
                    operation.state not in {"active", "cleaned"}
                    or operation.target != route
                    or operation.verification_sha256 != route.proof_sha256
                    or operation.source_head_seq != route.checkpoint_seq
                ):
                    raise ConfigError("selected graph rebuild proof differs from its journal")
            return route

        return await self._store._transaction(body)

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
        if not holder_id or not owner_nonce or holder_id == owner_nonce:
            raise ValueError("graph holder id and distinct owner nonce are required")

        async def body(session: AsyncClientSession) -> None:
            state = await self._store._c("graph_admission").find_one(
                {"_id": deployment_id}, session=session
            )
            admitted = (
                state is not None
                and state["generation_id"] == generation_id
                and (
                    (state["state"] == "open" and state["epoch"] == epoch)
                    or (
                        kind == "read"
                        and state["state"] == "draining"
                        and state["epoch"] == epoch + 1
                    )
                )
            )
            if not admitted or state is None:
                raise ConfigError("graph generation admission is fenced or stale")
            changed = await self._store._c("graph_admission").update_one(
                {"_id": deployment_id, "revision": state["revision"]},
                {"$inc": {"revision": 1}},
                session=session,
            )
            if changed.modified_count != 1:
                raise ConfigError("graph admission changed during holder entry")
            await self._store._c("graph_holders").insert_one(
                {
                    "_id": holder_id,
                    "owner_nonce": owner_nonce,
                    "deployment_id": deployment_id,
                    "generation_id": generation_id,
                    "epoch": epoch,
                    "kind": kind,
                    "operation_id": None,
                    "created_at": datetime.now(UTC).isoformat(),
                },
                session=session,
            )

        await self._store._transaction(body)
        return GraphAdmissionToken(
            deployment_id, generation_id, epoch, holder_id, kind, owner_nonce
        )

    async def fork_read(
        self, parent: GraphAdmissionToken, *, holder_id: str, owner_nonce: str
    ) -> GraphAdmissionToken:
        parent.require_live()
        if not holder_id or not owner_nonce or holder_id == owner_nonce:
            raise ValueError("graph holder id and distinct owner nonce are required")

        async def body(session: AsyncClientSession) -> None:
            updated = await self._store._c("graph_holders").update_one(
                {
                    "_id": parent.holder_id,
                    "owner_nonce": parent.owner_nonce,
                    "deployment_id": parent.deployment_id,
                    "generation_id": parent.generation_id,
                    "epoch": parent.epoch,
                    "kind": parent.kind,
                    "operation_id": parent.operation_id,
                },
                {"$inc": {"fork_revision": 1}},
                session=session,
            )
            if updated.modified_count != 1:
                raise ConfigError("graph parent read holder has already drained")
            await self._store._c("graph_holders").insert_one(
                {
                    "_id": holder_id,
                    "owner_nonce": owner_nonce,
                    "deployment_id": parent.deployment_id,
                    "generation_id": parent.generation_id,
                    "epoch": parent.epoch,
                    "kind": "read",
                    "operation_id": None,
                    "created_at": datetime.now(UTC).isoformat(),
                },
                session=session,
            )

        await self._store._transaction(body)
        return GraphAdmissionToken(
            parent.deployment_id, parent.generation_id, parent.epoch, holder_id, "read", owner_nonce
        )

    async def discard_acquisition(self, token: GraphAdmissionToken) -> None:
        """Clear only the caller's exact acquisition, including an unknown commit."""
        await self._store._c("graph_holders").delete_one(
            {
                "_id": token.holder_id,
                "owner_nonce": token.owner_nonce,
                "deployment_id": token.deployment_id,
                "generation_id": token.generation_id,
                "epoch": token.epoch,
                "kind": token.kind,
                "operation_id": token.operation_id,
            }
        )

    async def exit(self, token: GraphAdmissionToken) -> None:
        token.require_live()
        deleted = await self._store._c("graph_holders").delete_one(
            {
                "_id": token.holder_id,
                "owner_nonce": token.owner_nonce,
                "deployment_id": token.deployment_id,
                "generation_id": token.generation_id,
                "epoch": token.epoch,
                "kind": token.kind,
                "operation_id": token.operation_id,
            }
        )
        if deleted.deleted_count != 1:
            raise ConfigError("graph admission holder is missing or already released")
        token.released = True

    async def validate_holder(self, token: GraphAdmissionToken) -> None:
        token.require_live()
        holder = await self._store._c("graph_holders").find_one(
            {
                "_id": token.holder_id,
                "owner_nonce": token.owner_nonce,
                "deployment_id": token.deployment_id,
                "generation_id": token.generation_id,
                "epoch": token.epoch,
                "kind": token.kind,
                "operation_id": token.operation_id,
            },
            {"_id": 1},
        )
        if holder is None:
            raise ConfigError("graph admission holder no longer exists")

    async def fence(
        self, deployment_id: str, generation_id: str, epoch: int, operation_id: str
    ) -> int:
        if not operation_id:
            raise ValueError("graph rebuild operation id is required")

        async def body(session: AsyncClientSession) -> int:
            state = await self._store._c("graph_admission").find_one(
                {"_id": deployment_id}, session=session
            )
            if state is None or state["generation_id"] != generation_id:
                raise ConfigError("graph admission source generation is missing")
            if state["state"] == "draining" and state["operation_id"] == operation_id:
                return int(state["epoch"])
            if state["state"] != "open" or state["epoch"] != epoch:
                raise ConfigError("graph admission fence conflicts with another operation")
            changed = await self._store._c("graph_admission").update_one(
                {"_id": deployment_id, "revision": state["revision"]},
                {
                    "$set": {"state": "draining", "operation_id": operation_id},
                    "$inc": {"epoch": 1, "revision": 1},
                },
                session=session,
            )
            if changed.modified_count != 1:
                raise ConfigError("graph admission fence raced")
            return epoch + 1

        return await self._store._transaction(body)

    async def active_mutation_holders(self, deployment_id: str, operation_id: str) -> int:
        state = await self._store._c("graph_admission").find_one({"_id": deployment_id})
        if state is None or state.get("operation_id") != operation_id:
            raise ConfigError("graph drain operation is no longer current")
        return int(
            await self._store._c("graph_holders").count_documents(
                {"deployment_id": deployment_id, "kind": "mutation"}
            )
        )

    async def live_holders(self, deployment_id: str, generation_id: str) -> int:
        return int(
            await self._store._c("graph_holders").count_documents(
                {"deployment_id": deployment_id, "generation_id": generation_id}
            )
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
        if not holder_id or not owner_nonce or holder_id == owner_nonce:
            raise ValueError("graph coordinator holder id and distinct owner nonce are required")

        async def body(session: AsyncClientSession) -> str:
            state = await self._store._c("graph_admission").find_one(
                {"_id": deployment_id}, session=session
            )
            if (
                state is None
                or state["state"] != "draining"
                or state["operation_id"] != operation_id
                or state["epoch"] != epoch
            ):
                raise ConfigError("graph coordinator does not own the draining fence")
            generation_id = str(state["generation_id"])
            existing = await self._store._c("graph_holders").find_one(
                {"_id": holder_id}, session=session
            )
            if existing is not None:
                if (
                    existing.get("deployment_id") == deployment_id
                    and existing.get("generation_id") == generation_id
                    and existing.get("epoch") == epoch
                    and existing.get("kind") == "coordinator"
                    and existing.get("operation_id") == operation_id
                    and existing.get("owner_nonce") == owner_nonce
                ):
                    return generation_id
                raise ConfigError("graph coordinator holder id belongs to another operation")
            changed = await self._store._c("graph_admission").update_one(
                {"_id": deployment_id, "revision": state["revision"]},
                {"$inc": {"revision": 1}},
                session=session,
            )
            if changed.modified_count != 1:
                raise ConfigError("graph coordinator admission raced")
            await self._store._c("graph_holders").insert_one(
                {
                    "_id": holder_id,
                    "owner_nonce": owner_nonce,
                    "deployment_id": deployment_id,
                    "generation_id": generation_id,
                    "epoch": epoch,
                    "kind": "coordinator",
                    "operation_id": operation_id,
                    "created_at": datetime.now(UTC).isoformat(),
                },
                session=session,
            )
            return generation_id

        generation_id = await self._store._transaction(body)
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

        async def body(session: AsyncClientSession) -> None:
            binding = await self._store._c("projector_bindings").find_one(
                self._key(source.deployment_id), session=session
            )
            admission = await self._store._c("graph_admission").find_one(
                {"_id": source.deployment_id}, session=session
            )
            operation = await self._store._c("graph_rebuilds").find_one(
                {"_id": operation_id, "deployment_id": source.deployment_id}, session=session
            )
            journal = self._decode_operation(operation) if operation is not None else None
            proof_valid = (
                journal is not None
                and journal.state in {"verified", "active", "cleaned"}
                and journal.source == source
                and journal.target == target
                and journal.verification_sha256 == target.proof_sha256
                and journal.source_head_seq == target.checkpoint_seq
            )
            offset_before = await self._store._c("offsets").find_one(
                {"_id": "graph"}, session=session
            )
            if (
                proof_valid
                and journal is not None
                and journal.state in {"active", "cleaned"}
                and binding is not None
                and binding.get("route_certificate") == asdict(target)
                and admission is not None
                and admission["state"] == "open"
                and admission["generation_id"] == target.generation_id
                and admission["epoch"] == target.epoch
                and offset_before is not None
                and int(offset_before["last_seq"]) >= target.checkpoint_seq
            ):
                return
            if (
                binding is None
                or binding.get("route_certificate") != asdict(source)
                or admission is None
                or admission["state"] != "draining"
                or admission["operation_id"] != operation_id
                or admission["epoch"] != target.epoch
                or offset_before is None
                or int(offset_before["last_seq"]) != target.checkpoint_seq
                or not proof_valid
                or journal is None
                or journal.state != "verified"
            ):
                raise ConfigError("graph activation source, fence or proof changed")
            holders = await self._store._c("graph_holders").count_documents(
                {
                    "deployment_id": source.deployment_id,
                    "kind": {"$in": ["mutation", "coordinator"]},
                },
                session=session,
            )
            if holders:
                raise ConfigError("graph activation still has active mutation holders")
            changed = await self._store._c("projector_bindings").update_one(
                {**self._key(source.deployment_id), "route_certificate": asdict(source)},
                {
                    "$set": {
                        "provider": target.provider,
                        "target_fingerprint": target.target_fingerprint,
                        "generation_id": target.generation_id,
                        "route_certificate": asdict(target),
                        "updated_at": datetime.now(UTC).isoformat(),
                    }
                },
                session=session,
            )
            if changed.modified_count != 1:
                raise ConfigError("graph binding changed during activation")
            offset = await self._store._c("offsets").update_one(
                {"_id": "graph", "last_seq": int(offset_before["last_seq"])},
                {"$set": {"last_seq": target.checkpoint_seq}},
                session=session,
            )
            if offset.matched_count != 1:
                raise ConfigError("graph activation has no durable projector offset")
            state = await self._store._c("graph_admission").update_one(
                {"_id": source.deployment_id, "revision": admission["revision"]},
                {
                    "$set": {
                        "generation_id": target.generation_id,
                        "state": "open",
                        "operation_id": None,
                    },
                    "$inc": {"revision": 1},
                },
                session=session,
            )
            if state.modified_count != 1:
                raise ConfigError("graph admission changed during activation")
            active = replace(journal, revision=journal.revision + 1, state="active")
            updated = await self._store._c("graph_rebuilds").update_one(
                {
                    "_id": operation_id,
                    "deployment_id": source.deployment_id,
                    "revision": journal.revision,
                    "state": "verified",
                },
                {
                    "$set": {
                        "state": active.state,
                        "revision": active.revision,
                        "payload": asdict(active),
                    }
                },
                session=session,
            )
            if updated.modified_count != 1:
                raise ConfigError("graph rebuild journal changed during activation")

        await self._store._transaction(body)

    async def recover_abandoned(
        self,
        request: GraphRebuildRecoveryRequest,
        proof: GraphRebuildQuiescenceProof,
    ) -> GraphRebuildRecoveryReceipt:
        validate_graph_recovery_proof(request, proof)

        async def body(session: AsyncClientSession) -> GraphRebuildRecoveryReceipt:
            binding = await self._store._c("projector_bindings").find_one(
                self._key(request.deployment_id), session=session
            )
            admission = await self._store._c("graph_admission").find_one(
                {"_id": request.deployment_id}, session=session
            )
            row = await self._store._c("graph_rebuilds").find_one(
                {"_id": request.operation_id, "deployment_id": request.deployment_id},
                session=session,
            )
            validate_graph_recovery_proof(request, proof)
            if binding is None or admission is None or row is None:
                raise ConfigError("graph recovery source, admission or journal is absent")
            operation = self._decode_operation(row)
            source = operation.source
            if (
                operation.target is not None
                and binding.get("route_certificate") == asdict(operation.target)
                and operation.state in {"active", "cleaned"}
            ):
                if (
                    admission.get("state") != "open"
                    or admission.get("generation_id") != operation.target.generation_id
                    or admission.get("epoch") != request.expected_epoch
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
                    recovery_expected_revision=request.expected_operation_revision,
                    recovery_expected_epoch=request.expected_epoch,
                    recovery_actor=request.actor,
                    recovered_at=recovered_at,
                )
                await self._store._c("graph_holders").delete_many(
                    {
                        "deployment_id": request.deployment_id,
                        "generation_id": source.generation_id,
                        "epoch": {"$lte": request.expected_epoch},
                    },
                    session=session,
                )
                updated = await self._store._c("graph_rebuilds").update_one(
                    {
                        "_id": request.operation_id,
                        "deployment_id": request.deployment_id,
                        "revision": operation.revision,
                    },
                    {
                        "$set": {
                            "revision": recorded.revision,
                            "state": recorded.state,
                            "payload": asdict(recorded),
                        }
                    },
                    session=session,
                )
                if updated.modified_count != 1:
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
                and binding.get("route_certificate") == asdict(reopened)
                and admission.get("state") == "open"
                and admission.get("generation_id") == source.generation_id
                and admission.get("epoch") == reopened.epoch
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
                or binding.get("route_certificate") != asdict(source)
                or admission.get("generation_id") != source.generation_id
                or admission.get("epoch") != request.expected_epoch
                or (
                    admission.get("state") == "draining"
                    and admission.get("operation_id") != request.operation_id
                )
                or (admission.get("state") == "open" and admission.get("operation_id") is not None)
                or admission.get("state") not in {"open", "draining"}
            ):
                raise ConfigError("graph recovery operation or fence changed; request fresh proof")
            recovered_at = datetime.now(UTC).isoformat()
            failed = replace(
                operation,
                revision=operation.revision + 1,
                state="failed",
                recovery_proof_id=proof.proof_id,
                recovery_evidence_reference=request.evidence_reference,
                recovery_expected_revision=request.expected_operation_revision,
                recovery_expected_epoch=request.expected_epoch,
                recovery_actor=request.actor,
                recovered_at=recovered_at,
            )
            await self._store._c("graph_holders").delete_many(
                {
                    "deployment_id": request.deployment_id,
                    "generation_id": source.generation_id,
                    "epoch": {"$lte": request.expected_epoch},
                },
                session=session,
            )
            changed = await self._store._c("projector_bindings").update_one(
                {**self._key(request.deployment_id), "route_certificate": asdict(source)},
                {"$set": {"route_certificate": asdict(reopened)}},
                session=session,
            )
            if changed.modified_count != 1:
                raise ConfigError("graph recovery binding changed before proof commit")
            changed = await self._store._c("graph_admission").update_one(
                {"_id": request.deployment_id, "revision": admission["revision"]},
                {
                    "$set": {
                        "generation_id": source.generation_id,
                        "epoch": reopened.epoch,
                        "state": "open",
                        "operation_id": None,
                    },
                    "$inc": {"revision": 1},
                },
                session=session,
            )
            if changed.modified_count != 1:
                raise ConfigError("graph recovery admission changed before proof commit")
            changed = await self._store._c("graph_rebuilds").update_one(
                {
                    "_id": request.operation_id,
                    "deployment_id": request.deployment_id,
                    "revision": operation.revision,
                },
                {
                    "$set": {
                        "revision": failed.revision,
                        "state": failed.state,
                        "payload": asdict(failed),
                    }
                },
                session=session,
            )
            if changed.modified_count != 1:
                raise ConfigError("graph recovery journal changed before proof commit")
            return GraphRebuildRecoveryReceipt(
                request.deployment_id,
                request.operation_id,
                failed.revision,
                request.expected_epoch,
                reopened.epoch,
                proof.proof_id,
                recovered_at,
            )

        return await self._store._transaction(body)

    async def abort(
        self, source: GraphRouteCertificate, operation_id: str
    ) -> GraphRouteCertificate:
        """Reopen the unchanged source at the fenced epoch after failed work."""
        reopened = replace(source, epoch=source.epoch + 1)

        async def body(session: AsyncClientSession) -> None:
            binding = await self._store._c("projector_bindings").find_one(
                self._key(source.deployment_id), session=session
            )
            admission = await self._store._c("graph_admission").find_one(
                {"_id": source.deployment_id}, session=session
            )
            if (
                binding is not None
                and binding.get("route_certificate") == asdict(reopened)
                and admission is not None
                and admission["state"] == "open"
                and admission["generation_id"] == source.generation_id
                and admission["epoch"] == reopened.epoch
            ):
                return
            operation = await self._store._c("graph_rebuilds").find_one(
                {"_id": operation_id, "deployment_id": source.deployment_id}, session=session
            )
            journal = self._decode_operation(operation) if operation is not None else None
            if (
                binding is None
                or binding.get("route_certificate") != asdict(source)
                or admission is None
                or admission["state"] != "draining"
                or admission["generation_id"] != source.generation_id
                or admission["operation_id"] != operation_id
                or admission["epoch"] != reopened.epoch
                or journal is None
                or journal.source != source
                or journal.state not in {"failed", "aborted"}
            ):
                raise ConfigError("graph abort source, fence or failed operation changed")
            holders = await self._store._c("graph_holders").count_documents(
                {
                    "deployment_id": source.deployment_id,
                    "kind": {"$in": ["mutation", "coordinator"]},
                },
                session=session,
            )
            if holders:
                raise ConfigError("graph abort still has active mutation holders")
            changed = await self._store._c("projector_bindings").update_one(
                {**self._key(source.deployment_id), "route_certificate": asdict(source)},
                {"$set": {"route_certificate": asdict(reopened)}},
                session=session,
            )
            if changed.modified_count != 1:
                raise ConfigError("graph binding changed during abort")
            state = await self._store._c("graph_admission").update_one(
                {"_id": source.deployment_id, "revision": admission["revision"]},
                {"$set": {"state": "open", "operation_id": None}, "$inc": {"revision": 1}},
                session=session,
            )
            if state.modified_count != 1:
                raise ConfigError("graph admission changed during abort")

        await self._store._transaction(body)
        return reopened
