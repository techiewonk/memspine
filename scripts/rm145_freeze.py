"""Freeze exact checkout bytes to a new ignored review directory.

Candidate modules are read as source files, never imported or executed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path, PurePosixPath


def _git(root: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=root, stderr=subprocess.PIPE)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _unsafe_link(path: Path) -> bool:
    """Find symlinks and Windows junctions, including dangling links."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _no_links(path: Path) -> None:
    for part in (path, *path.parents):
        if _unsafe_link(part):
            raise ValueError(f"symlink or junction path: {part}")


def _root(raw: str | None) -> Path:
    supplied = Path(raw) if raw is not None else Path(__file__).resolve().parents[1]
    _no_links(supplied.absolute())
    if not supplied.is_dir():
        raise ValueError("source root is not a directory")
    root = supplied.resolve(strict=True)
    top = Path(_git(root, "rev-parse", "--show-toplevel").decode("utf-8").strip()).resolve()
    if root != top:
        raise ValueError("source root must be the exact Git checkout root")
    return root


def _safe_name(name: str) -> PurePosixPath:
    if (
        not name
        or "\\" in name
        or ":" in name
        or name.startswith("/")
        or any(part in ("", ".", "..") for part in name.split("/"))
    ):
        raise ValueError(f"unsafe Git path: {name!r}")
    path = PurePosixPath(name)
    if path.is_absolute() or path.as_posix() != name:
        raise ValueError(f"unsafe Git path: {name!r}")
    return path


def _output(root: Path, raw: str) -> tuple[Path, str]:
    requested = Path(raw)
    components = raw.replace("\\", "/").split("/")
    drive = requested.drive
    if (
        not raw
        or ".." in components
        or "." in components
        or (drive and not requested.is_absolute())
        or ":" in raw[len(drive) :]
    ):
        raise ValueError("output path may not traverse")
    candidate = requested if requested.is_absolute() else root / requested
    _no_links(candidate.absolute())
    if os.path.lexists(candidate):
        raise ValueError("output already exists")
    if not candidate.parent.is_dir():
        raise ValueError("output parent must already exist")
    output = candidate.resolve(strict=False)
    results = root / "tests" / "verification-results"
    try:
        relative = output.relative_to(results).as_posix()
    except ValueError as exc:
        raise ValueError("output must be under this checkout's results tree") from exc
    if relative in ("", "."):
        raise ValueError("output must be a strict results descendant")
    output_rel = output.relative_to(root).as_posix()
    for target in (output.parent.relative_to(root).as_posix(), output_rel):
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", "--no-index", "--", target],
            cwd=root,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        if ignored.returncode != 0:
            raise ValueError("output must be in a Git-ignored subtree")
    return output, output_rel


def _paths(raw: bytes) -> list[str]:
    if raw and not raw.endswith(b"\0"):
        raise ValueError("malformed Git path list")
    return [_safe_name(item.decode("utf-8")).as_posix() for item in raw.split(b"\0") if item]


def _status(raw: bytes) -> list[str]:
    """Parse porcelain -z, rejecting renames/copies with their extra NUL field."""
    if raw and not raw.endswith(b"\0"):
        raise ValueError("malformed Git status")
    changed: list[str] = []
    for item in raw.split(b"\0"):
        if not item:
            continue
        if len(item) < 4 or item[2:3] != b" ":
            raise ValueError("malformed Git status")
        xy = item[:2].decode("ascii")
        if xy != "??" and (any(char not in " MA" for char in xy) or xy == "  "):
            raise ValueError(f"unsupported Git status: {xy!r}")
        changed.append(_safe_name(item[3:].decode("utf-8")).as_posix())
    return sorted(set(changed))


