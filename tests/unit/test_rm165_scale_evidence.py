"""Offline durability and proof checks for the selected RM-165 scale test."""

from __future__ import annotations

import importlib.util
import json
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from memspine.services.storage.graph_rebuild_port import (
    GraphRebuildOperation,
    GraphRouteCertificate,
)
from memspine.store.events import EventKind


def _module() -> Any:
    path = Path(__file__).resolve().parents[1] / "integration" / "rm165_scale_evidence.py"
    spec = importlib.util.spec_from_file_location("rm165_scale_evidence", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_writer_manifest_and_missing_artifact_rejection(tmp_path: Path) -> None:
    module = _module()
    writer = module.Evidence(tmp_path)
    writer.add("checkpoint", cursor=160_005)
    writer.artifact("sample.json", {"actual": "abc"})
    writer.finish()
    rows = module.parse(writer.run, required_kinds={"run_opened", "checkpoint"})
    assert rows[-1]["cursor"] == 160_005
    manifest = json.loads((writer.run / "manifest.json").read_text())
    assert manifest["pytest_process_passed"] is None
    assert set(manifest["artifact_hashes"]) == {"events.jsonl", "sample.json"}
    (writer.run / "sample.json").unlink()
    with pytest.raises(ValueError, match="missing RM-165 artifact"):
        module.parse(writer.run)


def test_destination_required_and_unwritable_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _module()
    monkeypatch.delenv(module.ENV, raising=False)
    with pytest.raises(RuntimeError, match="requires"):
        module.Evidence.required_from_env()
    monkeypatch.setenv(module.ENV, str(tmp_path / "absent"))
    with pytest.raises(RuntimeError, match="missing"):
        module.Evidence.required_from_env()
    monkeypatch.setenv(module.ENV, str(tmp_path))
    with monkeypatch.context() as patch:

        def denied(*_args: object, **_kwargs: object) -> None:
            raise PermissionError("evidence destination denied")

        patch.setattr(module.Path, "mkdir", denied)
        with pytest.raises(PermissionError, match="denied"):
            module.Evidence.required_from_env()


def test_historical_provenance_is_configured_and_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _module()
    monkeypatch.delenv(module.PRIOR_ENV, raising=False)
    monkeypatch.delenv(module.ACCEPTANCE_ENV, raising=False)
    assert module.prior_provenance() == {}
    monkeypatch.setenv(module.ACCEPTANCE_ENV, "1")
    with pytest.raises(RuntimeError, match=module.PRIOR_ENV):
        module.prior_provenance()
    archive = tmp_path / "archive"
    historical = archive / "historical_evidence"
    historical.mkdir(parents=True)
    receipt = historical / "review.json"
    receipt.write_bytes(b"review evidence\n")
    source = archive / "source/tests/integration/test_rm165_graph_rebuild_scale.py"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"frozen source\n")
    manifest = archive / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "kind": "historical_source_and_evidence_preservation_not_acceptance",
                "artifacts": [
                    {"copy": "historical_evidence/review.json", "sha256": module.sha256(receipt)}
                ],
                "frozen_source": {
                    "tests/integration/test_rm165_graph_rebuild_scale.py": module.sha256(source)
                },
            }
        )
    )
    monkeypatch.setenv(module.PRIOR_ENV, str(manifest))
    assert module.prior_provenance()["historical_scale_source"]["sha256"] == module.sha256(source)
    receipt.write_bytes(b"changed\n")
    with pytest.raises(ValueError, match="artifact mismatch"):
        module.prior_provenance()


def test_proof_preimage_matches_production_formula() -> None:
    module = _module()
    operation = SimpleNamespace(
        operation_id="op",
        source=SimpleNamespace(generation_id="active"),
        target_generation_id="target",
        target_cursor_seq=160_005,
    )
    actual = {
        "nodes_count": 39_999,
        "nodes_sha256": "a" * 64,
        "edges_count": 120_000,
        "edges_sha256": "b" * 64,
    }
    preimage = module.proof_preimage(operation, actual, 1)
    assert preimage["head_seq"] == 160_005 and preimage["lost_count"] == 1
    assert (
        module.proof_sha256(preimage)
        == module.hashlib.sha256(json.dumps(preimage, sort_keys=True).encode()).hexdigest()
    )
    assert module.proof_sha256({**preimage, "lost_count": 0}) != module.proof_sha256(preimage)


