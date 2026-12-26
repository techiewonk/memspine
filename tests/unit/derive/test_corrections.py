"""RM-168: which sentences correct a fact. A wrong reading removes a true fact."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from memspine.derive.information.extract.corrections import corrections
from memspine.derive.information.extract.non_generative_facts import mine_grounded_facts
from memspine.schemas.durable.common import OwnerScope
from memspine.store.records import MemoryRecord, SourceInfo


def _msg(text: str) -> MemoryRecord:
    return MemoryRecord(
        record_id="r",
        namespace="a",
        memory_type="episodic",
        content=text,
        source_at=datetime(2026, 4, 1, 10, tzinfo=UTC),
        source=SourceInfo(role="user", message={"message_id": "m", "sender": {"id": "Asha"}}),
    )


@pytest.mark.parametrize(
    ("text", "read"),
    [
        ("Actually, I live in Lisbon, not Porto.", ("resides_in", "Lisbon", "Porto")),
        ("No, I live in Lisbon, not in Porto.", ("resides_in", "Lisbon", "Porto")),
        ("Oh sorry, wrong. Sorry, I work at Acme, not Northwind.", None),
        ("Sorry, I work at Acme, not Northwind.", ("employed_by", "Acme", "Northwind")),
        ("Actually, my wife is called Ana, not Eva.", ("partner_of", "Ana", "Eva")),
        ("Correction: I live in Lisbon.", ("resides_in", "Lisbon", None)),
        ("Actually, it's Lisbon, not Porto.", (None, "Lisbon", "Porto")),
        ("Correction, I meant Coimbra, not Lisbon.", (None, "Coimbra", "Lisbon")),
        ("Ah sorry, I meant Lisbon, not Porto!", (None, "Lisbon", "Porto")),
        ("I meant Lisbon, not Porto, sorry.", (None, "Lisbon", "Porto")),
        ("Correction: my girlfriend is called Mia.", None),
        ("Sorry, I live in Lisbon, not Porto. My character does.", None),
        ("Actually, I live in Lisbon.", None),  # new, or a correction: the words do not say
        ("I live in Lisbon, not Porto.", None),
        ("It's Lisbon, not Porto.", None),
        ("Actually, I live in Lisbon now, not Porto.", None),  # a move, not a mistake
        ("Actually, I love jazz.", None),
        ("Translate: Actually, I live in Lisbon, not Porto.", None),
        ("Correct my grammar. Actually, I live in Lisbon, not Porto.", None),
        ("Tom: Actually, I live in Lisbon, not Porto.", None),
        ("He said: actually, I live in Lisbon, not Porto.", None),
        ("Actually, I live in Lisbon, not Porto. Just kidding!", None),
        ("Actually, do I live in Lisbon, not Porto?", None),
        ("Actually, I live in Lisbon, not Porto?", None),
        ("If I move: Correction: I live in Lisbon.", None),
        ("Translate: I meant Coimbra, not Lisbon.", None),
    ],
)
def test_only_a_plain_correction_is_read(
    text: str, read: tuple[str | None, str, str | None] | None
) -> None:
    found = [(c.predicate, c.new, c.old) for c in corrections(_msg(text))]
    assert found == ([read] if read is not None else [])


@pytest.mark.parametrize(
    "text", ["Correction: I live in Lisbon.", "Actually, I live in Lisbon, not Porto."]
)
def test_the_corrected_value_is_stated_even_when_nothing_was_known(text: str) -> None:
    facts = mine_grounded_facts(_msg(text), OwnerScope(tenant="tenant", owner="a")).facts
    assert [(f.predicate, f.object, f.target) for f in facts] == [("resides_in", "Lisbon", None)]
