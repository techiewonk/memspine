"""Offline negative controls for exact RM-165 fixture scope ownership."""

from __future__ import annotations

import importlib.util
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


@pytest.fixture(scope="module")
def fixture_scope() -> Any:
    path = Path(__file__).resolve().parents[1] / "integration" / "rm165_physical_fixture.py"
    spec = importlib.util.spec_from_file_location("rm165_physical_fixture", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _graph(scope: Any) -> Any:
    return SimpleNamespace(
        _physical_scope=SimpleNamespace(
            deployment_id=scope.deployment_id,
            physical_generation_id=scope.physical_generation,
            node_label=scope.node_label,
            database=scope.database,
        ),
        _ex=SimpleNamespace(
            _fmt={"N": scope.node_label, "R": scope.relationship_type},
            _database=scope.database,
        ),
    )


def _scratch() -> Any:
    return SimpleNamespace(
        deployment_id="fixture-deployment",
        generations={"active"},
        generation_operations={"active": None},
        manual_scopes={
            ("fixture-deployment", "control"),
            ("fixture-deployment", "control_seed"),
            ("fixture-deployment-foreign", "active"),
        },
    )


def _journal(
    scratch: Any, *, operation: str = "op-1", target: str = "generation-1"
) -> dict[str, Any]:
    return {
        "deployment_id": scratch.deployment_id,
        "operation_id": operation,
        "target_generation_id": target,
        "source": {
            "deployment_id": scratch.deployment_id,
            "generation_id": "active",
            "proof_kind": "initial",
            "proof_id": "initial",
        },
    }


def test_independent_route_vectors_and_manual_controls(fixture_scope: Any) -> None:
    active = fixture_scope.route_scope("rm165-scale-64032da77464", "active")
    target = fixture_scope.route_scope(
        "rm165-scale-64032da77464",
        "rm165-54e3f81f66fc44a0959ffd49559ea49f",
        operation_id="ff0e057891134baeb4046d884550ef67",
    )
    assert active.physical_generation == "active"
    assert active.node_label == "MemNode_ce4f08e0ea18ae059d818bd5"
    assert target.physical_generation == "graph.primary:rm165-54e3f81f66fc44a0959ffd49559ea49f"
    assert target.node_label == "MemNode_e42541acc88ffb01af3a91ed"
    assert target.relationship_type == "MemRel_e42541acc88ffb01af3a91ed"
    source_after_rebuild = fixture_scope.route_scope(
        "fixture-deployment", "generation-1", operation_id="op-1"
    )
    assert source_after_rebuild.physical_generation == "graph.primary:generation-1"
    for manual in ("control", "control_seed"):
        scope = fixture_scope.manual_scope("fixture-deployment", manual)
        assert scope.physical_generation == manual
        assert (
            scope.node_label
            != fixture_scope.route_scope(
                "fixture-deployment", manual, operation_id="op-manual"
            ).node_label
        )
    assert (
        fixture_scope.manual_scope("fixture-deployment-foreign", "active").physical_generation
        == "active"
    )


def test_bound_scope_refuses_production_mapping_drift(
    fixture_scope: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memspine.providers import placement

    expected = fixture_scope.route_scope("fixture-deployment", "generation-1", operation_id="op-1")
    assert (
        fixture_scope.assert_bound_scope(_graph(expected), expected)["node_label"]
        == expected.node_label
    )
    monkeypatch.setattr(placement, "physical_generation_id", lambda service, logical: logical)
    with pytest.raises(AssertionError, match="physical mapping"):
        fixture_scope.assert_bound_scope(_graph(expected), expected)


def test_digest_observer_exact_roles_and_old_wrong_label(fixture_scope: Any) -> None:
    source = fixture_scope.route_scope("fixture-deployment", "active")
    target = fixture_scope.route_scope("fixture-deployment", "generation-1", operation_id="op-1")
    observer = fixture_scope.DigestObserver(source)
    observer.set_target(target)
    assert (
        observer.record(_graph(fixture_scope.manual_scope("fixture-deployment", "control")), {})
        is None
    )
    assert (
        observer.record(
            _graph(fixture_scope.manual_scope("fixture-deployment-foreign", "active")), {}
        )
        is None
    )
    assert observer.record(_graph(source), {"nodes_count": 1})[0] == "source"
    wrong = fixture_scope._scope(
        "fixture-deployment",
        "generation-1",
        operation_id="op-1",
        logical_generation=None,
        provenance="old_wrong_fixture",
    )
    assert observer.record(_graph(wrong), {}) is None
    with pytest.raises(AssertionError, match="missing"):
        observer.require_complete()
    assert observer.record(_graph(target), {"nodes_count": 1})[0] == "target"
    assert set(observer.require_complete()) == {"source", "target"}
    with pytest.raises(AssertionError, match="duplicate"):
        observer.record(_graph(target), {})


def test_registration_journal_recovery_and_conflicts(fixture_scope: Any) -> None:
    scratch = _scratch()
    fixture_scope.register_generation(scratch, "generation-1", "op-1")  # before target open
    fixture_scope.register_generation(scratch, "generation-1", "op-1")  # exact duplicate
    fixture_scope.register_journal_payload(scratch, _journal(scratch))
    scopes = fixture_scope.cleanup_allowlist(scratch)
    target = fixture_scope.route_scope(scratch.deployment_id, "generation-1", operation_id="op-1")
    assert target.node_label in {scope.node_label for scope in scopes}
    assert len(scopes) == 5  # active, target, two controls, foreign sentinel
    with pytest.raises(ValueError, match="conflicting"):
        fixture_scope.register_generation(scratch, "generation-1", "other-op")
    foreign = _journal(scratch)
    foreign["deployment_id"] = "other-deployment"
    with pytest.raises(ValueError, match="foreign"):
        fixture_scope.register_journal_payload(scratch, foreign)
    assert fixture_scope.cleanup_allowlist(scratch) == scopes
    journal_only = _scratch()
    fixture_scope.register_journal_payload(journal_only, _journal(journal_only))
    assert target.node_label in {
        scope.node_label for scope in fixture_scope.cleanup_allowlist(journal_only)
    }


@pytest.mark.asyncio
async def test_partial_open_and_verified_observer_failure_keep_target_allowlisted(
    fixture_scope: Any,
) -> None:
    scratch = _scratch()
    operation = SimpleNamespace(target_generation_id="generation-1", operation_id="op-1")
    expected = fixture_scope.route_scope(scratch.deployment_id, "generation-1", operation_id="op-1")

    async def partial_open(_engine: Any, _operation: Any) -> Any:
        assert expected.node_label in {
            scope.node_label for scope in fixture_scope.cleanup_allowlist(scratch)
        }
        raise RuntimeError("partial open")

    with pytest.raises(RuntimeError, match="partial open"):
        await fixture_scope.open_registered_target(scratch, None, operation, partial_open)
    observer = fixture_scope.DigestObserver(
        fixture_scope.route_scope(scratch.deployment_id, "active")
    )
    observer.set_target(expected)
    observer.record(_graph(observer.source), {})
    with pytest.raises(AssertionError, match="missing"):
        observer.require_complete()
    assert expected.node_label in {
        scope.node_label for scope in fixture_scope.cleanup_allowlist(scratch)
    }


@pytest.mark.asyncio
async def test_bound_open_mismatch_closes_returned_resources(fixture_scope: Any) -> None:
    scratch = _scratch()
    operation = SimpleNamespace(target_generation_id="generation-1", operation_id="op-1")
    expected = fixture_scope.route_scope(scratch.deployment_id, "generation-1", operation_id="op-1")
    closed: list[bool] = []

    async def close_all() -> Any:
        closed.append(True)
        return SimpleNamespace(failures=[])

    async def mismatched_open(_engine: Any, _operation: Any) -> Any:
        wrong_graph = _graph(replace(expected, node_label="MemNode_" + "0" * 24))
        return wrong_graph, object(), SimpleNamespace(close_all=close_all)

    with pytest.raises(AssertionError, match="differs"):
        await fixture_scope.open_registered_target(scratch, None, operation, mismatched_open)
    assert closed == [True]
    assert expected.node_label in {
        scope.node_label for scope in fixture_scope.cleanup_allowlist(scratch)
    }


def test_nonactive_journal_source_and_foreign_manual_refusal(fixture_scope: Any) -> None:
    scratch = _scratch()
    previous = _journal(scratch)
    fixture_scope.register_journal_payload(scratch, previous)
    successor = _journal(scratch, operation="op-2", target="generation-2")
    successor["source"] = {
        "deployment_id": scratch.deployment_id,
        "generation_id": "generation-1",
        "proof_kind": "rebuild",
        "proof_id": "op-1",
    }
    fixture_scope.register_journal_payload(scratch, successor)
    scopes = fixture_scope.cleanup_allowlist(scratch)
    assert fixture_scope.route_scope(
        scratch.deployment_id, "generation-1", operation_id="op-1"
    ).node_label in {scope.node_label for scope in scopes}
    assert fixture_scope.route_scope(
        scratch.deployment_id, "generation-2", operation_id="op-2"
    ).node_label in {scope.node_label for scope in scopes}
    scratch.manual_scopes.add(("foreign-deployment", "control"))
    with pytest.raises(ValueError, match="foreign manual"):
        fixture_scope.cleanup_allowlist(scratch)


class _Result:
    def __init__(self, count: int = 0) -> None:
        self.count = count

    def single(self) -> dict[str, int]:
        return {"c": self.count}

    def consume(self) -> None:
        pass


class _Session:
    def __init__(
        self,
        label: str,
        *,
        nodes: int = 0,
        relationships: int = 0,
        cross: int = 0,
        wrong_type: int = 0,
    ) -> None:
        self.label = label
        self.nodes = nodes
        self.relationships = relationships
        self.cross = cross
        self.wrong_type = wrong_type
        self.commands: list[str] = []
        self.indexes = 1
        self.constraints = 1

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
        if "count(n)" in query:
            return _Result(self.nodes)
        raise AssertionError("unexpected query")


def test_bounded_cleanup_exact_physical_scope(fixture_scope: Any) -> None:
    target = fixture_scope.route_scope("fixture-deployment", "generation-1", operation_id="op-1")
    session = _Session(target.node_label, nodes=3, relationships=2)
    result = fixture_scope.cleanup_scope(session, target, [target])
    assert result["node_label"] == target.node_label
    assert (
        result["nodes"]
        == result["relationships"]
        == result["owned_indexes"]
        == result["owned_constraints"]
        == 0
    )
    assert all("DETACH DELETE" not in command for command in session.commands)
    assert all(
        "MemNode_" not in command or target.node_label in command for command in session.commands
    )
    assert any("LIMIT 500 DELETE r" in command for command in session.commands)
    assert any("LIMIT 500 DELETE n" in command for command in session.commands)


def test_wrong_label_and_ownership_refuse_before_delete(fixture_scope: Any) -> None:
    target = fixture_scope.route_scope("fixture-deployment", "generation-1", operation_id="op-1")
    wrong = fixture_scope._scope(
        "fixture-deployment",
        "generation-1",
        operation_id="op-1",
        logical_generation="generation-1",
        provenance=target.provenance,
    )
    session = _Session(target.node_label, nodes=3)
    with pytest.raises(ValueError, match="ownership differs"):
        fixture_scope.cleanup_scope(session, wrong, [wrong])
    assert session.commands == []
    for tampered in (
        replace(target, deployment_id="other"),
        replace(target, database="other"),
        replace(target, relationship_type="MemRel_" + "0" * 24),
    ):
        session = _Session(target.node_label, nodes=3)
        with pytest.raises(ValueError):
            fixture_scope.cleanup_scope(session, tampered, [tampered])
        assert session.commands == []
    for kwargs in ({"cross": 1}, {"wrong_type": 1}):
        session = _Session(target.node_label, nodes=3, **kwargs)
        with pytest.raises(ValueError):
            fixture_scope.cleanup_scope(session, target, [target])
        assert not any("DELETE" in command or "DROP" in command for command in session.commands)
    session = _Session(target.node_label, nodes=3)
    with pytest.raises(ValueError, match="allowlisted"):
        fixture_scope.cleanup_scope(session, target, [])
    assert session.commands == []


def test_forged_provenance_refused_before_first_query(fixture_scope: Any) -> None:
    route = fixture_scope.route_scope("fixture-deployment", "generation-1", operation_id="op-1")
    manual = fixture_scope.manual_scope("fixture-deployment", "control")
    for forged in (
        replace(route, provenance="manual"),
        replace(manual, provenance="route_or_journal"),
    ):
        session = _Session(forged.node_label, nodes=3)
        with pytest.raises(ValueError, match="ownership differs"):
            fixture_scope.cleanup_scope(session, forged, [forged])
        assert session.commands == []
