"""Open F12 gate: unsupported source text needs observable unresolved evidence."""

from __future__ import annotations

from pathlib import Path

import pytest
from scenario_harness import boot, claims, edges, entity_ids, msg, send, settle

from memspine.store.events import fingerprint_payload


async def test_portuguese_clause_has_source_bound_unresolved_annotation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    content = "Eu moro em Lisboa desde 2020."
    eng = await boot(monkeypatch, tmp_path / "f12-unresolved.sqlite")
    try:
        [source] = await send(
            eng,
            [msg("pt-only", "Inês", content, "2026-10-01T09:00+01:00")],
        )
        await settle(eng)
        assert await claims(eng) == []
        assert await edges(eng) == []
        assert await entity_ids(eng, "Lisboa") == []
        unresolved = await eng.unresolved_annotations("a")
        assert len(unresolved) == 1
        [report] = unresolved
        assert report.source.record_id == report.source.source_id == source.record_id
        assert report.source.source_version == source.version
        assert report.source.content_hash == fingerprint_payload({"content": source.content})
        assert report.kind == "extraction_attempt"
        assert report.reason == "no_supported_rule"
        assert report.asserted is False
        assert report.attribute is None and report.value is None
        assert report.span is not None
        assert (report.span.start, report.span.end, report.span.quote) == (0, len(content), None)
        assert report.producer_revision == "personal-rules:2"
        assert report.policy_revision
        assert await eng.unresolved_annotations("other") == []
    finally:
        await eng.stop()
