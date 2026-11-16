"""Open F12 gate: unsupported source text needs observable unresolved evidence."""

from __future__ import annotations

from pathlib import Path

import pytest
from scenario_harness import boot, claims, msg, send, settle


async def test_portuguese_clause_has_source_bound_unresolved_annotation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "f12-unresolved.sqlite")
    try:
        [source] = await send(
            eng,
            [msg("pt-only", "Inês", "Eu moro em Lisboa desde 2020.", "2026-10-01T09:00+01:00")],
        )
        await settle(eng)
        assert await claims(eng) == []
        unresolved = await eng.unresolved_annotations("a")
        assert any(
            item.source.record_id == source.record_id and item.asserted is False
            for item in unresolved
        )
    finally:
        await eng.stop()
