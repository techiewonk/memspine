"""Pure candidate-import controls with invented modules and file origins."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts/verification"))
from temporal_compat.evidence import EvidenceError, Imports, digest, verify_imports


def _candidate(tmp_path: Path) -> tuple[Path, Path, dict[str, dict[str, Any]]]:
    root = tmp_path / "candidate"
    own = root / "src/memspine/__init__.py"
    own.parent.mkdir(parents=True)
    own.write_text("# invented candidate\n", encoding="utf-8")
    rel = own.relative_to(root).as_posix()
    return root, own, {rel: {"sha256": digest(own), "bytes": own.stat().st_size}}


def test_external_relative_and_stdin_origins_do_not_become_candidate_files(
    tmp_path: Path,
) -> None:
    root, own, rows = _candidate(tmp_path)
    # A real basename collision in the working tree must not reclassify torch.ops.
    (root / "_ops.py").write_text("# unrelated invented file\n", encoding="utf-8")
    observed = {
        "memspine": SimpleNamespace(__file__=str(own)),
        "torch.ops": SimpleNamespace(__file__="_ops.py"),
        "torch.classes": SimpleNamespace(__file__="_classes.py"),
        "__main__": SimpleNamespace(__file__="<stdin>"),
        "__mp_main__": SimpleNamespace(__file__="<stdin>"),
    }
    audit = Imports(root)
    audit.snapshot(observed)
    assert audit.missing == {}
    assert audit.wrong_origins == {}
    assert set(audit.modules) == {"memspine"}
    assert verify_imports(audit, rows, rows)["actual_memspine_modules"] == 1


@pytest.mark.parametrize(
    ("name", "origin"),
    [
        ("memspine", "src/memspine/__init__.py"),
        ("memspine", None),
    ],
)
def test_owned_relative_or_missing_origin_is_rejected(
    tmp_path: Path, name: str, origin: str | None
) -> None:
    root, own, _ = _candidate(tmp_path)
    observed = {"memspine": SimpleNamespace(__file__=str(own))}
    observed[name] = SimpleNamespace(__file__=origin)
    with pytest.raises(EvidenceError) as caught:
        Imports(root).snapshot(observed)
    assert caught.value.diagnostic is not None
    assert caught.value.diagnostic["reason"] == "wrong_origin"
    assert name in {row["name"] for row in caught.value.diagnostic["modules"]}


def test_foreign_owned_origin_is_rejected(tmp_path: Path) -> None:
    root, _, _ = _candidate(tmp_path)
    foreign = tmp_path / "foreign/__init__.py"
    foreign.parent.mkdir()
    foreign.write_text("# invented foreign package\n")
    with pytest.raises(EvidenceError) as caught:
        Imports(root).snapshot({"memspine": SimpleNamespace(__file__=str(foreign))})
    assert caught.value.diagnostic is not None
    assert caught.value.diagnostic["modules"][0]["name"] == "memspine"


def test_dormant_candidate_helper_name_does_not_claim_external_origin(tmp_path: Path) -> None:
    root, own, _ = _candidate(tmp_path)
    helper = root / "scripts/verification/eval_memory_runner.py"
    helper.parent.mkdir(parents=True)
    helper.write_text("# invented helper\n")
    foreign = tmp_path / "foreign/eval_memory_runner.py"
    foreign.parent.mkdir()
    foreign.write_text("# invented foreign helper\n")
    audit = Imports(root)
    audit.snapshot(
        {
            "memspine": SimpleNamespace(__file__=str(own)),
            "eval_memory_runner": SimpleNamespace(__file__=str(foreign)),
        }
    )
    assert set(audit.modules) == {"memspine"}
    assert audit.wrong_origins == {}


@pytest.mark.parametrize("change", ["delete", "drift"])
def test_owned_file_disappearance_or_hash_drift_stays_fatal(tmp_path: Path, change: str) -> None:
    root, own, before = _candidate(tmp_path)
    audit = Imports(root)
    audit.snapshot({"memspine": SimpleNamespace(__file__=str(own))})
    if change == "delete":
        own.unlink()
    else:
        own.write_text("# altered invented candidate\n")
    with pytest.raises(EvidenceError) as caught:
        verify_imports(audit, before, before)
    assert caught.value.diagnostic is not None
    assert caught.value.diagnostic["reason"] == "hash_or_inventory_mismatch"
    assert caught.value.diagnostic["modules"][0]["name"] == "memspine"


def test_zero_owned_imports_stays_fatal(tmp_path: Path) -> None:
    root, _, _ = _candidate(tmp_path)
    audit = Imports(root)
    audit.snapshot({"torch.ops": SimpleNamespace(__file__="_ops.py")})
    with pytest.raises(EvidenceError) as caught:
        verify_imports(audit, {}, {})
    assert caught.value.diagnostic == {"reason": "zero_memspine_imports", "modules": []}
