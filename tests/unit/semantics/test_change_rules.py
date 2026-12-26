"""ADR-107: every kind of fact says what a second value means."""

from __future__ import annotations

import pytest

from memspine.semantics import PredicateSpec, SemanticRegistry, load_builtin_registry
from memspine.trust.claim_disputes import CHANGEABLE

PREDICATES = load_builtin_registry().predicates


def test_one_at_a_time_and_never_changing_kinds() -> None:
    one = {n for n, p in PREDICATES.items() if p.change == "one"}
    fixed = {n for n, p in PREDICATES.items() if p.change == "fixed"}
    assert one == {
        "resides_in", "works_in", "employed_by", "spouse_of", "partner_of", "located_in", "due_by",
    }  # fmt: skip
    assert fixed == {"born_in"}
    assert one | fixed == CHANGEABLE


def test_what_happened_is_never_replaced() -> None:
    assert {n for n, p in PREDICATES.items() if p.change == "once"} == {
        n for n, p in PREDICATES.items() if p.semantics == "event"
    }


@pytest.mark.parametrize(
    "name", ["allergic_to", "has_condition", "takes_medication", "intolerant_of"]
)
def test_a_new_health_fact_never_replaces_another(name: str) -> None:
    assert PREDICATES[name].change == "many"


def test_opposites_name_each_other() -> None:
    assert {n: p.opposite for n, p in PREDICATES.items() if p.opposite} == {
        "likes": "dislikes",
        "dislikes": "likes",
    }
    alone = [p for n, p in PREDICATES.items() if n != "dislikes"]
    with pytest.raises(ValueError, match="opposite"):
        SemanticRegistry(alone, [], [])


def test_an_event_cannot_be_replaceable() -> None:
    spec = PREDICATES["visited"].model_dump() | {"change": "one"}
    with pytest.raises(ValueError, match="happens once"):
        PredicateSpec.model_validate(spec)
