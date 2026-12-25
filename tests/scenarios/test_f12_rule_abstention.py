"""F12: an attempted built-in extraction with no supported rule is inspectable."""

from __future__ import annotations

from pathlib import Path

import pytest
from scenario_harness import boot, claims, edges, msg, send, settle

from memspine.derive.information.extract import non_generative_facts
from memspine.derive.information.extract.non_generative_facts import FactStageResult


@pytest.mark.parametrize(
    "content",
    ["Eu moro em Lisboa desde 2020.", "今日は風が強いです。", "Hello, how are you?"],
)
async def test_attempt_is_source_bound_without_a_semantic_guess(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: str
) -> None:
    eng = await boot(monkeypatch, tmp_path / "attempt.db")
    try:
        [source] = await send(eng, [msg("m-1", "Inês", content, "2026-10-01T09:00+01:00")])
        await settle(eng)
        [report] = await eng.unresolved_annotations("a")
        assert report.kind == "extraction_attempt"
        assert report.reason == "no_supported_rule"
        assert report.asserted is False
        assert report.attribute is None and report.value is None
        assert report.span is not None
        assert (report.span.start, report.span.end, report.span.quote) == (0, len(content), None)
        assert report.source.record_id == source.record_id
        assert report.source.source_version == source.version
        assert report.source.content_hash
        assert report.producer_revision == "personal-rules:2"
        assert report.policy_revision
        assert await claims(eng) == []
        assert await edges(eng) == []
        assert await eng.unresolved_annotations("other") == []
        assert await eng.flush_windows("a")
        assert await eng.unresolved_annotations("a") == [report]
    finally:
        await eng.stop()


async def test_supported_mixed_source_and_existing_candidate_take_precedence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "mixed.db")
    try:
        mixed, unmapped = await send(
            eng,
            [
                msg("mixed", "Inês", "Olá! I live in Évora.", "2026-10-01T09:00+01:00"),
                msg("unmapped", "Inês", "I grew up in Porto.", "2026-10-01T09:01+01:00"),
            ],
        )
        report = await eng.unresolved_annotations("a")
        assert not any(item.source.record_id == mixed.record_id for item in report)
        [candidate] = [item for item in report if item.source.record_id == unmapped.record_id]
        assert candidate.kind == "candidate"
        assert candidate.reason == "unsupported_predicate"
        assert (candidate.attribute, candidate.value) == ("origin", "Porto")
        assert [(fact.predicate, fact.object) for fact in await claims(eng)] == [
            ("resides_in", "Évora")
        ]
    finally:
        await eng.stop()


class _EmptyExtractor:
    identity = "empty"

    async def extract(self, record: object, scope: object) -> FactStageResult:
        return FactStageResult()


async def test_configured_empty_extractor_is_not_a_built_in_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "configured.db", extractor=_EmptyExtractor())
    try:
        await send(
            eng,
            [msg("m-1", "Inês", "Eu moro em Lisboa desde 2020.", "2026-10-01T09:00+01:00")],
        )
        assert await eng.unresolved_annotations("a") == []
    finally:
        await eng.stop()


async def test_non_user_turn_is_not_a_built_in_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "non-user.db")
    try:
        await send(
            eng,
            [
                msg(
                    "m-1",
                    "assistant",
                    "Eu moro em Lisboa desde 2020.",
                    "2026-10-01T09:00+01:00",
                    role="assistant",
                )
            ],
        )
        assert all(
            item.kind != "extraction_attempt" for item in await eng.unresolved_annotations("a")
        )
    finally:
        await eng.stop()


async def test_public_read_rejects_attempt_span_shorter_than_current_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "bad-span.db")
    try:
        await send(eng, [msg("m-1", "Inês", "Eu moro em Lisboa.", "2026-10-01T09:00+01:00")])
        [valid] = await eng.unresolved_annotations("a")
        raw = valid.model_dump(mode="json")
        raw["span"]["end"] -= 1
        assert eng._windows is not None
        monkeypatch.setattr(eng._windows, "unresolved_annotations", lambda namespace: [raw])
        assert await eng.unresolved_annotations("a") == []
    finally:
        await eng.stop()


async def test_report_reopens_rebuilds_replaces_and_erases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "durable.db"
    eng = await boot(monkeypatch, db)
    [source] = await send(eng, [msg("m-1", "Inês", "Eu moro em Lisboa.", "2026-10-01T09:00+01:00")])
    [original] = await eng.unresolved_annotations("a")
    await eng.stop()
    eng = await boot(monkeypatch, db)
    try:
        assert await eng.unresolved_annotations("a") == [original]
        await eng.rebuild()
        assert await eng.unresolved_annotations("a") == [original]

        [erased_source] = await send(
            eng,
            [msg("m-2", "Inês", "Hoje está sol.", "2026-10-01T09:01+01:00")],
            session="s2",
        )
        assert len(await eng.unresolved_annotations("a")) == 2
        await eng.forget(erased_source.record_id, namespace="a", hard=True)
        assert await eng.unresolved_annotations("a") == [original]
        await eng.rebuild()
        assert await eng.unresolved_annotations("a") == [original]

        # A later policy run with an explicit empty outcome replaces the old report.
        monkeypatch.setattr(
            non_generative_facts, "mine_grounded_facts", lambda record, scope: FactStageResult()
        )
        assert (
            await eng.activate_derivation_policy(
                "a",
                policy_revision="rules:empty",
                registry_digest="registry:empty",
                runner_quiesced=True,
            )
            == 1
        )
        assert await eng.unresolved_annotations("a") == []
        await eng.forget(source.record_id, namespace="a", hard=True)
        await eng.rebuild()
        assert await eng.unresolved_annotations("a") == []
    finally:
        await eng.stop()
