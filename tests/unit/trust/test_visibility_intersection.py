"""Derived records inherit the intersection of their sources' audiences."""

from __future__ import annotations

from memspine.store.records import MemoryRecord, RecordAxes
from memspine.trust.visibility import restrict_to_parents, visible_to


def _record(visibility: str | None, *participants: str) -> MemoryRecord:
    return MemoryRecord(
        namespace="reader",
        memory_type="semantic",
        content="source",
        tags=[f"visibility:{visibility}"] if visibility is not None else [],
        axes=RecordAxes(participants=list(participants)),
    )


def test_private_parent_overrides_first_participant_from_shared_parent() -> None:
    derived = restrict_to_parents(
        _record(None),
        [_record("participants", "alice", "bob"), _record("private", "bob")],
    )
    assert derived.axes.participants == ["bob", "alice"]
    assert visible_to(derived, "bob")
    assert not visible_to(derived, "alice")


def test_disjoint_parent_audiences_fail_closed() -> None:
    derived = restrict_to_parents(
        _record("owner_shared"),
        [_record("private", "alice"), _record("private", "bob")],
    )
    assert derived.axes.participants == []
    assert not visible_to(derived, "alice")
    assert not visible_to(derived, "bob")


def test_own_audience_and_owner_shared_parent_are_respected() -> None:
    derived = restrict_to_parents(
        _record("participants", "alice", "bob"),
        [_record("owner_shared"), _record("participants", "bob", "carol")],
    )
    assert derived.axes.participants == ["bob"]
    assert visible_to(derived, "bob")
    assert not visible_to(derived, "alice")
    assert not visible_to(derived, "carol")


def test_zero_parent_keeps_own_visibility_and_participants() -> None:
    own = _record("private", "Alice")
    derived = restrict_to_parents(own, [])
    assert derived.axes.participants == ["Alice"]
    assert visible_to(derived, "alice")
    assert not visible_to(derived, "bob")
    open_record = _record("owner_shared", "Alice")
    assert restrict_to_parents(open_record, []).axes.participants == ["Alice"]


def test_unrestricted_child_does_not_dilute_finite_parent() -> None:
    derived = restrict_to_parents(_record("owner_shared"), [_record("participants", "bob")])
    assert visible_to(derived, "bob")
    assert not visible_to(derived, "alice")
