"""A private graph target cannot certify a sparse canonical event stream."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from memspine.exceptions import ConfigError
from memspine.providers.graph_rebuild import _replay_target
from memspine.services.storage.graph_rebuild_port import (
    GraphRebuildOperation,
    initial_graph_route,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rows", "head", "message"),
    [
        ([2], 2, "missing or reordered canonical event"),
        ([], 2, "did not reach the canonical event head"),
    ],
)
async def test_private_replay_rejects_sparse_or_unseen_source_head(
    rows: list[int], head: int, message: str
) -> None:
    source = initial_graph_route("dep", "graph:neo4j:v1", "a" * 64, "active")
    operation = GraphRebuildOperation("op", "dep", source, "private", "replaying", 2)

    class Storage:
        async def read_events(self, *, after_seq: int, limit: int) -> list[SimpleNamespace]:
            assert after_seq == 0 and limit > 0
            return [SimpleNamespace(seq=seq) for seq in rows]

        async def event_head_seq(self) -> int:
            return head

    class Projector:
        async def apply(self, _event: object) -> None:
            raise AssertionError("a sparse event must not reach graph projection")

        async def flush(self) -> None:
            raise AssertionError("a sparse event must not advance graph projection")

    engine = SimpleNamespace(_storage=Storage(), _graph_routes=object())
    with pytest.raises(ConfigError, match=message):
        await _replay_target(engine, Projector(), operation)  # type: ignore[arg-type]
