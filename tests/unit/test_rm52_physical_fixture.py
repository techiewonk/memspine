"""Offline controls for exact RM-52 route and cleanup ownership."""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integration"))

from rm52_physical_fixture import (
    GraphScopeRegistry,
    cleanup_registered_graphs,
    cleanup_verified_scope,
    prepare_graph_scopes,
)
from rm165_physical_fixture import route_scope

MAIN = "rm52-graph-" + "a" * 32
SIBLING = "rm52-sibling-" + "b" * 32


def _registry() -> GraphScopeRegistry:
    return prepare_graph_scopes(MAIN, SIBLING)


def test_canonical_registration_and_operation_conflict() -> None:
    registry = _registry()
    active = registry.register_route(MAIN, "active")
    sibling = registry.register_route(SIBLING, "active")
    target = registry.register_route(MAIN, "generation-1", operation_id="op-1")
    assert active == route_scope(MAIN, "active")
    assert sibling == route_scope(SIBLING, "active")
    assert target == route_scope(MAIN, "generation-1", operation_id="op-1")
    assert target.physical_generation == "graph.primary:generation-1"
    assert target.provenance == "route_or_journal"
    assert registry.register_route(MAIN, "generation-1", operation_id="op-1") == target
    assert registry.cleanup_allowlist() == [active, sibling, target]
    assert registry.cleanup_allowlist() is not registry.cleanup_allowlist()
    with pytest.raises(ValueError, match="operation ownership changed"):
        registry.register_route(MAIN, "generation-1", operation_id="op-2")
    assert registry.cleanup_allowlist() == [active, sibling, target]


def test_precreated_scopes_survive_failed_boot() -> None:
    registry = prepare_graph_scopes(MAIN, SIBLING)

    def boot() -> None:
        assert {scope.deployment_id for scope in registry.cleanup_allowlist()} == {MAIN, SIBLING}
        raise RuntimeError("boot failed")

    with pytest.raises(RuntimeError, match="boot failed"):
        boot()
    assert len(registry.cleanup_allowlist()) == 2


@pytest.mark.parametrize(
    ("deployment", "generation", "operation"),
    [
        ("rm52-graph-" + "c" * 32, "active", None),
        (SIBLING, "generation-1", "op-1"),
        (MAIN, "generation-1", None),
        (MAIN, "graph.primary:generation-1", "op-1"),
        (MAIN, "active", "op-1"),
    ],
)
def test_unowned_registration_refuses_without_mutation(
    deployment: str, generation: str, operation: str | None
) -> None:
    registry = _registry()
    with pytest.raises(ValueError):
        registry.register_route(deployment, generation, operation_id=operation)
    assert registry.cleanup_allowlist() == [
        route_scope(MAIN, "active"),
        route_scope(SIBLING, "active"),
    ]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("node_label", "MemNode_" + "0" * 24),
        ("relationship_type", "MemRel_" + "0" * 24),
        ("database", "other"),
        ("provenance", "target_open"),
        ("operation_id", "op-2"),
    ],
)
def test_tampered_private_scope_refuses_before_cleanup(field: str, value: str) -> None:
    registry = _registry()
    target = registry.register_route(MAIN, "generation-1", operation_id="op-1")
    registry._scopes[(MAIN, "generation-1", "op-1")] = replace(target, **{field: value})
    with pytest.raises(ValueError):
        registry.cleanup_allowlist()


def test_duplicate_and_physical_collision_refuse() -> None:
    registry = _registry()
    active = registry.register_route(MAIN, "active")
    registry._scopes[(MAIN, "other", None)] = active
    with pytest.raises(ValueError):
        registry.cleanup_allowlist()


class _Result:
    def __init__(self, count: int = 0) -> None:
        self.count = count

    def single(self) -> dict[str, int]:
        return {"c": self.count}

    def consume(self) -> None:
        pass


class _Session:
    def __init__(
        self, *, nodes: int = 0, relationships: int = 0, cross: int = 0, wrong_type: int = 0
    ) -> None:
        self.nodes = nodes
        self.relationships = relationships
        self.cross = cross
        self.wrong_type = wrong_type
        self.indexes = 1
        self.constraints = 1
        self.commands: list[str] = []

    def run(self, query: str, **params: Any) -> _Result:
        self.commands.append(query)
        if "SHOW INDEXES" in query:
            return _Result(self.indexes)
        if "SHOW CONSTRAINTS" in query:
            return _Result(self.constraints)
        if query.startswith("DROP INDEX"):
            self.indexes = 0
            return _Result()
        if query.startswith("DROP CONSTRAINT"):
            self.constraints = 0
            return _Result()
        if "WHERE NOT" in query:
            return _Result(self.cross)
        if "type(r) <>" in query:
            return _Result(self.wrong_type)
        if "DELETE r" in query:
            count, self.relationships = self.relationships, 0
            return _Result(count)
        if "DELETE n" in query:
            count, self.nodes = self.nodes, 0
            return _Result(count)
        if "count(DISTINCT r)" in query:
            return _Result(self.relationships)
        if "MATCH ()-[r:" in query:
            return _Result(self.relationships)
        if "count(n)" in query:
            return _Result(self.nodes)
        raise AssertionError(f"unexpected query: {query}")

    def __enter__(self) -> _Session:
        return self

    def __exit__(self, *_args: Any) -> None:
        pass


