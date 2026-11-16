"""RM-48 provenance through the public canonical message acceptance path."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from memspine import Engine
from memspine.ingest import source_provenance
from memspine.store.rebuild import replay_sqlite
from memspine.store.records import MemoryRecord


def _engine(path: Path) -> Engine:
    return Engine(
        template="core",
        dotenv_path=None,
        storage={
            "records": {
                "provider": "sqlite",
                "settings": {"path": str(path), "busy_timeout_s": 5.0},
            }
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"episodic": {"enabled": True}},
    )


def _message(record: MemoryRecord) -> dict[str, Any]:
    message = record.source.message
    assert message is not None
    return message


async def test_public_ingestion_routes_special_origins_and_persists_axes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    original_tool = source_provenance.tool_provenance
    original_structured = source_provenance.structured_provenance

    def tool_spy(**kwargs: Any) -> Any:
        calls.append(("tool", kwargs))
        return original_tool(**kwargs)

    def structured_spy(**kwargs: Any) -> Any:
        calls.append(("structured", kwargs))
        return original_structured(**kwargs)

    monkeypatch.setattr(source_provenance, "tool_provenance", tool_spy)
    monkeypatch.setattr(source_provenance, "structured_provenance", structured_spy)
    path = tmp_path / "provenance.db"
    eng = _engine(path)
    await eng.start()
    try:
        messages = [
            {
                "message_id": "tool-1",
                "role": "user",  # role must not decide the origin
                "content": "The tool reported a status, without proving the operation succeeded.",
                "sender": {"id": "agent-7", "kind": "agent"},
                "provenance": {
                    "origin": "tool_output",
                    "assertion_owner_id": "operator-3",
                    "asset_id": "tool-log-4",
                    "explicit_fetch": True,
                },
                "metadata": {
                    "origin": "web_page",
                    "source_origin": "email",
                    "sender_id": "forged-sender",
                    "assertion_owner_id": "forged-owner",
                    "trust_tier": "verified",
                },
            },
            {
                "message_id": "row-1",
                "role": "tool",  # role must not decide the origin
                "content": "A structured row records one observation.",
                "sender": {"id": "service-5", "kind": "service"},
                "provenance": {
                    "origin": "structured_record",
                    "asset_id": "table-9",
                },
            },
            {
                "message_id": "ordinary-1",
                "role": "tool",
                "content": "An ordinary raw message despite its role.",
                "sender": {"id": "agent-8", "kind": "agent"},
            },
        ]
        rows = await eng.ingest_messages(messages, namespace="rm48", session_id="session-1")
        assert len(rows) == 3
        assert [kind for kind, _ in calls] == ["tool", "structured"]
        assert calls[0][1] == {
            "source_id": "tool-1",
            "sender_id": "agent-7",
            "assertion_owner_id": "operator-3",
            "asset_id": "tool-log-4",
            "explicit_fetch": True,
        }
        assert calls[1][1]["assertion_owner_id"] is None
        expected = [
            ("tool_output", "tool-1", "agent-7", "operator-3", "tool-log-4", True),
            ("structured_record", "row-1", "service-5", None, "table-9", False),
            ("raw_message", "ordinary-1", "agent-8", None, None, False),
        ]
        for record, axes in zip(rows, expected, strict=True):
            provenance = _message(record)["source_provenance"]
            assert (
                tuple(
                    provenance[key]
                    for key in (
                        "origin",
                        "source_id",
                        "sender_id",
                        "assertion_owner_id",
                        "asset_id",
                        "explicit_fetch",
                    )
                )
                == axes
            )
            assert provenance["trust_tier"] is None
        assert _message(rows[0])["metadata"] == messages[0]["metadata"]
        before_events = len(await eng._require_started().read_events())
        retry = await eng.ingest_messages(messages, namespace="rm48", session_id="session-1")
        assert [r.record_id for r in retry] == [r.record_id for r in rows]
        assert len(await eng._require_started().read_events()) == before_events
        await eng.rebuild()
        for record in rows:
            loaded = await eng._require_started().get_record(record.record_id)
            assert loaded is not None
            assert _message(loaded)["source_provenance"] == _message(record)["source_provenance"]
    finally:
        await eng.stop()

    reopened = _engine(path)
    await reopened.start()
    try:
        for record in rows:
            loaded = await reopened._require_started().get_record(record.record_id)
            assert loaded is not None
            assert _message(loaded)["source_provenance"] == _message(record)["source_provenance"]
    finally:
        await reopened.stop()


@pytest.mark.parametrize(
    "bad, reason",
    [
        ({"origin": "ocr"}, "asset"),
        ({"origin": "transcript"}, "asset"),
        ({"origin": "attachment_text"}, "asset"),
        ({"origin": "web_page"}, "explicit fetch"),
        ({"origin": "unrecognised"}, "unknown source_origin"),
        ({"origin": "tool_output", "trust_tier": "verified"}, "trust_tier"),
        ({"origin": "tool_output", "explicit_fetch": "yes"}, "explicit_fetch"),
    ],
)
async def test_invalid_later_provenance_rejects_whole_batch(
    tmp_path: Path, bad: dict[str, Any], reason: str
) -> None:
    eng = _engine(tmp_path / "invalid.db")
    await eng.start()
    try:
        before_events = len(await eng._require_started().read_events())
        with pytest.raises(ValueError, match=reason):
            await eng.ingest_messages(
                [
                    {"message_id": "good", "role": "user", "content": "A valid first item."},
                    {
                        "message_id": "bad",
                        "role": "user",
                        "content": "An invalid second item.",
                        "provenance": bad,
                    },
                ],
                namespace="rm48",
                session_id="session-1",
            )
        assert await eng.list_records(namespace="rm48") == []
        assert len(await eng._require_started().read_events()) == before_events
    finally:
        await eng.stop()


async def test_ordinary_asset_and_web_origins_keep_their_explicit_links(tmp_path: Path) -> None:
    eng = _engine(tmp_path / "ordinary.db")
    await eng.start()
    try:
        rows = await eng.ingest_messages(
            [
                {
                    "message_id": "ocr-1",
                    "role": "user",
                    "content": "Text from a scan.",
                    "provenance": {"origin": "ocr", "asset_id": "scan-1"},
                },
                {
                    "message_id": "web-1",
                    "role": "user",
                    "content": "A fetched page.",
                    "provenance": {"origin": "web_page", "explicit_fetch": True},
                },
                {
                    "message_id": "email-1",
                    "role": "user",
                    "content": "An email.",
                    "provenance": {"origin": "email"},
                },
            ],
            namespace="rm48",
            session_id="session-1",
        )
        values = [_message(r)["source_provenance"] for r in rows]
        assert [(v["origin"], v["asset_id"], v["explicit_fetch"]) for v in values] == [
            ("ocr", "scan-1", False),
            ("web_page", None, True),
            ("email", None, False),
        ]
    finally:
        await eng.stop()


@pytest.mark.parametrize("origin", ["tool_output", "structured_record", "email"])
async def test_public_null_fetch_keeps_false_without_reading_metadata(
    tmp_path: Path, origin: str
) -> None:
    eng = _engine(tmp_path / f"null-fetch-{origin}.db")
    await eng.start()
    try:
        bag = {"explicit_fetch": True, "origin": "web_page", "trust_tier": "trusted"}
        (record,) = await eng.ingest_messages(
            [
                {
                    "message_id": f"null-fetch-{origin}",
                    "role": "user",
                    "content": "A source with an explicitly null fetch marker.",
                    "provenance": {"origin": origin, "explicit_fetch": None},
                    "metadata": bag,
                }
            ],
            namespace="rm48",
            session_id="session-1",
        )
        assert _message(record)["source_provenance"]["origin"] == origin
        assert _message(record)["source_provenance"]["explicit_fetch"] is False
        assert _message(record)["source_provenance"]["trust_tier"] is None
        assert _message(record)["metadata"] == bag
    finally:
        await eng.stop()


async def test_hard_forget_and_sqlite_replay_do_not_resurrect_tool_source(tmp_path: Path) -> None:
    source = tmp_path / "source.db"
    target = tmp_path / "replayed.db"
    eng = _engine(source)
    await eng.start()
    try:
        (record,) = await eng.ingest_messages(
            [
                {
                    "message_id": "tool-forget",
                    "role": "tool",
                    "content": "A tool output that must be erased.",
                    "provenance": {"origin": "tool_output"},
                }
            ],
            namespace="rm48",
            session_id="session-1",
        )
        assert _message(record)["source_provenance"]["origin"] == "tool_output"
        await eng.forget(record.record_id, namespace="rm48", hard=True)
        await eng.rebuild()
        assert await eng._require_started().get_record(record.record_id) is None
    finally:
        await eng.stop()
    result = await replay_sqlite(str(source), str(target))
    assert result.events_written == result.events_read > 0
    reopened = _engine(target)
    await reopened.start()
    try:
        assert await reopened._require_started().get_record(record.record_id) is None
        assert all(
            r.record_id != record.record_id for r in await reopened.list_records(namespace="rm48")
        )
    finally:
        await reopened.stop()
