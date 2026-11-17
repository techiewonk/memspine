"""Independent, exact Neo4j scope ownership for RM-165 test fixtures only."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any

PAGE = 500
_IDENT = re.compile(r"Mem(?:Node|Rel)_[0-9a-f]{24}\Z")


@dataclass(frozen=True)
class OwnedScope:
    deployment_id: str
    operation_id: str | None
    logical_generation: str | None
    physical_generation: str
    node_label: str
    relationship_type: str
    database: str
    provenance: str

    def public_record(self) -> dict[str, str | None]:
        return asdict(self)


def _scope(
    deployment_id: str,
    physical_generation: str,
    *,
    operation_id: str | None,
    logical_generation: str | None,
    provenance: str,
) -> OwnedScope:
    if not all(
        isinstance(value, str) and value
        for value in (deployment_id, physical_generation, provenance)
    ):
        raise ValueError("incomplete fixture scope identity")
    suffix = hashlib.sha256(f"{deployment_id}:graph:{physical_generation}".encode()).hexdigest()[
        :24
    ]
    return OwnedScope(
        deployment_id,
        operation_id,
        logical_generation,
        physical_generation,
        f"MemNode_{suffix}",
        f"MemRel_{suffix}",
        "neo4j",
        provenance,
    )


def route_scope(
    deployment_id: str,
    logical_generation: str,
    *,
    operation_id: str | None = None,
    provenance: str = "route_or_journal",
) -> OwnedScope:
    """Fixture oracle, specified independently of production placement helpers."""
    if (
        not isinstance(logical_generation, str)
        or not logical_generation
        or logical_generation.startswith("graph.primary:")
        or (logical_generation == "active" and operation_id is not None)
        or (logical_generation != "active" and not isinstance(operation_id, str))
        or (logical_generation != "active" and not operation_id)
    ):
        raise ValueError("route generation has no reviewed operation owner")
    physical = "active" if logical_generation == "active" else f"graph.primary:{logical_generation}"
    return _scope(
        deployment_id,
        physical,
        operation_id=operation_id,
        logical_generation=logical_generation,
        provenance=provenance,
    )


def manual_scope(deployment_id: str, physical_generation: str) -> OwnedScope:
    """Explicit controls are already physical names and must never be prefixed."""
    if physical_generation not in {"control", "control_seed", "active"}:
        raise ValueError("unapproved manual fixture scope")
    return _scope(
        deployment_id,
        physical_generation,
        operation_id=None,
        logical_generation=None,
        provenance="manual",
    )


def assert_bound_scope(graph: Any, expected: OwnedScope) -> dict[str, str]:
    """Compare oracle values with both production placement and live bound fields."""
    from memspine.providers.placement import physical_generation_id

    if expected.logical_generation is not None:
        actual_physical = physical_generation_id("graph.primary", expected.logical_generation)
        if actual_physical != expected.physical_generation:
            raise AssertionError("production route physical mapping differs from fixture oracle")
    scope = graph._physical_scope
    executor = graph._ex
    observed = {
        "deployment_id": scope.deployment_id,
        "physical_generation": scope.physical_generation_id,
        "node_label": executor._fmt["N"],
        "relationship_type": executor._fmt["R"],
        "database": executor._database,
    }
    for key, value in observed.items():
        if value != getattr(expected, key):
            raise AssertionError(f"bound graph {key} differs from fixture oracle")
    if scope.node_label != expected.node_label or scope.database != expected.database:
        raise AssertionError("bound graph physical scope differs from fixture oracle")
    return observed


async def open_registered_target(
    scratch: Any,
    engine: Any,
    operation: Any,
    opener: Callable[[Any, Any], Awaitable[tuple[Any, Any, Any]]],
) -> tuple[Any, Any, Any]:
    """Own the expected scope before opening; close a returned mismatched target."""
    register_generation(scratch, operation.target_generation_id, operation.operation_id)
    expected = route_scope(
        scratch.deployment_id,
        operation.target_generation_id,
        operation_id=operation.operation_id,
        provenance="target_open",
    )
    graph, projector, resources = await opener(engine, operation)
    try:
        assert_bound_scope(graph, expected)
    except BaseException as error:
        report = await resources.close_all()
        if report.failures:
            raise AssertionError("mismatched target resources did not close") from error
        raise
    return graph, projector, resources


class DigestObserver:
    """Record only the two expected physical verification scopes, exactly once."""

    def __init__(self, source: OwnedScope) -> None:
        self.source = source
        self.target: OwnedScope | None = None
        self.observed: dict[str, dict[str, object]] = {}

    def set_target(self, target: OwnedScope) -> None:
        if self.target is not None and self.target != target:
            raise AssertionError("target verification scope changed")
        if target.node_label == self.source.node_label:
            raise AssertionError("target verification overlaps source")
        self.target = target

    def record(
        self,
        graph: Any,
        digest: dict[str, object],
    ) -> tuple[str, OwnedScope, dict[str, str]] | None:
        label = graph._ex._fmt["N"]
        for role, scope in (("source", self.source), ("target", self.target)):
            if scope is None or label != scope.node_label:
                continue
            if role in self.observed:
                raise AssertionError(f"duplicate {role} verification digest")
            bound = assert_bound_scope(graph, scope)
            self.observed[role] = digest
            return role, scope, bound
        return None

    def require_complete(self) -> dict[str, dict[str, object]]:
        if set(self.observed) != {"source", "target"}:
            raise AssertionError("source or target verification digest missing")
        return self.observed


def register_generation(scratch: Any, logical: str, operation_id: str | None) -> None:
    expected = route_scope(scratch.deployment_id, logical, operation_id=operation_id)
    previous = scratch.generation_operations.get(logical)
    if logical in scratch.generation_operations and previous != expected.operation_id:
        raise ValueError("conflicting fixture generation operation owner")
    scratch.generations.add(logical)
    scratch.generation_operations[logical] = expected.operation_id


def register_journal_payload(scratch: Any, payload: dict[str, Any]) -> None:
    if not isinstance(payload, dict) or payload.get("deployment_id") != scratch.deployment_id:
        raise ValueError("foreign or malformed rebuild journal")
    operation = payload.get("operation_id")
    target = payload.get("target_generation_id")
    source = payload.get("source")
    if not isinstance(operation, str) or not operation or not isinstance(target, str):
        raise ValueError("rebuild journal operation or target missing")
    if not isinstance(source, dict) or source.get("deployment_id") != scratch.deployment_id:
        raise ValueError("rebuild journal source ownership differs")
    source_generation = source.get("generation_id")
    if not isinstance(source_generation, str):
        raise ValueError("rebuild journal source generation missing")
    if target == "active" or target == source_generation:
        raise ValueError("rebuild journal target generation is not isolated")
    source_operation = None if source_generation == "active" else source.get("proof_id")
    if source_generation != "active" and source.get("proof_kind") != "rebuild":
        raise ValueError("nonactive source route lacks rebuild proof")
    register_generation(scratch, source_generation, source_operation)
    register_generation(scratch, target, operation)


def cleanup_allowlist(scratch: Any) -> list[OwnedScope]:
    if scratch.generations != set(scratch.generation_operations):
        raise ValueError("unowned fixture generation")
    allowed_manual = {
        (scratch.deployment_id, "control"),
        (scratch.deployment_id, "control_seed"),
        (scratch.deployment_id + "-foreign", "active"),
    }
    if not scratch.manual_scopes <= allowed_manual:
        raise ValueError("foreign manual fixture scope")
    scopes = [
        route_scope(
            scratch.deployment_id, logical, operation_id=operation, provenance="route_or_journal"
        )
        for logical, operation in sorted(scratch.generation_operations.items())
    ]
    scopes += [
        manual_scope(deployment, physical) for deployment, physical in sorted(scratch.manual_scopes)
    ]
    by_label: dict[str, OwnedScope] = {}
    for scope in scopes:
        prior = by_label.setdefault(scope.node_label, scope)
        if prior != scope:
            raise ValueError("conflicting fixture physical scope")
    return list(by_label.values())


def _count(session: Any, query: str, **params: Any) -> int:
    row = session.run(query, **params).single()
    if row is None or not isinstance(row.get("c"), int) or row["c"] < 0:
        raise ValueError("fixture cleanup count missing")
    return int(row["c"])


def cleanup_scope(session: Any, scope: OwnedScope, allowlist: list[OwnedScope]) -> dict[str, Any]:
    """Delete only an independently derived, registered scope in bounded batches."""
    if scope not in allowlist or allowlist.count(scope) != 1:
        raise ValueError("fixture cleanup scope is not uniquely allowlisted")
    expected = (
        route_scope(
            scope.deployment_id,
            scope.logical_generation,
            operation_id=scope.operation_id,
            provenance="route_or_journal",
        )
        if scope.logical_generation is not None
        else manual_scope(scope.deployment_id, scope.physical_generation)
    )
    if scope != expected or scope.database != "neo4j":
        raise ValueError("fixture cleanup scope ownership differs")
    label, rel = scope.node_label, scope.relationship_type
    if not _IDENT.fullmatch(label) or not _IDENT.fullmatch(rel):
        raise ValueError("fixture cleanup label or relationship malformed")
    if _count(session, f"MATCH (n:`{label}`)-[r]-(m) WHERE NOT m:`{label}` RETURN count(r) AS c"):
        raise ValueError("fixture scope has a cross-scope relationship")
    if _count(
        session, f"MATCH (n:`{label}`)-[r]-() WHERE type(r) <> $rel RETURN count(r) AS c", rel=rel
    ):
        raise ValueError("fixture scope has an unexpected relationship type")
    while _count(
        session,
        f"MATCH (n:`{label}`)-[r]-() WITH DISTINCT r LIMIT {PAGE} DELETE r RETURN count(r) AS c",
    ):
        pass
    if scope not in allowlist:
        raise ValueError("fixture cleanup ownership changed before node deletion")
    while _count(session, f"MATCH (n:`{label}`) WITH n LIMIT {PAGE} DELETE n RETURN count(n) AS c"):
        pass
    if scope not in allowlist:
        raise ValueError("fixture cleanup ownership changed before schema cleanup")
    session.run(f"DROP INDEX {label}_id IF EXISTS").consume()
    session.run(f"DROP CONSTRAINT {label}_key IF EXISTS").consume()
    nodes = _count(session, f"MATCH (n:`{label}`) RETURN count(n) AS c")
    relationships = _count(session, f"MATCH (n:`{label}`)-[r]-() RETURN count(DISTINCT r) AS c")
    indexes = _count(
        session,
        "SHOW INDEXES YIELD name WHERE name = $name RETURN count(*) AS c",
        name=f"{label}_id",
    )
    constraints = _count(
        session,
        "SHOW CONSTRAINTS YIELD name WHERE name = $name RETURN count(*) AS c",
        name=f"{label}_key",
    )
    if nodes or relationships or indexes or constraints:
        raise AssertionError("owned fixture physical scope remains after cleanup")
    return {
        **scope.public_record(),
        "nodes": nodes,
        "relationships": relationships,
        "owned_indexes": indexes,
        "owned_constraints": constraints,
    }