class _Driver:
    def __init__(self, sessions: list[_Session]) -> None:
        self.sessions = sessions
        self.databases: list[str] = []

    def __enter__(self) -> _Driver:
        return self

    def __exit__(self, *_args: Any) -> None:
        pass

    def session(self, *, database: str) -> _Session:
        self.databases.append(database)
        return self.sessions[len(self.databases) - 1]


def test_exact_bounded_cleanup_and_isolation() -> None:
    registry = _registry()
    source = registry.register_route(MAIN, "active")
    sibling = registry.register_route(SIBLING, "active")
    target = registry.register_route(MAIN, "generation-1", operation_id="op-1")
    sessions = {
        scope.node_label: _Session(nodes=3, relationships=2) for scope in (source, sibling, target)
    }
    allowlist = registry.cleanup_allowlist()
    for scope in (source, target):
        result = cleanup_verified_scope(sessions[scope.node_label], scope, allowlist)
        assert all(
            result[key] == 0
            for key in ("nodes", "relationships", "owned_indexes", "owned_constraints")
        )
        assert any("LIMIT 500 DELETE r" in query for query in sessions[scope.node_label].commands)
        assert any("LIMIT 500 DELETE n" in query for query in sessions[scope.node_label].commands)
        assert any("MATCH ()-[r:" in query for query in sessions[scope.node_label].commands)
    assert sessions[sibling.node_label].nodes == 3
    assert sessions[sibling.node_label].commands == []
    assert all("DETACH DELETE" not in q for session in sessions.values() for q in session.commands)
    assert cleanup_verified_scope(sessions[sibling.node_label], sibling, allowlist)["nodes"] == 0


@pytest.mark.parametrize("kwargs", [{"cross": 1}, {"wrong_type": 1}])
def test_unsafe_edges_refuse_before_delete(kwargs: dict[str, int]) -> None:
    registry = _registry()
    source = registry.register_route(MAIN, "active")
    session = _Session(nodes=3, relationships=2, **kwargs)
    with pytest.raises(ValueError):
        cleanup_verified_scope(session, source, registry.cleanup_allowlist())
    assert not any("DELETE" in q or "DROP" in q for q in session.commands)


def test_complete_registry_validates_before_driver_and_exact_database() -> None:
    registry = prepare_graph_scopes(MAIN, SIBLING)
    first = _Session(nodes=1)
    second = _Session(nodes=1)
    driver = _Driver([first, second])
    calls: list[str] = []

    def open_driver() -> _Driver:
        calls.append("open")
        return driver

    assert len(cleanup_registered_graphs(registry, open_driver)) == 2
    assert calls == ["open"]
    assert driver.databases == ["neo4j", "neo4j"]
    registry._scopes[(MAIN, "active", None)] = replace(
        registry._scopes[(MAIN, "active", None)], node_label="MemNode_" + "0" * 24
    )
    calls.clear()
    with pytest.raises(ValueError):
        cleanup_registered_graphs(registry, open_driver)
    assert calls == []


@pytest.mark.parametrize("missing_deployment", [MAIN, SIBLING])
def test_missing_precreated_active_scope_refuses_before_driver(missing_deployment: str) -> None:
    registry = prepare_graph_scopes(MAIN, SIBLING)
    registered = registry.cleanup_allowlist()
    assert {scope.deployment_id for scope in registered} == {MAIN, SIBLING}
    del registry._scopes[(missing_deployment, "active", None)]
    opened: list[bool] = []
    session = _Session(nodes=3, relationships=2)

    def open_driver() -> _Driver:
        opened.append(True)
        return _Driver([session])

    with pytest.raises(ValueError, match="registered graph scope proof is missing"):
        cleanup_registered_graphs(registry, open_driver)
    assert opened == []
    assert session.commands == []
    assert session.nodes == 3 and session.relationships == 2


def test_missing_registered_target_refuses_before_driver() -> None:
    registry = prepare_graph_scopes(MAIN, SIBLING)
    target = registry.register_route(MAIN, "generation-1", operation_id="op-1")
    assert target in registry.cleanup_allowlist()
    del registry._scopes[(MAIN, "generation-1", "op-1")]
    opened: list[bool] = []
    session = _Session(nodes=3, relationships=2)

    def open_driver() -> _Driver:
        opened.append(True)
        return _Driver([session])

    with pytest.raises(ValueError, match="registered graph scope proof is missing"):
        cleanup_registered_graphs(registry, open_driver)
    assert opened == []
    assert session.commands == []
    assert session.nodes == 3 and session.relationships == 2


def test_global_relationship_absence_is_required() -> None:
    registry = _registry()
    scope = registry.register_route(MAIN, "active")

    class Residual(_Session):
        def run(self, query: str, **params: Any) -> _Result:
            if query.startswith("MATCH ()-[r:"):
                return _Result(1)
            return super().run(query, **params)

    with pytest.raises(RuntimeError, match="relationship type remains"):
        cleanup_verified_scope(Residual(nodes=1), scope, registry.cleanup_allowlist())
