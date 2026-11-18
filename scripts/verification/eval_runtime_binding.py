"""Exact, independently pinned runtime binding for the memory evaluation launcher."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from temporal_compat.common import digest, inventory, inventory_digest
from temporal_compat.evidence import Imports, verify_imports

if TYPE_CHECKING:
    from eval_local_qwen_profile import QwenSelection

KIND = "EVAL_MEMORY_RUNTIME_BINDING_V1"


class ImportAuditError(ValueError):
    """A delegated import rejection with bounded, payload-free audit metadata."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        name: str,
        path: str | None = None,
        origin: str | None = None,
    ) -> None:
        super().__init__(message)
        row = {"name": name}
        if path is not None:
            row["path"] = path
        if origin is not None:
            row["origin"] = origin
        self.diagnostic = {"reason": reason, "modules": [row]}


HELPERS = (
    "scripts/verification/eval_runtime_binding.py",
    "scripts/verification/eval_memory_preflight.py",
    "scripts/verification/eval_memory_runner.py",
    "scripts/verification/temporal_compat/__init__.py",
    "scripts/verification/temporal_compat/common.py",
    "scripts/verification/temporal_compat/evidence.py",
    "scripts/verification/eval_derivation_snapshot.py",
    "scripts/verification/eval_local_qwen_profile.py",
    "scripts/verification/eval_local_qwen_runner.py",
)
BGE_HELPERS = HELPERS[:7]
HELPER_MODULES = {
    "eval_runtime_binding": HELPERS[0],
    "eval_memory_preflight": HELPERS[1],
    "eval_memory_runner": HELPERS[2],
    "temporal_compat": HELPERS[3],
    "temporal_compat.common": HELPERS[4],
    "temporal_compat.evidence": HELPERS[5],
    "eval_derivation_snapshot": HELPERS[6],
    "eval_local_qwen_profile": HELPERS[7],
    "eval_local_qwen_runner": HELPERS[8],
}
DATA_NAMES = (
    "fixture",
    "dev_json",
    "projection_manifest",
    "query_ids",
    "projection_receipt",
    "split",
    "historical_harness_bridge",
)
QWEN_DATA_NAMES = (*DATA_NAMES, "verified_stack", "selected_query_ids", "context_metadata")
QWEN_PROTOCOL_ID = "conv26-local-qwen-cpu-qa"
BOUNDED_QWEN_PROTOCOL_ID = "locomo-dev-local-qwen-bounded-qa"
FULL_DEV_QWEN_PROTOCOL_ID = "locomo-dev-local-qwen-full-qa"
ABSTENTION_QWEN_PROTOCOL_ID = "locomo-dev-local-qwen-abstention-qa"
HELDOUT_QWEN_PROTOCOL_ID = "locomo-heldout-local-qwen-factual-qa"
HELDOUT_ORIGINAL_CONTROL_ROOT = Path(
    "C:/Users/hembad/.codex/worktrees/locomo-qwen-heldout/memspine-restructure/"
    "tests/verification-results/locomo-heldout-root-20261118-01"
)
HELDOUT_RECOVERY_CONTROL_ROOT = Path(
    "C:/Users/hembad/.codex/worktrees/locomo-qwen-heldout-recovery/memspine-restructure/"
    "tests/verification-results/locomo-heldout-root-20261118-01"
)
HELDOUT_PARTIAL_CONTROL_ROOT = Path(
    "C:/Users/hembad/.codex/worktrees/locomo-qwen-heldout-partial/memspine-restructure/"
    "tests/verification-results/locomo-heldout-root-20261118-01"
)
HELDOUT_CONTINUATION_INPUTS = ("heldout_continuation", "heldout_partial_continuation")
HELDOUT_ROLE_SHA256 = "f49be933de8ff9141e75e7ef497c5a4a5be94ee3cccdb0eb6ad4690ef61d031e"
HELDOUT_CORPUS_SHA256 = "79fa87e90f04081343b8c8debecb80a9a6842b76a7aa537dc9fdf651ea698ff4"
HELDOUT_REVISION_ID = "sha256:79fa87e90f040813"
HELDOUT_SPLIT_SHA256 = "44b53bf0d4b58ac08ff2e3046b94171fc8da1962f5630196541e3b4959f760ae"
HELDOUT_PREFLIGHT_HEAD = "6aafec30a19e8e7e9d5d38cd7d2b7567d88ea47f"
HELDOUT_PREFLIGHT_INVENTORY_COUNT = 3677
HELDOUT_PREFLIGHT_INVENTORY_SHA256 = (
    "6296606be99a2c2a0cc1fdf8158fda5d8e645b7572759ae13bfa7c7e8623c6ca"
)
HELDOUT_PREFLIGHT_PROTOCOL_SHA256 = (
    "acd70ccf1f705db5cf2c070454e811b7a2bea8afaaf2685249b64e5bfc94895f"
)
HELDOUT_PREFLIGHT_FILES = {
    "cli": (
        "evals/memspine_evals/cli.py",
        "68bf1e02f60aa79077fd491e58ab0396140eca5229fb31ea87affc011d565e51",
    ),
    "module": (
        "evals/memspine_evals/selected_preflight.py",
        "4edee1d69ed947011051e61d5a235706439f1b1dbc692dd764bd3e85ad433ef6",
    ),
    "protocol": (
        "evals/analysis/selected_protocol_2026_11_16.json",
        HELDOUT_PREFLIGHT_PROTOCOL_SHA256,
    ),
    "evaluation_plan": (
        "../memory-research/paper_spine/EVALUATION_PLAN_2026-09.md",
        "2093ed2e51ddb0f423981629bee1206589f25d67c3afe2d5a46000c237c8f449",
    ),
    "loop_metric_contract": (
        "../memory-research/paper_spine/evaluation/LOOP_METRIC_CONTRACT.md",
        "76218dd66519654b70ce74999a3c12871a0d7c56cba4bc8852fd6128ecad88f7",
    ),
}
QWEN_PROTOCOL_IDS = (
    QWEN_PROTOCOL_ID,
    BOUNDED_QWEN_PROTOCOL_ID,
    FULL_DEV_QWEN_PROTOCOL_ID,
    ABSTENTION_QWEN_PROTOCOL_ID,
    HELDOUT_QWEN_PROTOCOL_ID,
)
HELDOUT_QWEN_DATA_NAMES = (
    "fixture",
    "verified_stack",
    "context_metadata",
    "historical_harness_bridge",
    "heldout_plan",
    "heldout_corpus",
    "split",
)
FULL_DEV_QWEN_DATA_NAMES = (*QWEN_DATA_NAMES, "full_dev_plan")
ABSTENTION_QWEN_DATA_NAMES = (*QWEN_DATA_NAMES, "abstention_query_ids", "abstention_plan")
ABSTENTION_QUERY_IDS_SHA256 = "989b26694de4bb373d7987ddbdaf288a3ba132177b5d7545081627336bd28d79"
STAGE985_HEAD = "9853459fe267213cbf19e9799cab9a1a5720082a"
STAGE985_EVAL_ROOT = Path(
    "C:/Users/hembad/.codex/worktrees/approved-runtime-integration/memspine-restructure"
)
ALLOWED_EVAL_DELTAS = frozenset(
    {
        "evals/memspine_evals/runner.py",
        "evals/memspine_evals/systems/memspine_system.py",
        "evals/memspine_evals/readers.py",
        "evals/tests/test_window_harness.py",
        "evals/tests/test_reader_judge_fixes.py",
    }
)
REQUIRED_EVAL_DELTAS = frozenset(
    {
        "evals/memspine_evals/systems/memspine_system.py",
        "evals/memspine_evals/readers.py",
    }
)