def _index_modes(root: Path) -> None:
    for item in _git(root, "ls-files", "--stage", "-z").split(b"\0"):
        if not item:
            continue
        try:
            metadata, raw_name = item.split(b"\t", 1)
            mode, _, stage = metadata.split(b" ", 2)
            _safe_name(raw_name.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("malformed Git index") from exc
        if mode not in (b"100644", b"100755") or stage != b"0":
            raise ValueError("unsupported Git index mode or unresolved stage")


def _file(root: Path, name: str) -> Path:
    path = root.joinpath(*_safe_name(name).parts)
    _no_links(path)
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError as exc:
        raise ValueError(f"missing source file: {name}") from exc
    if not stat.S_ISREG(mode):
        raise ValueError(f"source is not a regular file: {name}")
    return path


def _capture(
    root: Path,
) -> tuple[dict[str, str], dict[str, bytes], bytes, bytes, bytes, str, str]:
    head = _git(root, "rev-parse", "HEAD").decode("ascii").strip()
    branch = _git(root, "branch", "--show-current").decode("utf-8").strip()
    inventory_raw = _git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
    status_raw = _git(root, "status", "--porcelain=v1", "--untracked-files=all", "-z")
    _index_modes(root)
    inventory = sorted(set(_paths(inventory_raw)))
    changed = _status(status_raw)
    if not set(changed).issubset(inventory):
        raise ValueError("changed path absent from source inventory")
    hashes: dict[str, str] = {}
    copies: dict[str, bytes] = {}
    changed_set = set(changed)
    for name in inventory:
        data = _file(root, name).read_bytes()
        hashes[name] = _sha(data)
        if name in changed_set:
            copies[name] = data
    patch = _git(root, "diff", "HEAD", "--binary")
    return hashes, copies, patch, status_raw, inventory_raw, head, branch


def _provenance(root: Path) -> dict[str, str]:
    sources = {
        "memspine": "src/memspine/__init__.py",
        "entity_pin": "src/memspine/store/entity_pin.py",
        "entity_resolution": "src/memspine/store/entity_resolution.py",
    }
    return {key: str(_file(root, name)) for key, name in sources.items()}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, help="fresh ignored results directory")
    parser.add_argument("--source-root", help="exact Git checkout root")
    args = parser.parse_args(argv)
    try:
        root = _root(args.source_root)
        output, output_rel = _output(root, args.output)
        hashes, copies, patch, status, inventory, head, branch = _capture(root)
        provenance = _provenance(root)
        changed = sorted(copies)
        rows = [
            {"path": name, "sha256": hashes[name], "raw_copy": f"source-snapshot/{name}.raw"}
            for name in changed
        ]
        manifest = {
            "source_root": str(root),
            "base_head": head,
            "branch": branch,
            "excluded_output_subtree": output_rel + "/",
            "python_executable": sys.executable,
            "provenance_method": "source_paths_not_runtime_import",
            "import_provenance": provenance,
            "source_file_count": len(hashes),
            "source_sha256": hashes,
            "changed_paths": changed,
            "changed_sha256": {name: hashes[name] for name in changed},
            "changed_snapshots": "source-snapshot/<changed path>.raw",
            "changed": rows,
            "tracked_diff": "changes.patch",
        }
        encoded = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
        output.mkdir(exist_ok=False)  # exclusive claim after all input validation
        for row in rows:
            target = output.joinpath(*PurePosixPath(row["raw_copy"]).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as handle:
                handle.write(copies[row["path"]])
        with (output / "changes.patch").open("xb") as handle:
            handle.write(patch)
        if (
            _git(root, "rev-parse", "HEAD").decode("ascii").strip() != head
            or _git(root, "status", "--porcelain=v1", "--untracked-files=all", "-z") != status
            or _git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
            != inventory
            or _git(root, "diff", "HEAD", "--binary") != patch
            or any(_sha(_file(root, name).read_bytes()) != value for name, value in hashes.items())
        ):
            raise ValueError("source changed during freeze; incomplete output has no manifest")
        with (output / "source-manifest.json").open("xb") as handle:
            handle.write(encoded)
    except (OSError, UnicodeError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"rm145_freeze: {exc}", file=sys.stderr)
        return 2
    print(f"Frozen {len(changed)} changed paths and {len(hashes)} source files in {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
