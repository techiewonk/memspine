"""RM145 review freezer: real Git inputs, exact bytes, and exclusive outputs."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest

FREEZER = Path(__file__).resolve().parents[2] / "scripts" / "rm145_freeze.py"
RESULTS = Path("tests/verification-results/run")


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root).decode("utf-8").strip()


def _repo(path: Path) -> Path:
    path.mkdir()
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "review@example.invalid")
    _git(path, "config", "user.name", "Review Fixture")
    for name in (
        "src/memspine/__init__.py",
        "src/memspine/store/entity_pin.py",
        "src/memspine/store/entity_resolution.py",
        "tests/verification-results/conftest.py",
        "notes.txt",
    ):
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"original\n")
    (path / ".gitignore").write_text("tests/verification-results/run/\n", encoding="utf-8")
    (path / RESULTS).mkdir(parents=True)
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "baseline")
    return path


def _run(
    root: Path, output: str | Path, *, source_root: Path | None = None
) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-B", str(FREEZER), "--output", str(output)]
    command.extend(["--source-root", str(source_root or root)])
    return subprocess.run(command, cwd=root, capture_output=True, text=True, check=False)


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree_hashes(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): _hash(p) for p in root.rglob("*") if p.is_file()}


def _manifest(root: Path, child: str) -> dict[str, Any]:
    return cast(
        dict[str, Any], json.loads((root / RESULTS / child / "source-manifest.json").read_text())
    )


def test_fresh_cli_freeze_has_exact_standard_and_rich_bytes(tmp_path: Path) -> None:
    root = _repo(tmp_path / "fresh repo")
    (root / "notes.txt").write_bytes(b"changed\r\n\xff\x00")
    staged = root / "docs" / "caf\u00e9 name.txt"
    staged.parent.mkdir()
    staged.write_bytes(b"staged\r\n\x80")
    _git(root, "add", staged.relative_to(root).as_posix())
    (root / "untracked space.bin").write_bytes(b"\x00\xff\r\n")
    result = _run(root, RESULTS / "first")
    assert result.returncode == 0, result.stderr
    manifest = _manifest(root, "first")
    assert manifest["source_root"] == str(root.resolve())
    assert manifest["base_head"] == _git(root, "rev-parse", "HEAD")
    assert manifest["provenance_method"] == "source_paths_not_runtime_import"
    assert "tests/verification-results/conftest.py" in manifest["source_sha256"]
    assert sorted(manifest["changed_paths"]) == [
        "docs/caf\u00e9 name.txt",
        "notes.txt",
        "untracked space.bin",
    ]
    patch = (root / RESULTS / "first" / "changes.patch").read_text(encoding="latin-1")
    assert "new file mode 100644" in patch and "docs/caf" in patch
    rows = manifest["changed"]
    assert [row["path"] for row in rows] == manifest["changed_paths"]
    for row in rows:
        raw = row["raw_copy"]
        assert raw.endswith(".raw") and not Path(raw).is_absolute()
        copy = (root / RESULTS / "first" / raw).resolve()
        assert copy.is_relative_to((root / RESULTS / "first").resolve())
        assert copy.read_bytes() == (root / row["path"]).read_bytes()
        assert _hash(copy) == row["sha256"] == manifest["changed_sha256"][row["path"]]
    listed = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=root
    )
    assert set(manifest["source_sha256"]) == {
        name.decode("utf-8") for name in listed.split(b"\0") if name
    }
    assert manifest["source_file_count"] == len(manifest["source_sha256"])
    assert all(path.suffix != ".py" for path in (root / RESULTS / "first").rglob("*.raw"))


def test_repeated_or_existing_output_never_changes_first_freeze(tmp_path: Path) -> None:
    root = _repo(tmp_path / "repeat")
    first = root / RESULTS / "first"
    assert _run(root, RESULTS / "first").returncode == 0
    before = _tree_hashes(first)
    assert _run(root, RESULTS / "first").returncode == 2
    assert _tree_hashes(first) == before
    (root / RESULTS / "empty").mkdir()
    assert _run(root, RESULTS / "empty").returncode == 2
    existing = root / RESULTS / "file"
    existing.write_bytes(b"keep")
    assert _run(root, RESULTS / "file").returncode == 2
    assert existing.read_bytes() == b"keep"
    assert _run(root, RESULTS / "second").returncode == 0
    assert _tree_hashes(first) == before


def test_paths_source_root_and_links_fail_before_any_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path / "invalid")
    outside = tmp_path / "outside-new"
    invalid = [
        RESULTS / ".." / "escape",
        Path("tests/verification-results"),
        Path("tests/verification-results/not-ignored"),
        RESULTS / "file:ads",
        Path("C:drive-relative"),
        outside,
    ]
    for output in invalid:
        result = _run(root, output)
        assert result.returncode == 2, (output, result.stdout)
    assert not outside.exists()
    assert not (root / "tests/verification-results/not-ignored").exists()
    assert not (root / RESULTS / "escape").exists()
    assert _run(root, RESULTS / "wrong-root", source_root=root / "src").returncode == 2
    assert not (root / RESULTS / "wrong-root").exists()
    linked = root / RESULTS / "linked"
    try:
        linked.symlink_to(tmp_path / "missing-target", target_is_directory=True)
    except OSError:
        # Exercise the same public main with a simulated reparse-point result.
        spec = importlib.util.spec_from_file_location("rm145_freeze_test", FREEZER)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        original = module._unsafe_link
        monkeypatch.setattr(module, "_unsafe_link", lambda path: path == linked or original(path))
        assert (
            module.main(["--output", str(RESULTS / "linked" / "new"), "--source-root", str(root)])
            == 2
        )
        assert not (linked / "new").exists()
        monkeypatch.setattr(
            module, "_unsafe_link", lambda path: path == root / "notes.txt" or original(path)
        )
        assert (
            module.main(["--output", str(RESULTS / "symlink-source"), "--source-root", str(root)])
            == 2
        )
        assert not (root / RESULTS / "symlink-source").exists()
        return
    assert _run(root, RESULTS / "linked" / "new").returncode == 2
    assert _run(root, RESULTS / "linked").returncode == 2
    assert not (tmp_path / "missing-target").exists()
    assert _run(root, RESULTS / "source-link", source_root=linked).returncode == 2
    source_link = root / "source-link.txt"
    source_link.symlink_to(root / "notes.txt")
    assert _run(root, RESULTS / "symlink-source").returncode == 2
    assert not (root / RESULTS / "symlink-source").exists()


def test_deleted_renamed_and_unsupported_git_statuses_refuse(tmp_path: Path) -> None:
    deleted = _repo(tmp_path / "deleted")
    (deleted / "notes.txt").unlink()
    assert _run(deleted, RESULTS / "deleted-output").returncode == 2
    assert not (deleted / RESULTS / "deleted-output").exists()
    renamed = _repo(tmp_path / "renamed")
    _git(renamed, "mv", "notes.txt", "renamed.txt")
    assert _run(renamed, RESULTS / "renamed-output").returncode == 2
    assert not (renamed / RESULTS / "renamed-output").exists()
    spec = importlib.util.spec_from_file_location("rm145_freeze_status_test", FREEZER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for status in (b"UU conflict\0", b" T type\0", b"R  new\0old\0", b"bad", b"?? ../escape\0"):
        with pytest.raises(ValueError):
            module._status(status)
    for name in ("../escape", "/absolute", "C:drive", "file:ads", "a//b"):
        with pytest.raises(ValueError):
            module._safe_name(name)


def test_new_freeze_reflects_new_source_without_changing_old_one(tmp_path: Path) -> None:
    root = _repo(tmp_path / "immutable")
    (root / "notes.txt").write_bytes(b"first\r\n")
    assert _run(root, RESULTS / "one").returncode == 0
    first = root / RESULTS / "one"
    old = _tree_hashes(first)
    old_manifest = _hash(first / "source-manifest.json")
    (root / "notes.txt").write_bytes(b"second\x00\xff")
    assert _run(root, RESULTS / "two").returncode == 0
    new = root / RESULTS / "two"
    assert _tree_hashes(first) == old
    assert _hash(first / "source-manifest.json") == old_manifest
    assert (first / "source-snapshot/notes.txt.raw").read_bytes() == b"first\r\n"
    assert (new / "source-snapshot/notes.txt.raw").read_bytes() == b"second\x00\xff"
    assert (
        _manifest(root, "one")["changed_sha256"]["notes.txt"]
        != _manifest(root, "two")["changed_sha256"]["notes.txt"]
    )