def _fields(value: Any, expected: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError(f"malformed {label} fields")
    return value


def _file_pin(value: Any, label: str) -> tuple[Path, str]:
    row = _fields(value, {"path", "sha256"}, label)
    path = Path(row["path"])
    if not path.is_absolute() or not isinstance(row["sha256"], str):
        raise ValueError(f"malformed {label} pin")
    resolved = path.resolve(strict=True)
    if not resolved.is_file() or digest(resolved) != row["sha256"]:
        raise ValueError(f"{label} bytes differ from pin")
    return resolved, row["sha256"]


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root, text=True).strip()


def _tree(value: Any, label: str, package: str) -> tuple[Path, str, dict[str, dict[str, Any]]]:
    row = _fields(
        value,
        {"root", "head", "clean", "inventory_count", "inventory_sha256", "inventory_file"},
        label,
    )
    root = Path(row["root"]).resolve(strict=True)
    if not Path(row["root"]).is_absolute() or row["clean"] is not True:
        raise ValueError(f"{label} root or clean declaration invalid")
    if _git(root, "rev-parse", "HEAD") != row["head"] or _git(root, "status", "--porcelain"):
        raise ValueError(f"{label} HEAD or clean worktree differs")
    actual = inventory(root)
    inventory_path, _ = _file_pin(row["inventory_file"], f"{label} inventory file")
    if (
        inventory_path.is_relative_to(root)
        or type(row["inventory_count"]) is not int
        or row["inventory_count"] != len(actual)
        or row["inventory_sha256"] != inventory_digest(actual)
        or json.loads(inventory_path.read_text(encoding="utf-8")) != actual
        or not (root / package).is_dir()
    ):
        raise ValueError(f"{label} raw inventory or package differs")
    return root, row["head"], actual


def _reviewed_runtime(root: Path, head: str, reviews: Mapping[str, Any]) -> dict[str, str]:
    row = _fields(reviews, {"source_manifest", "r1", "r2", "commit_receipt"}, "reviews")
    manifest_path, manifest_hash = _file_pin(row["source_manifest"], "source manifest")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if Path(manifest.get("source_root", "")).resolve(strict=True) != root:
        raise ValueError("source manifest belongs to another runtime")
    changed = manifest.get("changed")
    if (
        not isinstance(changed, list)
        or not changed
        or len(changed) != len({item.get("path") for item in changed if isinstance(item, dict)})
    ):
        raise ValueError("source manifest changed paths invalid")
    for item in changed:
        _fields(item, {"path", "sha256", "raw_copy"}, "changed source")
        source = (root / item["path"]).resolve(strict=True)
        copy = (manifest_path.parent / item["raw_copy"]).resolve(strict=True)
        if (
            not source.is_relative_to(root)
            or not copy.is_relative_to(manifest_path.parent)
            or digest(source) != item["sha256"]
            or digest(copy) != item["sha256"]
        ):
            raise ValueError("reviewed source bytes differ")
    refs: dict[str, str] = {"source_manifest": manifest_hash}
    for role in ("r1", "r2"):
        review_path, review_hash = _file_pin(row[role], f"{role} review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        if (
            review.get("verdict") != "APPROVED"
            or review.get("final_manifest_sha256") != manifest_hash
            or f"_{role.upper()}_" not in str(review.get("kind", ""))
        ):
            raise ValueError(f"{role} does not approve integrated source")
        refs[role] = review_hash
    if refs["r1"] == refs["r2"]:
        raise ValueError("two distinct source review receipts required")
    commit_path, commit_hash = _file_pin(row["commit_receipt"], "exact source commit")
    commit = json.loads(commit_path.read_text(encoding="utf-8"))
    if (
        commit.get("kind") != "EXACT_REVIEWED_SOURCE_COMMIT"
        or commit.get("head") != head
        or commit.get("source_manifest_sha256") != manifest_hash
        or commit.get("clean") is not True
        or commit.get("owned_paths") != changed
        or {
            entry.get("role"): (entry.get("path"), entry.get("sha256"))
            for entry in commit.get("reviews", [])
        }
        != {
            "R1": (str(Path(row["r1"]["path"])), refs["r1"]),
            "R2": (str(Path(row["r2"]["path"])), refs["r2"]),
        }
    ):
        raise ValueError("clean committed source differs from final reviews")
    refs["commit_receipt"] = commit_hash
    return refs


def _historical_eval_hashes(root: Path) -> dict[str, str]:
    """Read the complete historical eval Python tree from the immutable Git commit."""
    if _git(root, "cat-file", "-t", STAGE985_HEAD) != "commit":
        raise ValueError("historical Stage985 source commit is unavailable")
    raw = subprocess.check_output(
        ["git", "ls-tree", "-r", "--name-only", "-z", STAGE985_HEAD, "--", "evals"],
        cwd=root,
    )
    paths = sorted(name.decode("utf-8") for name in raw.split(b"\0") if name.endswith(b".py"))
    if not paths or len(paths) != len(set(paths)):
        raise ValueError("historical evaluation Python inventory is incomplete")
    return {
        name: hashlib.sha256(
            subprocess.check_output(["git", "show", f"{STAGE985_HEAD}:{name}"], cwd=root)
        ).hexdigest()
        for name in paths
    }


