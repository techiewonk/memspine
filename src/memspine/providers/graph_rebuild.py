"""Isolated, journalled Neo4j graph generation rebuild (RM-165)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import asdict, replace
from typing import Any
from uuid import uuid4

from memspine.config.constants import REPLAY_BATCH_SIZE
from memspine.exceptions import ConfigError
from memspine.providers.lifecycle import ProviderLifecycleManager
from memspine.providers.switching import graph_route_from_certificate
from memspine.runtime.builders.stores import build_graph_store_for_route, graph_projector
from memspine.runtime.container import Wiring, client_is_memory
from memspine.services.graph.neo4j import Neo4jGraphStore
from memspine.services.storage.graph_admission import _acquire_owned, _release
from memspine.services.storage.graph_rebuild_port import (
    GraphAdmissionToken,
    GraphRebuildOperation,
    GraphRouteCertificate,
    GraphRoutePort,
)
from memspine.store.projections.projector import Projector
from memspine.store.replay import catch_up
from memspine.store.semantic_cap import SemanticCapGraphFence

Engine = Any

__all__ = [
    "cleanup_retained_neo4j",
    "prepare_neo4j_rebuild",
    "read_only_cap_graph_fence",
    "rebuild_neo4j_generation",
]


class _TargetCloseUncertain(ConfigError):
    """A private target may still have live writers; only guarded recovery may retire it."""


async def _close_partial_target(resources: ProviderLifecycleManager) -> None:
    try:
        report = await resources.close_all()
    except BaseException as exc:
        uncertain = _TargetCloseUncertain(
            "partial graph target close failed; guarded recovery is required"
        )
        uncertain.add_note(f"close failure: {type(exc).__name__}")
        raise uncertain from exc
    if report.failures:
        raise _TargetCloseUncertain(
            "partial graph target close was incomplete; guarded recovery is required"
        )


async def pending_graph_rebuilds(
    port: GraphRoutePort, deployment_id: str, *, limit: int = 2
) -> tuple[GraphRebuildOperation, ...]:
    """Find pending copies through bounded, schema-checked journal pages."""
    after: str | None = None
    pending: list[GraphRebuildOperation] = []
    while True:
        page = await port.list_rebuilds(deployment_id, after_operation_id=after, limit=100)
        for operation in page:
            if operation.state not in {"cleaned", "target_cleaned"}:
                pending.append(operation)
                if len(pending) >= limit:
                    return tuple(pending)
        if len(page) < 100:
            return tuple(pending)
        after = page[-1].operation_id


async def read_only_cap_graph_fence(engine: Engine) -> SemanticCapGraphFence | None:
    """Certify the active graph and every retained copy without opening a provider.

    This runs under the caller's mutation holder. Native erasure acceptance
    checks the same durable route, admission and complete journal inventory.
    """
    graph = engine._graph
    port = engine._graph_routes
    if graph is None:
        return None
    if port is None or engine._provider_owner_id is None:
        raise ConfigError("graph cap erasure has no durable route port")
    deployment_id = engine._provider_owner_id
    route = await port.active_route(deployment_id)
    admission = await port.admission_state(deployment_id)
    if (
        route is None
        or route != engine._graph_route
        or admission is None
        or admission.state != "open"
        or admission.operation_id is not None
        or admission.generation_id != route.generation_id
        or admission.epoch != route.epoch
    ):
        raise ConfigError("graph route or admission changed before cap erasure")
    if isinstance(graph, Neo4jGraphStore):
        graph.assert_current_physical_scope(route)
    after: str | None = None
    pending: list[GraphRebuildOperation] = []
    while True:
        page = await port.list_rebuilds(deployment_id, after_operation_id=after, limit=100)
        pending.extend(
            operation for operation in page if operation.state not in {"cleaned", "target_cleaned"}
        )
        if len(page) < 100:
            break
        after = page[-1].operation_id
    # Both native route stores refuse creation while any earlier operation
    # still needs cleanup. Multiple pending rows mean an unsupported/legacy
    # inventory that the existing post-accept cleanup cannot discharge.
    if len(pending) > 1:
        raise ConfigError("graph has multiple retained copies requiring cleanup")
    physical: dict[str, str | None] = {}
    for operation in pending:
        if operation.state == "active" and operation.target == route:
            kind = "source"
            generation_id = operation.source.generation_id
        elif operation.state in {"failed", "aborted"} and route in {
            operation.source,
            replace(operation.source, epoch=operation.source.epoch + 1),
        }:
            kind = "failed_target"
            generation_id = operation.target_generation_id
        else:
            raise ConfigError("graph has an unquiesced retained copy")
        if await port.live_holders(deployment_id, generation_id):
            raise ConfigError("retained graph copy still has live holders")
        if not isinstance(graph, Neo4jGraphStore):
            raise ConfigError("retained graph copy has no read-only physical inspector")
        physical[operation.operation_id] = await graph.inspect_retired_owned(
            operation, copy_kind=kind
        )
    return SemanticCapGraphFence.prepare(
        asdict(route),
        asdict(admission),
        [asdict(operation) for operation in pending],
        physical_scope_digests=physical,
    )


async def _quiesce_producers(engine: Engine) -> None:
    """Drain Engine-owned background writes while its original route still serves."""
    if engine._provider_changes_controller is not None:
        controller = engine._provider_changes_controller
        await controller.stop_cleanup_worker()
        engine._provider_changes_controller = None
    if engine._scheduler is not None:
        scheduler = engine._scheduler
        await scheduler.stop()
        engine._scheduler = None
    if engine._derive_sched is not None:
        derive_scheduler = engine._derive_sched
        await derive_scheduler.stop()
        engine._derive_sched = None
    temporal = engine._resolved is not None and engine._resolved.config.workers.runner == "temporal"
    if temporal and engine._runner is not None:
        runner = engine._runner
        await runner.close()
        engine._runner = None
    if engine._windows is not None:
        windows = engine._windows
        await windows.stop()
        engine._windows = None
    if engine._runner is not None:
        runner = engine._runner
        await runner.close()
        engine._runner = None


async def _drain_mutations(engine: Engine, operation_id: str) -> None:
    port = engine._graph_routes
    assert port is not None
    # Time limits may stop the operation, but never steal a remaining holder.
    for _ in range(300):
        if await port.active_mutation_holders(engine._provider_owner_id or "", operation_id) == 0:
            return
        await asyncio.sleep(0.1)
    raise TimeoutError("graph rebuild has live mutation holders; source remains fenced")


async def _drain_source_holders(engine: Engine, source: GraphRouteCertificate) -> None:
    """Keep the old Engine resources alive until every pinned read has finished."""
    port = engine._graph_routes
    assert port is not None
    for _ in range(300):
        if await port.live_holders(source.deployment_id, source.generation_id) == 0:
            return
        await asyncio.sleep(0.1)
    raise TimeoutError("graph source has live readers; Engine resources remain open")


async def _open_target(
    engine: Engine, operation: GraphRebuildOperation
) -> tuple[Neo4jGraphStore, Projector, ProviderLifecycleManager]:
    config = engine._config()
    current = operation.source
    target_identity = GraphRouteCertificate(
        current.deployment_id,
        current.provider,
        current.target_fingerprint,
        operation.target_generation_id,
        0,
        current.epoch + 1,
        "rebuild",
        operation.operation_id,
        "0" * 64,
    )
    route = graph_route_from_certificate(target_identity)
    assert route is not None
    resources = ProviderLifecycleManager(
        close_timeout_s=config.runtime.provider_services.close_timeout_s
    )
    assert engine._resource_registry is not None
    wiring = Wiring(
        resources=resources,
        health_timeout_s=config.runtime.provider_services.health_timeout_s,
        startup_timeout_s=config.runtime.provider_services.startup_timeout_s,
        owner_id=current.deployment_id,
        explicit_owner_id=True,
        projection_routes={"graph": route},
        sql=engine._sql,
        records=engine._storage,
        registry=engine._resource_registry,
    )
    try:
        graph = await build_graph_store_for_route(
            config, wiring, expected_target_fingerprint=current.target_fingerprint
        )
        if not isinstance(graph, Neo4jGraphStore):
            raise ConfigError("RM-165 requires an isolated Neo4j target")
        port = engine._graph_routes
        assert port is not None
        graph.bind_rebuild_target(port, operation)
        projector = graph_projector(graph, config, engine._embedder)
        return graph, projector, resources
    except BaseException as primary:
        try:
            await _close_partial_target(resources)
        except _TargetCloseUncertain as uncertain:
            raise uncertain from primary
        raise


async def _open_retired_source(
    engine: Engine, source: GraphRouteCertificate
) -> tuple[Neo4jGraphStore, ProviderLifecycleManager]:
    """Open the exact formerly selected physical scope, without binding it active."""
    config = engine._config()
    resources = ProviderLifecycleManager(
        close_timeout_s=config.runtime.provider_services.close_timeout_s
    )
    route = graph_route_from_certificate(source)
    assert engine._resource_registry is not None
    wiring = Wiring(
        resources=resources,
        health_timeout_s=config.runtime.provider_services.health_timeout_s,
        startup_timeout_s=config.runtime.provider_services.startup_timeout_s,
        owner_id=source.deployment_id,
        explicit_owner_id=True,
        projection_routes={} if route is None else {"graph": route},
        sql=engine._sql,
        records=engine._storage,
        registry=engine._resource_registry,
    )
    try:
        graph = await build_graph_store_for_route(
            config, wiring, expected_target_fingerprint=source.target_fingerprint
        )
    except BaseException:
        await resources.close_all()
        raise
    if not isinstance(graph, Neo4jGraphStore):
        await resources.close_all()
        raise ConfigError("retained graph source is not an owned Neo4j generation")
    return graph, resources


async def cleanup_retained_neo4j(engine: Engine, *, required: bool = False) -> bool:
    """Delete a durable retained source before declaring later erasure complete.

    The active route's proof names its rebuild journal.  That journal remains
    discoverable after process death until cleanup records a terminal state.
    """
    port = engine._graph_routes
    current = engine._graph_route
    if port is None or current is None:
        return True
    pending = await pending_graph_rebuilds(port, current.deployment_id)
    if not pending:
        return True
    if len(pending) != 1:
        if required:
            raise ConfigError("graph erasure is pending cleanup of a non-current generation")
        return False
    operation = pending[0]
    if operation.state in {"failed", "aborted"}:
        copy = replace(
            operation.source,
            generation_id=operation.target_generation_id,
            epoch=operation.source.epoch + 1,
            proof_kind="rebuild",
            proof_id=operation.operation_id,
            proof_sha256="0" * 64,
        )
        graph, resources = await _open_retired_source(engine, copy)
        try:
            await graph.delete_retired_owned(port, operation, copy_kind="failed_target")
        finally:
            report = await resources.close_all()
            if report.failures:
                raise ConfigError("failed graph target resources did not close cleanly")
        cleaned = replace(operation, revision=operation.revision + 1, state="target_cleaned")
        await port.save_rebuild(cleaned, expected_revision=operation.revision)
        return True
    if operation.state != "active" or operation.target != current:
        if required:
            raise ConfigError("graph erasure is pending cleanup of a non-current generation")
        return False
    if await port.live_holders(operation.deployment_id, operation.source.generation_id):
        if required:
            raise ConfigError("retained graph generation has live readers; erasure is pending")
        return False
    graph, resources = await _open_retired_source(engine, operation.source)
    try:
        await graph.delete_retired_owned(port, operation)
    finally:
        report = await resources.close_all()
        if report.failures:
            raise ConfigError("retained graph source resources did not close cleanly")
    cleaned = replace(operation, revision=operation.revision + 1, state="cleaned")
    await port.save_rebuild(cleaned, expected_revision=operation.revision)
    return True


async def _replay_target(
    engine: Engine, projector: Projector, operation: GraphRebuildOperation
) -> GraphRebuildOperation:
    storage = engine._storage
    port = engine._graph_routes
    assert storage is not None and port is not None
    cursor = operation.target_cursor_seq
    while True:
        events = await storage.read_events(after_seq=cursor, limit=REPLAY_BATCH_SIZE)
        if not events:
            head = await storage.event_head_seq()
            if cursor != head:
                raise ConfigError("graph target replay did not reach the canonical event head")
            return operation
        for event in events:
            if event.seq != cursor + 1:
                raise ConfigError("graph target replay has a missing or reordered canonical event")
            await projector.apply(event)
            cursor = event.seq
        await projector.flush()
        updated = replace(operation, revision=operation.revision + 1, target_cursor_seq=cursor)
        await port.save_rebuild(updated, expected_revision=operation.revision)
        operation = updated


async def _failure_reopen(engine: Engine, operation_id: str, source: GraphRouteCertificate) -> None:
    """Classify an unknown cutover commit before touching the retained source."""
    port = engine._graph_routes
    assert port is not None
    current = await port.active_route(source.deployment_id)
    if current != source:
        # A committed target or prior abort cannot be rolled back by a late retry.
        known_target = current is not None and current.proof_id == operation_id
        known_abort = current == replace(source, epoch=source.epoch + 1)
        if not (known_target or known_abort):
            raise ConfigError("graph route changed to an unrelated generation during recovery")
        await _drain_source_holders(engine, source)
        await engine.stop()
        await engine.start()
        return
    operation = await port.get_rebuild(operation_id)
    if operation is None:
        raise ConfigError("graph rebuild journal disappeared before failure recovery")
    if operation.state not in {"failed", "aborted"}:
        failed = replace(operation, revision=operation.revision + 1, state="failed")
        await port.save_rebuild(failed, expected_revision=operation.revision)
    reopened = await port.abort(source, operation_id)
    engine._graph_route = reopened
    await _drain_source_holders(engine, source)
    await engine.stop()
    await engine.start()


async def _recover_after_failure(
    engine: Engine,
    operation: GraphRebuildOperation,
    *,
    coordinator_holder_id: str,
    coordinator_owner_nonce: str,
    coordinator_enter_attempted: bool,
    coordinator_returned: bool,
) -> None:
    """Re-read durable state after any ambiguous fence or holder commit."""
    port = engine._graph_routes
    assert port is not None
    if coordinator_enter_attempted and not coordinator_returned:
        admission = await port.admission_state(operation.deployment_id)
        if (
            admission is not None
            and admission.state == "draining"
            and admission.operation_id == operation.operation_id
        ):
            # The first insert may have committed before its response was lost.
            # Retrying the same caller-chosen identity cannot steal another holder.
            candidate = GraphAdmissionToken(
                operation.deployment_id,
                operation.source.generation_id,
                admission.epoch,
                coordinator_holder_id,
                "coordinator",
                coordinator_owner_nonce,
                operation.operation_id,
            )
            token = await _acquire_owned(
                port,
                candidate,
                port.enter_coordinator(
                    operation.deployment_id,
                    operation.operation_id,
                    admission.epoch,
                    holder_id=coordinator_holder_id,
                    owner_nonce=coordinator_owner_nonce,
                ),
            )
            await _release(port, token)
    admission = await port.admission_state(operation.deployment_id)
    if (
        admission is not None
        and admission.state == "draining"
        and admission.operation_id == operation.operation_id
    ):
        await _failure_reopen(engine, operation.operation_id, operation.source)
        await cleanup_retained_neo4j(engine, required=True)
        return
    current = await port.active_route(operation.deployment_id)
    if current != operation.source:
        # Unknown activation or prior abort: never retry the old source route.
        await _failure_reopen(engine, operation.operation_id, operation.source)
        await cleanup_retained_neo4j(engine, required=True)
        return
    if admission is None or admission.state != "open":
        raise ConfigError("graph rebuild admission is not safely open after failure")
    await _drain_source_holders(engine, operation.source)
    await engine.stop()
    await engine.start()
    # A pre-fence failure has no target rows, but terminalize its journal so
    # future controlled transitions are not blocked by an abandoned prepare.
    current_operation = await port.get_rebuild(operation.operation_id)
    if current_operation is not None and current_operation.state in {"preparing", "replaying"}:
        failed = replace(current_operation, revision=current_operation.revision + 1, state="failed")
        await port.save_rebuild(failed, expected_revision=current_operation.revision)
    await cleanup_retained_neo4j(engine, required=True)


async def _finish_despite_cancellation(work: asyncio.Task[None]) -> None:
    """Await recovery to a durable terminal state even under repeated cancellation."""
    while True:
        try:
            await asyncio.shield(work)
            return
        except asyncio.CancelledError:
            if work.done():
                break
    await work


async def prepare_neo4j_rebuild(engine: Engine) -> GraphRebuildOperation:
    """Reserve the exact private operation before any projector reset can occur."""
    storage = engine._storage
    port = engine._graph_routes
    gate = engine._graph_gate
    source = engine._graph_route
    graph = engine._graph
    if storage is None or port is None or gate is None or source is None or graph is None:
        raise ConfigError("graph rebuild requires a started, bound Engine")
    if not isinstance(graph, Neo4jGraphStore):
        raise ConfigError("RM-165 isolated rebuild requires Neo4j")
    if client_is_memory(engine._config()):
        raise ConfigError("Neo4j generation rebuild requires a durable records store")
    await storage.assert_full_event_history()
    if await pending_graph_rebuilds(port, source.deployment_id):
        raise ConfigError("graph rebuild has a prior generation cleanup obligation")
    operation = GraphRebuildOperation(
        uuid4().hex,
        source.deployment_id,
        source,
        f"rm165-{uuid4().hex}",
        "preparing",
        1,
        recovery_parent_operation_id=engine._recovery_parent_operation_id,
    )
    await port.save_rebuild(operation, expected_revision=None)
    return operation


async def rebuild_neo4j_generation(
    engine: Engine, source_projector: Projector, *, prepared: GraphRebuildOperation | None = None
) -> int:
    """Rebuild the active graph through a private generation and atomic route CAS."""
    storage = engine._storage
    port = engine._graph_routes
    gate = engine._graph_gate
    source = engine._graph_route
    graph = engine._graph
    if storage is None or port is None or gate is None or source is None or graph is None:
        raise ConfigError("graph rebuild requires a started, bound Engine")
    if not isinstance(graph, Neo4jGraphStore):
        raise ConfigError("RM-165 isolated rebuild requires Neo4j")
    operation = prepared if prepared is not None else await prepare_neo4j_rebuild(engine)
    if operation.source != source or operation.state != "preparing":
        raise ConfigError("prepared graph rebuild no longer belongs to the selected source")
    coordinator_holder_id = uuid4().hex
    coordinator_owner_nonce = uuid4().hex
    coordinator_enter_attempted = False
    coordinator_returned = False
    target_resources: ProviderLifecycleManager | None = None
    try:
        await _quiesce_producers(engine)
        replaying = replace(operation, revision=2, state="replaying")
        await port.save_rebuild(replaying, expected_revision=1)
        operation = replaying
        fence_epoch = await port.fence(
            source.deployment_id, source.generation_id, source.epoch, operation.operation_id
        )
        operation = replace(operation, revision=3, state="draining")
        await port.save_rebuild(operation, expected_revision=2)
        await _drain_mutations(engine, operation.operation_id)
        coordinator_enter_attempted = True
        candidate = GraphAdmissionToken(
            source.deployment_id,
            source.generation_id,
            fence_epoch,
            coordinator_holder_id,
            "coordinator",
            coordinator_owner_nonce,
            operation.operation_id,
        )
        token = await _acquire_owned(
            port,
            candidate,
            port.enter_coordinator(
                source.deployment_id,
                operation.operation_id,
                fence_epoch,
                holder_id=coordinator_holder_id,
                owner_nonce=coordinator_owner_nonce,
            ),
        )
        coordinator_returned = True
        async with gate.coordinator(token, operation):
            # Catch any committed, unprojected tail under the owned source token.
            await catch_up(storage, [source_projector])
            target_graph, target_projector, target_resources = await _open_target(engine, operation)
            operation = await _replay_target(engine, target_projector, operation)
            if operation.target_cursor_seq != await storage.event_head_seq():
                raise ConfigError("graph target verification head changed under the source fence")
            lost = engine.__dict__.get("_erasure_state")
            if lost is not None and lost.lost:
                for record_id in sorted(lost.lost):
                    await target_graph.delete_node(record_id)
            source_digest = await graph.verification_digest()
            target_digest = await target_graph.verification_digest()
            if source_digest != target_digest:
                raise ConfigError(
                    "graph rebuild target node/edge/qualifier digest differs from source"
                )
            head = operation.target_cursor_seq
            evidence: dict[str, Any] = {
                "schema_version": 1,
                "operation_id": operation.operation_id,
                "source_generation": source.generation_id,
                "target_generation": operation.target_generation_id,
                "head_seq": head,
                "graph_digest": target_digest,
                "lost_count": 0 if lost is None else len(lost.lost),
            }
            proof = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
            target = GraphRouteCertificate(
                source.deployment_id,
                source.provider,
                source.target_fingerprint,
                operation.target_generation_id,
                head,
                fence_epoch,
                "rebuild",
                operation.operation_id,
                proof,
            )
            operation = replace(
                operation,
                revision=operation.revision + 1,
                state="verified",
                captured_head_seq=head,
                source_head_seq=head,
                erase_checkpoint_seq=head,
                target=target,
                verification_report_id=f"rm165-{uuid4().hex}",
                verification_sha256=proof,
            )
            await port.save_rebuild(operation, expected_revision=operation.revision - 1)
        if target_resources is not None:
            report = await target_resources.close_all()
            if report.failures:
                raise ConfigError("graph rebuild target resources did not close cleanly")
            target_resources = None
        await port.activate(source, target, operation.operation_id)
        active = replace(operation, revision=operation.revision + 1, state="active")
        await port.save_rebuild(active, expected_revision=operation.revision)
        await _drain_source_holders(engine, source)
        await engine.stop()
        await engine.start()
        await cleanup_retained_neo4j(engine, required=True)
        return head
    except BaseException as primary:
        original_error = primary

        async def finish() -> None:
            if isinstance(original_error, _TargetCloseUncertain):
                return  # preserve the nonterminal journal until exact quiescence proof
            if target_resources is not None:
                try:
                    report = await target_resources.close_all()
                    if report.failures:
                        raise ConfigError(
                            "graph rebuild target did not close; guarded recovery is required"
                        )
                except BaseException as cleanup_error:
                    original_error.add_note(
                        "graph rebuild target close was not proven: "
                        f"{type(cleanup_error).__name__}; guarded recovery is required"
                    )
                    raise
            await _recover_after_failure(
                engine,
                operation,
                coordinator_holder_id=coordinator_holder_id,
                coordinator_owner_nonce=coordinator_owner_nonce,
                coordinator_enter_attempted=coordinator_enter_attempted,
                coordinator_returned=coordinator_returned,
            )

        try:
            recovery = asyncio.create_task(finish())
            await _finish_despite_cancellation(recovery)
        except BaseException as recovery_error:
            primary.add_note(f"graph rebuild recovery incomplete: {type(recovery_error).__name__}")
        raise
