"""Run and attest the frozen RM-152 Mongo process-kill candidate gate."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from pymongo import MongoClient
from test_rm152_crash_process import (
    MAIN,
    PYTHON,
    ROOT,
    _close_handle,
    _kill_runtime,
    _owned,
    _owned_descendant,
    _runtime_handle,
)

FILES = (
    ROOT / "tests" / "integration" / "test_rm152_crash_process.py",
    ROOT / "tests" / "integration" / "rm152_crash_worker.py",
    Path(__file__),
)
SCENARIOS = {
    "intake_accept",
    "intake_prefix",
    "outbox_claim",
    "outbox_authorize",
    "outbox_effect_complete",
    "outbox_rollback",
    "noncrash_controls",
    "negative_cleanup",
}
CRASH_SCENARIOS = SCENARIOS - {"noncrash_controls", "negative_cleanup"}


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            value.update(block)
    return value.hexdigest()


def inventory(expected: dict[str, str]) -> dict[str, str]:
    return {name: digest(ROOT / name) for name in expected}


def junit_counts(path: Path) -> dict[str, int]:
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    return {
        key: sum(int(s.attrib.get(key, "0")) for s in suites)
        for key in ("tests", "failures", "errors", "skipped")
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--candidate-label", required=True)
    args = parser.parse_args()
    manifest_path = args.manifest.resolve(strict=True)
    baseline_path = args.baseline.resolve(strict=True)
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    assert Path(baseline["manifest"]).resolve(strict=True) == manifest_path
    assert Path(baseline["worktree"]).resolve(strict=True) == ROOT.resolve(strict=True)
    manifest_sha = digest(manifest_path)
    assert manifest_sha == baseline["manifest_sha256"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected: dict[str, str] = manifest["source_test_dep_hashes"]
    assert len(expected) == baseline["inventory_verified"]
    before = inventory(expected)
    assert before == expected, "frozen v3 source inventory differs before run"
    helper_before = {str(p.relative_to(ROOT)).replace("\\", "/"): digest(p) for p in FILES}
    output = args.out.resolve()
    output.mkdir(parents=True, exist_ok=False)
    os.environ["MEMSPINE_TEST_OWNED_STACK_ROOT"] = str(MAIN)
    identity, url = _owned()
    env = os.environ.copy()
    env.update(
        {
            "PYTHONPATH": str(ROOT / "src"),
            "MEMSPINE_TEST_MONGO_OWNED": "1",
            "MEMSPINE_TEST_OWNED_STACK_ROOT": str(MAIN),
            "RM152_CRASH_EVIDENCE_DIR": str(output),
        }
    )
    env.pop("RM152_CRASH_DEBUG", None)
    command = [
        str(PYTHON),
        "-m",
        "pytest",
        "-q",
        "tests/integration/test_rm152_crash_process.py",
        "--tb=short",
        f"--junitxml={output / 'junit.xml'}",
    ]
    start = time.time()
    with (output / "pytest.log").open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            command,
            cwd=ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            exit_code = process.wait(timeout=480)
        except subprocess.TimeoutExpired:
            # The venv launcher may be a shim. On timeout, terminate only the
            # exact pytest child of our Popen after checking its command line.
            descendant = _owned_descendant(process, ("pytest", "test_rm152_crash_process.py"))
            if descendant is not None:
                handle = _runtime_handle(descendant)
                try:
                    _kill_runtime(descendant, process.pid, process, handle)
                finally:
                    _close_handle(handle)
            elif process.poll() is None:
                process.kill()
                process.wait(timeout=10)
            exit_code = -1
    end = time.time()
    after = inventory(expected)
    helper_after = {str(p.relative_to(ROOT)).replace("\\", "/"): digest(p) for p in FILES}
    receipts = [
        json.loads(p.read_text(encoding="utf-8")) for p in sorted(output.glob("rm152_crash_*.json"))
    ]
    names = {row["scenario"] for row in receipts}
    assert names == SCENARIOS
    assert before == after == expected and helper_before == helper_after
    assert all(not audit["mismatches"] for row in receipts for audit in row["child_imports"])
    expected_audits = {
        "intake_accept": 3,
        "intake_prefix": 3,
        "outbox_claim": 2,
        "outbox_authorize": 2,
        "outbox_effect_complete": 2,
        "outbox_rollback": 2,
        "noncrash_controls": 3,
        "negative_cleanup": 2,
    }
    assert all(len(row["child_imports"]) == expected_audits[row["scenario"]] for row in receipts)
    assert all(
        row["kill"] and row["kill"]["runtime_exit"] == 0xE152
        for row in receipts
        if row["scenario"] in CRASH_SCENARIOS
    )
    negative = next(row for row in receipts if row["scenario"] == "negative_cleanup")
    assert len(negative["exceptional_cleanup"]) == 4
    assert all(item["runtime_exit"] == 0xE152 for item in negative["exceptional_cleanup"])
    assert _owned()[0] == identity
    with MongoClient(url, serverSelectionTimeoutMS=10000) as client:
        remaining = set(client.list_database_names())
    assert all(
        row["database"] not in remaining and row["database"] + "_owner" not in remaining
        for row in receipts
    )
    counts = junit_counts(output / "junit.xml")
    result: dict[str, Any] = {
        "label": args.candidate_label,
        "manifest_sha256": manifest_sha,
        "manifest": str(manifest_path),
        "baseline": str(baseline_path),
        "head": manifest["head"],
        "interpreter": str(PYTHON),
        "worktree": str(ROOT),
        "command": command,
        "owned_stack_identity": identity,
        "started_epoch_s": start,
        "ended_epoch_s": end,
        "duration_s": end - start,
        "exit_code": exit_code,
        "junit_counts": counts,
        "source_inventory_count": len(expected),
        "source_inventory_exact_before_after": before == after == expected,
        "test_helper_sha256": helper_before,
        "scenario_names": sorted(names),
        "child_import_audits": sum(len(row["child_imports"]) for row in receipts),
        "independent_boundary_receipts": len(receipts),
        "database_cleanup_verified": True,
        "artifacts": {p.name: digest(p) for p in sorted(output.iterdir()) if p.is_file()},
    }
    (output / "receipt.json").write_text(
        json.dumps(result, indent=2, default=str) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                key: result[key]
                for key in (
                    "exit_code",
                    "junit_counts",
                    "source_inventory_exact_before_after",
                    "child_import_audits",
                    "independent_boundary_receipts",
                    "database_cleanup_verified",
                )
            },
            indent=2,
        )
    )
    return (
        0
        if exit_code == 0 and counts == {"tests": 8, "failures": 0, "errors": 0, "skipped": 0}
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
