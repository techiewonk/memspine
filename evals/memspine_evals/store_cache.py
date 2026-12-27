"""REL-08: keep a built memory and use it again while nothing that writes memory has changed.

The key covers the messages, the settings of the arm, the installed storage and model packages,
and every source file of memspine except :data:`READ_ONLY`. A test proves that no module that
writes memory imports one of those.

An engine refuses a store that was moved to another folder, so a memory with a key is always built
and opened in the same folder, ``live/<key>``, by one run at a time.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Mapping
from functools import cache
from importlib import metadata
from pathlib import Path
from typing import Any

from .contracts import EvalItem

#: files of ``src/memspine`` that only answer questions; a change in them keeps saved memories
READ_ONLY = (
    "compose/answer_check.py",
    "compose/pipeline/pack.py",
    "compose/pipeline/sections.py",
    "compose/pipeline/windows.py",
    "read/legs/",
    "read/pipeline/legs/",
    "read/pipeline/lift.py",
    "read/pipeline/gate.py",
    "read/pipeline/rerank.py",
    "read/pipeline/deep.py",
    "read/pipeline/router.py",
)
_PACKAGES = ("lancedb", "tantivy", "onnxruntime", "tokenizers", "sqlalchemy", "pydantic", "numpy")
_ORIGIN = "eval_origin.json"
MAX_BYTES = 20 * 1024**3


@cache
def writing_code_hash() -> str:
    """A hash of the memspine source, without :data:`READ_ONLY`."""
    import memspine

    root = Path(str(memspine.__file__)).parent
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root).as_posix()
        if not path.is_file() or "__pycache__" in name or name.startswith(READ_ONLY):
            continue
        digest.update(name.encode() + b"\0" + path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()


def _versions() -> dict[str, str]:
    found = {}
    for name in _PACKAGES:
        try:
            found[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            found[name] = "none"
    return found


class StoreCache:
    """Saved memories under ``root``, one folder for each key."""

    def __init__(self, root: str | Path, max_bytes: int = MAX_BYTES) -> None:
        self.root = Path(root)
        self.max_bytes = max_bytes

    def key(self, item: EvalItem, arm: Mapping[str, Any]) -> str:
        turns = [
            [t.turn_id, t.session_id, t.speaker, t.text, t.timestamp, t.meta] for t in item.history
        ]
        blob = json.dumps(
            [item.item_id, turns, arm, _versions(), writing_code_hash()],
            sort_keys=True,
            default=str,
        )
        return hashlib.sha256(blob.encode()).hexdigest()[:32]

    def claim(self, key: str, wait_s: float = 1800.0) -> tuple[Path, sqlite3.Connection]:
        """The empty folder of ``key`` and its lock. Close the lock when the engine has stopped;
        it also ends with the process."""
        live = self.root / "live"
        live.mkdir(parents=True, exist_ok=True)
        lock = sqlite3.connect(live / f"{key}.lock", timeout=wait_s, isolation_level=None)
        lock.execute("BEGIN EXCLUSIVE")
        folder = live / key
        if folder.exists():  # left by a run that was stopped
            shutil.rmtree(folder)
        folder.mkdir()
        return folder, lock

    def load(self, key: str, into: Path) -> dict[str, Any] | None:
        """Copy the saved memory into the empty folder ``into``; None when there is none."""
        saved = self.root / key
        if not (saved / _ORIGIN).is_file():
            return None
        shutil.copytree(saved, into, dirs_exist_ok=True)
        (into / _ORIGIN).unlink()
        os.utime(saved)
        found: dict[str, Any] = json.loads((saved / _ORIGIN).read_text(encoding="utf-8"))
        return found

    def save(self, key: str, store: Path, origin: Mapping[str, Any]) -> None:
        """Save the folder of a stopped engine. Two runs may save the same key at once."""
        self.root.mkdir(parents=True, exist_ok=True)
        part = Path(tempfile.mkdtemp(prefix=f"part-{key}-", dir=self.root))
        shutil.copytree(store, part, dirs_exist_ok=True)
        (part / _ORIGIN).write_text(json.dumps(origin), encoding="utf-8")
        for wait_s in (0.1, 0.2, 0.5, 1.0, 2.0, 4.0, None):
            try:
                part.rename(self.root / key)
                break
            except OSError:
                if (self.root / key / _ORIGIN).is_file():  # the other run was first
                    shutil.rmtree(part, ignore_errors=True)
                    break
                if wait_s is None:
                    shutil.rmtree(part, ignore_errors=True)
                    raise
                time.sleep(wait_s)  # Windows: a scanner still has one of the new files open
        self._trim(key)

    def _trim(self, keep: str) -> None:
        """Remove the memories used longest ago until the folder is under its limit."""
        saved = [p for p in self.root.iterdir() if (p / _ORIGIN).is_file()]
        size = {p: sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) for p in saved}
        total = sum(size.values())
        for path in sorted(saved, key=lambda p: p.stat().st_mtime):
            if total <= self.max_bytes:
                return
            if path.name != keep:
                shutil.rmtree(path, ignore_errors=True)
                total -= size[path]
