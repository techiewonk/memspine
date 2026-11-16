"""F8 source-backed cancellation remains reversible across durable replay."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from scenario_harness import (
    assert_replay,
    boot,
    by_predicate,
    candidate,
    claims,
    envelope_of,
    semantic_hits,
    send,
    support,
    tick,
)
from test_scenario_f08_commitment import CANCEL, COMMIT, _agent, _commit, _extractor

DEADLINE = "2026-11-05T17:00+01:00"


def _assert_persisted_deadline(record, source) -> None:
    envelope = envelope_of(record)
    assert envelope.registry.object_kind == "temporal"
    assert envelope.registry.cardinality_scope == {"precision": "minute"}
    assert envelope.object is not None and envelope.object.surface == DEADLINE
    due = datetime.fromisoformat(envelope.object.surface)
    assert due.tzinfo is not None and due.utcoffset() is not None
    assert due.astimezone(UTC) == datetime(2026, 11, 5, 16, 0, tzinfo=UTC)
    assert {
        (e.turn.source_id, e.turn.source_version) for e in envelope.evidence if e.turn is not None
    } == {(source.record_id, source.version)}


def _with_deadline():
    extractor = _extractor()

    def paired(record, scope):
        return [
            *_commit(record, scope),
            candidate(
                record,
                scope,
                predicate="due_by",
                obj=DEADLINE,
                subject="quarterly report",
                subject_type="document",
                object_kind="temporal",
                evidence=support(record, DEADLINE),
                cardinality_scope={"precision": "minute"},
            ),
        ]

    extractor.on(COMMIT, paired)
    return extractor


async def test_cancellation_source_erase_restores_only_its_commitment_after_reopen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "f8-lifecycle.sqlite"
    eng = await boot(monkeypatch, path, extractor=_with_deadline())
    try:
        known_before_commit = await tick()
        [source] = await send(eng, [_agent("owner-commit", COMMIT, "2026-10-20T09:00+01:00")])
        [other_source] = await send(
            eng,
            [_agent("other-commit", COMMIT, "2026-10-20T09:00+01:00")],
            ns="independent",
        )
        [cancellation] = await send(eng, [_agent("owner-cancel", CANCEL, "2026-10-21T09:00+01:00")])
        [closed] = by_predicate(await claims(eng), "committed_to")
        [deadline] = by_predicate(await claims(eng), "due_by")
        assert (deadline.subject, deadline.object, deadline.sources) == (
            "quarterly report",
            DEADLINE,
            (source.record_id,),
        )
        start = COMMIT.index(DEADLINE)
        assert deadline.evidence == ((source.record_id, start, start + len(DEADLINE), DEADLINE),)
        deadline_record = await eng.get_record(deadline.record_id, "a")
        assert deadline_record is not None
        _assert_persisted_deadline(deadline_record, source)
        assert (
            await semantic_hits(eng, "quarterly report due", recorded_before=known_before_commit)
            == []
        )
        assert deadline.text in await semantic_hits(eng, "quarterly report due")
        assert closed.outcome == "declined"
        assert set(closed.sources) == {source.record_id, cancellation.record_id}
        [other] = by_predicate(await claims(eng, "independent"), "committed_to")
        assert other.outcome == "none" and other.sources == (other_source.record_id,)
        await assert_replay(eng, ["agent-7", "quarterly report", "Kim"])
    finally:
        await eng.stop()

    eng = await boot(monkeypatch, path, extractor=_with_deadline())
    try:
        [persisted] = by_predicate(await claims(eng), "committed_to")
        assert persisted.record_id == closed.record_id
        assert persisted.outcome == "declined"
        assert set(persisted.sources) == {source.record_id, cancellation.record_id}
        [persisted_deadline] = by_predicate(await claims(eng), "due_by")
        assert persisted_deadline.record_id == deadline.record_id
        assert persisted_deadline.sources == (source.record_id,)
        deadline_record = await eng.get_record(persisted_deadline.record_id, "a")
        assert deadline_record is not None
        _assert_persisted_deadline(deadline_record, source)
        [other] = by_predicate(await claims(eng, "independent"), "committed_to")
        assert other.outcome == "none" and other.sources == (other_source.record_id,)

        await eng.forget(cancellation.record_id, namespace="a", hard=True)
        [restored] = by_predicate(await claims(eng), "committed_to")
        assert restored.outcome == "none" and restored.sources == (source.record_id,)
        assert restored.record_id != persisted.record_id
        assert by_predicate(await claims(eng), "due_by") == [persisted_deadline]
        assert by_predicate(await claims(eng, "independent"), "committed_to") == [other]
        await assert_replay(eng, ["agent-7", "quarterly report", "Kim"])
        [replayed] = by_predicate(await claims(eng), "committed_to")
        assert replayed.outcome == "none" and replayed.sources == (source.record_id,)
    finally:
        await eng.stop()

    eng = await boot(monkeypatch, path, extractor=_with_deadline())
    try:
        [persisted_restored] = by_predicate(await claims(eng), "committed_to")
        assert persisted_restored.record_id == restored.record_id
        assert persisted_restored.outcome == "none"
        assert persisted_restored.sources == (source.record_id,)
        assert persisted.record_id not in {
            claim.record_id for claim in await claims(eng, superseded=True)
        }
        [persisted_deadline] = by_predicate(await claims(eng), "due_by")
        assert persisted_deadline.record_id == deadline.record_id
        assert persisted_deadline.sources == (source.record_id,)
        deadline_record = await eng.get_record(persisted_deadline.record_id, "a")
        assert deadline_record is not None
        _assert_persisted_deadline(deadline_record, source)
        [persisted_other] = by_predicate(await claims(eng, "independent"), "committed_to")
        assert persisted_other == other
        await assert_replay(eng, ["agent-7", "quarterly report", "Kim"])
        assert by_predicate(await claims(eng), "committed_to") == [persisted_restored]
        assert by_predicate(await claims(eng), "due_by") == [persisted_deadline]
        assert by_predicate(await claims(eng, "independent"), "committed_to") == [persisted_other]
    finally:
        await eng.stop()