def _reviewed_delta_bridge(
    bridge_path: Path,
    runtime_root: Path,
    runtime_head: str,
    runtime_inventory_sha256: str,
    harness_inventory: Mapping[str, Mapping[str, Any]],
    review_pins: Mapping[str, Any],
    review_hashes: Mapping[str, str],
) -> None:
    """Bind every historical and current eval Python byte to the two source reviews."""
    row = _fields(
        json.loads(bridge_path.read_text(encoding="utf-8")),
        {
            "kind",
            "old_runtime_head",
            "new_runtime_head",
            "new_runtime_inventory_sha256",
            "new_runtime_source_manifest_sha256",
            "source_manifest",
            "r1",
            "r2",
            "old_python",
            "new_python",
            "changed_paths",
        },
        "reviewed evaluation delta bridge",
    )
    if (
        row["kind"] != "ROOT_REVIEWED_EVAL_HARNESS_DELTA_BRIDGE"
        or row["old_runtime_head"] != STAGE985_HEAD
        or row["new_runtime_head"] != runtime_head
        or row["new_runtime_inventory_sha256"] != runtime_inventory_sha256
        or row["new_runtime_source_manifest_sha256"] != review_hashes["source_manifest"]
    ):
        raise ValueError("reviewed evaluation delta bridge identity differs")
    for role in ("source_manifest", "r1", "r2"):
        pin = _fields(row[role], {"path", "sha256"}, f"bridge {role}")
        if pin != review_pins[role] or pin["sha256"] != review_hashes[role]:
            raise ValueError(f"reviewed evaluation delta bridge {role} differs")
    old = _historical_eval_hashes(runtime_root)
    new = {
        name: entry["sha256"]
        for name, entry in harness_inventory.items()
        if name.startswith("evals/") and name.endswith(".py")
    }
    if row["old_python"] != old or row["new_python"] != new or set(old) != set(new):
        raise ValueError("complete historical or current evaluation source inventory differs")
    changed = sorted(name for name in old if old[name] != new[name])
    if (
        row["changed_paths"] != changed
        or not REQUIRED_EVAL_DELTAS.issubset(changed)
        or not set(changed).issubset(ALLOWED_EVAL_DELTAS)
    ):
        raise ValueError("unreviewed evaluation source delta")
    manifest_path, _ = _file_pin(review_pins["source_manifest"], "source manifest")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    recorded = {item["path"] for item in manifest["changed"]}
    if not set(changed).issubset(recorded):
        raise ValueError("evaluation delta absent from final reviewed source manifest")


def heldout_plan(
    inputs: Mapping[str, Any], selected_preflight_tree: Mapping[str, Any]
) -> dict[str, Any]:
    """Assemble the reviewed held-out authority from metadata only."""
    from eval_local_qwen_profile import HELDOUT_DEV_ITEM_IDS, HELDOUT_ITEM_IDS

    tree = _fields(
        selected_preflight_tree,
        {"root", "head", "clean", "inventory_count", "inventory_sha256", "inventory_file"},
        "held-out selected preflight tree",
    )
    if (
        tree["head"] != HELDOUT_PREFLIGHT_HEAD
        or tree["clean"] is not True
        or type(tree["inventory_count"]) is not int
        or tree["inventory_count"] != HELDOUT_PREFLIGHT_INVENTORY_COUNT
        or tree["inventory_sha256"] != HELDOUT_PREFLIGHT_INVENTORY_SHA256
        or not Path(tree["root"]).is_absolute()
    ):
        raise ValueError("held-out selected preflight checkout pin differs")
    tool_root = Path(tree["root"]).resolve(strict=True)
    preflight_files = {
        name: {"path": str((tool_root / path).resolve(strict=True)), "sha256": sha}
        for name, (path, sha) in HELDOUT_PREFLIGHT_FILES.items()
    }
    for name, pin in preflight_files.items():
        _file_pin(pin, f"selected preflight {name}")
    _file_pin(tree["inventory_file"], "selected preflight inventory file")
    corpus = _fields(inputs["heldout_corpus"], {"path", "sha256"}, "held-out corpus")
    split_path, split_sha = _file_pin(inputs["split"], "held-out split")
    if (
        not Path(corpus["path"]).is_absolute()
        or corpus["sha256"] != HELDOUT_CORPUS_SHA256
        or split_path.name != "locomo_split.json"
        or split_sha != HELDOUT_SPLIT_SHA256
    ):
        raise ValueError("held-out corpus or split pin differs")
    split = json.loads(split_path.read_text(encoding="utf-8"))
    protocol = _qwen_protocol(inputs, HELDOUT_QWEN_PROTOCOL_ID)
    if (
        split.get("dataset_id") != "locomo"
        or split.get("revision_id") != HELDOUT_REVISION_ID
        or split.get("content_sha256") != HELDOUT_CORPUS_SHA256
        or split.get("dev_items") != list(HELDOUT_DEV_ITEM_IDS)
        or split.get("heldout_items") != list(HELDOUT_ITEM_IDS)
        or split.get("blind") is True
        or hashlib.sha256("\n".join(HELDOUT_ITEM_IDS).encode("utf-8")).hexdigest()
        != HELDOUT_ROLE_SHA256
        or not _matches_counts(
            split.get("category_balance", {}).get("heldout"), **protocol["category_counts"]
        )
    ):
        raise ValueError("held-out split role, order or factual categories differ")
    return {
        "kind": "ROOT_LOCOMO_HELDOUT_FACTUAL_SELECTION",
        "corpus": corpus,
        "split": inputs["split"],
        "revision_id": HELDOUT_REVISION_ID,
        "instruments": {
            **{name: inputs[name] for name in ("fixture", "verified_stack", "context_metadata")},
            "context_protocol": protocol,
        },
        "selected_preflight_tree": tree,
        "selected_preflight_files": preflight_files,
    }


