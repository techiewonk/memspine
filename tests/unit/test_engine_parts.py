"""The Engine is assembled from parts; every part must keep the RM-75 binding."""

from __future__ import annotations

import inspect

from memspine.api.engine import Engine


def test_every_coroutine_method_of_every_part_is_bound() -> None:
    """``bind_methods`` reads one class at a time, so a part that is not bound fails silently."""
    parts = Engine.__mro__[:-1]
    assert len(parts) > 2
    unbound = [
        f"{part.__name__}.{name}"
        for part in parts
        for name, fn in vars(part).items()
        if inspect.iscoroutinefunction(fn) and not getattr(fn, "_memspine_bound", False)
    ]
    # Static helpers have no engine to bind to.
    static = {
        f"{part.__name__}.{name}"
        for part in parts
        for name, fn in vars(part).items()
        if isinstance(fn, staticmethod)
    }
    assert [name for name in unbound if name not in static] == []


def test_no_method_is_defined_by_two_parts() -> None:
    seen: dict[str, str] = {}
    for part in Engine.__mro__[:-1]:
        for name, fn in vars(part).items():
            if callable(fn) and not name.startswith("__"):
                assert name not in seen, f"{name} is in {seen[name]} and {part.__name__}"
                seen[name] = part.__name__
