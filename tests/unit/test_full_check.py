"""scripts/full_check.py: no test file can be left out of the full check (RM-217)."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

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


def test_a_run_that_drops_tests_is_noticed() -> None:
    """``pytest.exit(returncode=0)`` in a test ends the run with exit code 0."""
    assert _CHECK.lost_tests("collected 5 items\n\n== 2 passed in 0.10s ==\n") == 3
    whole = "collected 9 items / 2 deselected / 1 skipped / 7 selected\n\n"
    assert _CHECK.lost_tests(whole + "= 6 passed, 2 skipped, 2 deselected in 1.0s =\n") == 0
    assert _CHECK.lost_tests(whole + "= 5 passed, 2 skipped, 2 deselected in 1.0s =\n") == 1


def test_a_run_uses_this_checkout_and_no_personal_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k nothing")
    monkeypatch.setenv("PYTHONPATH", "elsewhere")
    show = "import os, memspine; print(os.environ.get('PYTEST_ADDOPTS'), memspine.__file__)"
    code, text = _CHECK._run([sys.executable, "-c", show], tmp_path / "log.txt")
    options, source = text.split(maxsplit=1)
    assert code == 0 and options == "None"
    assert Path(source.strip()).is_relative_to(_ROOT / "src")


def test_a_new_file_that_was_never_added_is_reported(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "src").mkdir()
    (tmp_path / "src/new.py").write_text("")
    assert _CHECK.untracked_code(tmp_path, ignored=False) == ["src/new.py"]
    (tmp_path / "src/memspine").mkdir()
    (tmp_path / "src/memspine/template.yaml").write_text("")
    assert "src/memspine/template.yaml" in _CHECK.untracked_code(tmp_path, ignored=False)
    assert _CHECK.untracked_code(tmp_path) == []


def test_a_file_without_any_collected_test_is_noticed() -> None:
    here, other = "tests/unit/test_full_check.py", "tests/unit/test_docs_examples.py"
    output = "tests\\unit\\test_full_check.py ....     [ 83%]\n"  # as pytest prints it here
    assert _CHECK.silent_files(output, [here, other]) == [other]
    skipped = output + f"SKIPPED [1] {other}:3: needs a server\n"
    assert _CHECK.silent_files(skipped, [here, other]) == []