def _complete_trace(module: Any, profile: str = "full") -> list[dict[str, object]]:
    full = profile == "full"
    nodes, edges = (39_999, 120_000) if full else (249, 751)
    appended, head = (160_001, 160_005) if full else (1000, 1000)
    pre_phase = "pre_rebuild_after_erasure" if full else "pre_rebuild"
    deployment = "owned-scale"
    source_label = module._route_label(deployment, "active")
    target_label = module._route_label(deployment, "target")
    foreign_label = module._owned_label(deployment + "-foreign", "active")
    control_label = module._owned_label(deployment, "control")
    control_seed_label = module._owned_label(deployment, "control_seed")
    normalized = {
        "nodes_count": nodes,
        "nodes_sha256": "a" * 64,
        "edges_count": edges,
        "edges_sha256": "b" * 64,
    }
    production = {
        "nodes_count": nodes,
        "nodes_sha256": "c" * 64,
        "edges_count": edges,
        "edges_sha256": "d" * 64,
    }
    source_route = GraphRouteCertificate(
        deployment, "neo4j", "fingerprint", "active", 0, 0, "initial", "initial", "0" * 64
    )
    preimage = module.proof_preimage(
        SimpleNamespace(
            operation_id="op",
            source=source_route,
            target_generation_id="target",
            target_cursor_seq=head,
        ),
        production,
        1 if full else 0,
    )
    proof = module.proof_sha256(preimage)
    target_route = GraphRouteCertificate(
        deployment, "neo4j", "fingerprint", "target", head, 1, "rebuild", "op", proof
    )
    preparing = GraphRebuildOperation("op", deployment, source_route, "target", "preparing", 1)
    replaying = replace(preparing, state="replaying", revision=2)
    draining = replace(replaying, state="draining", revision=3)
    checkpoint = replace(draining, revision=4, target_cursor_seq=head)
    verified = GraphRebuildOperation(
        "op",
        deployment,
        source_route,
        "target",
        "verified",
        5,
        target_cursor_seq=head,
        captured_head_seq=head,
        source_head_seq=head,
        erase_checkpoint_seq=head,
        target=target_route,
        verification_report_id="report",
        verification_sha256=proof,
    )
    active = replace(verified, state="active", revision=6)
    terminal = replace(active, state="cleaned", revision=7)
    source, target = asdict(source_route), asdict(target_route)
    rows: list[dict[str, object]] = [
        {"kind": "run_opened", "profile": profile},
        {
            "kind": "owned_launcher",
            "launcher_path": str(Path.cwd() / "scripts/local_services.py"),
            "launcher_sha256": "0" * 64,
            "launcher_root": str(Path.cwd()),
            "launcher_state_path": str(Path.cwd() / "state.json"),
            "explicit_selection": True,
        },
        {"kind": "expected_oracle", "digest": normalized},
        {"kind": "source_route", "route": source},
        {
            "kind": "foreign_oracle",
            "phase": "before_rebuild",
            "actual": {"nodes_count": 2, "edges_count": 1},
            "label": foreign_label,
            "database": "neo4j",
        },
        {
            "kind": "canonical_source",
            "appended": appended,
            "source_head": appended,
            "first_kind": EventKind.WRITE.value,
            "last_kind": EventKind.LINK.value,
            **({"sacrificial_record_id": "sacrifice"} if full else {}),
        },
        {
            "kind": "graph_oracle",
            "phase": pre_phase,
            "expected": normalized,
            "actual": normalized,
            "equal": True,
            "label": source_label,
            "database": "neo4j",
        },
    ]
    if full:
        rows.append(
            {
                "kind": "sacrificial_erasure",
                "record_absent": True,
                "graph_offset": head,
                "records_offset": head,
            }
        )
    rows.append(
        {
            "kind": "projector_offsets",
            "phase": "before_rebuild",
            "enabled": ["graph", "records"],
            "offsets": {"graph": head, "records": head},
            "canonical_head": head,
        }
    )
    for operation, previous in ((preparing, None), (replaying, 1), (draining, 2), (checkpoint, 3)):
        rows.append(
            {"kind": "journal_state", "operation": asdict(operation), "expected_revision": previous}
        )
    for role, label in (("source", source_label), ("target", target_label)):
        physical = "active" if role == "source" else "graph.primary:target"
        rows.append(
            {
                "kind": "production_verification_digest",
                "role": role,
                "actual": production,
                "label": label,
                "database": "neo4j",
                "physical_scope": {
                    "deployment_id": deployment,
                    "operation_id": None if role == "source" else "op",
                    "logical_generation": "active" if role == "source" else "target",
                    "physical_generation": physical,
                    "node_label": label,
                    "relationship_type": label.replace("MemNode_", "MemRel_", 1),
                    "database": "neo4j",
                },
                "bound_scope": {
                    "deployment_id": deployment,
                    "physical_generation": physical,
                    "node_label": label,
                    "relationship_type": label.replace("MemNode_", "MemRel_", 1),
                    "database": "neo4j",
                },
            }
        )
    rows += [
        {"kind": "journal_state", "operation": asdict(verified), "expected_revision": 4},
        {"kind": "loss_observation", "operation_id": "op", "lost_count": 1 if full else 0},
        {
            "kind": "verified_proof",
            "preimage": preimage,
            "computed_sha256": proof,
            "persisted_sha256": proof,
            "source_digest": production,
            "target_digest": production,
            "report_id": "report",
        },
        {"kind": "journal_state", "operation": asdict(active), "expected_revision": 5},
    ]
    rel_batches = (edges + 99) // 100
    node_batches = (nodes + 99) // 100
    for index in range(rel_batches):
        rows.append(
            {
                "kind": "retired_batch",
                "op": "retired_rel_batch",
                "label": source_label,
                "database": "neo4j",
                "requested_limit": 100,
                "returned_removed": min(100, edges - index * 100),
            }
        )
    for index in range(node_batches):
        rows.append(
            {
                "kind": "retired_batch",
                "op": "retired_node_batch",
                "label": source_label,
                "database": "neo4j",
                "requested_limit": 100,
                "returned_removed": min(100, nodes - index * 100),
            }
        )
    rows += [
        {"kind": "journal_state", "operation": asdict(terminal), "expected_revision": 6},
        {"kind": "public_rebuild_return", "counts": {"graph": head, "records": head}},
        {
            "kind": "retirement_assertions",
            "relationship_batches": rel_batches,
            "node_batches": node_batches,
            "relationships_removed": edges,
            "nodes_removed": nodes,
            "edge_first": True,
            "bound": 100,
        },
        {"kind": "retired_old_zero", "nodes": 0, "label": source_label, "database": "neo4j"},
        {"kind": "active_route", "route": target},
    ]
    for phase in ("post_rebuild", "after_reopen"):
        rows.append(
            {
                "kind": "graph_oracle",
                "phase": phase,
                "expected": normalized,
                "actual": normalized,
                "equal": True,
                "label": target_label,
                "database": "neo4j",
            }
        )
        rows.append(
            {
                "kind": "projector_offsets",
                "phase": "after_rebuild" if phase == "post_rebuild" else "after_reopen",
                "enabled": ["graph", "records"],
                "offsets": {"graph": head, "records": head},
                "canonical_head": head,
            }
        )
        if full and phase == "post_rebuild":
            rows.append({"kind": "sacrificial_after_rebuild", "record_absent": True})
        if phase == "after_reopen":
            rows.append({"kind": "reopened_route", "route": target})
        rows.append(
            {
                "kind": "foreign_oracle",
                "phase": "after_rebuild" if phase == "post_rebuild" else "after_reopen",
                "actual": {"nodes_count": 2, "edges_count": 1},
                "label": foreign_label,
                "database": "neo4j",
            }
        )
    rows += [
        {
            "kind": "tail_present",
            "record_id": "tail",
            "record_present": True,
            "nodes": nodes + 1,
            "edges": edges + 1,
            "graph_offset": head + 2,
        },
        {
            "kind": "graph_oracle",
            "phase": "after_tail_erasure",
            "expected": normalized,
            "actual": normalized,
            "equal": True,
            "label": target_label,
            "database": "neo4j",
        },
        {
            "kind": "tail_erased",
            "record_id": "tail",
            "record_absent": True,
            "forget_present": True,
            "payload_redacted": True,
            "event_kinds": [EventKind.WRITE.value, EventKind.LINK.value, EventKind.FORGET.value],
            "before_tail_seq": head,
            "graph_offset": head + 4,
        },
        {
            "kind": "projector_offsets",
            "phase": "after_tail_erasure",
            "enabled": ["graph", "records"],
            "offsets": {"graph": head + 4, "records": head + 4},
            "canonical_head": head + 4,
        },
        {
            "kind": "foreign_oracle",
            "phase": "after_tail_erasure",
            "actual": {"nodes_count": 2, "edges_count": 1},
            "label": foreign_label,
            "database": "neo4j",
        },
        {"kind": "terminal_journal", "operation": asdict(terminal)},
        {"kind": "test_body_checks_complete", "cleanup_pending": True},
        {
            "kind": "cleanup_complete",
            "owned_labels": [
                source_label,
                target_label,
                foreign_label,
                control_label,
                control_seed_label,
            ],
            "physical_scopes": [
                {
                    "node_label": label,
                    "relationship_type": label.replace("MemNode_", "MemRel_", 1),
                    "deployment_id": deployment + "-foreign"
                    if label == foreign_label
                    else deployment,
                    "logical_generation": ("active" if label == source_label else "target")
                    if label in (source_label, target_label)
                    else None,
                    "physical_generation": (
                        "active"
                        if label in (source_label, foreign_label)
                        else "graph.primary:target"
                        if label == target_label
                        else "control"
                        if label == control_label
                        else "control_seed"
                    ),
                    "operation_id": "op" if label == target_label else None,
                    "provenance": "route_or_journal"
                    if label in (source_label, target_label)
                    else "manual",
                    "database": "neo4j",
                    "nodes": 0,
                    "relationships": 0,
                    "owned_indexes": 0,
                    "owned_constraints": 0,
                }
                for label in (
                    source_label,
                    target_label,
                    foreign_label,
                    control_label,
                    control_seed_label,
                )
            ],
            "owned_labels_zero": True,
            "mongo_database_absent": True,
        },
    ]
    return rows


