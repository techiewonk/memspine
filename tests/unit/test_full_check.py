"""scripts/full_check.py: no test file can be left out of the full check (RM-217)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location("full_check", _ROOT / "scripts/full_check.py")
assert _SPEC is not None and _SPEC.loader is not None
_CHECK = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_CHECK)


def test_every_test_folder_is_included_and_saved_evidence_is_not() -> None:
    found = _CHECK.test_files(_ROOT)
    folders = {p.relative_to(_ROOT / "tests").parts[0] for p in found["tests"]}
    assert {"unit", "scenarios", "integration", "combinations", "e2e", "golden"} <= folders
    assert _CHECK.EVIDENCE_DIR not in folders
    assert found["evals"]


def test_groups_keep_every_file_once(tmp_path: Path) -> None:
    files = []
    for number, size in enumerate((5, 50, 5, 5, 40)):
        files.append(tmp_path / f"test_{number}.py")
        files[-1].write_text("#" * size)
    packed = _CHECK.groups(files, limit=30)
    assert sorted(p for g in packed for p in g) == files
    assert packed[0] == [files[1]]


def test_a_run_that_ended_early_has_no_counts() -> None:
    assert _CHECK.counts("....  [100%]\n12 passed, 3 skipped in 4.05s\n") == {
        "passed": 12,
        "skipped": 3,
    }
    assert _CHECK.counts("....  [ 50%]\n") == {}


def test_every_source_file_is_in_git() -> None:
    assert _CHECK.untracked_code(_ROOT) == []


def test_failed_names_are_read_from_the_summary() -> None:
    text = (
        "FAILED tests\\unit\\test_a.py::test_x[a b] - AssertionError: no\n"
        "ERROR tests/integration/test_b.py - ModuleNotFoundError: x\n"
        "FAILED tests/unit/test_c.py::test_y\n"
    )
    assert _CHECK.failures(text) == [
        "tests/integration/test_b.py",
        "tests/unit/test_a.py::test_x[a b]",
        "tests/unit/test_c.py::test_y",
    ]
