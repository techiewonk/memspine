"""Durable, independently checkable evidence for the opt-in RM-165 scale test.

This module is test instrumentation. It never derives an expected graph digest
from the graph under test and never changes the rebuild implementation.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from memspine.store.events import EventKind

ENV = "MEMSPINE_TEST_RM165_EVIDENCE_DIR"
PRIOR_ENV = "MEMSPINE_TEST_RM165_PRIOR_MANIFEST"
ACCEPTANCE_ENV = "MEMSPINE_TEST_RM165_ACCEPTANCE"
SCHEMA = 1


def prior_provenance() -> dict[str, dict[str, object]]:
    """Bind a caller supplied historical archive, if this is an acceptance run."""
    raw = os.environ.get(PRIOR_ENV)
    if not raw:
        if os.environ.get(ACCEPTANCE_ENV) == "1":
            raise RuntimeError(f"RM-165 acceptance requires {PRIOR_ENV}")
        return {}
    manifest_path = Path(raw)
    if not manifest_path.is_file():
        raise RuntimeError(f"missing prior RM-165 provenance manifest: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("kind") != "historical_source_and_evidence_preservation_not_acceptance":
        raise ValueError("wrong historical RM-165 provenance manifest kind")
    root = manifest_path.parent.resolve()
    result = {
        "historical_manifest": {
            "path": str(manifest_path),
            "bytes": manifest_path.stat().st_size,
            "sha256": sha256(manifest_path),
        }
    }
    for item in manifest.get("artifacts", []):
        relative = Path(item["copy"])
        path = (root / relative).resolve()
        if not path.is_relative_to(root) or not path.is_file() or sha256(path) != item["sha256"]:
            raise ValueError(f"historical RM-165 artifact mismatch: {relative}")
        result[str(relative)] = {
            "path": str(path),
            "bytes": path.stat().st_size,
            "sha256": item["sha256"],
        }
    scale_source = root / "source/tests/integration/test_rm165_graph_rebuild_scale.py"
    frozen_hash = manifest.get("frozen_source", {}).get(
        "tests/integration/test_rm165_graph_rebuild_scale.py"
    )
    if not scale_source.is_file() or sha256(scale_source) != frozen_hash:
        raise ValueError("historical RM-165 scale source mismatch")
    result["historical_scale_source"] = {
        "path": str(scale_source),
        "bytes": scale_source.stat().st_size,
        "sha256": frozen_hash,
    }
    return result


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def proof_preimage(
    operation: Any, graph_digest: dict[str, object], lost_count: int
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "operation_id": operation.operation_id,
        "source_generation": operation.source.generation_id,
        "target_generation": operation.target_generation_id,
        "head_seq": operation.target_cursor_seq,
        "graph_digest": graph_digest,
        "lost_count": lost_count,
    }


def proof_sha256(preimage: dict[str, object]) -> str:
    return hashlib.sha256(json.dumps(preimage, sort_keys=True).encode()).hexdigest()


class Evidence:
    def __init__(
        self,
        parent: Path,
        *,
        profile: str = "full",
        provenance: dict[str, dict[str, object]] | None = None,
    ) -> None:
        if profile not in {"full", "calibration"}:
            raise ValueError("unknown RM-165 evidence profile")
        self.profile = profile
        if not parent.is_dir():
            raise RuntimeError(f"RM-165 evidence destination is missing: {parent}")
        self.run = parent / f"rm165-{profile}-v{SCHEMA}-{uuid.uuid4().hex}"
        self.run.mkdir(exist_ok=False)
        self._events = self.run / "events.jsonl"
        self._sequence = 0
        self.provenance = provenance or {}
        self.add("run_opened", profile=profile, created_utc=datetime.now(UTC).isoformat())

    @classmethod
    def required_from_env(
        cls, *, profile: str = "full", provenance: dict[str, dict[str, object]] | None = None
    ) -> Evidence:
        raw = os.environ.get(ENV)
        if not raw:
            raise RuntimeError(f"RM-165 acceptance requires {ENV}")
        return cls(Path(raw), profile=profile, provenance=provenance)

    def add(self, kind: str, **fields: object) -> None:
        self._sequence += 1
        row = {"schema_version": SCHEMA, "sequence": self._sequence, "kind": kind, **fields}
        data = (json.dumps(row, sort_keys=True, default=str, separators=(",", ":")) + "\n").encode()
        with self._events.open("ab") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())

    def artifact(self, name: str, value: object) -> None:
        if not name.endswith(".json") or Path(name).name != name or name == "manifest.json":
            raise ValueError("invalid evidence artifact name")
        data = (json.dumps(value, sort_keys=True, default=str, indent=2) + "\n").encode()
        with (self.run / name).open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())

    def finish(self) -> Path:
        artifacts = {
            path.name: {"bytes": path.stat().st_size, "sha256": sha256(path)}
            for path in sorted(self.run.iterdir())
            if path.is_file() and path.name != "manifest.json"
        }
        manifest = {
            "schema_version": SCHEMA,
            "profile": self.profile,
            "run": self.run.name,
            "artifact_hashes": artifacts,
            "prior_provenance": self.provenance,
            "pytest_process_passed": None,
            "status_note": "In-test evidence only; supervisor exit code and JUnit after fixture teardown are authoritative.",
        }
        data = (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode()
        with (self.run / "manifest.json").open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        return self.run / "manifest.json"


def parse(run: Path, *, required_kinds: set[str] | None = None) -> list[dict[str, Any]]:
    manifest_path = run / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema_version") != SCHEMA or manifest.get("run") != run.name:
        raise ValueError("invalid RM-165 evidence manifest")
    if manifest.get("profile") not in {"full", "calibration"}:
        raise ValueError("invalid RM-165 evidence profile")
    files = manifest.get("artifact_hashes")
    if not isinstance(files, dict) or "events.jsonl" not in files:
        raise ValueError("missing RM-165 event artifact")
    for name, record in files.items():
        path = run / name
        if Path(name).name != name or not path.is_file():
            raise ValueError(f"missing RM-165 artifact: {name}")
        if path.stat().st_size != record["bytes"] or sha256(path) != record["sha256"]:
            raise ValueError(f"altered RM-165 artifact: {name}")
    actual = {p.name for p in run.iterdir() if p.is_file() and p.name != "manifest.json"}
    if actual != set(files):
        raise ValueError("unmanifested RM-165 artifact")
    rows = [
        json.loads(line) for line in (run / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    if not rows or [row.get("sequence") for row in rows] != list(range(1, len(rows) + 1)):
        raise ValueError("incomplete RM-165 event sequence")
    if rows[0].get("kind") != "run_opened" or rows[0].get("profile") != manifest["profile"]:
        raise ValueError("RM-165 run profile contradicts manifest")
    kinds = {row.get("kind") for row in rows}
    if required_kinds and not required_kinds <= kinds:
        raise ValueError(f"missing RM-165 evidence kinds: {sorted(required_kinds - kinds)}")
    return rows


def _owned_label(deployment: str, generation: str) -> str:
    scope = hashlib.sha256(f"{deployment}:graph:{generation}".encode()).hexdigest()[:24]
    return f"MemNode_{scope}"


def _route_physical_generation(logical: str) -> str:
    return "active" if logical == "active" else f"graph.primary:{logical}"


def _route_label(deployment: str, logical: str) -> str:
    return _owned_label(deployment, _route_physical_generation(logical))


PROFILES = {
    "full": {
        "nodes": 39_999,
        "edges": 120_000,
        "appended": 160_001,
        "pre_phase": "pre_rebuild_after_erasure",
        "sacrificial": True,
    },
    "calibration": {
        "nodes": 249,
        "edges": 751,
        "appended": 1000,
        "pre_phase": "pre_rebuild",
        "sacrificial": False,
    },
}


def validate_scale(run: Path) -> dict[str, object]:
    """Full-scale evidence only; calibration cannot satisfy this acceptance gate."""
    return _validate_profile(run, "full")


def validate_calibration(run: Path) -> dict[str, object]:
    """The real 1000-event public calibration's separate evidence gate."""
    return _validate_profile(run, "calibration")