def _require_heldout_plan(inputs: Mapping[str, Any]) -> dict[str, Any]:
    path, _ = _file_pin(inputs["heldout_plan"], "held-out factual plan")
    plan = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(plan, dict):
        raise ValueError("held-out reviewed plan authority differs")
    plan_inputs = inputs
    if any(name in inputs for name in HELDOUT_CONTINUATION_INPUTS):
        fixture_pin = plan["instruments"]["fixture"]
        original_fixture = (
            HELDOUT_ORIGINAL_CONTROL_ROOT.parents[2] / "tests/fixtures/eval_pilot/local_qwen.json"
        )
        if (
            Path(fixture_pin["path"]) != original_fixture
            or fixture_pin["sha256"] != inputs["fixture"]["sha256"]
            or _file_pin(fixture_pin, "original held-out fixture")[0] != original_fixture
        ):
            raise ValueError("held-out continuation fixture bytes or original path differ")
        plan_inputs = {**inputs, "fixture": fixture_pin}
    if plan != heldout_plan(plan_inputs, plan.get("selected_preflight_tree")):
        raise ValueError("held-out reviewed plan authority differs")
    return plan


def check_heldout_preflight_receipt(
    inputs: Mapping[str, Any], receipt: Path, expected_sha256: str
) -> dict[str, Any]:
    """Verify the late metadata receipt and its reviewed checkout before payload decode."""
    from eval_local_qwen_profile import HELDOUT_ITEM_IDS, _unique_object

    plan = _require_heldout_plan(inputs)
    _tree(plan["selected_preflight_tree"], "selected preflight tooling", "evals/memspine_evals")
    path, _ = _file_pin(
        {"path": str(receipt), "sha256": expected_sha256}, "selected preflight receipt"
    )
    actual = json.loads(path.read_bytes(), object_pairs_hook=_unique_object)
    expected = {
        "dataset": "locomo",
        "role": "heldout",
        "item_count": len(HELDOUT_ITEM_IDS),
        "item_ids_sha256": HELDOUT_ROLE_SHA256,
        "data_sha256": HELDOUT_CORPUS_SHA256,
        "protocol_file_sha256": HELDOUT_PREFLIGHT_PROTOCOL_SHA256,
        "status": "preflight-ok; no adapter or backend constructed",
    }
    if actual != expected or type(actual["item_count"]) is not int:
        raise ValueError("held-out selected preflight status, role, corpus or protocol differs")
    return actual


def _qwen_query_ids(path: Path, label: str) -> Any:
    return _fields(
        json.loads(path.read_text(encoding="utf-8")),
        {"query_ids"},
        label,
    )["query_ids"]


def _require_reviewed_qwen_plan(
    reviews: Mapping[str, Any], inputs: Mapping[str, Any], protocol_id: str
) -> None:
    if protocol_id == FULL_DEV_QWEN_PROTOCOL_ID:
        manifest_key, plan_key, label = "full_dev_selection", "full_dev_plan", "full DEV"
    elif protocol_id == ABSTENTION_QWEN_PROTOCOL_ID:
        manifest_key, plan_key, label = "abstention_selection", "abstention_plan", "DEV abstention"
    elif protocol_id == HELDOUT_QWEN_PROTOCOL_ID:
        manifest_key, plan_key, label = "heldout_selection", "heldout_plan", "held-out factual"
    else:
        return
    path, _ = _file_pin(reviews["source_manifest"], "source manifest")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest.get(manifest_key) != inputs[plan_key]:
        raise ValueError(f"{label} plan pin differs from the reviewed source manifest")
    if protocol_id == HELDOUT_QWEN_PROTOCOL_ID:
        _require_heldout_plan(inputs)
        for name in HELDOUT_CONTINUATION_INPUTS:
            continuation_pin = inputs.get(name)
            if manifest.get(name) != continuation_pin:
                raise ValueError("held-out continuation differs from the reviewed source manifest")
            if continuation_pin is not None:
                for role in ("r1", "r2"):
                    review_path, _ = _file_pin(
                        reviews[role], f"held-out continuation {role} review"
                    )
                    review = json.loads(review_path.read_text(encoding="utf-8"))
                    if review.get(name) != continuation_pin:
                        raise ValueError(
                            f"held-out continuation scope differs from the {role} review"
                        )


def _matches_counts(row: object, **expected: int) -> bool:
    return isinstance(row, dict) and all(
        type(row.get(key)) is int and row[key] == value for key, value in expected.items()
    )


def _resolved_qwen_role(row: object, count: int) -> bool:
    return _matches_counts(row, attempted=count, completed=count, errors=0, unknown_outcome=0)


def _full_dev_paired_ids(plan: Mapping[str, Any]) -> list[str]:
    """Read paired IDs from the audited metadata pinned by the approved plan."""
    from eval_local_qwen_profile import PILOT_QUERY_IDS, PROFILE_NAME

    audit_path, _ = _file_pin(plan["independent32_audit"], "independent paired audit")
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    if (
        not isinstance(audit, dict)
        or audit.get("kind") != "LOCOMO_COMPLETE32_INDEPENDENT_FINAL_AUDIT"
        or audit.get("complete") is not True
        or not isinstance(paired := audit.get("paired_rows"), list)
        or not paired
        or any(
            not isinstance(row, dict)
            or not isinstance(row.get("query_id"), str)
            or any(
                type(row.get(field)) not in (int, float) or row[field] not in (0, 1)
                for field in ("baseline_score", "memory_score")
            )
            for row in paired
        )
    ):
        raise ValueError("full DEV prior audit lacks complete paired scores")
    size = len(paired)
    physical = audit.get("physical_generation")
    if (
        not _matches_counts(audit.get("overall"), selected_and_scored_per_arm=size)
        or not _matches_counts(physical, total=4 * size)
        or not isinstance(roles := physical.get("roles"), dict)
        or not all(_resolved_qwen_role(roles.get(role), 2 * size) for role in ("reader", "judge"))
    ):
        raise ValueError("full DEV prior audit generation accounting differs")

    pilot_path, _ = _file_pin(plan["pilot8_receipt"], "prior pilot receipt")
    pilot = json.loads(pilot_path.read_text(encoding="utf-8"))
    size = len(PILOT_QUERY_IDS)
    if (
        not isinstance(pilot, dict)
        or pilot.get("kind") != "LOCOMO_DEV_LOCAL_QWEN_CONV26_QA"
        or pilot.get("complete") is not True
        or pilot.get("selected_query_ids") != list(PILOT_QUERY_IDS)
        or not isinstance(arms := pilot.get("arms"), dict)
        or not _matches_counts(
            attempts := pilot.get("generation_attempts"),
            reader_attempts=2 * size,
            judge_attempts=2 * size,
            total_attempts=4 * size,
        )
        or not isinstance(by_arm := attempts.get("by_arm"), dict)
    ):
        raise ValueError("full DEV prior pilot receipt lacks complete paired accounting")
    for arm in ("verbatim-bm25", PROFILE_NAME):
        result = arms.get(arm)
        requests = by_arm.get(arm)
        if (
            not _matches_counts(result, selected=size, attempted=size, scored=size, unattempted=0)
            or not isinstance(questions := result.get("questions"), list)
            or any(
                not isinstance(question, dict) or question.get("scored") is not True
                for question in questions
            )
            or [question.get("query_id") for question in questions] != list(PILOT_QUERY_IDS)
            or not isinstance(requests, dict)
            or not all(
                _resolved_qwen_role(requests.get(role), size) for role in ("reader", "judge")
            )
        ):
            raise ValueError("full DEV prior pilot arm lacks complete paired accounting")
    return [*PILOT_QUERY_IDS, *(row["query_id"] for row in paired)]


