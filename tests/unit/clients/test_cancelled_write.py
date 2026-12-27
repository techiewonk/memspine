"""A write that is cancelled between two statements must not leave the database locked."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import aiosqlite
import pytest

from memspine.clients.sqlite.connector import SQLiteClient, SQLiteSpec


def _locked(path: Path) -> bool:
    other = sqlite3.connect(path, timeout=0.1, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        other.execute("ROLLBACK")
    except sqlite3.OperationalError:
        return True
    finally:
        other.close()
    return False


@pytest.mark.parametrize("again", [False, True])
async def test_a_cancelled_write_frees_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, again: bool
) -> None:
    """The cancelled SELECT has a row nobody read; ``again``: a second cancel hits the rollback."""
    path = tmp_path / "m.db"
    client = SQLiteClient(SQLiteSpec(path=str(path), busy_timeout_s=0.5))
    await client.open()
    async with client.engine.begin() as conn:
        await conn.exec_driver_sql("CREATE TABLE t (a)")
        await conn.exec_driver_sql("INSERT INTO t VALUES (1), (2)")
    run: Any = aiosqlite.Connection._execute
    stopped: list[str] = []

    async def cancel_after(self: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
        name = getattr(fn, "__name__", "")
        result = await run(self, fn, *args, **kwargs)
        if (args and args[0] == "SELECT a FROM t") or (again and stopped and name == "rollback"):
            stopped.append(name)
            raise asyncio.CancelledError
        return result

    kept: list[BaseException] = []  # a logged or stored error keeps the statement alive
    with monkeypatch.context() as patch:
        patch.setattr(aiosqlite.Connection, "_execute", cancel_after)
        try:
            async with client.engine.begin() as conn:
                await conn.exec_driver_sql("BEGIN IMMEDIATE")
                await conn.exec_driver_sql("SELECT a FROM t")
        except asyncio.CancelledError as exc:
            kept.append(exc)
    assert kept
    assert stopped[0] == "execute"
    assert not _locked(path)
    async with client.engine.begin() as conn:
        await conn.exec_driver_sql("INSERT INTO t VALUES (3)")
    await client.close()
