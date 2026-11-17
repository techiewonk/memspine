"""ADR-089 exact-name entity selection shared by ordinary and native pin doors."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

MAX_CHAIN = 16


def types_compatible(existing: str | None, requested: str | None) -> bool:
    return existing is None or requested is None or existing == requested


class SelectRows(Protocol):
    async def __call__(
        self,
        namespace: str,
        kind: str,
        *,
        key: str | None = None,
        ref: str | None = None,
    ) -> Sequence[Any]: ...


class IncompleteEntityDecision(ValueError):
    """A native snapshot cannot certify the selector's complete group result."""


@dataclass(frozen=True)
class EntityGroup:
    entity_id: str
    entity_type: str | None
    basis: str | None


@dataclass(frozen=True)
class MatchDecision:
    outcome: Literal["none", "type_clash", "unique", "ambiguous"]
    selected_id: str | None
    candidates: tuple[str, ...]


def select_groups(groups: Mapping[str, EntityGroup], requested_type: str | None) -> MatchDecision:
    """The unchanged ADR-089 real/placeholder decision over representative groups."""
    if not groups:
        return MatchDecision("none", None, ())
    compatible = {
        eid: row for eid, row in groups.items() if types_compatible(row.entity_type, requested_type)
    }
    if not compatible:
        return MatchDecision("type_clash", None, tuple(sorted(groups)))
    real = sorted(e for e, row in compatible.items() if row.basis != "ambiguous")
    placeholders = sorted(e for e, row in compatible.items() if row.basis == "ambiguous")
    if len(real) <= 1:
        return MatchDecision("unique", real[0] if real else placeholders[0], ())
    return MatchDecision("ambiguous", placeholders[0] if placeholders else None, tuple(real))


async def representative(
    select_rows: SelectRows,
    namespace: str,
    entity_id: str,
    *,
    through_seq: int | None = None,
    strict: bool = False,
) -> str:
    """Follow the same first merge row and sequence cutoff as the existing resolver."""
    current = entity_id
    seen: set[str] = set()
    for _ in range(MAX_CHAIN):
        if strict and current in seen:
            raise IncompleteEntityDecision("entity merge chain is cyclic")
        seen.add(current)
        kept = await select_rows(namespace, "merge", ref=current)
        if through_seq is not None:
            kept = [row for row in kept if row.seq <= through_seq]
        if not kept:
            return current
        current = kept[0].entity_id
    if strict:
        raise IncompleteEntityDecision("entity merge chain exceeds the supported bound")
    return current


async def match_index(
    select_rows: SelectRows,
    namespace: str,
    name: str,
    entity_type: str | None,
    *,
    before_seq: int | None = None,
    exclude: str | None = None,
    strict: bool = False,
) -> MatchDecision:
    """Read every relevant row from one view, then apply the pure selector."""
    rows = await select_rows(namespace, "name", key=name)
    if before_seq is not None:
        rows = [row for row in rows if row.seq < before_seq]
    groups: dict[str, EntityGroup] = {}
    for entity_id in dict.fromkeys(row.entity_id for row in rows):
        rep = await representative(
            select_rows,
            namespace,
            entity_id,
            through_seq=before_seq - 1 if before_seq is not None else None,
            strict=strict,
        )
        if exclude is not None and rep == exclude:
            continue
        entity_rows = await select_rows(namespace, "entity", key=rep)
        if strict and len(entity_rows) > 1:
            raise IncompleteEntityDecision("entity representative is ambiguous")
        if strict and not entity_rows:
            raise IncompleteEntityDecision("entity representative is missing")
        if entity_rows and (before_seq is None or entity_rows[0].seq < before_seq):
            row = entity_rows[0]
            groups.setdefault(
                rep,
                EntityGroup(rep, row.data.get("type"), row.data.get("basis")),
            )
    return select_groups(groups, entity_type)