def load_qwen_selection(inputs: Mapping[str, Any], protocol_id: str) -> QwenSelection:
    """Resolve the independently pinned DEV ID files and validate QA selection."""
    from eval_local_qwen_profile import QwenSelection

    if protocol_id == HELDOUT_QWEN_PROTOCOL_ID:
        raise ValueError("derive the held-out schedule after sealed preflight")
    selected_path, _ = _file_pin(inputs["selected_query_ids"], "selected query IDs")
    selected = _qwen_query_ids(selected_path, "selected query IDs")
    selection = (
        None
        if protocol_id in (FULL_DEV_QWEN_PROTOCOL_ID, ABSTENTION_QWEN_PROTOCOL_ID)
        else QwenSelection.from_ids(protocol_id, selected)
    )
    if selection is not None and selection.is_pilot:
        return selection

    from eval_memory_runner import FACTUAL_QUERY_IDS_SHA256, PROJECTION_MANIFEST_SHA256

    factual_path, factual_sha = _file_pin(inputs["query_ids"], "DEV factual query IDs")
    if factual_sha != FACTUAL_QUERY_IDS_SHA256:
        raise ValueError("DEV factual query IDs differ from independent pin")
    factual_ids = _qwen_query_ids(factual_path, "DEV factual query IDs")
    if selection is not None:
        selection.require_factual_order(factual_ids)
        return selection

    if protocol_id == ABSTENTION_QWEN_PROTOCOL_ID:
        label = "DEV abstention"
        plan_path, _ = _file_pin(inputs["abstention_plan"], f"{label} plan")
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        ids_path, ids_sha = _file_pin(inputs["abstention_query_ids"], f"{label} query IDs")
        projection_path, projection_sha = _file_pin(inputs["projection_manifest"], "DEV projection")
        projection = json.loads(projection_path.read_text(encoding="utf-8"))
        if (
            ids_sha != ABSTENTION_QUERY_IDS_SHA256
            or projection_sha != PROJECTION_MANIFEST_SHA256
            or not isinstance(projection, dict)
            or not isinstance(projection.get("query_id_file_sha256"), dict)
            or projection["query_id_file_sha256"].get(ids_path.name) != ids_sha
            or not isinstance(plan, dict)
            or plan.get("factual_id_source") != inputs["query_ids"]
            or plan.get("abstention_id_source") != inputs["abstention_query_ids"]
            or plan.get("projection_manifest") != inputs["projection_manifest"]
        ):
            raise ValueError("DEV abstention plan, projection or ID manifest pins differ")
        selection = QwenSelection.from_ids(
            protocol_id,
            selected,
            factual_ids=factual_ids,
            abstention_ids=_qwen_query_ids(ids_path, f"{label} query IDs"),
            abstention_plan=plan,
        )
    else:
        label = "full DEV"
        plan_path, _ = _file_pin(inputs["full_dev_plan"], f"{label} plan")
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        if not isinstance(plan, dict) or plan.get("factual_id_source") != inputs["query_ids"]:
            raise ValueError("full DEV plan factual manifest pin differs")
        selection = QwenSelection.from_ids(
            protocol_id,
            selected,
            factual_ids=factual_ids,
            paired_ids=_full_dev_paired_ids(plan),
            full_dev_plan=plan,
        )
    for group in plan["groups"]:
        group_path, _ = _file_pin(group["file"], f"{label} group query IDs")
        if _qwen_query_ids(group_path, f"{label} group query IDs") != group["query_ids"] or (
            group["item_id"] == selection.item_id and group["file"] != inputs["selected_query_ids"]
        ):
            raise ValueError(f"{label} plan group query file or pin differs")
    return selection


def _qwen_protocol(
    inputs: Mapping[str, Any], protocol_id: str = QWEN_PROTOCOL_ID
) -> dict[str, Any]:
    """Derive the QA protocol from independently pinned selection and context metadata."""
    from eval_local_qwen_profile import (
        ABSTENTION_PROMPT_ID,
        ABSTENTION_PROMPT_SHA256,
        ABSTENTION_SUITE_SHA256,
        EXPECTED,
        FACTUAL_JUDGE_PROMPT_SHA256,
        FACTUAL_READER_PROMPT_SHA256,
        HELDOUT_CATEGORIES,
        HELDOUT_CATEGORY_COUNTS,
        HELDOUT_ITEM_IDS,
        MODEL_DIGEST,
        PROFILE_NAME,
    )

    heldout = protocol_id == HELDOUT_QWEN_PROTOCOL_ID
    selection = None if heldout else load_qwen_selection(inputs, protocol_id)
    selected_count = sum(HELDOUT_CATEGORY_COUNTS.values()) if heldout else len(selection.query_ids)
    metadata_path, _ = _file_pin(inputs["context_metadata"], "served context metadata")
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    if (
        not isinstance(metadata, dict)
        or metadata.get("kind") != "LOCAL_QWEN_SERVED_CONTEXT_METADATA"
        or metadata.get("model") != "qwen3.5:9b"
        or metadata.get("model_digest") != MODEL_DIGEST
        or metadata.get("loaded_digest") != MODEL_DIGEST
        or type(metadata.get("loaded_context_length")) is not int
        or metadata["loaded_context_length"] != 16384
        or metadata.get("load_only") is not True
        or metadata.get("load_done") is not True
        or metadata.get("paid_calls") != 0
    ):
        raise ValueError("selected local Qwen served context metadata differs")
    chat = EXPECTED["reader_judge"]
    protocol = {
        "protocol_id": protocol_id,
        "budget_tokens": 4096,
        "top_k": 10,
        "seed": 11,
        **(
            {"selected_item_ids": list(HELDOUT_ITEM_IDS)}
            if heldout
            else {
                "selected_item_ids": [selection.item_id],
                "selected_query_ids": list(selection.query_ids),
            }
        ),
        "qa_mode": True,
        "arms": ["verbatim-bm25", PROFILE_NAME],
        "reader_judge_model": chat["model"],
        "reader_judge_digest": MODEL_DIGEST,
        "reader_judge_endpoint": chat["endpoint"],
        "reasoning_effort": chat["reasoning_effort"],
        "max_output_tokens": 512,
        "reader_attempts_max": 2 * selected_count,
        "judge_attempts_max": 2 * selected_count,
        "generation_attempts_max": 4 * selected_count,
        "loaded_context_length": 16384,
    }
    if heldout:
        protocol.update(
            dataset_role="heldout",
            role_sha256=HELDOUT_ROLE_SHA256,
            category_counts=dict(HELDOUT_CATEGORY_COUNTS),
            query_policy={"categories": list(HELDOUT_CATEGORIES), "repair_evidence": False},
            reader_prompt_sha256=FACTUAL_READER_PROMPT_SHA256,
            judge_prompt_id="inline",
            judge_prompt_sha256=FACTUAL_JUDGE_PROMPT_SHA256,
            request_timeout_s=chat["timeout_seconds"],
            concurrency=chat["concurrency"],
            retries=chat["retries"],
            paid_api_calls=0,
            engine_generation_calls=0,
        )
    elif selection.is_abstention:
        protocol.update(
            judge_suite_sha256=ABSTENTION_SUITE_SHA256,
            judge_prompt_id=ABSTENTION_PROMPT_ID,
            judge_prompt_sha256=ABSTENTION_PROMPT_SHA256,
        )
    return protocol


