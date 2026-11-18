"""Portable, pinned paths and source evidence for the exact Temporal gate."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import subprocess
from typing import Any

TOOLS = pathlib.Path(__file__).resolve().parent
SELECTORS = (
    "tests/integration/test_temporal_resonate_recovery.py::test_temporal_engine_cycle_persists_across_engine_reopen",
    "tests/integration/test_temporal_resonate_recovery.py::test_temporal_engine_outbox_activity_drains_reopened_namespace",
)


def digest(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inventory(root: pathlib.Path) -> dict[str, dict[str, Any]]:
    raw = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=root
    )
    rows: dict[str, dict[str, Any]] = {}
    for item in raw.split(b"\0"):
        if item:
            rel = os.fsdecode(item).replace("\\", "/")
            target = root / rel
            if target.is_file():
                rows[rel] = {"sha256": digest(target), "bytes": target.stat().st_size}
    return dict(sorted(rows.items()))


def inventory_digest(rows: dict[str, dict[str, Any]]) -> str:
    return hashlib.sha256(
        json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def script_hashes() -> dict[str, str]:
    return {p.name: digest(p) for p in sorted(TOOLS.glob("*.py"))}


def test_hashes() -> dict[str, str]:
    tests = TOOLS.parents[2] / "tests" / "verification" / "temporal_compat"
    return {p.name: digest(p) for p in sorted(tests.glob("*.py"))}


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser()
    result.add_argument("--candidate-root", type=pathlib.Path, required=True)
    result.add_argument("--output-dir", type=pathlib.Path, required=True)
    result.add_argument("--source-pins", type=pathlib.Path, required=True)
    result.add_argument("--expected-pins-sha256", required=True)
    return result


def load_plan(args: argparse.Namespace) -> tuple[pathlib.Path, pathlib.Path, dict[str, Any]]:
    root = args.candidate_root.resolve(strict=True)
    out = args.output_dir.resolve()
    pins_path = args.source_pins.resolve(strict=True)
    if digest(pins_path) != args.expected_pins_sha256:
        raise RuntimeError("source pins differ from reviewed SHA-256")
    pins = json.loads(pins_path.read_text(encoding="utf8"))
    if pins.get("kind") != "RM52_TEMPORAL_COMPAT_V4":
        raise RuntimeError("wrong v4 source pins")
    if pins.get("scripts") != script_hashes():
        raise RuntimeError("verification scripts differ from source pins")
    if pins.get("offline_tests") != test_hashes():
        raise RuntimeError("offline controls differ from source pins")
    if pins.get("recipe_sha256") != digest(TOOLS / "README.md"):
        raise RuntimeError("verification recipe differs from source pins")
    if (
        pins.get("candidate_head")
        != subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    ):
        raise RuntimeError("candidate HEAD differs from source pins")
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=root).strip():
        raise RuntimeError("candidate is not clean")
    if pins.get("candidate_inventory_sha256") != inventory_digest(inventory(root)):
        raise RuntimeError("candidate raw inventory differs from source pins")
    if out.is_relative_to(root):
        raise RuntimeError("output directory must be outside candidate")
    if not out.is_relative_to(TOOLS.parents[2] / "tests" / "verification-results"):
        raise RuntimeError("output directory must be in dedicated tooling results")
    if pins_path.is_relative_to(root):
        raise RuntimeError("source pins must be outside candidate")
    return root, out, pins


def ensure_run_environment(root: pathlib.Path, out: pathlib.Path, pins: dict[str, Any]) -> None:
    os.environ["RM52_GATE_CANDIDATE_ROOT"] = str(root)
    os.environ["RM52_GATE_OUTPUT_DIR"] = str(out)
    os.environ["MEMSPINE_TEST_TEMPORAL_ADDRESS"] = pins["temporal_address"]
    os.environ["MEMSPINE_TEST_TEMPORAL_NAMESPACE"] = pins["temporal_namespace"]
