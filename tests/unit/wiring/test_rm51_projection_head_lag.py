"""RM-51: a committed source transition must fence marker append before row projection."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

import memspine
from memspine import Engine
from memspine.config.schema import MemspineConfig
from memspine.exceptions import StorageError
from memspine.services.llm.base import LLMRouter
from memspine.services.storage.sqlite.schema import (
    memory_events,
    memory_records,
    records_projection_state,
)
from memspine.store.events import EventKind, MemoryEvent


async def _engine(
    monkeypatch: pytest.MonkeyPatch, path: Path, *, resolver: bool, rolling: bool
) -> Engine:
    async def router(
        config: MemspineConfig, hooks: object = None, wiring: object = None
    ) -> LLMRouter:
        return LLMRouter({})

    monkeypatch.setattr("memspine.runtime.container.build_llm_router", router)
    eng = Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": "rm51-head-lag"},
        storage={"records": {"provider": "sqlite", "settings": {"path": str(path)}}},
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={
            "episodic": {"enabled": True},
            "semantic": {"enabled": True},
            "associative": {"enabled": True, "policies": {"entity_nodes": True}},
        },
        write={
            "online_extractor": True,
            "window_extract": "facts",
            "window_async": False,
            "window_max_turns": 1,
            "window_idle_s": 0.0,
            "resolver": resolver,
        },
        workers={"outbox": False},
        **({"event_log": {"mode": "rolling", "retention_days": 30}} if rolling else {}),
    )
    await eng.start()
    return eng


@pytest.mark.parametrize("rolling", [False, True])
async def test_inline_marker_guard_rejects_committed_unprojected_quarantine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rolling: bool
) -> None:
    path = tmp_path / "head-lag.db"
    writer = await _engine(monkeypatch, path, resolver=True, rolling=rolling)
    reader: Engine | None = None
    release = asyncio.Event()
    quarantine_task: asyncio.Task[Any] | None = None
    try:
        assert writer._windows is not None
        # Start the second client before the accepted inline intent exists;
        # normal startup recovery must not consume this test's pending work.
        reader = await _engine(monkeypatch, path, resolver=False, rolling=rolling)

        async def fail_projection(*args: Any, **kwargs: Any) -> int:
            raise RuntimeError("hold accepted inline intent before projection")

        writer._windows._resolver.project_inline_claim = fail_projection
        raw_records = await writer.ingest_messages(
            [
                {
                    "message_id": "head-lag-source",
                    "role": "user",
                    "sender": {"id": "Mira"},
                    "content": "I work for Acme.",
                    "created_at": "2026-10-24T10:00:00+00:00",
                }
            ],
            namespace="a",
            session_id="s1",
            conversation_id="s1",
        )
        with pytest.raises(RuntimeError, match="hold accepted inline intent"):
            await writer.flush_windows("a")
        assert len(raw_records) == 1
        raw = raw_records[0]
        claims = await writer._require_started().list_records("a", "semantic")
        assert len(claims) == 1
        intent = claims[0].fingerprint.envelope["extras"]["resolver_projection_inline"]
        assert intent["raw_sources"][0][1:4] == [
            raw.record_id,
            raw.version,
            raw.content_fingerprint,
        ]
        assert not [
            event
            for event in await writer._require_started().read_events(after_seq=0, limit=1000)
            if event.actor == "resolver_projection"
        ]

        assert reader._windows is not None
        committed = asyncio.Event()
        storage = writer._require_started()
        append = storage.append_event

        async def pause_after_commit(event: MemoryEvent) -> MemoryEvent:
            result = await append(event)
            if (
                event.kind is EventKind.DECAY_TRANSITION
                and event.payload.get("record_id") == raw.record_id
                and event.payload.get("set", {}).get("quarantined") is True
            ):
                committed.set()
                await release.wait()
            return result

        monkeypatch.setattr(storage, "append_event", pause_after_commit)
        quarantine_task = asyncio.create_task(writer.quarantine(raw.record_id, namespace="a"))
        await asyncio.wait_for(committed.wait(), timeout=10)
        assert reader._sql is not None
        async with reader._sql.engine.connect() as conn:
            head = await conn.scalar(select(func.max(memory_events.c.seq)))
            cursor = await conn.scalar(select(records_projection_state.c.cursor))
            old = (
                await conn.execute(
                    select(
                        memory_records.c.version,
                        memory_records.c.content_fingerprint,
                        memory_records.c.status,
                        memory_records.c.quarantined,
                    ).where(memory_records.c.record_id == raw.record_id)
                )
            ).one()
        assert isinstance(head, int) and isinstance(cursor, int) and head > cursor
        assert (old.version, old.content_fingerprint, old.status, old.quarantined) == (
            raw.version,
            raw.content_fingerprint,
            "activated",
            False,
        )
        if rolling:
            await reader._require_started().prune_events(datetime.now(UTC) + timedelta(days=1))
            retained = await reader._require_started().read_events(after_seq=cursor, limit=1000)
            assert any(
                event.kind is EventKind.DECAY_TRANSITION
                and event.payload.get("record_id") == raw.record_id
                for event in retained
            )
        assert reader._windows is not None
        outcome = "accepted"
        error = None
        try:
            await reader._windows.recover_inline_resolver("a")
        except (StorageError, ValueError) as exc:
            outcome = "rejected"
            error = f"{type(exc).__name__}: {exc}"
        after_guard = await reader._require_started().read_events(after_seq=0, limit=1000)
        appended_markers = [event for event in after_guard if event.actor == "resolver_projection"]
        observed = {
            "python_module": str(memspine.__file__),
            "raw_id": raw.record_id,
            "raw_version": raw.version,
            "raw_hash": raw.content_fingerprint,
            "committed_head": head,
            "certified_records_cursor": cursor,
            "projected_raw": {
                "version": old.version,
                "hash": old.content_fingerprint,
                "status": old.status,
                "quarantined": old.quarantined,
            },
            "guard_outcome": outcome,
            "guard_error": error,
            "rolling": rolling,
            "postguard_head": max(event.seq or 0 for event in after_guard),
            "appended_marker_ids": [event.event_id for event in appended_markers],
        }
        if artifact := os.environ.get("RM51_HEAD_LAG_ARTIFACT"):
            Path(artifact).write_text(json.dumps(observed, indent=2) + "\n", encoding="utf-8")
        assert outcome == "rejected", observed
    finally:
        release.set()
        if quarantine_task is not None:
            await asyncio.wait_for(quarantine_task, timeout=10)
        if reader is not None:
            await reader.stop()
        await writer.stop()
