"""Graph projector (D0.1/ADR-015): the association graph as a projection.

Projected kinds:

- ``WRITE`` — one node per record (labels: ``[memory_type]``, properties kept
  minimal: ``namespace``; also the node's ``namespace`` column, KB-1). WRITE
  payloads carrying derivation provenance (``consolidation``/``reflection``
  member ids, P3.1/M13.7) also project ``derived_from`` edges from the derived
  record to each member,
- ``LINK`` — one edge per event (``rel``/``weight``/``reason`` ride as edge
  properties; ``kind`` too when the payload carries one), stored under the
  event's namespace so PPR/BFS/Leiden stay inside one tenant (KB-1). A
  ``weight: 0.0`` LINK is the budget-prune tombstone (ADR-015): the edge is
  upserted inert, and every reader treats weight ``<= 0`` as gone,
- ``FORGET`` — ``delete_node`` cascades every touching edge (M7).

GP-2 (``memories.associative.policies.entity_nodes``, off by default): a WRITE
also projects one ``ent:<namespace>:<uuid7>`` node per entity link the event
records (RM-130: the ids are minted on the write path and read from the WRITE's
``entity_links``, never minted here) and a ``mentions`` edge record -> entity
weighted by the record's trust (:mod:`memspine.memories.associative.entities`). A re-projected record whose
names changed tombstones its stale mentions; a FORGET removes the record's
mentions with its node, and an entity left with no live mention is removed.
Everything is derived from the event alone, so rebuild == incremental.

Idempotency: every operation is an upsert or an idempotent delete, so catch-up
re-delivery and full rebuilds are safe. Known limit (documented, ADR-015): a
DECAY_TRANSITION that changes ``memory_type`` (working→episodic page-out) does
not relabel the node — labels are advisory, never a retrieval gate.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from memspine.derive.information.extract.gliner_mentions import MentionSpan, bind_gliner_mentions
from memspine.memories.associative.entities import (
    ENTITY_LABEL,
    ENTITY_SURFACE_LABEL,
    HAS_MENTION_REL,
    MENTION_OCCURRENCE_LABEL,
    MENTIONS_REL,
    REFERS_TO_REL,
    EntityPolicy,
    canonical_entity,
    is_entity_node,
    surface_node_id,
)
from memspine.memories.associative.entity_index import LINKS_KEY, link_names
from memspine.memories.shared.shared_identity import (
    IDENTITY_ANCHOR_REL,
    IDENTITY_DEP_REL,
    SharedIdentityBinding,
    binding_live,
    edge_properties,
    identity_hub,
)
from memspine.memories.shared.shared_identity import (
    MARKER as SHARED_IDENTITY_MARKER,
)
from memspine.memories.shared.shared_identity import (
    RECHECK_MARKER as SHARED_IDENTITY_RECHECK_MARKER,
)
from memspine.observability.logging import get_logger
from memspine.services.graph.base import GraphEdge, GraphStore
from memspine.store.events import EventKind, MemoryEvent, fingerprint_payload
from memspine.store.projections.projector import Projector
from memspine.store.records import EntityMention, MemoryRecord

__all__ = ["GraphProjector"]

_log = get_logger(__name__)

#: WRITE-payload keys that carry derivation provenance (audit-traced too).
_DERIVATION_KEYS = ("consolidation", "reflection")


class GraphProjector(Projector):
    name = "graph"

    def __init__(
        self,
        store: GraphStore,
        entities: EntityPolicy | None = None,
        embed: Callable[[list[str]], Awaitable[list[list[float]]]] | None = None,
        identity_storage: object | None = None,
    ) -> None:
        self._store = store
        self._entities = entities
        #: GR-3 (``graph.entity_embeddings``): embeds entity names into the graph
        #: store's entity index (native HNSW + FTS on LadybugDB).
        self._embed = embed
        self._identity_storage = identity_storage
        #: TI-1: edges the last WRITE added (mentions + derived_from); read by the inspect hook
        self.last_edges = 0

    async def apply(self, event: MemoryEvent) -> None:
        await self._apply(event)

    async def _apply(self, event: MemoryEvent) -> None:
        if event.kind is EventKind.WRITE:
            self.last_edges = 0
            record = MemoryRecord.model_validate(event.payload["record"])
            await self._store.upsert_node(
                record.record_id,
                labels=[record.memory_type],
                properties={"namespace": record.namespace},
                namespace=record.namespace,
            )
            await self._project_bound_mentions(record)
            if self._entities is not None:
                raw_links = event.payload.get(LINKS_KEY)
                await self._project_mentions(
                    record, raw_links if isinstance(raw_links, list) else []
                )
            for key in _DERIVATION_KEYS:
                derivation = event.payload.get(key)
                if derivation is None:
                    continue
                if not isinstance(derivation, dict):
                    # Malformed provenance must be loud (D-18): a silent skip
                    # here drops derived_from edges from the projection forever.
                    _log.warning(
                        "graph_projector.malformed_derivation",
                        seq=event.seq,
                        key=key,
                        got=type(derivation).__name__,
                    )
                    continue
                members = derivation.get("member_record_ids")
                if not isinstance(members, list):
                    _log.warning(
                        "graph_projector.malformed_member_record_ids",
                        seq=event.seq,
                        key=key,
                        got=type(members).__name__,
                    )
                    continue
                for member in members:
                    await self._store.upsert_edge(
                        record.record_id,
                        str(member),
                        "derived_from",
                        {"weight": 1.0, "reason": key},
                        namespace=record.namespace,
                    )
                    self.last_edges += 1
            await self._reconcile_identity_source(record.record_id)
        elif event.kind is EventKind.LINK:
            payload = event.payload
            properties: dict[str, object] = {
                "weight": float(payload.get("weight", 1.0)),
                "reason": str(payload.get("reason", "")),
            }
            kind = payload.get("kind")
            if isinstance(kind, str) and kind:
                properties["kind"] = kind
            extra = payload.get("props")
            if isinstance(extra, dict):  # F-02c: typed edge properties of a compiled edge
                properties.update({str(k): v for k, v in extra.items() if k != "weight"})
            for side in ("src_node", "dst_node"):  # F-02c: labelled nodes the compiler owns
                node = payload.get(side)
                if isinstance(node, dict):
                    await self._store.upsert_node(
                        str(payload["src" if side == "src_node" else "dst"]),
                        labels=[str(x) for x in node.get("labels", ())],
                        properties=dict(node.get("properties") or {}),
                        namespace=event.namespace,
                    )
            rel = str(payload.get("rel", "related"))
            await self._store.upsert_edge(
                str(payload["src"]),
                str(payload["dst"]),
                rel,
                properties,
                namespace=event.namespace,
            )
        elif event.kind is EventKind.FORGET:
            # A forgotten memory must stop being reachable (M7): the node and
            # every touching edge go, both soft and hard forget.
            record_id = str(event.payload["record_id"])
            await self._reconcile_identity_source(record_id)
            occurrences = await self._mention_occurrences(record_id)
            surfaces: list[str] = []
            for occurrence in occurrences:
                surfaces.extend(
                    edge.dst
                    for edge in await self._store.edges_of(occurrence)
                    if edge.src == occurrence and edge.rel_type == REFERS_TO_REL
                )
            mentioned = await self._mentioned(record_id) if self._entities is not None else []
            await self._store.delete_node(record_id)
            for occurrence in occurrences:
                await self._store.delete_node(occurrence)
            await self._drop_orphans(mentioned)
            await self._drop_surface_orphans(surfaces)
        elif (
            event.kind is EventKind.MARKER and event.payload.get("marker") == SHARED_IDENTITY_MARKER
        ):
            await self._project_shared_identity(event)
        elif (
            event.kind is EventKind.MARKER
            and event.payload.get("marker") == SHARED_IDENTITY_RECHECK_MARKER
        ):
            binding = SharedIdentityBinding.model_validate(event.payload["binding"])
            await self._reconcile_identity_pair(binding)
        elif (
            event.kind is EventKind.DECAY_TRANSITION
            and event.payload.get("transition") == "grant->archived"
        ):
            await self._reconcile_identity_source(str(event.payload["record_id"]))

    async def _project_shared_identity(self, event: MemoryEvent) -> None:
        if self._identity_storage is None:
            return
        raw = event.payload.get("binding")
        if not isinstance(raw, dict) or not raw.get("id"):
            return  # hard-erasure scrubbed this canonical marker
        binding = SharedIdentityBinding.model_validate(raw)
        if binding.grantee != event.namespace or not await binding_live(
            self._identity_storage, binding
        ):
            return
        hub = identity_hub(binding.id)
        await self._store.upsert_node(
            hub,
            labels=["shared_identity_dependency"],
            properties={"namespace": binding.grantee},
            namespace=binding.grantee,
        )
        await self._store.upsert_edge(
            hub,
            binding.keep.id,
            IDENTITY_ANCHOR_REL,
            {"weight": 0.0, "binding": binding.model_dump(mode="json")},
            namespace=binding.grantee,
        )
        refs = [
            binding.grant,
            *binding.evidence,
            *binding.citations,
            *binding.keep.sources,
            *binding.absorb.sources,
        ]
        for ref in {(ref.id, ref.version): ref for ref in refs}.values():
            await self._store.upsert_edge(
                ref.id,
                hub,
                IDENTITY_DEP_REL,
                {"weight": 0.0},
                namespace=binding.grantee,
            )

        await self._reconcile_identity_pair(binding)

    async def _identity_edge(self, binding: SharedIdentityBinding) -> GraphEdge | None:
        edges = await self._store.frontier_edges(
            [binding.keep.id], namespace=binding.grantee, rel_type="same_as"
        )
        return next(
            (
                edge
                for edge in edges
                if edge.src == binding.keep.id and edge.dst == binding.absorb.id
            ),
            None,
        )

    async def _reconcile_identity_source(self, record_id: str) -> None:
        if self._identity_storage is None:
            return
        bindings: dict[str, SharedIdentityBinding] = {}
        for dep in await self._store.edges_of(record_id):
            if dep.rel_type != IDENTITY_DEP_REL or dep.src != record_id:
                continue
            for anchor in await self._store.edges_of(dep.dst):
                if anchor.rel_type != IDENTITY_ANCHOR_REL or anchor.src != dep.dst:
                    continue
                try:
                    binding = SharedIdentityBinding.model_validate(anchor.properties["binding"])
                except Exception:
                    continue
                bindings[binding.id] = binding
        for binding in bindings.values():
            await self._reconcile_identity_pair(binding)

    async def _reconcile_identity_pair(self, binding: SharedIdentityBinding) -> None:
        if self._identity_storage is None:
            return
        edge = await self._identity_edge(binding)
        supports: list[SharedIdentityBinding] = []
        for anchor in await self._store.edges_of(binding.keep.id):
            if anchor.rel_type != IDENTITY_ANCHOR_REL or anchor.dst != binding.keep.id:
                continue
            try:
                support = SharedIdentityBinding.model_validate(anchor.properties["binding"])
            except Exception:
                continue
            if (
                anchor.src != identity_hub(support.id)
                or support.grantee != binding.grantee
                or support.keep.id != binding.keep.id
                or support.absorb.id != binding.absorb.id
            ):
                continue
            if await binding_live(self._identity_storage, support):
                supports.append(support)
            else:
                await self._store.delete_node(identity_hub(support.id))
        if edge is None and not supports:
            return
        await self._store.upsert_edge(
            binding.keep.id,
            binding.absorb.id,
            "same_as",
            edge_properties(supports),
            namespace=binding.grantee,
        )

    async def _mention_occurrences(self, record_id: str) -> list[str]:
        """Occurrence nodes currently projected for ``record_id``."""
        return [
            edge.dst
            for edge in await self._store.edges_of(record_id)
            if edge.src == record_id and edge.rel_type == HAS_MENTION_REL and edge.weight > 0
        ]

    async def _project_bound_mentions(self, record: MemoryRecord) -> None:
        """BI-08: project every exact annotation as an individual occurrence.

        The occurrence identity includes the complete source binding and offsets;
        replay therefore upserts the same nodes, while a new source version cannot
        overwrite the provenance of an older occurrence.  These edges are always
        explicitly unasserted and are never relation evidence.
        """
        mentions = record.fingerprint.entity_mentions
        if mentions:
            rebound = bind_gliner_mentions(
                record,
                (
                    MentionSpan(
                        text=mention.text,
                        label=mention.label,
                        start=mention.start,
                        end=mention.end,
                        confidence=mention.confidence,
                        asserted=False,
                    )
                    for mention in mentions
                ),
            )
            if rebound != mentions:
                raise ValueError("entity mentions do not match the current source binding")
        try:
            existing = await self._mention_occurrences(record.record_id)
        except Exception:
            # A plain WRITE with no bound annotations must not add a new graph
            # dependency to the write path.  Graph evolution already reports
            # provider failures and can catch up from the event log.  A batch
            # that actually carries mentions remains loud so it cannot be
            # acknowledged without projecting its source-bound occurrences.
            if mentions:
                raise
            return
        wanted: dict[str, tuple[EntityMention, str]] = {}
        for mention in mentions:
            identity = {
                "namespace": mention.source_namespace,
                "record_id": mention.source_record_id,
                "version": mention.source_version,
                "content_fingerprint": mention.source_content_fingerprint,
                "binding_hash": mention.source_binding_hash,
                "label": mention.label,
                "start": mention.start,
                "end": mention.end,
                "text": mention.text,
            }
            occurrence_id = f"mention:{mention.source_namespace}:{fingerprint_payload(identity)}"
            surface = canonical_entity(mention.text)
            surface_id = surface_node_id(mention.source_namespace, mention.label, surface)
            wanted[occurrence_id] = (mention, surface_id)

        stale = [node_id for node_id in existing if node_id not in wanted]
        stale_surfaces: list[str] = []
        for occurrence_id in stale:
            stale_surfaces.extend(
                edge.dst
                for edge in await self._store.edges_of(occurrence_id)
                if edge.src == occurrence_id and edge.rel_type == REFERS_TO_REL
            )
            await self._store.delete_node(occurrence_id)

        for occurrence_id, (mention, surface_id) in wanted.items():
            properties = {
                "namespace": mention.source_namespace,
                "source_record_id": mention.source_record_id,
                "source_version": mention.source_version,
                "source_content_fingerprint": mention.source_content_fingerprint,
                "source_binding_hash": mention.source_binding_hash,
                "label": mention.label,
                "text": mention.text,
                "start": mention.start,
                "end": mention.end,
                "confidence": mention.confidence,
                "source_role": mention.source_role,
                "source_channel": mention.source_channel,
                "source_message_id": mention.source_message_id,
                "sender_id": mention.sender_id,
                "sender_role": mention.sender_role,
                "created_at": mention.created_at,
                "asserted": False,
            }
            await self._store.upsert_node(
                occurrence_id,
                labels=[MENTION_OCCURRENCE_LABEL],
                properties=properties,
                namespace=record.namespace,
            )
            await self._store.upsert_node(
                surface_id,
                labels=[ENTITY_SURFACE_LABEL, mention.label],
                properties={
                    "namespace": record.namespace,
                    "label": mention.label,
                    "surface": canonical_entity(mention.text),
                    "asserted": False,
                },
                namespace=record.namespace,
            )
            edge_properties = {
                "weight": 1.0,
                "asserted": False,
                "source_version": mention.source_version,
                "source_content_fingerprint": mention.source_content_fingerprint,
                "start": mention.start,
                "end": mention.end,
            }
            await self._store.upsert_edge(
                record.record_id,
                occurrence_id,
                HAS_MENTION_REL,
                edge_properties,
                namespace=record.namespace,
            )
            await self._store.upsert_edge(
                occurrence_id,
                surface_id,
                REFERS_TO_REL,
                edge_properties,
                namespace=record.namespace,
            )
        self.last_edges += len(wanted) * 2
        await self._drop_surface_orphans(stale_surfaces)

    async def _drop_surface_orphans(self, surface_ids: list[str]) -> None:
        for surface_id in dict.fromkeys(surface_ids):
            edges = await self._store.edges_of(surface_id)
            if not any(edge.rel_type == REFERS_TO_REL and edge.weight > 0 for edge in edges):
                await self._store.delete_node(surface_id)

    async def _mentioned(self, record_id: str, live_only: bool = False) -> list[str]:
        """The entity nodes ``record_id``'s ``mentions`` edges point at."""
        return [
            edge.dst
            for edge in await self._store.edges_of(record_id)
            if edge.rel_type == MENTIONS_REL
            and edge.src == record_id
            and is_entity_node(edge.dst)
            and (edge.weight > 0 or not live_only)
        ]

    async def _project_mentions(self, record: MemoryRecord, links: list[object]) -> None:
        """GP-2: entity nodes + ``mentions`` edges for one WRITE (idempotent). The entity ids
        are the event's recorded links (RM-130); a record whose links name nothing it still
        carries (a redacted record) projects none."""
        weight = max(0.0, min(1.0, record.trust))
        pairs = (
            [
                (str(link["entity_id"]), name)
                for name, link in link_names(record, [x for x in links if isinstance(x, dict)])
            ]
            if weight > 0
            else []
        )
        wanted = list(dict.fromkeys(node for node, _ in pairs))
        stale = [
            node
            for node in await self._mentioned(record.record_id, live_only=True)
            if node not in wanted
        ]
        for node_id in wanted:
            await self._store.upsert_node(
                node_id,
                labels=[ENTITY_LABEL],
                properties={"namespace": record.namespace},
                namespace=record.namespace,
            )
        if self._embed is not None and pairs:
            await self._embed_entities(record.namespace, pairs)
        for node_id in wanted:
            await self._store.upsert_edge(
                record.record_id,
                node_id,
                MENTIONS_REL,
                {"weight": weight, "reason": "entity"},
                namespace=record.namespace,
            )
        self.last_edges += len(wanted)
        for node_id in stale:
            # The port has no single-edge delete: a weight-0 tombstone (ADR-015).
            await self._store.upsert_edge(
                record.record_id,
                node_id,
                MENTIONS_REL,
                {"weight": 0.0, "reason": "entity"},
                namespace=record.namespace,
            )
        await self._drop_orphans(stale)

    async def _embed_entities(self, namespace: str, pairs: list[tuple[str, str]]) -> None:
        """GR-3: the entity names' embeddings into the store's entity index. An
        enhancer: a failure is logged and the graph projection goes on."""
        upsert = getattr(self._store, "upsert_entity_vector", None)
        if upsert is None or self._embed is None:
            return
        try:
            vectors = await self._embed([name for _, name in pairs])
            for (node_id, name), vector in zip(pairs, vectors, strict=True):
                await upsert(namespace, node_id, name, vector)
        except Exception as exc:
            _log.warning("graph.entity_embedding_failed", namespace=namespace, error=str(exc))

    async def _drop_orphans(self, entity_ids: list[str]) -> None:
        """Remove each entity node no live ``mentions`` edge points at any more."""
        for node_id in dict.fromkeys(entity_ids):
            edges = await self._store.edges_of(node_id)
            if not any(e.rel_type == MENTIONS_REL and e.weight > 0 for e in edges):
                await self._store.delete_node(node_id)

    async def reset(self) -> None:
        await self._store.clear()
