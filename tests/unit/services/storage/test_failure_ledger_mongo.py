"""Offline ownership and failure propagation of Mongo dead-letter writes."""

from __future__ import annotations

from typing import Any

import pytest

from memspine.services.storage.failure_ledger_mongo import MongoFailureLedger


class _Rows:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def count_documents(self, query: dict[str, Any]) -> int:
        return sum(all(row.get(key) == value for key, value in query.items()) for row in self.rows)


class _Database:
    def __init__(self) -> None:
        self.rows = _Rows()

    def __getitem__(self, key: str) -> Any:
        return self.rows if key.endswith("dead_letters") else object()


class _Connector:
    def __init__(self) -> None:
        self.db = _Database()

    def sync_database(self) -> _Database:
        return self.db


def test_queued_record_settles_before_count_and_keeps_only_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector = _Connector()
    ledger = MongoFailureLedger(connector, "owned_", clock=lambda: 123.0)  # type: ignore[arg-type]
    monkeypatch.setattr(ledger, "_insert", connector.db.rows.rows.append)
    ledger.record("ns", "win", 2, "bad_schema", detail="x" * 350, item={"secret": "abc"})
    assert ledger.count("ns") == 1
    row = connector.db.rows.rows[0]
    assert row["at"] == 123.0
    assert row["detail"] == "x" * 300
    assert row["item_hash"] is not None
    assert row["content"] is None
    assert "secret" not in str(row)
    ledger.close()


def test_failed_background_write_is_not_reported_as_durable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger = MongoFailureLedger(_Connector(), "owned_")  # type: ignore[arg-type]

    def fail(_row: dict[str, Any]) -> None:
        raise RuntimeError("write failed")

    monkeypatch.setattr(ledger, "_insert", fail)
    ledger.record("ns", "win", 0, "bad_schema")
    with pytest.raises(RuntimeError, match="write failed"):
        ledger.count()
    ledger.close()
