"""Process-death fixture for the real SQLite maintenance recovery test."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

EOF_EXIT_CODE = 0xE156


def await_owned_go(bootstrap: Path, database: Path) -> None:
    """Block before any application import until the parent retains our handle."""
    bootstrap.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "executable": sys.executable,
                "script": str(Path(__file__).resolve()),
                "database": str(database.resolve()),
                "shutdown_exit_code": EOF_EXIT_CODE,
            }
        ),
        encoding="utf-8",
    )
    if os.read(sys.stdin.fileno(), 1) != b"G":
        os._exit(EOF_EXIT_CODE)


async def main(
    path: Path,
    barrier: Path,
    reset_flag: Path,
    graph_on: bool,
    bootstrap: Path,
    engine_class: Any,
) -> None:
    stage = bootstrap.with_suffix(".stage")
    engine = engine_class(
        template="core",
        dotenv_path=None,
        storage={"records": {"provider": "sqlite", "settings": {"path": str(path)}}},
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"semantic": {"enabled": True}, "associative": {"enabled": graph_on}},
    )
    stage.write_text("Engine constructed", encoding="utf-8")
    await engine.start()
    stage.write_text("Engine started", encoding="utf-8")
    await engine.write("A durable crash recovery needle", entity="Crash")
    stage.write_text("source seeded", encoding="utf-8")
    gate = engine._maintenance_gate
    assert gate is not None
    ready = [asyncio.Event(), asyncio.Event()]
    never = asyncio.Event()

    async def old_holder(kind: str, index: int) -> None:
        async with gate.hold(kind):  # type: ignore[arg-type]
            ready[index].set()
            await never.wait()

    readers = [
        asyncio.create_task(old_holder("read", 0)),
        asyncio.create_task(old_holder("mutation", 1)),
    ]
    await asyncio.gather(*(event.wait() for event in ready))
    for projector in engine._projectors:
        original = projector.reset

        async def marked_reset(original_reset=original):
            reset_flag.write_text("reset entered", encoding="utf-8")
            await original_reset()

        projector.reset = marked_reset
    rebuild = asyncio.create_task(engine.rebuild())
    for _ in range(300):
        inventory = None
        try:
            inventory = await gate.port.recovery_inventory(gate.deployment_id)
        except Exception:
            pass
        if inventory is not None and inventory.state == "exclusive" and len(inventory.holders) == 3:
            break
        await asyncio.sleep(0.02)
    else:
        raise RuntimeError("real rebuild did not enter exclusive drain")
    assert not rebuild.done() and not reset_flag.exists()
    own_src = Path(__file__).resolve().parents[2] / "src"
    modules = {
        name: str(Path(module.__file__).resolve())
        for name, module in sorted(sys.modules.items())
        if (name == "memspine" or name.startswith("memspine."))
        and getattr(module, "__file__", None)
    }
    mismatches = [
        name
        for name, module_path in modules.items()
        if not Path(module_path).is_relative_to(own_src)
    ]
    barrier.write_text(
        json.dumps(
            {
                "engine_source": str(Path(sys.modules[engine_class.__module__].__file__).resolve()),
                "pid": os.getpid(),
                "executable": sys.executable,
                "module_paths": modules,
                "import_mismatches": mismatches,
                "state": inventory.state,
                "kinds": sorted(holder.kind for holder in inventory.holders),
                "deployment": inventory.deployment_id,
            }
        ),
        encoding="utf-8",
    )
    await never.wait()
    await asyncio.gather(*readers, rebuild)


if __name__ == "__main__":
    await_owned_go(Path(sys.argv[5]), Path(sys.argv[1]))
    if os.environ.get("RM55_TEST_CHILD_HANG_BEFORE_ENGINE") == "1":
        Path(sys.argv[5]).with_suffix(".stage").write_text(
            "injected pre-Engine hang", encoding="utf-8"
        )
        while True:
            time.sleep(1)
    if os.environ.get("RM55_TEST_CHILD_FAIL_BEFORE_ENGINE") == "1":
        raise RuntimeError("injected pre-Engine startup failure")
    stage = Path(sys.argv[5]).with_suffix(".stage")
    stage.write_text("importing Engine", encoding="utf-8")
    from memspine import Engine

    stage.write_text("Engine imported", encoding="utf-8")
    asyncio.run(
        main(
            Path(sys.argv[1]),
            Path(sys.argv[2]),
            Path(sys.argv[3]),
            sys.argv[4] == "1",
            Path(sys.argv[5]),
            Engine,
        )
    )