def _qwen_identity(
    inputs: Mapping[str, Any], cache: Mapping[str, Any], protocol_id: str = QWEN_PROTOCOL_ID
) -> None:
    """Tie the named proposal and actual cache to Root's independent observations."""
    from eval_local_qwen_profile import (
        CANONICAL_FIXTURE,
        FIXTURE_SHA256,
        PROFILE_NAME,
        ROOT_VERIFIED_STACK,
        SNAPSHOT_REVISION,
        VERIFIED_STACK_SHA256,
        load_proposal,
        load_verified_stack,
        validate_cache_pins,
    )

    fixture, fixture_sha = _file_pin(inputs["fixture"], "local Qwen fixture")
    observed, observed_sha = _file_pin(inputs["verified_stack"], "Root verified stack")
    if (
        fixture != CANONICAL_FIXTURE.resolve(strict=True)
        or fixture_sha != FIXTURE_SHA256
        or observed != ROOT_VERIFIED_STACK.resolve(strict=True)
        or observed_sha != VERIFIED_STACK_SHA256
        or (
            protocol_id == QWEN_PROTOCOL_ID
            and inputs["selected_query_ids"]["sha256"]
            != "6524749fada1e587651d98a3ab925edb6528866397fb1bb7a099e6aab5734b64"
        )
        or inputs["context_metadata"]["sha256"]
        != "661d55e3f9b882e3d1861344156ee8df9a40de982a3accfb0c4557d092b09737"
    ):
        raise ValueError("selected local Qwen evidence path or pin differs")
    profile = load_proposal(fixture, expected_sha256=FIXTURE_SHA256)
    stack = load_verified_stack(observed, expected_sha256=VERIFIED_STACK_SHA256)
    if (
        cache["model_id"] != PROFILE_NAME
        or cache["revision"] != SNAPSHOT_REVISION
        or Path(cache["snapshot"]).resolve(strict=True) != profile.snapshot.resolve(strict=True)
        or cache["files"] != stack.cache_files
        or stack.snapshot != profile.snapshot
    ):
        raise ValueError("selected local Qwen cache identity differs")
    validate_cache_pins(profile.snapshot, stack.cache_files, expected_snapshot=profile.snapshot)


def _require_qwen_module_origin(tooling_root: Path) -> None:
    expected = (tooling_root / HELPER_MODULES["eval_local_qwen_profile"]).resolve(strict=True)
    loaded = sys.modules.get("eval_local_qwen_profile")
    if loaded is None:
        spec = importlib.util.find_spec("eval_local_qwen_profile")
        origin = None if spec is None else spec.origin
    else:
        origin = getattr(loaded, "__file__", None)
    if origin is None or Path(origin).resolve(strict=True) != expected:
        raise ValueError("foreign local Qwen profile helper import")


