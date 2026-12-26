"""The events that create, merge and rename entities."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Any

import fastuuid

from memspine.memories.associative.entities import canonical_entity
from memspine.memories.associative.entity_index.names import ALIAS_MARKER, LINK_MARKER, MERGE_MARKER
from memspine.store.events import EventKind, MemoryEvent, fingerprint_payload


def entity_link_event(namespace: str, entity_id: str, target: str) -> MemoryEvent:
    """The resolution pass's link of a deferred / raced entity into its unique match."""
    return MemoryEvent(
        kind=EventKind.MARKER,
        namespace=namespace,
        actor="system",
        payload={
            "marker": LINK_MARKER,
            "link_id": fingerprint_payload({"link": [entity_id, target]}),
            "entity_id": entity_id,
            "target": target,
        },
    )


def merge_event(
    namespace: str, keep: str, absorb: str, evidence: Sequence[str], *, actor: str = "user"
) -> MemoryEvent:
    """An evidence-cited merge of entity ``absorb`` into ``keep`` (both in ``namespace``)."""
    cited = sorted(set(evidence))
    merge_id = fingerprint_payload({"merge": [keep, absorb, cited]})
    return MemoryEvent(
        kind=EventKind.MARKER,
        namespace=namespace,
        actor=actor,
        payload={
            "marker": MERGE_MARKER,
            "merge_id": merge_id,
            "keep": keep,
            "absorb": absorb,
            "evidence": cited,
        },
    )


def alias_event(
    namespace: str, entity_id: str, alias: str, evidence: Sequence[str], *, actor: str = "user"
) -> MemoryEvent:
    """An evidence-cited alias name for ``entity_id``.

    The ``alias_id`` is opaque (a uuid7 minted once into the event, like an entity id): a hash
    of the alias text would survive the text's erasure and be reversible by guessing."""
    cited = sorted(set(evidence))
    canonical = canonical_entity(alias)
    alias_id = str(fastuuid.uuid7())
    return MemoryEvent(
        kind=EventKind.MARKER,
        namespace=namespace,
        actor=actor,
        payload={
            "marker": ALIAS_MARKER,
            "alias_id": alias_id,
            "entity_id": entity_id,
            "alias": canonical,
            "evidence": cited,
        },
    )


def scrub_alias_marker(payload: dict[str, Any], erased: Collection[str]) -> bool:
    """ADR-095 (entity name index copy class): empty the alias text of an ``entity_index.alias``
    marker payload that cites any of the ``erased`` record ids (the alias was read from that
    evidence). The marker, its ids and the evidence ids stay; replay of a scrubbed marker
    contests the entity, as the live undo did. Mutates ``payload``; True when it changed."""
    if payload.get("marker") != ALIAS_MARKER or not payload.get("alias"):
        return False
    evidence = payload.get("evidence")
    if not isinstance(evidence, list) or not {str(e) for e in evidence} & set(erased):
        return False
    payload["alias"] = ""
    return True