def _write_trace(
    module: Any, parent: Path, rows: list[dict[str, object]], profile: str = "full"
) -> Path:
    writer = module.Evidence(parent, profile=profile)
    writer._events.write_bytes(
        b"".join(
            (json.dumps({"schema_version": 1, "sequence": i, **row}) + "\n").encode()
            for i, row in enumerate(rows, 1)
        )
    )
    writer.finish()
    return cast(Path, writer.run)


@pytest.mark.parametrize(
    "mutation, message",
    [
        ("missing_provenance", "provenance"),
        ("wrong_provenance", "provenance"),
        ("extra_reported_label", "cleanup"),
        ("duplicate_reported_label", "cleanup"),
        ("missing_checked_scope", "cleanup"),
    ],
)
def test_cleanup_physical_ownership_evidence_is_exact(
    tmp_path: Path,
    mutation: str,
    message: str,
) -> None:
    module = _module()
    rows = _complete_trace(module, "calibration")
    cleanup = cast(dict[str, Any], next(row for row in rows if row["kind"] == "cleanup_complete"))
    scopes = cleanup["physical_scopes"]
    labels = cleanup["owned_labels"]
    if mutation == "missing_provenance":
        for scope in scopes:
            scope.pop("provenance")
    elif mutation == "wrong_provenance":
        scopes[0]["provenance"] = "manual"
    elif mutation == "extra_reported_label":
        labels.append("MemNode_" + "f" * 24)
    elif mutation == "duplicate_reported_label":
        labels.append(labels[0])
    else:
        scopes.pop()
    with pytest.raises(ValueError, match=message):
        module.validate_calibration(_write_trace(module, tmp_path, rows, "calibration"))


