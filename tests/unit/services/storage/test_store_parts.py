"""The two record stores are built from parts; every method must have exactly one home."""

from __future__ import annotations

from collections import Counter

import pytest

pytest.importorskip("pymongo")

from memspine.services.base import ServiceAdapter
from memspine.services.storage.mongodb import MongoRecordsStore
from memspine.services.storage.sql_base import SqlStorage


@pytest.mark.parametrize("store", [MongoRecordsStore, SqlStorage])
def test_every_method_lives_in_one_part(store: type) -> None:
    parts = store.__mro__[: store.__mro__.index(ServiceAdapter)]
    names = Counter(
        name
        for part in parts
        for name in vars(part)
        if name == "__init__" or not name.startswith("__")
    )
    names = Counter({k: n for k, n in names.items() if not k.startswith("_abc_")})
    assert names["append_event"] == 1
    assert [name for name, count in names.items() if count > 1] == []
