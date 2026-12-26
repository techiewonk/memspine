"""The read-only proof that a graph and its retained copies are current before a cap erasure.

Kept apart from the rebuild (``graph_rebuild``), which builds stores and so needs ``runtime``;
``trust`` calls this one.
"""

from __future__ import annotations

from dataclasses import asdict, replace
from typing import Any

from memspine.exceptions import ConfigError
from memspine.services.graph.neo4j import Neo4jGraphStore
from memspine.services.storage.graph_rebuild_port import GraphRebuildOperation
from memspine.store.semantic_cap import SemanticCapGraphFence

Engine = Any

__all__ = ["read_only_cap_graph_fence"]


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