def test_offline_scale_arithmetic_accepts_complete_trace(tmp_path: Path) -> None:
    module = _module()
    assert module.validate_scale(_write_trace(module, tmp_path, _complete_trace(module)))[
        "cleanup_complete"
    ]


def test_native_shaped_calibration_profile_and_full_cross_rejection(tmp_path: Path) -> None:
    module = _module()
    assert EventKind.FORGET.value == "memory.forget"
    calibration = _write_trace(
        module, tmp_path, _complete_trace(module, "calibration"), "calibration"
    )
    assert module.validate_calibration(calibration)["source_events"] == 1000
    with pytest.raises(ValueError, match="refuses"):
        module.validate_scale(calibration)
    full = _write_trace(module, tmp_path, _complete_trace(module))
    with pytest.raises(ValueError, match="refuses"):
        module.validate_calibration(full)


@pytest.mark.parametrize(
    "mutation, message",
    [
        ("short_event_kind", "tail"),
        ("junk_suffix_kind", "tail"),
        ("missing_production", "digest"),
        ("wrong_calibration_count", "oracle"),
        ("fabricated_erasure", "fabricated"),
        ("reopened_zero", "offset"),
        ("missing_cleanup", "missing"),
    ],
)
def test_calibration_profile_rejects_rehashed_corruption(
    tmp_path: Path, mutation: str, message: str
) -> None:
    module = _module()
    rows = _complete_trace(module, "calibration")

    def find(kind: str, **fields: object) -> dict[str, object]:
        return next(
            row
            for row in rows
            if row["kind"] == kind and all(row.get(k) == v for k, v in fields.items())
        )

    if mutation == "short_event_kind":
        find("tail_erased")["event_kinds"] = ["write", "link", "forget"]
    elif mutation == "junk_suffix_kind":
        find("tail_erased")["event_kinds"] = ["junk.forget"]
    elif mutation == "missing_production":
        rows.remove(find("production_verification_digest", role="target"))
    elif mutation == "wrong_calibration_count":
        find("expected_oracle")["digest"]["nodes_count"] = 250
    elif mutation == "fabricated_erasure":
        rows.append({"kind": "sacrificial_erasure", "record_absent": True})
    elif mutation == "reopened_zero":
        find("projector_offsets", phase="after_reopen")["offsets"]["graph"] = 0
    elif mutation == "missing_cleanup":
        rows.remove(find("cleanup_complete"))
    with pytest.raises(ValueError, match=message):
        module.validate_calibration(_write_trace(module, tmp_path, rows, "calibration"))


