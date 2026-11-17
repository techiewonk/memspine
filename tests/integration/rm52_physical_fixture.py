"""Exact, operation-bound Neo4j scope registration for RM-52 fixtures."""

from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

from rm165_physical_fixture import OwnedScope, cleanup_scope, route_scope

_MAIN = re.compile(r"rm52-graph-[0-9a-f]{32}\Z")
_SIBLING = re.compile(r"rm52-sibling-[0-9a-f]{32}\Z")


class GraphScopeRegistry:
    """Keep canonical route proofs for two pre-created deployment identities."""

    def __init__(self, deployment_id: str, sibling_deployment_id: str) -> None:
        if (
            not isinstance(deployment_id, str)
            or not _MAIN.fullmatch(deployment_id)
            or not isinstance(sibling_deployment_id, str)
            or not _SIBLING.fullmatch(sibling_deployment_id)
            or deployment_id == sibling_deployment_id
        ):
            raise ValueError("RM-52 graph deployment identities are not exact UUID names")
        self.deployment_id = deployment_id
        self.sibling_deployment_id = sibling_deployment_id
        self._scopes: dict[tuple[str, str, str | None], OwnedScope] = {}
        self._registered_keys: set[tuple[str, str, str | None]] = set()

    def register_route(
        self,
        deployment_id: str,
        logical_generation: str,
        *,
        operation_id: str | None = None,
    ) -> OwnedScope:
        """Record a route before its graph may be opened."""
        if deployment_id not in (self.deployment_id, self.sibling_deployment_id):
            raise ValueError("RM-52 graph deployment is outside exact fixture ownership")
        if deployment_id == self.sibling_deployment_id and logical_generation != "active":
            raise ValueError("RM-52 sibling has no target operation ownership")
        expected = route_scope(deployment_id, logical_generation, operation_id=operation_id)
        key = (deployment_id, logical_generation, operation_id)
        for prior_key, prior in self._scopes.items():
            if prior_key[:2] == key[:2] and (prior_key != key or prior != expected):
                raise ValueError("RM-52 graph route operation ownership changed")
            if prior_key != key and (
                prior.node_label == expected.node_label
                or prior.relationship_type == expected.relationship_type
                or (prior.deployment_id, prior.physical_generation)
                == (expected.deployment_id, expected.physical_generation)
            ):
                raise ValueError("RM-52 graph physical scope collision")
        self._scopes[key] = expected
        self._registered_keys.add(key)
        return expected

    def cleanup_allowlist(self) -> list[OwnedScope]:
        """Return a fresh, fully validated snapshot for bounded cleanup."""
        if set(self._scopes) != self._registered_keys:
            raise ValueError("RM-52 registered graph scope proof is missing or unrecorded")
        if (self.deployment_id, "active", None) not in self._scopes or (
            self.sibling_deployment_id,
            "active",
            None,
        ) not in self._scopes:
            raise ValueError("RM-52 precreated active scope proof is missing")
        seen: set[tuple[str, str]] = set()
        scopes: list[OwnedScope] = []
        for key, scope in self._scopes.items():
            if not isinstance(scope, OwnedScope):
                raise ValueError("RM-52 graph scope record is malformed")
            deployment_id, logical_generation, operation_id = key
            if deployment_id not in (self.deployment_id, self.sibling_deployment_id):
                raise ValueError("RM-52 graph scope has foreign deployment")
            if deployment_id == self.sibling_deployment_id and logical_generation != "active":
                raise ValueError("RM-52 sibling target is not owned")
            expected = route_scope(deployment_id, logical_generation, operation_id=operation_id)
            if scope != expected or scope.provenance != "route_or_journal":
                raise ValueError("RM-52 graph scope proof differs from canonical route")
            physical = (scope.deployment_id, scope.physical_generation)
            if physical in seen or any(
                old.node_label == scope.node_label
                or old.relationship_type == scope.relationship_type
                for old in scopes
            ):
                raise ValueError("RM-52 graph scope is duplicated or collides")
            seen.add(physical)
            scopes.append(expected)
        return scopes


def prepare_graph_scopes(deployment_id: str, sibling_deployment_id: str) -> GraphScopeRegistry:
    """Register both active graph scopes before boot or physical creation."""
    registry = GraphScopeRegistry(deployment_id, sibling_deployment_id)
    registry.register_route(deployment_id, "active")
    registry.register_route(sibling_deployment_id, "active")
    return registry


def cleanup_verified_scope(
    session: Any, scope: OwnedScope, allowlist: list[OwnedScope]
) -> dict[str, Any]:
    """Run shared bounded cleanup and verify global absence of its exact edge type."""
    report = cleanup_scope(session, scope, allowlist)
    edges = session.run(
        f"MATCH ()-[r:`{scope.relationship_type}`]->() RETURN count(r) AS c"
    ).single()
    if edges is None or not isinstance(edges.get("c"), int) or edges["c"]:
        raise RuntimeError("RM-52 exact graph relationship type remains after cleanup")
    return report


def cleanup_registered_graphs(
    registry: GraphScopeRegistry,
    open_driver: Callable[[], AbstractContextManager[Any]],
) -> list[dict[str, Any]]:
    """Validate every scope before any driver or mutation can start."""
    allowlist = registry.cleanup_allowlist()
    if not allowlist:
        return []
    reports: list[dict[str, Any]] = []
    with open_driver() as driver:
        for scope in allowlist:
            with driver.session(database=scope.database) as session:
                reports.append(cleanup_verified_scope(session, scope, allowlist))
    return reports