@dataclass(frozen=True, slots=True)
class EvalRuntimeBinding:
    pins_path: Path
    pins_sha256: str
    runtime_root: Path
    runtime_head: str
    runtime_inventory: dict[str, dict[str, Any]]
    runtime_inventory_sha256: str
    harness_root: Path
    harness_head: str
    harness_inventory: dict[str, dict[str, Any]]
    harness_inventory_sha256: str
    tooling_root: Path
    tooling_head: str
    helpers: dict[str, str]
    interpreter: dict[str, str]
    inputs: dict[str, dict[str, Any]]
    cache: dict[str, Any]
    effective_config_sha256: str
    context_protocol: dict[str, Any]
    review_hashes: dict[str, str]

    @property
    def source(self) -> Path:
        return self.runtime_root / "src/memspine"

    @property
    def evaluation_source(self) -> Path:
        return self.harness_root / "evals/memspine_evals"

    def identity(self) -> dict[str, Any]:
        return {
            "source_pins_sha256": self.pins_sha256,
            "runtime_root": str(self.runtime_root),
            "runtime_head": self.runtime_head,
            "runtime_inventory_sha256": self.runtime_inventory_sha256,
            "harness_root": str(self.harness_root),
            "harness_head": self.harness_head,
            "harness_inventory_sha256": self.harness_inventory_sha256,
            "tooling_head": self.tooling_head,
            "helpers": self.helpers,
            "interpreter": self.interpreter,
            "inputs": self.inputs,
            "cache": self.cache,
            "effective_config_sha256": self.effective_config_sha256,
            "context_protocol": self.context_protocol,
            "reviews": self.review_hashes,
        }

    def check_inputs(self) -> None:
        if digest(self.pins_path) != self.pins_sha256:
            raise ValueError("runtime source pins changed during execution")
        declared = json.loads(self.pins_path.read_text(encoding="utf-8"))
        for name, row in declared["reviews"].items():
            _, observed = _file_pin(row, f"{name} review evidence")
            if observed != self.review_hashes[name]:
                raise ValueError("runtime review evidence changed during execution")
        protocol_id = self.context_protocol["protocol_id"]
        # The held-out runner verifies this file after the exposure and selected preflight gates.
        for name, row in self.inputs.items():
            if name != "heldout_corpus":
                _file_pin(row, name)
        _require_reviewed_qwen_plan(declared["reviews"], self.inputs, protocol_id)
        if protocol_id in QWEN_PROTOCOL_IDS:
            if self.context_protocol != _qwen_protocol(self.inputs, protocol_id):
                raise ValueError("selected local Qwen QA protocol changed during execution")
            _qwen_identity(self.inputs, self.cache, protocol_id)
        else:
            snapshot = Path(self.cache["snapshot"]).resolve(strict=True)
            for name, row in self.cache["files"].items():
                relative = Path(name)
                path = (snapshot / relative).resolve(strict=True)
                if (
                    relative.is_absolute()
                    or ".." in relative.parts
                    or not (
                        path.is_relative_to(snapshot)
                        or path.is_relative_to(snapshot.parent.parent / "blobs")
                    )
                    or type(row["bytes"]) is not int
                    or path.stat().st_size != row["bytes"]
                    or digest(path) != row["sha256"]
                ):
                    raise ValueError(f"cached model file differs: {name}")
        for rel, expected in self.helpers.items():
            if digest(self.tooling_root / rel) != expected:
                raise ValueError(f"Tooling helper bytes differ: {rel}")

    def check_imports(self, runtime: Imports) -> dict[str, Any]:
        runtime.snapshot(
            delegated_names=frozenset(HELPER_MODULES),
            delegated_prefixes=("memspine_evals",),
        )
        result = verify_imports(runtime, self.runtime_inventory, inventory(self.runtime_root))
        for name, rel in HELPER_MODULES.items():
            module = sys.modules.get(name)
            if module is None:
                continue
            origin = getattr(module, "__file__", None)
            if not isinstance(origin, str) or not Path(origin).is_absolute():
                raise ImportAuditError(
                    f"Tooling helper has no absolute origin: {name}",
                    reason="wrong_origin",
                    name=name,
                    path=rel,
                    origin="<no __file__>" if not origin else "<relative __file__>",
                )
            try:
                path = Path(origin).resolve(strict=True)
            except (OSError, RuntimeError, ValueError) as exc:
                raise ImportAuditError(
                    f"Tooling helper file missing: {name}",
                    reason="missing_file",
                    name=name,
                    path=rel,
                    origin="<missing absolute __file__>",
                ) from exc
            expected = (self.tooling_root / rel).resolve(strict=True)
            if path != expected:
                raise ImportAuditError(
                    f"foreign Tooling helper import: {name}",
                    reason="wrong_origin",
                    name=name,
                    path=rel,
                    origin="<foreign absolute __file__>",
                )
            if rel not in self.helpers or digest(path) != self.helpers[rel]:
                raise ImportAuditError(
                    f"foreign Tooling helper import: {name}",
                    reason="hash_or_inventory_mismatch",
                    name=name,
                    path=rel,
                )
        for name, module in tuple(sys.modules.items()):
            if name != "memspine_evals" and not name.startswith("memspine_evals."):
                continue
            origin = getattr(module, "__file__", None)
            if not isinstance(origin, str) or not Path(origin).is_absolute():
                raise ImportAuditError(
                    f"evaluation module has no absolute origin: {name}",
                    reason="wrong_origin",
                    name=name,
                    origin="<no __file__>" if not origin else "<relative __file__>",
                )
            try:
                path = Path(origin).resolve(strict=True)
            except (OSError, RuntimeError, ValueError) as exc:
                raise ImportAuditError(
                    f"evaluation module file missing: {name}",
                    reason="missing_file",
                    name=name,
                    origin="<missing absolute __file__>",
                ) from exc
            if not path.is_relative_to(self.evaluation_source):
                raise ImportAuditError(
                    f"foreign evaluation import: {name}",
                    reason="wrong_origin",
                    name=name,
                    origin="<foreign absolute __file__>",
                )
            rel = path.relative_to(self.harness_root).as_posix()
            if (
                rel not in self.harness_inventory
                or digest(path) != self.harness_inventory[rel]["sha256"]
            ):
                raise ImportAuditError(
                    f"unreviewed evaluation import: {name}",
                    reason="hash_or_inventory_mismatch",
                    name=name,
                    path=rel,
                )
        for name, module in tuple(sys.modules.items()):
            origin = getattr(module, "__file__", None)
            if not origin:
                continue
            try:
                rel = Path(origin).resolve(strict=True).relative_to(self.tooling_root).as_posix()
            except (OSError, ValueError):
                continue
            if rel.startswith("scripts/verification/") and (
                rel not in self.helpers or digest(self.tooling_root / rel) != self.helpers[rel]
            ):
                raise ImportAuditError(
                    f"unreviewed Tooling import: {name}",
                    reason="hash_or_inventory_mismatch",
                    name=name,
                    path=rel,
                )
        return result