def _validate_profile(run: Path, profile: str) -> dict[str, object]:
    spec = PROFILES[profile]
    manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("profile") != profile:
        raise ValueError(f"RM-165 {profile} validator refuses {manifest.get('profile')} evidence")
    required = {
        "owned_launcher",
        "expected_oracle",
        "canonical_source",
        "graph_oracle",
        "production_verification_digest",
        "verified_proof",
        "loss_observation",
        "journal_state",
        "retired_batch",
        "retirement_assertions",
        "retired_old_zero",
        "projector_offsets",
        "public_rebuild_return",
        "source_route",
        "active_route",
        "reopened_route",
        "foreign_oracle",
        "tail_erased",
        "terminal_journal",
        "test_body_checks_complete",
        "cleanup_complete",
        "tail_present",
    }
    if spec["sacrificial"]:
        required |= {"sacrificial_erasure", "sacrificial_after_rebuild"}
    rows = parse(run, required_kinds=required)
    if not spec["sacrificial"] and any(row["kind"].startswith("sacrificial_") for row in rows):
        raise ValueError("calibration evidence fabricated sacrificial erasure")

    def selected(kind: str) -> list[dict[str, Any]]:
        return [row for row in rows if row["kind"] == kind]

    def one(kind: str) -> dict[str, Any]:
        matches = selected(kind)
        if len(matches) != 1:
            raise ValueError(f"expected exactly one {kind} record")
        return matches[0]

    def phases(kind: str, expected_phases: tuple[str, ...]) -> dict[str, dict[str, Any]]:
        matches = selected(kind)
        if [row.get("phase") for row in matches] != list(expected_phases):
            raise ValueError(f"missing, duplicate or unordered {kind} phase")
        return {row["phase"]: row for row in matches}

    pre_phase = str(spec["pre_phase"])
    graph = phases(
        "graph_oracle", (pre_phase, "post_rebuild", "after_reopen", "after_tail_erasure")
    )
    offsets = phases(
        "projector_offsets",
        ("before_rebuild", "after_rebuild", "after_reopen", "after_tail_erasure"),
    )
    foreign = phases(
        "foreign_oracle", ("before_rebuild", "after_rebuild", "after_reopen", "after_tail_erasure")
    )
    production_rows = selected("production_verification_digest")
    if [row.get("role") for row in production_rows] != ["source", "target"]:
        raise ValueError("production source/target digest cardinality or order differs")
    production = {row["role"]: row["actual"] for row in production_rows}

    def before(left: dict[str, Any], right: dict[str, Any]) -> None:
        if left["sequence"] >= right["sequence"]:
            raise ValueError(f"evidence event order changed: {left['kind']} -> {right['kind']}")

    ordered = [
        one("owned_launcher"),
        one("expected_oracle"),
        one("source_route"),
        foreign["before_rebuild"],
        one("canonical_source"),
        graph[pre_phase],
        offsets["before_rebuild"],
        production_rows[0],
        production_rows[1],
        one("verified_proof"),
        one("public_rebuild_return"),
        one("retirement_assertions"),
        one("retired_old_zero"),
        one("active_route"),
        graph["post_rebuild"],
        offsets["after_rebuild"],
        foreign["after_rebuild"],
        graph["after_reopen"],
        offsets["after_reopen"],
        one("reopened_route"),
        foreign["after_reopen"],
        one("tail_present"),
        graph["after_tail_erasure"],
        one("tail_erased"),
        offsets["after_tail_erasure"],
        foreign["after_tail_erasure"],
        one("terminal_journal"),
        one("test_body_checks_complete"),
        one("cleanup_complete"),
    ]
    if spec["sacrificial"]:
        ordered.insert(ordered.index(offsets["before_rebuild"]), one("sacrificial_erasure"))
        ordered.insert(ordered.index(foreign["after_rebuild"]), one("sacrificial_after_rebuild"))
    for left, right in zip(ordered, ordered[1:]):
        before(left, right)

    launcher = one("owned_launcher")
    if (
        set(launcher)
        != {
            "schema_version",
            "sequence",
            "kind",
            "launcher_path",
            "launcher_sha256",
            "launcher_root",
            "launcher_state_path",
            "explicit_selection",
        }
        or not isinstance(launcher["explicit_selection"], bool)
        or not all(
            isinstance(launcher[key], str)
            for key in ("launcher_path", "launcher_sha256", "launcher_root", "launcher_state_path")
        )
        or len(launcher["launcher_sha256"]) != 64
        or any(char not in "0123456789abcdef" for char in launcher["launcher_sha256"])
        or Path(launcher["launcher_path"]).parent.parent != Path(launcher["launcher_root"])
    ):
        raise ValueError("owned launcher identity evidence is missing or unsanitized")

    expected = one("expected_oracle")["digest"]
    if expected["nodes_count"] != spec["nodes"] or expected["edges_count"] != spec["edges"]:
        raise ValueError("wrong full-scale oracle counts")
    source = one("canonical_source")
    if source["appended"] != spec["appended"] or source["source_head"] != spec["appended"]:
        raise ValueError("wrong canonical source arithmetic")
    if (
        source["first_kind"] != EventKind.WRITE.value
        or source["last_kind"] != EventKind.LINK.value
        or (spec["sacrificial"] and not source["sacrificial_record_id"])
    ):
        raise ValueError("canonical source boundary evidence missing")
    source_route = one("source_route")["route"]
    target_route = one("active_route")["route"]
    if source_route["generation_id"] == target_route["generation_id"]:
        raise ValueError("rebuild did not activate a new generation")
    if (
        source_route["deployment_id"] != target_route["deployment_id"]
        or source_route["provider"] != "neo4j"
        or target_route["provider"] != "neo4j"
        or source_route["target_fingerprint"] != target_route["target_fingerprint"]
        or target_route["epoch"] != source_route["epoch"] + 1
        or target_route["proof_kind"] != "rebuild"
    ):
        raise ValueError("source/target certificate identity differs")
    if target_route != one("reopened_route")["route"]:
        raise ValueError("route changed across reopen")
    source_label = _route_label(source_route["deployment_id"], source_route["generation_id"])
    target_label = _route_label(target_route["deployment_id"], target_route["generation_id"])
    foreign_label = _owned_label(source_route["deployment_id"] + "-foreign", "active")
    for phase, row in graph.items():
        label = source_label if phase == pre_phase else target_label
        if (
            row["label"] != label
            or row["database"] != "neo4j"
            or row["expected"] != expected
            or row["actual"] != expected
            or row["equal"] is not True
        ):
            raise ValueError(f"independent graph oracle or physical scope mismatch: {phase}")
    for role, row in zip(("source", "target"), production_rows):
        label = source_label if role == "source" else target_label
        route = source_route if role == "source" else target_route
        scope = row.get("physical_scope", {})
        bound = row.get("bound_scope", {})
        physical = _route_physical_generation(route["generation_id"])
        operation_id = None if route["generation_id"] == "active" else route["proof_id"]
        actual = row["actual"]
        if (
            row["label"] != label
            or row["database"] != "neo4j"
            or scope.get("deployment_id") != route["deployment_id"]
            or scope.get("operation_id") != operation_id
            or scope.get("logical_generation") != route["generation_id"]
            or scope.get("physical_generation") != physical
            or scope.get("node_label") != label
            or scope.get("relationship_type") != label.replace("MemNode_", "MemRel_", 1)
            or scope.get("database") != "neo4j"
            or bound.get("deployment_id") != route["deployment_id"]
            or bound.get("physical_generation") != physical
            or bound.get("node_label") != label
            or bound.get("relationship_type") != label.replace("MemNode_", "MemRel_", 1)
            or bound.get("database") != "neo4j"
            or actual["nodes_count"] != spec["nodes"]
            or actual["edges_count"] != spec["edges"]
            or any(
                not isinstance(actual[key], str)
                or len(actual[key]) != 64
                or any(char not in "0123456789abcdef" for char in actual[key])
                for key in ("nodes_sha256", "edges_sha256")
            )
        ):
            raise ValueError(f"production graph digest or physical scope mismatch: {role}")
    if production["source"] != production["target"]:
        raise ValueError("production source/target digest differs")
    foreign_values = [row["actual"] for row in foreign.values()]
    if any(
        row["label"] != foreign_label
        or row["database"] != "neo4j"
        or row["actual"]["nodes_count"] != 2
        or row["actual"]["edges_count"] != 1
        for row in foreign.values()
    ) or any(value != foreign_values[0] for value in foreign_values[1:]):
        raise ValueError("foreign sibling changed or has wrong physical scope")

    journal_rows = selected("journal_state")
    journals = [row["operation"] for row in journal_rows]
    revisions = [op["revision"] for op in journals]
    states = [op["state"] for op in journals]
    if (
        len(journals) < 6
        or states[:2] != ["preparing", "replaying"]
        or states[-3:] != ["verified", "active", "cleaned"]
        or any(state != "draining" for state in states[2:-3])
    ):
        raise ValueError("journal state sequence differs from public rebuild")
    # The test records this durable checkpoint before calling Engine.rebuild().
    # Every observed journal save, beginning with preparing, belongs after it.
    before(offsets["before_rebuild"], journal_rows[0])
    if revisions != list(range(1, len(journals) + 1)) or any(
        row["expected_revision"] != (None if index == 0 else index)
        for index, row in enumerate(journal_rows)
    ):
        raise ValueError("journal revision/CAS sequence is incomplete")
    cursors = [op["target_cursor_seq"] for op in journals]
    if any(right < left for left, right in zip(cursors, cursors[1:])) or any(
        cursor > target_route["checkpoint_seq"] for cursor in cursors
    ):
        raise ValueError("journal replay cursor sequence is inconsistent")
    if any(
        op["operation_id"] != target_route["proof_id"]
        or op["source"] != source_route
        or op["target_generation_id"] != target_route["generation_id"]
        or op["deployment_id"] != source_route["deployment_id"]
        for op in journals
    ):
        raise ValueError("journal identity or physical generation differs")
    verified_rows = [row for row in journal_rows if row["operation"]["state"] == "verified"]
    if len(verified_rows) != 1:
        raise ValueError("persisted verified journal evidence missing or duplicate")
    verified = verified_rows[0]["operation"]
    active_row, cleaned_row = journal_rows[-2:]
    before(journal_rows[-4], production_rows[0])
    before(production_rows[1], verified_rows[0])
    if (
        verified["target"] != target_route
        or verified["source_head_seq"] != verified["target_cursor_seq"]
        or verified["source_head_seq"] != verified["captured_head_seq"]
        or verified["source_head_seq"] != target_route["checkpoint_seq"]
        or verified["erase_checkpoint_seq"] < verified["source_head_seq"]
    ):
        raise ValueError("verified journal cursor/checkpoint mismatch")
    if (
        journals[0]["target_cursor_seq"] != 0
        or journals[1]["target_cursor_seq"] != 0
        or journals[-4]["target_cursor_seq"] != verified["target_cursor_seq"]
    ):
        raise ValueError("journal replay checkpoints differ from verified cursor")
    baseline = {key: value for key, value in verified.items() if key not in {"state", "revision"}}
    if any(
        {key: value for key, value in row["operation"].items() if key not in {"state", "revision"}}
        != baseline
        for row in (active_row, cleaned_row)
    ):
        raise ValueError("active/cleaned journal changed verified route or proof")
    if (spec["sacrificial"] and source["source_head"] >= verified["source_head_seq"]) or (
        not spec["sacrificial"] and source["source_head"] != verified["source_head_seq"]
    ):
        raise ValueError("source head and verified checkpoint differ")
    loss = one("loss_observation")
    if (
        loss["operation_id"] != verified["operation_id"]
        or type(loss["lost_count"]) is not int
        or loss["lost_count"] < 0
    ):
        raise ValueError("independent lost-count observation missing")
    before(verified_rows[0], loss)
    proof = one("verified_proof")
    before(loss, proof)
    before(proof, active_row)
    reconstructed = {
        "schema_version": 1,
        "operation_id": verified["operation_id"],
        "source_generation": source_route["generation_id"],
        "target_generation": target_route["generation_id"],
        "head_seq": verified["target_cursor_seq"],
        "graph_digest": production["target"],
        "lost_count": loss["lost_count"],
    }
    digest = proof_sha256(reconstructed)
    if (
        proof["preimage"] != reconstructed
        or proof["computed_sha256"] != digest
        or proof["persisted_sha256"] != digest
        or proof["source_digest"] != production["source"]
        or proof["target_digest"] != production["target"]
        or proof["report_id"] != verified["verification_report_id"]
        or verified["verification_sha256"] != digest
        or target_route["proof_sha256"] != digest
        or not proof["report_id"]
    ):
        raise ValueError("reconstructed production proof and journal/route differ")

    batches = selected("retired_batch")
    rel = [row for row in batches if row["op"] == "retired_rel_batch"]
    nodes = [row for row in batches if row["op"] == "retired_node_batch"]
    if (
        len(batches) != len(rel) + len(nodes)
        or len(rel) <= 1
        or len(nodes) <= 1
        or sum(row["returned_removed"] for row in rel) != spec["edges"]
        or sum(row["returned_removed"] for row in nodes) != spec["nodes"]
    ):
        raise ValueError("retirement batch totals mismatch")
    if max(row["sequence"] for row in rel) >= min(row["sequence"] for row in nodes):
        raise ValueError("retirement was not edge first")
    if any(
        row["label"] != source_label
        or row["database"] != "neo4j"
        or type(row["requested_limit"]) is not int
        or type(row["returned_removed"]) is not int
        or not 0 <= row["returned_removed"] <= row["requested_limit"] <= 100
        for row in batches
    ):
        raise ValueError("unbounded or wrong-scope retirement")
    before(active_row, batches[0])
    before(batches[-1], cleaned_row)
    before(cleaned_row, one("public_rebuild_return"))
    before(proof, batches[0])
    before(batches[-1], one("retired_old_zero"))
    old_zero = one("retired_old_zero")
    if (
        old_zero["nodes"] != 0
        or old_zero["label"] != source_label
        or old_zero["database"] != "neo4j"
    ):
        raise ValueError("retired source remains or old-zero scope differs")
    retirement = one("retirement_assertions")
    if (
        retirement["relationship_batches"] != len(rel)
        or retirement["node_batches"] != len(nodes)
        or retirement["relationships_removed"] != spec["edges"]
        or retirement["nodes_removed"] != spec["nodes"]
        or retirement["edge_first"] is not True
        or retirement["bound"] != 100
    ):
        raise ValueError("retirement summary contradicts batch trace")
    before(batches[-1], retirement)

    terminal = one("terminal_journal")["operation"]
    if (
        terminal["state"] != "cleaned"
        or terminal != journals[-1]
        or terminal["verification_sha256"] != digest
        or terminal["verification_report_id"] != proof["report_id"]
        or terminal["target"] != target_route
    ):
        raise ValueError("terminal cleaned journal or proof linkage differs")
    counts = one("public_rebuild_return")["counts"]
    enabled = offsets["before_rebuild"]["enabled"]
    if (
        not isinstance(enabled, list)
        or len(enabled) != len(set(enabled))
        or not {"records", "graph"} <= set(enabled)
        or set(counts) != set(enabled)
        or any(
            type(value) is not int or value != verified["source_head_seq"]
            for value in counts.values()
        )
    ):
        raise ValueError("public rebuild returned incomplete projector counts")
    for phase, row in offsets.items():
        head = row["canonical_head"]
        wanted = verified["source_head_seq"] if phase != "after_tail_erasure" else None
        if (
            row["enabled"] != enabled
            or set(row["offsets"]) != set(enabled)
            or type(head) is not int
            or head < verified["source_head_seq"]
            or (wanted is not None and head != wanted)
            or any(type(value) is not int or value != head for value in row["offsets"].values())
        ):
            raise ValueError(f"durable projector offset/head mismatch: {phase}")
    if offsets["after_tail_erasure"]["canonical_head"] <= verified["source_head_seq"]:
        raise ValueError("hard-erasure tail did not advance canonical head")
    if spec["sacrificial"]:
        sacrificial = one("sacrificial_erasure")
        if (
            sacrificial["record_absent"] is not True
            or sacrificial["graph_offset"] != verified["source_head_seq"]
            or sacrificial["records_offset"] != verified["source_head_seq"]
            or one("sacrificial_after_rebuild")["record_absent"] is not True
        ):
            raise ValueError("sacrificial hard-erasure evidence incomplete")
    tail_present = one("tail_present")
    tail = one("tail_erased")
    if (
        tail_present["record_present"] is not True
        or tail_present["nodes"] != cast(int, spec["nodes"]) + 1
        or tail_present["edges"] != cast(int, spec["edges"]) + 1
        or tail_present["graph_offset"] <= verified["source_head_seq"]
        or tail["record_absent"] is not True
        or tail["forget_present"] is not True
        or tail["payload_redacted"] is not True
        or EventKind.FORGET.value not in tail["event_kinds"]
        or any(kind not in {event.value for event in EventKind} for kind in tail["event_kinds"])
        or tail["record_id"] != tail_present["record_id"]
        or tail["before_tail_seq"] != offsets["after_reopen"]["offsets"]["graph"]
        or tail["graph_offset"] != offsets["after_tail_erasure"]["canonical_head"]
        or tail["graph_offset"] <= tail_present["graph_offset"]
    ):
        raise ValueError("tail hard-erasure evidence incomplete or contradictory")
    body = one("test_body_checks_complete")
    cleanup = one("cleanup_complete")
    checked = cleanup.get("physical_scopes")
    deployment = source_route["deployment_id"]
    manual_controls = {
        _owned_label(deployment, "control"): (deployment, "control"),
        _owned_label(deployment, "control_seed"): (deployment, "control_seed"),
        foreign_label: (deployment + "-foreign", "active"),
    }
    required_scopes = {source_label, target_label, *manual_controls}
    reported_labels = cleanup.get("owned_labels")
    if (
        not isinstance(reported_labels, list)
        or any(not isinstance(label, str) for label in reported_labels)
        or len(reported_labels) != len(set(reported_labels))
    ):
        raise ValueError("physical cleanup labels are missing or duplicate")
    checked_labels: set[str] = set()
    if isinstance(checked, list):
        for row in checked:
            if not isinstance(row, dict) or not isinstance(row.get("node_label"), str):
                raise ValueError("duplicate or malformed physical cleanup record")
            cleanup_label = row["node_label"]
            if cleanup_label in checked_labels:
                raise ValueError("duplicate or malformed physical cleanup record")
            checked_labels.add(cleanup_label)
            if cleanup_label == source_label:
                provenance = "route_or_journal"
                identity = (
                    deployment,
                    source_route["generation_id"],
                    _route_physical_generation(source_route["generation_id"]),
                    None if source_route["generation_id"] == "active" else source_route["proof_id"],
                )
                if (
                    row.get("deployment_id"),
                    row.get("logical_generation"),
                    row.get("physical_generation"),
                    row.get("operation_id"),
                ) != identity:
                    raise ValueError("source physical cleanup ownership differs")
            elif cleanup_label == target_label:
                provenance = "route_or_journal"
                identity = (
                    deployment,
                    target_route["generation_id"],
                    _route_physical_generation(target_route["generation_id"]),
                    target_route["proof_id"],
                )
                if (
                    row.get("deployment_id"),
                    row.get("logical_generation"),
                    row.get("physical_generation"),
                    row.get("operation_id"),
                ) != identity:
                    raise ValueError("target physical cleanup ownership differs")
            elif cleanup_label in manual_controls:
                provenance = "manual"
                manual_deployment, manual_generation = manual_controls[cleanup_label]
                if (
                    row.get("deployment_id"),
                    row.get("logical_generation"),
                    row.get("physical_generation"),
                    row.get("operation_id"),
                ) != (manual_deployment, None, manual_generation, None):
                    raise ValueError("manual physical cleanup ownership differs")
            else:
                raise ValueError("unreviewed physical cleanup scope")
            if row.get("provenance") != provenance:
                raise ValueError("physical cleanup provenance is missing or inconsistent")
            if (
                row.get("database") != "neo4j"
                or row.get("relationship_type") != cleanup_label.replace("MemNode_", "MemRel_", 1)
                or any(
                    row.get(key) != 0
                    for key in ("nodes", "relationships", "owned_indexes", "owned_constraints")
                )
            ):
                raise ValueError("physical cleanup record is incomplete")
    if (
        body["cleanup_pending"] is not True
        or cleanup["owned_labels_zero"] is not True
        or cleanup["mongo_database_absent"] is not True
        or set(reported_labels) != required_scopes
        or set(reported_labels) != checked_labels
    ):
        raise ValueError("post-teardown cleanup evidence missing")
    return {
        "events": len(rows),
        "expected": expected,
        "production": production,
        "proof_sha256": digest,
        "source_events": source["appended"],
        "cleanup_complete": True,
    }
