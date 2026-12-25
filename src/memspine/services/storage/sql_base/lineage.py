"""Which record was derived from which."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from memspine.services.storage.sql_base.state import SqlState
from memspine.store import lineage as lineage_store
from memspine.store.semantic_cap import SemanticCapLineageSnapshot

if TYPE_CHECKING:
    from memspine.schemas.durable.lineage import LineageEdge


class LineagePart(SqlState):
    """Which record was derived from which."""

    async def add_lineage(self, edges: Sequence[LineageEdge], namespace: str | None = None) -> int:
        from memspine.store.lineage import add_edges

        return await add_edges(self._client.engine, edges, namespace)

    async def lineage_parents(
        self, child_ids: Sequence[str], roles: Sequence[str] | None = None
    ) -> dict[str, list[LineageEdge]]:
        from memspine.store.lineage import parents_of

        return await parents_of(self._client.engine, child_ids, roles)

    async def lineage_snapshot(
        self, roots: tuple[str, ...], namespace: str
    ) -> SemanticCapLineageSnapshot:
        async with self._client.engine.connect() as conn:
            return await lineage_store.lineage_snapshot_on(conn, roots, namespace)

    async def lineage_children(
        self, parent_ids: Sequence[str], roles: Sequence[str] | None = None
    ) -> dict[str, list[LineageEdge]]:
        from memspine.store.lineage import children_of

        return await children_of(self._client.engine, parent_ids, roles)

    async def delete_lineage(self, edges: Sequence[LineageEdge]) -> int:
        from memspine.store.lineage import delete_edges

        return await delete_edges(self._client.engine, edges)