def load_runtime_binding(
    source_pins: Path,
    *,
    expected_pins_sha256: str,
    expected_head: str,
    expected_inventory_sha256: str,
    expected_bridge_sha256: str | None = None,
) -> EvalRuntimeBinding:
    """Validate Root's independently supplied exact pins before project import."""
    path = source_pins.resolve(strict=True)
    if not expected_pins_sha256 or digest(path) != expected_pins_sha256:
        raise ValueError("source pins differ from Root supplied SHA-256")
    row = _fields(
        json.loads(path.read_text(encoding="utf-8")),
        {
            "kind",
            "runtime",
            "harness",
            "tooling",
            "interpreter",
            "inputs",
            "cache",
            "effective_config_sha256",
            "context_protocol",
            "reviews",
        },
        "runtime binding",
    )
    if row["kind"] != KIND:
        raise ValueError("unapproved runtime binding proposal")
    runtime_root, runtime_head, runtime_inventory = _tree(row["runtime"], "runtime", "src/memspine")
    harness_root, harness_head, harness_inventory = _tree(
        row["harness"], "harness", "evals/memspine_evals"
    )
    if (
        runtime_head != expected_head
        or inventory_digest(runtime_inventory) != expected_inventory_sha256
    ):
        raise ValueError("runtime differs from separately declared HEAD or inventory")
    tooling = _fields(row["tooling"], {"root", "head", "helpers"}, "tooling")
    tooling_root = Path(tooling["root"]).resolve(strict=True)
    if (
        tooling_root != Path(__file__).resolve().parents[2]
        or _git(tooling_root, "rev-parse", "HEAD") != tooling["head"]
    ):
        raise ValueError("Tooling root or HEAD differs")
    protocol = row["context_protocol"]
    if not isinstance(protocol, dict):
        raise ValueError("memory evaluation context protocol invalid")
    protocol_id = protocol.get("protocol_id")
    is_qwen = protocol_id in QWEN_PROTOCOL_IDS
    helpers = tooling["helpers"]
    required_helpers = HELPERS if is_qwen else BGE_HELPERS
    if not isinstance(helpers, dict) or set(helpers) != set(required_helpers):
        raise ValueError("Tooling helper pin map incomplete")
    for rel, expected in helpers.items():
        target = (tooling_root / rel).resolve(strict=True)
        if not target.is_relative_to(tooling_root) or digest(target) != expected:
            raise ValueError("Tooling helper pin differs")
    interpreter = _fields(
        row["interpreter"], {"path", "sha256", "version", "venv_config_sha256"}, "interpreter"
    )
    python = Path(interpreter["path"]).resolve(strict=True)
    if (
        python != Path(sys.executable).resolve(strict=True)
        or digest(python) != interpreter["sha256"]
        or digest(python.parents[1] / "pyvenv.cfg") != interpreter["venv_config_sha256"]
        or subprocess.check_output([str(python), "--version"], text=True).strip()
        != interpreter["version"]
    ):
        raise ValueError("interpreter or virtual environment differs")
    input_names = QWEN_DATA_NAMES if is_qwen else DATA_NAMES
    if protocol_id == FULL_DEV_QWEN_PROTOCOL_ID:
        input_names = FULL_DEV_QWEN_DATA_NAMES
    elif protocol_id == ABSTENTION_QWEN_PROTOCOL_ID:
        input_names = ABSTENTION_QWEN_DATA_NAMES
    elif protocol_id == HELDOUT_QWEN_PROTOCOL_ID:
        input_names = HELDOUT_QWEN_DATA_NAMES
        if isinstance(row["inputs"], dict):
            continuation_names = tuple(
                name for name in HELDOUT_CONTINUATION_INPUTS if name in row["inputs"]
            )
            if len(continuation_names) > 1:
                raise ValueError("multiple live held-out continuation controls")
            input_names = (*input_names, *continuation_names)
    inputs = _fields(row["inputs"], set(input_names), "inputs")
    for name, pin in inputs.items():
        if name != "heldout_corpus":
            _file_pin(pin, name)
    cache = _fields(row["cache"], {"snapshot", "model_id", "revision", "files"}, "cache")
    snapshot = Path(cache["snapshot"]).resolve(strict=True)
    if (
        snapshot.name != cache["revision"]
        or not isinstance(cache["files"], dict)
        or not cache["files"]
    ):
        raise ValueError("cache catalogue or revision pin invalid")
    for name, pin in cache["files"].items():
        _fields(pin, {"sha256", "bytes"}, f"cache {name}")
    reviews = _reviewed_runtime(runtime_root, runtime_head, row["reviews"])
    _require_reviewed_qwen_plan(row["reviews"], inputs, protocol_id)
    bridge_path, _ = _file_pin(inputs["historical_harness_bridge"], "historical harness bridge")
    if is_qwen:
        if (
            not expected_bridge_sha256
            or inputs["historical_harness_bridge"]["sha256"] != expected_bridge_sha256
        ):
            raise ValueError("reviewed evaluation delta bridge differs from independent SHA")
        _require_qwen_module_origin(tooling_root)
        _reviewed_delta_bridge(
            bridge_path,
            runtime_root,
            runtime_head,
            inventory_digest(runtime_inventory),
            harness_inventory,
            row["reviews"],
            reviews,
        )
        if protocol != _qwen_protocol(inputs, protocol["protocol_id"]):
            raise ValueError("selected local Qwen QA protocol pin invalid")
        _require_qwen_module_origin(tooling_root)
    else:
        bridge = json.loads(bridge_path.read_text(encoding="utf-8"))
        if (
            bridge.get("kind") != "ROOT_HISTORICAL_EVAL_HARNESS_BYTE_BRIDGE"
            or bridge.get("old_runtime_head") != "9853459fe267213cbf19e9799cab9a1a5720082a"
            or bridge.get("new_runtime_base")
            != json.loads(
                Path(row["reviews"]["source_manifest"]["path"]).read_text(encoding="utf-8")
            ).get("base_head")
            or bridge.get("new_runtime_source_manifest_sha256") != reviews["source_manifest"]
            or bridge.get("all_compared_equal") is not True
            or bridge.get("changed_paths") != []
            or type(bridge.get("python_source_files_compared")) is not int
            or bridge["python_source_files_compared"] < 1
            or any(
                item.get("old_sha256") != item.get("new_sha256")
                or harness_inventory.get(item.get("path"), {}).get("sha256")
                != item.get("new_sha256")
                for item in bridge.get("rows", [])
            )
            or len(bridge.get("rows", [])) != bridge["python_source_files_compared"]
            or {item.get("path") for item in bridge.get("rows", [])}
            != {
                name
                for name in harness_inventory
                if name.startswith("evals/") and name.endswith(".py")
            }
        ):
            raise ValueError("historical projection adapter bridge differs from reviewed source")
    if (
        not isinstance(row["effective_config_sha256"], str)
        or re.fullmatch(r"[0-9a-f]{64}", row["effective_config_sha256"]) is None
        or (
            not is_qwen
            and protocol
            != {
                "protocol_id": "c0-1-retrieval-only",
                "budget_tokens": 4096,
                "top_k": 10,
                "seed": 11,
                "max_model_calls": 0,
                "retrieval_only": True,
                "selected_item_ids": ["conv-26"],
            }
        )
    ):
        raise ValueError("effective config or retrieval protocol pin invalid")
    binding = EvalRuntimeBinding(
        path,
        expected_pins_sha256,
        runtime_root,
        runtime_head,
        runtime_inventory,
        expected_inventory_sha256,
        harness_root,
        harness_head,
        harness_inventory,
        inventory_digest(harness_inventory),
        tooling_root,
        tooling["head"],
        helpers,
        interpreter,
        inputs,
        cache,
        row["effective_config_sha256"],
        row["context_protocol"],
        reviews,
    )
    binding.check_inputs()
    return binding
