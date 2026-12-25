"""RM-166, ADR-103: does a new home or job replace the one already known?

The words decide first, then an optional local model. Without a sure answer both facts stay and
are flagged. Invented names and wordings; none comes from a benchmark."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from scenario_harness import assert_replay, boot, by_predicate, claims, msg, send, settle

from memspine import Engine
from memspine.services.decider.decider import Decision


class _Model:
    decider_id = "fake"

    def __init__(self, label: str, confidence: float | None, *, fail: bool = False) -> None:
        self.label, self.confidence, self.fail = label, confidence, fail
        self.asked: list[tuple[str, str, str | None]] = []

    async def decide(self, task: str, question: str, context: str | None = None) -> Decision:
        self.asked.append((task, question, context))
        if self.fail:
            raise RuntimeError("no model")
        return Decision(self.label, self.confidence, None, task, self.decider_id)


async def _say(eng: Engine, *texts: str, start: int = 3) -> list[Any]:
    out = []
    for n, text in enumerate(texts):
        out += await send(
            eng, [msg(f"m-{start + n}", "Ravi", text, f"2026-0{start + n}-01T09:00Z")]
        )
    await settle(eng)
    return out


async def _facts(eng: Engine, predicate: str = "resides_in") -> dict[str, str]:
    """value -> ``active`` | ``superseded``, with ``!`` when it is flagged."""
    out: dict[str, str] = {}
    for claim in by_predicate(await claims(eng, superseded=True), predicate):
        stored = await eng._require_started().get_record(claim.record_id)
        assert stored is not None
        out[str(claim.object)] = claim.status + ("!" if "disputed" in stored.tags else "")
    return out


@pytest.mark.parametrize(
    ("texts", "predicate", "expected"),
    [
        (
            ("I live in Porto.", "I moved to Lisbon."),
            "resides_in",
            {"Porto": "superseded", "Lisbon": "active"},
        ),
        (
            ("I live in Porto.", "I've recently relocated to Lisbon."),
            "resides_in",
            {"Porto": "superseded", "Lisbon": "active"},
        ),
        (
            ("I live in Porto.", "I left Porto for Lisbon."),
            "resides_in",
            {"Porto": "superseded", "Lisbon": "active"},
        ),
        (
            ("I work at Northwind.", "I left Northwind for Acme."),
            "employed_by",
            {"Northwind": "superseded", "Acme": "active"},
        ),
        # the words do not say: both stay and are flagged
        (
            ("I live in Porto.", "I live in Lisbon."),
            "resides_in",
            {"Porto": "active!", "Lisbon": "active!"},
        ),
        (
            ("I work at Northwind.", "I work at Acme."),
            "employed_by",
            {"Northwind": "active!", "Acme": "active!"},
        ),
        # a move that may end either of two homes ends neither
        (
            ("I live in Porto.", "I live in Lisbon.", "I moved to Faro."),
            "resides_in",
            {"Porto": "active!", "Lisbon": "active!", "Faro": "active!"},
        ),
        # a move years before the day the known home was stated
        (
            ("I live in Porto.", "I moved to Lisbon in 2019."),
            "resides_in",
            {"Porto": "active!", "Lisbon": "active!"},
        ),
        # a new team is not a new home
        (("I live in Porto.", "I moved to Marketing."), "resides_in", {"Porto": "active"}),
    ],
)
async def test_the_words_decide_first(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    texts: tuple[str, ...],
    predicate: str,
    expected: dict[str, str],
) -> None:
    eng = await boot(monkeypatch, tmp_path / "m.db")
    try:
        await _say(eng, *texts)
        assert await _facts(eng, predicate) == expected
        await eng.rebuild()
        assert await _facts(eng, predicate) == expected
    finally:
        await eng.stop()


async def test_a_newer_start_date_wins_over_the_order_of_telling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "m.db")
    try:
        await _say(eng, "I have lived in Porto since 2022.", "I moved to Lisbon in 2019.")
        assert await _facts(eng) == {"Porto": "active", "Lisbon": "superseded"}
    finally:
        await eng.stop()


async def test_a_later_move_settles_the_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "m.db")
    try:
        await _say(eng, "I live in Porto.", "I live in Lisbon.", "I moved from Porto to Lisbon.")
        assert (await _facts(eng))["Lisbon"] == "active"
        await assert_replay(eng, ["Ravi", "Porto", "Lisbon"])
    finally:
        await eng.stop()


async def test_erasing_one_side_settles_the_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "m.db")
    try:
        _, second = await _say(eng, "I live in Porto.", "I live in Lisbon.")
        await eng.forget(second.record_id, namespace="a", hard=True)
        assert await _facts(eng) == {"Porto": "active"}
    finally:
        await eng.stop()


async def test_erasing_the_move_restores_the_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "m.db")
    try:
        _, move = await _say(eng, "I live in Porto.", "I moved to Lisbon.")
        await eng.forget(move.record_id, namespace="a", hard=True)
        assert await _facts(eng) == {"Porto": "active"}
    finally:
        await eng.stop()


async def test_a_move_to_a_home_already_known_can_be_erased(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "m.db")
    try:
        *_, move = await _say(eng, "I live in Porto.", "I live in Lisbon.", "I moved to Lisbon.")
        assert await _facts(eng) == {"Porto": "superseded", "Lisbon": "active"}
        await eng.forget(move.record_id, namespace="a", hard=True)
        found = await _facts(eng)
        assert {value: status.rstrip("!") for value, status in found.items()} == {
            "Porto": "active",
            "Lisbon": "active",
        }
    finally:
        await eng.stop()


async def test_a_move_can_still_be_corrected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "m.db")
    try:
        await _say(eng, "I live in Porto.", "I moved to Sweden.")
        text = "Correction, I meant Portugal, not Sweden."
        await send(eng, [msg("fix", "Ravi", text, "2026-05-01T09:00Z", reply_to="m-4")])
        await settle(eng)
        assert await _facts(eng) == {
            "Porto": "superseded",
            "Sweden": "superseded",
            "Portugal": "active",
        }
    finally:
        await eng.stop()


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        (_Model("replaces", 0.9), {"Porto": "superseded", "Lisbon": "active"}),
        (_Model("both", 0.9), {"Porto": "active", "Lisbon": "active"}),
        (_Model("replaces", 0.55), {"Porto": "active!", "Lisbon": "active!"}),
        (_Model("replaces", None), {"Porto": "active!", "Lisbon": "active!"}),
        (_Model("replaces", 0.9, fail=True), {"Porto": "active!", "Lisbon": "active!"}),
    ],
)
async def test_the_model_is_asked_only_when_the_words_do_not_say(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, model: _Model, expected: dict[str, str]
) -> None:
    model.asked.clear()
    eng = await boot(monkeypatch, tmp_path / "m.db")
    eng.set_change_decider(model)
    try:
        await _say(eng, "I live in Porto.", "I live in Lisbon.")
        assert await _facts(eng) == expected
        assert set(model.asked) == {("replaces", "I live in Porto.", "I live in Lisbon.")}
        model.asked.clear()
        await send(eng, [msg("z", "Mina", "I live in Faro.", "2026-07-01T09:00Z")])
        await send(eng, [msg("y", "Mina", "I moved to Braga.", "2026-08-01T09:00Z")])
        assert model.asked == []
    finally:
        await eng.stop()


async def test_who_decided_is_kept(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    eng = await boot(monkeypatch, tmp_path / "m.db")
    eng.set_change_decider(_Model("replaces", 0.9))
    try:
        await _say(eng, "I live in Porto.", "I live in Lisbon.")
        [new] = by_predicate(await claims(eng), "resides_in")
        stored = await eng._require_started().get_record(new.record_id)
        assert stored is not None and stored.fingerprint.envelope is not None
        assert stored.fingerprint.envelope["extras"]["claim_change"] == {
            "action": "end",
            "decided_by": "fake",
            "confidence": 0.9,
        }
    finally:
        await eng.stop()


async def test_read_returns_both_flagged_homes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eng = await boot(monkeypatch, tmp_path / "m.db")
    try:
        await _say(eng, "I live in Porto.", "I live in Lisbon.")
        found = [r for r in await eng.list_records("a") if "predicate:resides_in" in r.tags]
        low, high = sorted(found, key=lambda r: r.content)
        kept = eng._assembly.apply_floor([(high, 1.0), (low, 0.01)])
        assert {r.record_id for r, _ in kept} == {low.record_id, high.record_id}
        assert all(r.source_at and r.source_at > datetime(2026, 1, 1, tzinfo=UTC) for r in found)
    finally:
        await eng.stop()
