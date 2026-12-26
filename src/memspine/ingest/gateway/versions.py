"""Retiring the records of an earlier version of a source."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from memspine.observability import tap
from memspine.store.records import RecordStatus


@dataclass(frozen=True)
class SourceVersioner:
    """Chunk diff plus version events (W-24): a changed source re-points or retires its derived items.

    The diff itself is ``IntakeBook``'s (``VersionPlan``): unchanged chunks keep their record, changed
    ones are new records, vanished ones are retracted. :meth:`retire` is the second half: it archives
    the retracted chunk records and, through lineage, every derived record whose parents are all
    retired; a derived record that keeps a live parent is re-pointed (its edges to the retired parents
    are dropped from the lineage table). Idempotent: running it twice changes nothing more.
    """

    eng: Any

    async def retire(
        self,
        ns: str,
        retracted: Sequence[str],
        fresh: Sequence[str] = (),
        *,
        version: int = 1,
    ) -> dict[str, list[str]]:
        eng = self.eng
        storage = eng._require_started()
        records = await storage.list_records(ns)
        by_id = {r.record_id: r for r in records}
        live_status = (RecordStatus.ARCHIVED, RecordStatus.DELETED)
        retiring: set[str] = {
            r for r in retracted if r in by_id and by_id[r].status not in live_status
        }
        archived_before = {r for r in retracted if r in by_id and by_id[r].status in live_status}
        repointed: dict[str, set[str]] = {}
        frontier = set(retiring)
        while frontier:
            nxt: set[str] = set()
            for rec in records:
                if rec.record_id in retiring or rec.status in live_status:
                    continue
                parents = set(rec.source.parents)
                gone = parents & (retiring | archived_before)
                if not gone:
                    continue
                if parents - (retiring | archived_before):
                    repointed.setdefault(rec.record_id, set()).update(gone)
                else:
                    nxt.add(rec.record_id)
            retiring |= nxt
            frontier = nxt
        # a record whose last live parent went in a later round is retired, not re-pointed
        repointed = {k: v for k, v in repointed.items() if k not in retiring}
        if retiring:
            from memspine.derive.pipeline.stages.offline_common import archive_records

            async with eng._write_locks.setdefault(ns, asyncio.Lock()):
                await archive_records(
                    eng._append_and_project, ns, sorted(retiring), "intake_version", "source_edited"
                )
        edges_removed = 0
        if eng._config().write.lineage_table:
            from memspine.schemas.durable.lineage import LineageEdge

            drop = [
                LineageEdge(child=c, parent=p, role="support")
                for c, ps in repointed.items()
                for p in ps
            ]
            if drop:
                edges_removed = await storage.delete_lineage(drop)
            old = sorted(retracted)
            links = [
                LineageEdge(
                    child=new, parent=o, role="version_of", parent_version=max(1, version - 1)
                )
                for new, o in zip(fresh, old, strict=False)
            ]
            if links:
                await storage.add_lineage(links, ns)
        tap.event(
            "write.intake.retire",
            retracted=len(retracted),
            archived=len(retiring),
            repointed=len(repointed),
            edges_removed=edges_removed,
        )
        return {"archived": sorted(retiring), "repointed": sorted(repointed)}