@pytest.mark.parametrize("profile", ["full", "calibration"])
@pytest.mark.parametrize(
    "mutation",
    [
        "precall_saves_before_offsets",
        "precall_offset_after_preparing",
        "verified_before_target_digest",
        "active_before_proof",
        "active_before_verified",
        "cleaned_before_first_batch",
        "cleaned_between_batch_kinds",
        "duplicate_verified",
        "duplicate_active",
        "duplicate_cleaned",
        "revision_gap",
        "revision_duplicate",
    ],
)
def test_journal_production_retirement_order_rejects_rehashed_trace(
    tmp_path: Path, profile: str, mutation: str
) -> None:
    module = _module()
    rows = _complete_trace(module, profile)

    def journal(state: str) -> dict[str, object]:
        return next(
            row
            for row in rows
            if row["kind"] == "journal_state" and row["operation"]["state"] == state
        )

    def event(kind: str, **fields: object) -> dict[str, object]:
        return next(
            row
            for row in rows
            if row["kind"] == kind and all(row.get(key) == value for key, value in fields.items())
        )

    def move_before(moving: dict[str, object], anchor: dict[str, object]) -> None:
        rows.remove(moving)
        rows.insert(rows.index(anchor), moving)

    if mutation == "precall_saves_before_offsets":
        precall = [
            row
            for row in rows
            if row["kind"] == "journal_state"
            and row["operation"]["state"] in {"preparing", "replaying", "draining"}
        ]
        for row in precall:
            rows.remove(row)
        index = rows.index(event("projector_offsets", phase="before_rebuild"))
        rows[index:index] = precall
    elif mutation == "precall_offset_after_preparing":
        offset = event("projector_offsets", phase="before_rebuild")
        rows.remove(offset)
        rows.insert(rows.index(journal("replaying")), offset)
    elif mutation == "verified_before_target_digest":
        move_before(journal("verified"), event("production_verification_digest", role="target"))
    elif mutation == "active_before_proof":
        move_before(journal("active"), event("verified_proof"))
    elif mutation == "active_before_verified":
        move_before(journal("active"), journal("verified"))
    elif mutation == "cleaned_before_first_batch":
        move_before(journal("cleaned"), event("retired_batch", op="retired_rel_batch"))
    elif mutation == "cleaned_between_batch_kinds":
        move_before(journal("cleaned"), event("retired_batch", op="retired_node_batch"))
    elif mutation in {"duplicate_verified", "duplicate_active", "duplicate_cleaned"}:
        original = journal(mutation.removeprefix("duplicate_"))
        rows.insert(rows.index(original) + 1, json.loads(json.dumps(original)))
    elif mutation == "revision_gap":
        journal("active")["operation"]["revision"] += 2
    elif mutation == "revision_duplicate":
        journal("active")["operation"]["revision"] = journal("verified")["operation"]["revision"]
    validate = module.validate_scale if profile == "full" else module.validate_calibration
    with pytest.raises(ValueError):
        validate(_write_trace(module, tmp_path, rows, profile))


