"""Canonical public message identity across retries, source clocks and replay."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from memspine import Engine


def _engine(path: Path) -> Engine:
    return Engine(
        template="core",
        dotenv_path=None,
        deployment={"id": "rm49-message-identity"},
        storage={"records": {"provider": "sqlite", "settings": {"path": str(path)}}},
        model={"embedding": {"provider": "hash", "settings": {"dim": 64}}},
        memories={"episodic": {"enabled": True}},
    )


async def test_message_identity_clock_retry_and_erasure_survive_reopen(tmp_path: Path) -> None:
    path = tmp_path / "messages.sqlite"
    eng = _engine(path)
    await eng.start()
    try:
        aware = {
            "message_id": "m-aware",
            "role": "user",
            "sender": {"id": "mira", "kind": "human"},
            "content": "The calibration started at dawn.",
            "created_at": "2026-11-16T09:00:00+05:30",
            "provenance": {"origin": "raw_message", "assertion_owner_id": "mira"},
        }
        civil = {
            "message_id": "m-civil",
            "role": "assistant",
            "sender": {"id": "agent-1", "kind": "agent"},
            "content": "I will inspect the calibration notes.",
            "created_at": "2026-11-16T09:05:00",
            "reply_to": "m-aware",
        }
        first = await eng.ingest_messages([aware], namespace="owner", session_id="s49")
        reply = await eng.ingest_messages([civil], namespace="owner", session_id="s49")
        assert len(first) == len(reply) == 1
        assert first[0].valid_from == datetime(2026, 11, 16, 3, 30, tzinfo=UTC)
        assert first[0].source.message is not None
        assert first[0].source.message["message_id"] == "m-aware"
        assert first[0].source.message["sender"] == {"id": "mira", "kind": "human"}
        assert first[0].source.message["source_provenance"]["origin"] == "raw_message"
        assert first[0].source.message["source_provenance"]["sender_id"] == "mira"
        assert first[0].source.message["source_provenance"]["assertion_owner_id"] == "mira"
        assert first[0].source.message["source_provenance"]["trust_tier"] is None
        assert reply[0].source.message is not None
        assert reply[0].source.message["reply_to"] == "m-aware"
        assert reply[0].source.message["session_id"] == "s49"
        # ADR-102: a time without a zone is read as +00:00, and the record says so
        clock = reply[0].source.message["source_clock"]
        assert clock["precision"] == "instant" and clock["timezone_origin"] == "default"
        assert reply[0].source_at == datetime(2026, 11, 16, 9, 5, tzinfo=UTC)
        before_retry = len(await eng._require_started().read_events())
        assert [
            r.record_id
            for r in await eng.ingest_messages([aware], namespace="owner", session_id="s49")
        ] == [first[0].record_id]
        assert len(await eng._require_started().read_events()) == before_retry
        with pytest.raises(ValueError, match="changed content"):
            await eng.ingest_messages(
                [aware | {"content": "Conflicting revision"}], namespace="owner", session_id="s49"
            )
        assert len(await eng._require_started().read_events()) == before_retry
        assert await eng.retrieve("foreign", "episodic") == []
        await eng.rebuild()
    finally:
        await eng.stop()

    eng = _engine(path)
    await eng.start()
    try:
        timeline = await eng.timeline("owner")
        assert [r.record_id for r in timeline] == [first[0].record_id, reply[0].record_id]
        reopened_aware = await eng.get_record(first[0].record_id, "owner")
        reopened_civil = await eng.get_record(reply[0].record_id, "owner")
        assert reopened_aware is not None and reopened_civil is not None
        assert reopened_aware.valid_from == datetime(2026, 11, 16, 3, 30, tzinfo=UTC)
        assert reopened_aware.source.message is not None
        assert reopened_aware.source.message["message_id"] == "m-aware"
        assert reopened_aware.source.message["sender"] == {"id": "mira", "kind": "human"}
        provenance = reopened_aware.source.message["source_provenance"]
        assert (
            provenance["origin"],
            provenance["sender_id"],
            provenance["assertion_owner_id"],
            provenance["trust_tier"],
        ) == ("raw_message", "mira", "mira", None)
        assert reopened_aware.source.message["source_clock"]["precision"] == "instant"
        assert reopened_aware.source.message["source_clock"]["timezone_origin"] == "source"
        assert reopened_civil.source.message is not None
        assert reopened_civil.source.message["message_id"] == "m-civil"
        assert reopened_civil.source.message["sender"] == {"id": "agent-1", "kind": "agent"}
        assert reopened_civil.source.message["reply_to"] == "m-aware"
        assert reopened_civil.source.message["session_id"] == "s49"
        assert reopened_civil.source.message["source_clock"] == clock
        assert reopened_civil.source_at == reply[0].source_at
        before_retry = len(await eng._require_started().read_events())
        assert [
            r.record_id
            for r in await eng.ingest_messages([aware], namespace="owner", session_id="s49")
        ] == [first[0].record_id]
        assert [
            r.record_id
            for r in await eng.ingest_messages([civil], namespace="owner", session_id="s49")
        ] == [reply[0].record_id]
        assert len(await eng._require_started().read_events()) == before_retry
        await eng.forget(first[0].record_id, namespace="owner", hard=True)
        await eng.rebuild()
        assert first[0].record_id not in {r.record_id for r in await eng.timeline("owner")}
        with pytest.raises(ValueError, match="erased message"):
            await eng.ingest_messages([aware], namespace="owner", session_id="s49")
    finally:
        await eng.stop()
