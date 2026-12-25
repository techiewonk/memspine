"""Which record was derived from which."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from memspine.schemas.durable.lineage import LineageEdge
from memspine.services.storage.mongodb.state import MongoState
from memspine.services.storage.mongodb.support import Doc
from memspine.store.semantic_cap import (
    SEMANTIC_CAP_LINEAGE_MAX_DEPTH,
    SEMANTIC_CAP_LINEAGE_MAX_EDGES,
    SemanticCapLineageSnapshot,
    lineage_snapshot_from_rows,
)

if TYPE_CHECKING:
    from memspine.clients.mongodb.driver import AsyncClientSession


class LineagePart(MongoState):
    """Which record was derived from which."""

    # ---------------------------------------------------------------- lineage
    async def add_lineage(self, edges: Sequence[LineageEdge], namespace: str | None = None) -> int:
        """Insert edges; an existing (child, parent, role) is left alone. Returns edges added."""
        if not edges:
            return 0

        async def body(session: AsyncClientSession) -> int:
            await self._graph_source_guard(session)
            # The same counter document is touched by conditional cap acceptance.
            # Order allocation and edge inserts now commit together, so a cap's
            # closure read cannot race a half-written lineage batch.
            top = await self._next("lineage", session, by=len(edges))
            added = 0
            for i, edge in enumerate(edges):
                result = await self._c("lineage").update_one(
                    {"child": edge.child, "parent": edge.parent, "role": edge.role},
                    {
                        "$setOnInsert": {
                            "namespace": namespace,
                            "order": top - len(edges) + i + 1,
                            "edge": edge.model_dump_json(),
                        }
                    },
                    upsert=True,
                    session=session,
                )
                added += result.upserted_id is not None
            return added

        return await self._transaction(body)

    async def _edges(
        self, field: str, ids: Sequence[str], roles: Sequence[str] | None
    ) -> dict[str, list[LineageEdge]]:
        query: Doc = {field: {"$in": list(ids)}}
        if roles is not None:
            query["role"] = {"$in": list(roles)}
        out: dict[str, list[LineageEdge]] = {}
        cursor = self._c("lineage").find(query, {"edge": 1, field: 1}, sort=[("order", 1)])
        async for doc in cursor:
            out.setdefault(str(doc[field]), []).append(LineageEdge.model_validate_json(doc["edge"]))
        return out

    async def lineage_parents(
        self, child_ids: Sequence[str], roles: Sequence[str] | None = None
    ) -> dict[str, list[LineageEdge]]:
        return await self._edges("child", child_ids, roles)

    async def lineage_snapshot(
        self, roots: tuple[str, ...], namespace: str
    ) -> SemanticCapLineageSnapshot:
        return await self._lineage_snapshot_on(roots, namespace, None)

    async def _lineage_snapshot_on(
        self, roots: tuple[str, ...], namespace: str, session: AsyncClientSession | None
    ) -> SemanticCapLineageSnapshot:
        """Read only the complete bounded up/down closure, including row metadata."""
        seen: dict[tuple[str, str, str], tuple[LineageEdge, str | None, int]] = {}
        frontier_up = frontier_down = set(roots)
        visited_up: set[str] = set()
        visited_down: set[str] = set()
        for _ in range(SEMANTIC_CAP_LINEAGE_MAX_DEPTH):
            todo_up = sorted(frontier_up - visited_up)
            todo_down = sorted(frontier_down - visited_down)
            if not todo_up and not todo_down:
                break
            next_up: set[str] = set()
            next_down: set[str] = set()
            for field, ids, next_ids, next_field in (
                ("child", todo_up, next_up, "parent"),
                ("parent", todo_down, next_down, "child"),
            ):
                for index in range(0, len(ids), 400):
                    cursor = (
                        self._c("lineage")
                        .find(
                            {field: {"$in": ids[index : index + 400]}},
                            {
                                "child": 1,
                                "parent": 1,
                                "role": 1,
                                "namespace": 1,
                                "order": 1,
                                "edge": 1,
                            },
                            session=session,
                        )
                        .limit(SEMANTIC_CAP_LINEAGE_MAX_EDGES + 1)
                    )
                    batch = [doc async for doc in cursor]
                    if len(batch) > SEMANTIC_CAP_LINEAGE_MAX_EDGES:
                        raise ValueError("lineage closure exceeds its complete-read budget")
                    for doc in batch:
                        edge = LineageEdge.model_validate_json(doc["edge"])
                        row_namespace = doc.get("namespace")
                        order = doc.get("order")
                        if row_namespace != namespace or type(order) is not int:
                            raise ValueError("lineage closure has foreign or invalid metadata")
                        key = (edge.child, edge.parent, edge.role)
                        if (
                            doc.get("child") != edge.child
                            or doc.get("parent") != edge.parent
                            or doc.get("role") != edge.role
                        ):
                            raise ValueError("lineage closure row disagrees with its edge")
                        seen[key] = (edge, row_namespace, order)
                        next_ids.add(str(doc[next_field]))
                    if len(seen) > SEMANTIC_CAP_LINEAGE_MAX_EDGES:
                        raise ValueError("lineage closure exceeds its complete-read budget")
            visited_up.update(todo_up)
            visited_down.update(todo_down)
            frontier_up = next_up - visited_up
            frontier_down = next_down - visited_down
            if not frontier_up and not frontier_down:
                break
        else:
            if frontier_up or frontier_down:
                raise ValueError("lineage closure exceeds the certified depth")
        return lineage_snapshot_from_rows(tuple(seen.values()), roots, namespace)

    async def lineage_children(
        self, parent_ids: Sequence[str], roles: Sequence[str] | None = None
    ) -> dict[str, list[LineageEdge]]:
        return await self._edges("parent", parent_ids, roles)

    async def delete_lineage(self, edges: Sequence[LineageEdge]) -> int:
        if not edges:
            return 0

        async def body(session: AsyncClientSession) -> int:
            await self._graph_source_guard(session)
            await self._c("counters").find_one_and_update(
                {"_id": "lineage"},
                {"$inc": {"semantic_cap_guard": 1}},
                upsert=True,
                session=session,
            )
            result = await self._c("lineage").delete_many(
                {"$or": [{"child": e.child, "parent": e.parent, "role": e.role} for e in edges]},
                session=session,
            )
            return int(result.deleted_count)

        return await self._transaction(body)
