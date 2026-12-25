"""Resolve: moves, reply links and pending references between a window's facts."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from memspine.config import constants
from memspine.derive.information.check import role_filter
from memspine.schemas.durable.common import OwnerScope
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.workers.windows.sources import _evidence_sources
from memspine.workers.windows.state import WindowState


class ResolvePart(WindowState):
    """Resolve: moves, reply links and pending references between a window's facts."""

    async def _reply_move_origin(
        self, ns: str, reply: MemoryRecord, scope: OwnerScope
    ) -> tuple[Any | None, MemoryRecord | None]:
        """Load only the canonical parent of a live explicit reply for the F5 rule."""
        from memspine.derive.information.extract.discourse_rules import reply_move_origin
        from memspine.derive.information.extract.non_generative_facts import (
            assertion_owner,
            document_owner,
        )

        message = reply.source.message
        if not isinstance(message, dict) or reply.namespace != ns:
            return None, None
        reply_id = message.get("reply_to")
        if not isinstance(reply_id, str) or not reply_id:
            return None, None
        parent_tags = [
            tag[len(constants.REPLY_TO_PREFIX) :]
            for tag in reply.tags
            if tag.startswith(constants.REPLY_TO_PREFIX)
        ]
        if len(parent_tags) != 1:
            return None, None
        parent = await self._get(parent_tags[0])
        if (
            parent is None
            or parent.namespace != ns
            or parent.status is not RecordStatus.ACTIVATED
            or parent.quarantined
            or parent.instruction_flag
            or parent.source.role != "user"
            or reply.source.role != "user"
            or document_owner(parent) is not None
            or document_owner(reply) is not None
            or role_filter.block_reason(parent.tags) is not None
            or parent.recorded_at > reply.recorded_at
            or (
                parent.source_at is not None
                and reply.source_at is not None
                and parent.source_at.utcoffset() is not None
                and reply.source_at.utcoffset() is not None
                and parent.source_at > reply.source_at
            )
        ):
            return None, None
        old_message = parent.source.message
        if not isinstance(old_message, dict) or old_message.get("message_id") != reply_id:
            return None, None
        owner = assertion_owner(reply)
        if owner is None or owner != assertion_owner(parent):
            return None, None
        return reply_move_origin(reply, parent, scope, owner), parent

    async def _resolve_moves(
        self, ns: str, records: Sequence[MemoryRecord], result: Any, window: Sequence[Any]
    ) -> Any:
        """RM-167: give each stated move of ``result`` the known home of the same sender it
        ends, among the stored claims and the claims of this window's earlier turns."""
        if not any(fact.predicate == "move_destination" for fact in result.facts):
            return result
        from memspine.derive.information.extract.discourse_rules import resolve_move

        claims = await self._list_claims(ns) if self._list_claims is not None else []
        sources = {record.record_id: record for record in records}
        for source_id in {sid for claim in claims for sid in claim.source.parents} - set(sources):
            found = await self._get(source_id)
            if found is not None:
                sources[source_id] = found
        facts, unresolved = resolve_move(result.facts, claims, window=window, records=sources)
        self._counts["rule_moves_resolved"] += sum(
            fact.target is not None and fact.target.action == "end" for fact in facts
        )
        return result.model_copy(
            update={"facts": tuple(facts), "unresolved": (*result.unresolved, *unresolved)}
        )

    async def _resolve_pending(
        self, ns: str, record: MemoryRecord, result: Any
    ) -> tuple[Any, list[MemoryRecord]]:
        """RM-22 / RM-54: bind each pending correction or cancellation of ``result`` to the one
        live prior claim of the same sender it names (a grounded candidate with its target), or
        keep it as an unresolved annotation. Returns the result without pending changes and the
        stored sources the resolved candidates cite besides ``record``."""
        pending = tuple(getattr(result, "pending", ()) or ())
        if not pending:
            return result, []
        from memspine.derive.information.extract.discourse_rules import resolve_pending
        from memspine.derive.information.extract.non_generative_facts import UnresolvedFactCandidate

        claims = await self._list_claims(ns) if self._list_claims is not None else []
        sources: dict[str, MemoryRecord | None] = {record.record_id: record}

        async def load(source_id: str) -> MemoryRecord | None:
            if source_id not in sources:
                sources[source_id] = await self._get(source_id)
            return sources[source_id]

        for claim in claims:
            for parent in claim.source.parents:
                await load(parent)

        def message_of(source_id: str) -> str | None:
            found = sources.get(source_id)
            message = found.source.message if found is not None else None
            value = message.get("message_id") if isinstance(message, dict) else None
            return value if isinstance(value, str) else None

        facts = list(result.facts)
        unresolved = list(result.unresolved)
        cited: dict[str, MemoryRecord] = {}
        live = {k: v for k, v in sources.items() if v is not None}
        for change in pending:
            candidate, note, extra = resolve_pending(
                change, claims, message_of=message_of, records=live
            )
            if candidate is None:
                unresolved.append(
                    note
                    or UnresolvedFactCandidate(
                        source_id=record.record_id,
                        source_version=record.version,
                        reason="correction_requires_resolution",
                    )
                )
                continue
            missing = [sid for sid in extra if live.get(sid) is None]
            if missing:
                unresolved.append(
                    UnresolvedFactCandidate(
                        source_id=record.record_id,
                        source_version=record.version,
                        reason="cancellation_target_not_found",
                        attribute=change.kind,
                        value=change.old_value,
                        span=change.evidence.span,
                    )
                )
                continue
            cited.update({sid: live[sid] for sid in extra if sid != record.record_id})
            facts.append(candidate)
            self._counts[f"rule_{change.kind}s_resolved"] += 1
        resolved = result.model_copy(
            update={"facts": tuple(facts), "unresolved": tuple(unresolved), "pending": ()}
        )
        return resolved, list(cited.values())

    def _storable_facts(
        self, envelopes: Sequence[Any], records: Sequence[MemoryRecord]
    ) -> list[Any]:
        """The rule envelopes ``_store_rule_facts`` deposits: a deposit door exists and at least
        one evidence source is a live input of the window. The effect count is planned before
        the deposits, so it is taken from this same filter (RM-143 (d))."""
        if self._deposit_fact is None:
            return []
        live = {record.record_id for record in records}
        return [env for env in envelopes if any(sid in live for sid in _evidence_sources(env))]
