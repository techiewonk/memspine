"""Exercise RM-165 test controls across the real pytest autouse fixture lifecycle."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCALE = ROOT / "tests" / "integration" / "test_rm165_graph_rebuild_scale.py"
SELECTORS = {
    "calibration": "test_supervised_thousand_event_rebuild_calibration",
    "full": "test_scale_public_rebuild_from_canonical_source",
}
GUARD = """\
import json
import os
from pathlib import Path
import socket
import subprocess
from unittest.mock import patch
import pytest

state = {"collected": [], "intercepts": 0, "native_calls": 0, "body_calls": 0}
patches = []

def blocked(*args, **kwargs):
    state["native_calls"] += 1
    raise AssertionError("native entry blocked")

def pytest_collection_modifyitems(items):
    for item in items:
        if item.nodeid.endswith("::test_supervised_thousand_event_rebuild_calibration") or item.nodeid.endswith("::test_scale_public_rebuild_from_canonical_source"):
            state["collected"].append(item.nodeid)
            item.module._small_module = blocked

def pytest_collection_finish(session):
    guard = patch.object(subprocess, "Popen", blocked)
    guard.start()
    patches.append(guard)

@pytest.hookimpl(tryfirst=True)
def pytest_fixture_setup(fixturedef, request):
    if fixturedef.argname == "scale_evidence":
        state["env_at_evidence_setup"] = {key: os.environ.get(key) for key in (
            "MEMSPINE_EVENT_LOG__MODE", "MEMSPINE_TEST_RM165_EVIDENCE_DIR",
            "MEMSPINE_TEST_RM165_PRIOR_MANIFEST", "MEMSPINE_TEST_RM165_ACCEPTANCE",
            "MEMSPINE_TEST_RM165_CALIBRATE", "MEMSPINE_TEST_RM165_SCALE")}
        return None
    if fixturedef.argname != "scale_scratch":
        return None
    state["intercepts"] += 1
    guard = patch.object(socket.socket, "connect", blocked)
    guard.start()
    patches.append(guard)
    evidence = request.getfixturevalue("scale_evidence")
    state["run"] = str(evidence.run)
    state["profile"] = evidence.profile
    state["prior_entries"] = len(evidence.provenance)
    sentinel = object()
    fixturedef.cached_result = (sentinel, fixturedef.cache_key(request), None)
    return sentinel

def pytest_runtest_call(item):
    state["body_calls"] += 1
    raise AssertionError("test body blocked")

