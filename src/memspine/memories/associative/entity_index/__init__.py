"""RM-130 (ADR-089): opaque entity identity, write-time linking and the entity name index.

**Ids are event-sourced.** An entity id (``ent:<ns>:<uuid7>``) is minted once, on the write path
(:func:`resolve_record_links`), and recorded in the WRITE event's ``entity_links`` payload. The
graph projector and this module's :class:`EntityIndexProjector` only read ids from the log; replay
never mints one, so a rebuild reproduces the same ids and the same index.

**Linking rule.** A mention links to an existing entity automatically only when, in the same
namespace and against the *complete* name index, exactly one entity (a merge group counts once)
matches by exact canonical name or alias with a compatible type (``basis=unique_name``). Such a
link stays ``provisional`` until cited identity evidence (an alias or an explicit merge) confirms
the entity. Otherwise:

* no entity has the name: a new entity (``basis=new``);
* only entities of a clashing type have it: a new provisional entity (``basis=type_clash``),
  the clashing entities recorded as candidates;
* two or more compatible candidates: the mention joins the name's ambiguity placeholder
  (``basis=ambiguous``, candidates recorded), creating it when there is none;
* the index is behind the log for the namespace even after a bounded catch-up (the namespace's
  pending events are applied first), or another process's write lands between resolution and
  append: never an auto-link, a new provisional entity (``basis=deferred``, or ``new`` for the
  race).
* an ``entity_ref:<id>`` tag pins the subject (``basis=explicit``, confirmed); ``entity_ref:new``
  makes a distinct new entity.

**Re-linking.** A ``deferred`` or ``new`` entity is never a permanent separate identity by
accident: once the namespace's index is complete, the resolution pass (:func:`relink_events`)
resolves it as the write would have against the complete index at its own sequence (only name
rows older than it count). A unique match gets an ``entity_index.link`` MARKER folding the
entity into that match (still ``provisional``: a link is no identity evidence). The pass runs
before each write's resolution and after each write that minted an entity, so a cross-process
race (two writes both minting "Alice") is repaired by whichever writer sees both.

**Merges and aliases** are MARKER events (``entity_index.merge`` / ``entity_index.alias``) citing
evidence record ids. Forgetting (or erasing) the last live cited record undoes them; the
entities involved are then ``contested``. A merge or alias projected when none of its cited
evidence is live any more (a forget that won the race) is ignored and contests its entities.
A hard erase of any cited record undoes an alias and scrubs the alias text from its marker
(:func:`scrub_alias_marker`). Merges are namespace-local: cross-namespace grantee merges stay
compiled graph rows under the RM-55/F13 visibility rules.

**The index is a projection** kept in storage.records
(:mod:`~memspine.services.storage.entity_index_tables`), written only by
:class:`EntityIndexProjector` and cleared + replayed on rebuild.
"""

from __future__ import annotations

from memspine.memories.associative.entity_index.events import (
    alias_event,
    entity_link_event,
    merge_event,
    scrub_alias_marker,
)
from memspine.memories.associative.entity_index.freshness import _namespace_mark, index_watermark
from memspine.memories.associative.entity_index.linking import (
    _match,
    relink_events,
    resolve_record_links,
    with_entity_links,
)
from memspine.memories.associative.entity_index.names import (
    ALIAS_MARKER,
    ENTITY_STATUSES,
    GONE_KIND,
    INDEX_PROJECTOR,
    LINK_MARKER,
    MERGE_MARKER,
    EntityIndexProjectionIncomplete,
    NameEvictionListener,
    _representative,
    entity_names,
    entity_status,
    link_names,
    record_entity_ids,
)
from memspine.memories.associative.entity_index.pins import (
    capture_pin_witness,
    validate_subject_pin,
)
from memspine.memories.associative.entity_index.projector import (
    _CATCH_UP_PAGE,
    _CATCH_UP_PAGES,
    EntityIndexProjector,
)
from memspine.trust.erasure import LINKS_KEY

__all__ = [
    "ALIAS_MARKER",
    "ENTITY_STATUSES",
    "GONE_KIND",
    "INDEX_PROJECTOR",
    "LINKS_KEY",
    "LINK_MARKER",
    "MERGE_MARKER",
    "_CATCH_UP_PAGE",
    "_CATCH_UP_PAGES",
    "EntityIndexProjectionIncomplete",
    "EntityIndexProjector",
    "NameEvictionListener",
    "_match",
    "_namespace_mark",
    "_representative",
    "alias_event",
    "capture_pin_witness",
    "entity_link_event",
    "entity_names",
    "entity_status",
    "index_watermark",
    "link_names",
    "merge_event",
    "record_entity_ids",
    "relink_events",
    "resolve_record_links",
    "scrub_alias_marker",
    "validate_subject_pin",
    "with_entity_links",
]
