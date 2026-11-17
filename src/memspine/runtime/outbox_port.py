"""Durable outbox job and item contract shared by SQL and MongoDB.

The job book is synchronous because JobBook makes short, atomic store calls on a
worker thread. A records provider lends the backing connection; this port owns none.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from memspine.runtime.jobs import JobStore
from memspine.schemas.durable.common import OwnerScope

__all__ = ["EffectFence", "OutboxStore"]


class EffectFence(StrEnum):
    """Result of the source-aware effect authorization and finalization door."""

    AUTHORIZED = "authorized"
    COMPLETE = "complete"
    OK = "ok"
    BUSY = "busy"
    STALE_LEASE = "stale_lease"
    STALE_SOURCE = "stale_source"
    REPLAY_DIVERGED = "replay_diverged"

    def __bool__(self) -> bool:
        return self in (EffectFence.AUTHORIZED, EffectFence.COMPLETE, EffectFence.OK)


@runtime_checkable
class OutboxStore(JobStore, Protocol):
    """JobStore plus the durable item, draft, source and effect operations runners use."""

    def close(self) -> None: ...
    def prune_finished(self, scope: OwnerScope, stage: str, keep: int) -> int: ...
    def hole_scopes(self, stage: str) -> list[OwnerScope]: ...
    def put_item(
        self, scope: OwnerScope, stage: str, payload: dict[str, Any], at: datetime
    ) -> int: ...
    def stage_items(
        self, scope: OwnerScope, stage: str, payloads: Sequence[dict[str, Any]], at: datetime
    ) -> None: ...
    def promote_staged(
        self,
        scope: OwnerScope,
        stage: str,
        staged_offset: int,
        at: datetime,
        underived: bool = False,
    ) -> int | None: ...
    def prune_promoted_staged(self, scope: OwnerScope, stage: str, through: int) -> int: ...
    def get_item(self, scope: OwnerScope, stage: str, offset: int) -> dict[str, Any] | None: ...
    def last_offset(self, scope: OwnerScope, stage: str) -> int: ...
    def items_after(
        self, scope: OwnerScope, stage: str, after: int
    ) -> list[tuple[int, dict[str, Any]]]: ...
    def item_scopes(self, stage: str) -> list[OwnerScope]: ...
    def set_item(
        self, scope: OwnerScope, stage: str, offset: int, payload: dict[str, Any]
    ) -> None: ...
    def put_draft(
        self, scope: OwnerScope, stage: str, payload: dict[str, Any] | None, at: datetime
    ) -> None: ...
    def update_draft(
        self,
        scope: OwnerScope,
        stage: str,
        upsert: Sequence[dict[str, Any]],
        remove: Sequence[tuple[str, str]],
        at: datetime,
    ) -> int: ...
    def delete_draft_record(self, scope: OwnerScope, stage: str, record_id: str) -> int: ...
    def draft_has_record(self, scope: OwnerScope, stage: str, record_id: str) -> bool: ...
    def get_draft(self, scope: OwnerScope, stage: str) -> dict[str, Any] | None: ...
    def mark_sources(
        self, scope: OwnerScope, stage: str, sources: Sequence[dict[str, Any]], at: datetime
    ) -> list[str]: ...
    def source_snapshots(
        self, scope: OwnerScope, stage: str, record_ids: Sequence[str]
    ) -> list[dict[str, Any]]: ...
    def erased_sources(
        self, scope: OwnerScope, stage: str, record_ids: Sequence[str]
    ) -> list[str]: ...
    def erase_source(self, scope: OwnerScope, stage: str, record_id: str) -> bool: ...
    def has_source(self, scope: OwnerScope, stage: str, record_id: str) -> bool: ...
    def authorize_effects(
        self,
        *,
        job_id: str,
        epoch: int,
        scope: OwnerScope,
        stage: str,
        offset: int,
        effects: Sequence[dict[str, Any]],
        sources: Sequence[dict[str, Any]],
        at: datetime,
    ) -> EffectFence: ...
    def finalize_effects(
        self,
        *,
        job_id: str,
        epoch: int,
        effects: Sequence[dict[str, Any]],
        failure: dict[str, Any] | None,
        at: datetime,
    ) -> EffectFence: ...
    def effect_status(self, scope: OwnerScope) -> list[dict[str, Any]]: ...
    def completed_effects_for_item(
        self,
        scope: OwnerScope,
        stage: str,
        offset: int,
        sources: Sequence[dict[str, Any]],
    ) -> list[dict[str, Any]] | None: ...
    def item_created_at(self, scope: OwnerScope, stage: str, offset: int) -> datetime | None: ...
    def backlog(
        self, scope: OwnerScope | None = None, stage: str | None = None
    ) -> tuple[int, datetime | None]: ...
    def live_scopes(self) -> list[tuple[OwnerScope, str]]: ...
    def prune_items(self, scope: OwnerScope, stage: str, through: int) -> int: ...
