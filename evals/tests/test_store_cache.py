"""REL-08: a saved memory gives the same answers, and is not used once something changed."""

from __future__ import annotations

import ast
import dataclasses
from pathlib import Path
from typing import Any

import pytest
from memspine_evals import store_cache
from memspine_evals.contracts import EvalItem, Query, Turn
from memspine_evals.store_cache import READ_ONLY, StoreCache
from memspine_evals.systems.memspine_system import MemspineSystem

import memspine

ROOT = Path(str(memspine.__file__)).parent
CONFIG: dict[str, Any] = {
    "model": {"embedding": {"provider": "hash", "settings": {}}},
    "write": {"window_async": False},
    "storage": {
        "records": {"provider": "sqlite", "settings": {"path": "tempdir", "busy_timeout_s": 5.0}}
    },
}
SAID = ("I live in Porto.", "I work at Acme.", "The red kite broke.", "I moved to Lisbon.")
ITEM = EvalItem(
    item_id="x",
    history=tuple(
        Turn(f"t{n}", "s1", "Ravi", text, f"2024-03-0{n + 1}T10:00:00")
        for n, text in enumerate(SAID)
    ),
    queries=tuple(
        Query(query_id=f"q{n}", text=text, gold="")
        for n, text in enumerate(("Where does Ravi live?", "What broke?", "Where does Ravi work?"))
    ),
)


async def _run(cache: Path | None, item: EvalItem = ITEM, **config: Any) -> tuple[bool, list[Any]]:
    system = MemspineSystem(
        config={**CONFIG, **config}, as_app=True, store_cache=str(cache) if cache else None
    )
    system.declare_item(item)
    await system.reset(item.item_id)
    try:
        for turn in item.history:
            await system.insert(turn)
        await system.build()
        found = [await system.query(q.text, 4096, 10) for q in item.queries]
        return system._store_hit, [
            (f.text, [(e.turn_id in system._origin.values(), e.score) for e in f.evidence])
            for f in found
        ]
    finally:
        await system.close()


async def test_built_saved_and_uncached_memories_answer_the_same(tmp_path: Path) -> None:
    plain = await _run(None)
    built = await _run(tmp_path)
    reused = await _run(tmp_path)
    assert (plain[0], built[0], reused[0]) == (False, False, True)
    assert plain[1] == built[1] == reused[1]
    assert "Lisbon" in reused[1][0][0]


async def test_a_change_builds_the_memory_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _run(tmp_path)
    first = dataclasses.replace(ITEM.history[0], text="I live in Rome.")
    other = dataclasses.replace(ITEM, history=(first, *ITEM.history[1:]))
    assert not (await _run(tmp_path, other))[0]
    assert not (await _run(tmp_path, write={"window_async": False, "window_max_turns": 2}))[0]
    monkeypatch.setattr(store_cache, "writing_code_hash", lambda: "changed")
    assert not (await _run(tmp_path))[0]


async def test_questions_between_messages_never_use_a_saved_memory(tmp_path: Path) -> None:
    early = dataclasses.replace(ITEM.queries[0], after_turn="t1")
    item = dataclasses.replace(ITEM, queries=(early,))
    await _run(tmp_path, item)
    assert not (await _run(tmp_path, item))[0]
    kept = [p for p in tmp_path.iterdir() if p.name != "live"]
    assert len(kept) == 1  # to compare the stored facts


def test_a_file_in_use_for_a_moment_does_not_lose_the_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    store.mkdir()
    (store / "m.db").write_bytes(b"x")
    rename, tries = Path.rename, []

    def busy(self: Path, target: Path) -> Path:
        tries.append(target)
        if len(tries) < 3:
            raise PermissionError("in use")
        return rename(self, target)

    monkeypatch.setattr(Path, "rename", busy)
    cache = StoreCache(tmp_path / "cache")
    cache.save("a", store, {})
    assert [p.name for p in cache.root.iterdir()] == ["a"]


def test_the_oldest_memories_go_first(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    (store / "m.db").write_bytes(b"x" * 1000)
    cache = StoreCache(tmp_path / "cache", max_bytes=2500)
    for key in ("a", "b", "c"):
        cache.save(key, store, {})
    assert sorted(p.name for p in cache.root.iterdir()) == ["b", "c"]


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names |= {node.module, *(f"{node.module}.{a.name}" for a in node.names)}
    return names


def test_nothing_that_writes_memory_imports_the_read_only_files() -> None:
    """``api/`` holds the whole engine, so its questions side may import them."""
    closed = {f"memspine.{p.removesuffix('.py').rstrip('/').replace('/', '.')}" for p in READ_ONLY}
    assert all((ROOT / p).exists() for p in READ_ONLY)
    wrong = []
    for path in ROOT.rglob("*.py"):
        name = path.relative_to(ROOT).as_posix()
        if name.startswith((*READ_ONLY, "read/", "api/")) or name.endswith("__init__.py"):
            continue
        hit = {i for i in _imports(path) for c in closed if i == c or i.startswith(f"{c}.")}
        wrong += [(name, i) for i in sorted(hit)]
    assert wrong == []