def pytest_sessionfinish(session, exitstatus):
    for guard in reversed(patches):
        guard.stop()
    state["exit"] = int(exitstatus)
    if "run" in state:
        run = Path(state["run"])
        manifest = run / "manifest.json"
        state["manifest_exists"] = manifest.is_file()
        if manifest.is_file():
            data = json.loads(manifest.read_text(encoding="utf-8"))
            state["manifest_profile"] = data.get("profile")
            state["manifest_prior_entries"] = len(data.get("prior_provenance", {}))
            state["manifest_artifacts"] = sorted(data.get("artifact_hashes", {}))
            state["events"] = [json.loads(line)["kind"] for line in (run / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    Path(os.environ["RM165_LIFECYCLE_GUARD_OUT"]).write_text(json.dumps(state), encoding="utf-8")
"""


def _prior_archive(parent: Path) -> Path:
    archive = parent / "archive"
    copy = archive / "source" / "tests" / "integration" / SCALE.name
    copy.parent.mkdir(parents=True)
    source = SCALE.read_bytes()
    copy.write_bytes(source)
    manifest = archive / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "kind": "historical_source_and_evidence_preservation_not_acceptance",
                "artifacts": [],
                "frozen_source": {
                    "tests/integration/test_rm165_graph_rebuild_scale.py": hashlib.sha256(
                        source
                    ).hexdigest()
                },
            }
        ),
        encoding="utf-8",
    )
    return manifest


def _session(parent: Path, profile: str, controls: dict[str, str]) -> tuple[int, dict, str]:
    parent.mkdir()
    evidence = parent / "evidence"
    evidence.mkdir()
    (parent / "rm165_lifecycle_guard.py").write_text(GUARD, encoding="utf-8")
    result = parent / "guard.json"
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("MEMSPINE_RM165_") and not key.startswith("MEMSPINE_TEST_RM165_")
    }
    env.update(controls)
    env["MEMSPINE_EVENT_LOG__MODE"] = "must-be-scrubbed"
    env["RM165_LIFECYCLE_GUARD_OUT"] = str(result)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(
        (str(parent), str(ROOT / "src"), str(ROOT), str(ROOT / "tests" / "integration"))
    )
    command = [
        sys.executable,
        "-B",
        "-m",
        "pytest",
        "-q",
        "-o",
        "addopts=",
        "--disable-warnings",
        "-p",
        "no:cacheprovider",
        "-p",
        "no:deepeval",
        "-p",
        "rm165_lifecycle_guard",
        "--setup-only",
        f"tests/integration/{SCALE.name}::{SELECTORS[profile]}",
    ]
    completed = subprocess.run(
        command, cwd=ROOT, env=env, capture_output=True, text=True, check=False
    )
    return (
        completed.returncode,
        json.loads(result.read_text(encoding="utf-8")),
        completed.stdout + completed.stderr,
    )


@pytest.mark.skipif(
    sys.platform != "win32", reason="RM-165 native selector uses Windows event loop policy"
)
def test_rm165_controls_survive_real_autouse_lifecycle(tmp_path: Path) -> None:
    prior = _prior_archive(tmp_path)
    for profile, flag in (("calibration", "CALIBRATE"), ("full", "SCALE")):
        parent = tmp_path / profile
        code, state, output = _session(
            parent,
            profile,
            {
                "MEMSPINE_TEST_RM165_EVIDENCE_DIR": str(parent / "evidence"),
                "MEMSPINE_TEST_RM165_PRIOR_MANIFEST": str(prior),
                "MEMSPINE_TEST_RM165_ACCEPTANCE": "1",
                f"MEMSPINE_TEST_RM165_{flag}": "1",
            },
        )
        assert code == 0, output
        assert state["collected"] and state["intercepts"] == 1
        assert state["native_calls"] == state["body_calls"] == 0
        assert state["env_at_evidence_setup"]["MEMSPINE_EVENT_LOG__MODE"] is None
        assert state["env_at_evidence_setup"][f"MEMSPINE_TEST_RM165_{flag}"] == "1"
        assert Path(state["run"]).is_relative_to(parent / "evidence")
        assert state["profile"] == state["manifest_profile"] == profile
        assert state["manifest_exists"] and state["manifest_artifacts"] == ["events.jsonl"]
        assert state["events"] == ["run_opened"]
        assert state["prior_entries"] == state["manifest_prior_entries"] == 2

    parent = tmp_path / "missing-prior"
    code, state, output = _session(
        parent,
        "calibration",
        {
            "MEMSPINE_TEST_RM165_EVIDENCE_DIR": str(parent / "evidence"),
            "MEMSPINE_TEST_RM165_ACCEPTANCE": "1",
            "MEMSPINE_TEST_RM165_CALIBRATE": "1",
        },
    )
    assert code == 1 and "requires MEMSPINE_TEST_RM165_PRIOR_MANIFEST" in output
    assert state["env_at_evidence_setup"]["MEMSPINE_EVENT_LOG__MODE"] is None
    assert state["intercepts"] == state["native_calls"] == state["body_calls"] == 0
    assert not list((parent / "evidence").iterdir())

    parent = tmp_path / "old-only"
    code, state, output = _session(
        parent,
        "calibration",
        {
            "MEMSPINE_RM165_EVIDENCE_DIR": str(parent / "evidence"),
            "MEMSPINE_RM165_PRIOR_MANIFEST": str(prior),
            "MEMSPINE_RM165_ACCEPTANCE": "1",
            "MEMSPINE_RM165_CALIBRATE": "1",
        },
    )
    assert code == 0 and "1 skipped" in output
    assert state["intercepts"] == state["native_calls"] == state["body_calls"] == 0
    assert not list((parent / "evidence").iterdir())
