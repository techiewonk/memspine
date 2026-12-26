"""Bounded private Neo4j generation retirement (RM-165)."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from typing import Any

import pytest

from memspine.exceptions import ConfigError
from memspine.services.graph.neo4j import CYPHER, Neo4jGraphStore, Neo4jPhysicalScope
from memspine.services.storage.graph_rebuild_port import (
    GraphRebuildOperation,
    GraphRouteCertificate,
)


class _RetiredExecutor:
    def __init__(self, *, nodes: int, relationships: int, foreign_relationships: int = 0) -> None:
        self.nodes = nodes
        self.relationships = relationships
        self.foreign_relationships = foreign_relationships
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._database = "neo4j"
        self._fmt = {"N": "MemNode_" + sha256(b"owned-deployment:graph:active").hexdigest()[:24]}

    async def run(self, op: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.calls.append((op, dict(params)))
        if op == "retired_foreign_rel_count":
            return [{"c": self.foreign_relationships}]
        if op == "retired_rel_count":
            return [{"c": self.relationships}]
        if op == "node_count":
            return [{"c": self.nodes}]
        if op == "retired_rel_batch":
            count = min(self.relationships, params["limit"])
            self.relationships -= count
            return [{"c": count}]
        if op == "retired_node_batch":
            count = min(self.nodes, params["limit"])
            self.nodes -= count
            return [{"c": count}]
        return []

    async def close(self) -> None:
        return None


class _Route:
    def __init__(self, target: GraphRouteCertificate, *, holders: int = 0) -> None:
        self.target = target
        self.holders = holders

    async def active_route(self, _deployment_id: str) -> GraphRouteCertificate:
        return self.target

    async def live_holders(self, _deployment_id: str, _generation_id: str) -> int:
        return self.holders


def _operation() -> GraphRebuildOperation:
    source = GraphRouteCertificate(
        "owned-deployment",
        "graph:neo4j:v1",
        "a" * 64,
        "active",
        10,
        0,
        "initial",
        "initial",
        "b" * 64,
    )

    target = replace(
        source,
        generation_id="private-target",
        checkpoint_seq=12,
        epoch=1,
        proof_kind="rebuild",
        proof_id="operation",
        proof_sha256="c" * 64,
    )
    return GraphRebuildOperation(
        "operation",
        source.deployment_id,
        source,
        target.generation_id,
        "active",
        3,
        target_cursor_seq=12,
        captured_head_seq=10,
        source_head_seq=12,
        erase_checkpoint_seq=12,
        target=target,
        verification_report_id="report",
        verification_sha256=target.proof_sha256,
    )


def _graph(executor: _RetiredExecutor) -> Neo4jGraphStore:
    return Neo4jGraphStore(
        executor,
        physical_scope=Neo4jPhysicalScope(
            "owned-deployment", "active", "a" * 64, "neo4j", executor._fmt["N"]
        ),
    )


@pytest.mark.asyncio
async def test_retirement_bounds_relationships_before_nodes_and_preserves_scope() -> None:
    operation = _operation()
    executor = _RetiredExecutor(nodes=9, relationships=251)
    graph = _graph(executor)
    assert await graph.delete_retired_owned(_Route(operation.target), operation) == (9, 251)
    batches = [(op, p["limit"]) for op, p in executor.calls if op.endswith("_batch")]
    assert batches[:3] == [("retired_rel_batch", 100)] * 3
    assert batches[-1] == ("retired_node_batch", 100)
    assert all(op != "retired_node_batch" for op, _ in batches[:3])
    assert executor.calls[-2][0] == "retired_drop_id_index"
    assert executor.calls[-1][0] == "retired_drop_key_constraint"
    assert "MATCH (n:{N})-[r]-(m:{N})" in CYPHER["retired_rel_batch"]
    assert "DISTINCT r LIMIT $limit" in CYPHER["retired_rel_batch"]
    assert "DETACH DELETE" not in CYPHER["retired_node_batch"]


@pytest.mark.asyncio
async def test_retirement_refuses_cross_label_edge_before_any_deletion() -> None:
    operation = _operation()
    executor = _RetiredExecutor(nodes=2, relationships=1, foreign_relationships=1)
    with pytest.raises(ConfigError, match="cross-label"):
        await _graph(executor).delete_retired_owned(_Route(operation.target), operation)
    assert executor.nodes == 2 and executor.relationships == 1
    assert not any(op.endswith("_batch") for op, _ in executor.calls)


@pytest.mark.asyncio
async def test_retirement_refuses_live_reader_without_touching_graph() -> None:
    operation = _operation()
    executor = _RetiredExecutor(nodes=9, relationships=251)
    graph = _graph(executor)
    with pytest.raises(ConfigError, match="live readers"):
        await graph.delete_retired_owned(_Route(operation.target, holders=1), operation)
    assert executor.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong", ["generation", "label", "database", "endpoint"])
async def test_retirement_rejects_wrong_physical_handle_before_mutation(wrong: str) -> None:
    operation = _operation()
    executor = _RetiredExecutor(nodes=1, relationships=1)
    scope = Neo4jPhysicalScope("owned-deployment", "active", "a" * 64, "neo4j", executor._fmt["N"])
    if wrong == "generation":
        scope = replace(scope, physical_generation_id="graph.primary:sibling")
    elif wrong == "label":
        executor._fmt["N"] = "MemNode_sibling"
    elif wrong == "database":
        executor._database = "sibling"
    else:
        scope = replace(scope, target_fingerprint="d" * 64)
    graph = Neo4jGraphStore(executor, physical_scope=scope)
    with pytest.raises(ConfigError, match="physical owner or endpoint"):
        await graph.delete_retired_owned(_Route(operation.target), operation)
    assert executor.calls == []