@pytest.mark.parametrize("profile", ["full", "calibration"])
def test_additional_real_shaped_draining_checkpoint_is_valid(tmp_path: Path, profile: str) -> None:
    module = _module()
    rows = _complete_trace(module, profile)
    checkpoint = [
        row
        for row in rows
        if row["kind"] == "journal_state" and row["operation"]["state"] == "draining"
    ][-1]
    position = rows.index(checkpoint) + 1
    extra = json.loads(json.dumps(checkpoint))
    extra["operation"]["revision"] += 1
    extra["expected_revision"] += 1
    for row in rows[position:]:
        if row["kind"] == "journal_state":
            row["operation"]["revision"] += 1
            row["expected_revision"] += 1
        elif row["kind"] == "terminal_journal":
            row["operation"]["revision"] += 1
    rows.insert(position, extra)
    validate = module.validate_scale if profile == "full" else module.validate_calibration
    assert validate(_write_trace(module, tmp_path, rows, profile))["cleanup_complete"]


@pytest.mark.parametrize(
    "mutation, message",
    [
        ("duplicate_post", "phase"),
        ("reopen_zero", "offset"),
        ("short_batch", "batch totals"),
        ("wrong_batch_label", "scope"),
        ("wrong_production_label", "physical scope"),
        ("wrong_foreign_count", "foreign sibling"),
        ("wrong_loss", "proof"),
        ("missing_cleanup", "missing"),
        ("wrong_verified_head", "cursor"),
        ("reordered_graph", "phase"),
        ("duplicate_offset", "phase"),
        ("wrong_preimage_source", "proof"),
        ("wrong_route_proof", "mismatch"),
        ("early_cleanup", "order"),
        ("wrong_tail_head", "offset"),
        ("unsanitized_launcher", "unsanitized"),
    ],
)
def test_offline_scale_rejects_rehashed_contradictions(
    tmp_path: Path, mutation: str, message: str
) -> None:
    module = _module()
    rows = _complete_trace(module)

    def find(kind: str, **fields: object) -> dict[str, object]:
        return next(
            row
            for row in rows
            if row["kind"] == kind and all(row.get(k) == v for k, v in fields.items())
        )

    if mutation == "duplicate_post":
        row = find("graph_oracle", phase="post_rebuild")
        rows.insert(rows.index(row) + 1, {**row, "equal": False})
    elif mutation == "reopen_zero":
        find("projector_offsets", phase="after_reopen")["offsets"]["graph"] = 0
    elif mutation == "short_batch":
        find("retired_batch", op="retired_rel_batch")["returned_removed"] = 99
    elif mutation == "wrong_batch_label":
        find("retired_batch", op="retired_rel_batch")["label"] = "MemNode_foreign"
    elif mutation == "wrong_production_label":
        find("production_verification_digest", role="source")["label"] = "MemNode_foreign"
    elif mutation == "wrong_foreign_count":
        find("foreign_oracle", phase="after_reopen")["actual"]["nodes_count"] = 3
    elif mutation == "wrong_loss":
        find("loss_observation")["lost_count"] = 2
    elif mutation == "missing_cleanup":
        rows.remove(find("cleanup_complete"))
    elif mutation == "wrong_verified_head":
        next(
            row
            for row in rows
            if row["kind"] == "journal_state" and row["operation"]["state"] == "verified"
        )["operation"]["target_cursor_seq"] = 160_004
    elif mutation == "reordered_graph":
        left = find("graph_oracle", phase="post_rebuild")
        right = find("graph_oracle", phase="after_reopen")
        left_index, right_index = rows.index(left), rows.index(right)
        rows[left_index], rows[right_index] = right, left
    elif mutation == "duplicate_offset":
        row = find("projector_offsets", phase="after_reopen")
        rows.insert(rows.index(row) + 1, {**row, "canonical_head": 0})
    elif mutation == "wrong_preimage_source":
        find("verified_proof")["preimage"]["source_generation"] = "foreign"
    elif mutation == "wrong_route_proof":
        find("active_route")["route"]["proof_sha256"] = "0" * 64
    elif mutation == "early_cleanup":
        cleanup = find("cleanup_complete")
        rows.remove(cleanup)
        rows.insert(2, cleanup)
    elif mutation == "wrong_tail_head":
        find("projector_offsets", phase="after_tail_erasure")["canonical_head"] = 160_005
    elif mutation == "unsanitized_launcher":
        find("owned_launcher")["password"] = "must-not-be-emitted"
    with pytest.raises(ValueError, match=message):
        module.validate_scale(_write_trace(module, tmp_path, rows))
