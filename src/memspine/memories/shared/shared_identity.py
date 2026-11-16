"""Evidence-backed, grantee-only identity bindings over namespace-owned entities.

The canonical binding is a MARKER event. Its graph edge is a disposable projection;
every replay rechecks the current grant and pinned sources before restoring it.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

import orjson
from pydantic import BaseModel, ConfigDict, Field

from memspine.exceptions import ConflictError
from memspine.memories.shared.grants import parse_grant
from memspine.schemas.durable.common import SourceRef
from memspine.services.graph.qualifiers import EdgeQualifiers, with_qualifiers
from memspine.services.storage.entity_index_tables import entity_index_store_of
from memspine.store.events import EventKind, MemoryEvent, canonical_payload
from memspine.store.records import MemoryRecord, RecordStatus, SourceInfo
from memspine.store.scope import grant_allows
from memspine.trust.privacy import current_principal, inherited_consent, inherited_pii
from memspine.trust.visibility import restrict_to_parents, visible_to

MARKER = "shared_identity.binding"
ASSERTION_MARKER = "shared_identity.assertion"
ASSERTION_WRITE_ATTESTATION = "shared_identity_assertion_attested"
RECHECK_MARKER = "shared_identity.recheck"
ASSERTION_ATTRIBUTE = "identity_assertion"
IDENTITY_DEP_REL = "shared_identity_dep"
IDENTITY_ANCHOR_REL = "shared_identity_anchor"
_CLEANUP_ACTIVE: ContextVar[frozenset[int]] = ContextVar(
    "shared_identity_cleanup", default=frozenset()
)
_CLEANUP_DEFERRED: ContextVar[bool] = ContextVar("shared_identity_cleanup_deferred", default=False)


@contextmanager
def defer_cleanup() -> Iterator[None]:
    """Defer nested grant cleanup until the assertion writer releases its lock."""
    token = _CLEANUP_DEFERRED.set(True)
    try:
        yield
    finally:
        _CLEANUP_DEFERRED.reset(token)


def identity_hub(binding_id: str) -> str:
    return f"siddep:{binding_id}"


def scrub_binding_marker(payload: dict[str, Any], erased: set[str]) -> bool:
    """Remove a binding's source-qualified copy when any cited source is erased."""
    raw = payload.get("binding")
    if payload.get("marker") != MARKER or not isinstance(raw, dict):
        return False
    lineage = raw.get("lineage")
    if not isinstance(lineage, list) or not erased.intersection(map(str, lineage)):
        return False
    payload["binding"] = {}
    return True


def scrub_assertion_marker(payload: dict[str, Any], erased: set[str]) -> bool:
    """Remove a legacy hard-erased typed assertion's content digest from the log."""
    if payload.get("marker") != ASSERTION_MARKER or payload.get("record_id") not in erased:
        return False
    payload["content_digest"] = ""
    return True


class QualifiedEntityRef(BaseModel):
    """An entity ID qualified by its owning namespace and live source versions."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    namespace: str = Field(min_length=1)
    id: str = Field(min_length=1)
    sources: tuple[SourceRef, ...] = Field(min_length=1)


class SharedIdentityBinding(BaseModel):
    """A single independently authorized identity path; no source text is copied."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    id: str
    grantee: str
    keep: QualifiedEntityRef
    absorb: QualifiedEntityRef
    grant: SourceRef
    allowed_types: tuple[str, ...] | None
    evidence: tuple[SourceRef, ...]
    assertion_digests: tuple[str, ...]
    citations: tuple[SourceRef, ...]
    known_at: datetime
    lineage: tuple[str, ...]
    dependents: tuple[str, ...] = ()


class IdentityAssertion(BaseModel):
    """Operator-authored relation over qualified owned IDs, backed by pinned sources."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    grantee: str
    keep: QualifiedEntityRef
    absorb: QualifiedEntityRef
    grant: SourceRef
    allowed_types: tuple[str, ...] | None
    source_evidence: tuple[SourceRef, ...] = Field(min_length=1)


def _live(record: MemoryRecord | None, ref: SourceRef) -> bool:
    return bool(
        record is not None
        and record.record_id == ref.id
        and record.version == ref.version
        and record.status is RecordStatus.ACTIVATED
        and not record.quarantined
    )


def _readable(eng: Any, record: MemoryRecord) -> bool:
    """Apply the current principal and read purpose to an identity source."""
    viewer = current_principal()
    return eng._consent_ok(record) and (viewer is None or visible_to(record, viewer))


async def binding_readable(eng: Any, binding: SharedIdentityBinding) -> bool:
    """Read authorization is evaluated anew for each purpose and viewer."""
    storage = eng._require_started()
    for ref in [
        binding.grant,
        *binding.keep.sources,
        *binding.absorb.sources,
        *binding.evidence,
        *binding.citations,
    ]:
        record = await storage.get_record(ref.id)
        if record is None or not _readable(eng, record):
            return False
    return True


async def binding_live(storage: Any, binding: SharedIdentityBinding) -> bool:
    """Current authorization takes precedence over every historical graph view."""
    grant_record = await storage.get_record(binding.grant.id)
    if not _live(grant_record, binding.grant):
        return False
    assert grant_record is not None
    grant = parse_grant(grant_record)
    if (
        grant is None
        or grant.grantor != binding.absorb.namespace
        or grant.grantee != binding.grantee
    ):
        return False
    if grant.memory_types != (
        frozenset(binding.allowed_types) if binding.allowed_types is not None else None
    ):
        return False
    for endpoint in (binding.keep, binding.absorb):
        for ref in endpoint.sources:
            record = await storage.get_record(ref.id)
            if not _live(record, ref) or record.namespace != endpoint.namespace:
                return False
            if (
                endpoint is binding.absorb
                and grant.memory_types is not None
                and record.memory_type not in grant.memory_types
            ):
                return False
    if len(binding.assertion_digests) != len(binding.evidence):
        return False
    for ref, digest in zip(binding.evidence, binding.assertion_digests, strict=True):
        record = await storage.get_record(ref.id)
        if not _live(record, ref) or record.namespace != binding.grantee:
            return False
        assert record is not None
        if _assertion_seal(record) != digest:
            return False
    for ref in binding.citations:
        record = await storage.get_record(ref.id)
        if not _live(record, ref) or record.namespace != binding.grantee:
            return False
    return True


async def _entity_sources(storage: Any, namespace: str, entity_id: str) -> list[MemoryRecord]:
    index = entity_index_store_of(storage)
    sources: list[MemoryRecord] = []
    for link in await index.select(namespace, "link", entity_id=entity_id):
        record = await storage.get_record(link.key)
        if (
            record is not None
            and record.namespace == namespace
            and _live(record, SourceRef(id=record.record_id, version=record.version))
        ):
            sources.append(record)
    return sources


def _assertion_seal(record: MemoryRecord) -> str:
    """Pin the immutable assertion and its audience/provenance, not only text."""
    stable = record.model_dump(
        mode="json",
        include={
            "record_id",
            "namespace",
            "memory_type",
            "attribute",
            "version",
            "content",
            "source",
            "axes",
            "tags",
            "consent_tags",
            "pii_tier",
        },
    )
    return hashlib.sha256(canonical_payload(stable)).hexdigest()


async def _attested_assertion(storage: Any, ref: SourceRef, digest: str) -> bool:
    """Only the atomic operator WRITE can attest its exact assertion content."""
    after = 0
    while True:
        batch = await storage.read_events(after_seq=after, limit=256)
        if not batch:
            return False
        for event in batch:
            payload = event.payload
            snapshot = payload.get("record")
            if (
                event.kind is EventKind.WRITE
                and payload.get(ASSERTION_WRITE_ATTESTATION) is True
                and isinstance(snapshot, dict)
                and snapshot.get("record_id") == ref.id
                and snapshot.get("version") == ref.version
            ):
                try:
                    if _assertion_seal(MemoryRecord.model_validate(snapshot)) == digest:
                        return True
                except Exception:
                    continue
        assert batch[-1].seq is not None
        after = batch[-1].seq


async def _assertion_id_seen(storage: Any, record_id: str) -> bool:
    after = 0
    while True:
        batch = await storage.read_events(after_seq=after, limit=256)
        if not batch:
            return False
        for event in batch:
            snapshot = event.payload.get("record")
            if (
                event.kind is EventKind.WRITE
                and event.payload.get(ASSERTION_WRITE_ATTESTATION) is True
                and isinstance(snapshot, dict)
                and snapshot.get("record_id") == record_id
            ):
                return True
        assert batch[-1].seq is not None
        after = batch[-1].seq


async def _existing_binding(storage: Any, binding_id: str) -> SharedIdentityBinding | None:
    """An exact retry returns the first canonical known-time and marker."""
    after = 0
    while True:
        batch = await storage.read_events(after_seq=after, limit=256)
        if not batch:
            return None
        for event in batch:
            raw = event.payload.get("binding")
            if (
                event.kind is EventKind.MARKER
                and event.payload.get("marker") == MARKER
                and isinstance(raw, dict)
                and raw.get("id") == binding_id
            ):
                return SharedIdentityBinding.model_validate(raw)
        assert batch[-1].seq is not None
        after = batch[-1].seq


async def _assertion(record: MemoryRecord, storage: Any, ref: SourceRef) -> IdentityAssertion:
    if (
        record.memory_type != "shared"
        or record.attribute != ASSERTION_ATTRIBUTE
        or not await _attested_assertion(storage, ref, _assertion_seal(record))
    ):
        raise ConflictError("identity evidence must be an attested typed assertion")
    try:
        return IdentityAssertion.model_validate(orjson.loads(record.content))
    except Exception as exc:
        raise ConflictError("malformed typed identity assertion") from exc


def edge_properties(supports: Sequence[SharedIdentityBinding]) -> dict[str, object]:
    """The traversable edge carries only a safe summary of current support."""
    if not supports:
        return {"weight": 0.0, "reason": MARKER}
    earliest = min(supports, key=lambda binding: binding.known_at)
    qualifiers = EdgeQualifiers(
        known_at=earliest.known_at,
        scope=earliest.grantee,
    )
    return with_qualifiers(
        {"weight": 1.0, "reason": MARKER},
        qualifiers,
    )


async def create_assertion(
    eng: Any,
    *,
    keep: str,
    absorb: str,
    grantee_namespace: str,
    grant: SourceRef,
    source_evidence: Sequence[SourceRef],
    actor: str = "user",
) -> MemoryRecord:
    """Record an explicit operator assertion without interpreting source prose."""
    from memspine.memories.associative.entity_index import entity_names

    storage = eng._require_started()
    if keep == absorb or not source_evidence:
        raise ConflictError("shared identity assertion needs distinct entities and cited sources")
    grant_record = await storage.get_record(grant.id)
    if not _live(grant_record, grant):
        raise ConflictError("the cited grant is not live at its pinned version")
    assert grant_record is not None
    parsed = parse_grant(grant_record)
    if parsed is None or parsed.grantee != grantee_namespace:
        raise ConflictError("the cited grant does not authorize this grantee")
    if not _readable(eng, grant_record):
        raise ConflictError("the cited grant is not readable for this purpose")
    owner = parsed.grantor
    if owner == grantee_namespace:
        raise ConflictError("a shared assertion needs a foreign owner")
    if keep not in await entity_names(storage, grantee_namespace, [keep]):
        raise ConflictError("local entity is absent from its owned index")
    if absorb not in await entity_names(storage, owner, [absorb]):
        raise ConflictError("foreign entity is absent from its owned index")
    local_sources = await _entity_sources(storage, grantee_namespace, keep)
    owner_sources = [
        r
        for r in await _entity_sources(storage, owner, absorb)
        if r.memory_type != "shared"
        and (parsed.memory_types is None or r.memory_type in parsed.memory_types)
    ]
    if not local_sources or not owner_sources:
        raise ConflictError("both entities need live owned sources inside the grant scope")
    citations = tuple(
        sorted(
            {(ref.id, ref.version): ref for ref in source_evidence}.values(),
            key=lambda ref: (ref.id, ref.version),
        )
    )
    citation_records: list[MemoryRecord] = []
    for ref in citations:
        source = await storage.get_record(ref.id)
        if (
            not _live(source, ref)
            or source.namespace != grantee_namespace
            or source.memory_type == "shared"
        ):
            raise ConflictError("assertion citations must be live grantee-owned sources")
        if not _readable(eng, source):
            raise ConflictError("identity assertion citation is not readable for this purpose")
        citation_records.append(source)
    local_source = min(local_sources, key=lambda r: (r.recorded_at, r.record_id))
    owner_source = min(owner_sources, key=lambda r: (r.recorded_at, r.record_id))
    viewer = current_principal()
    if not _readable(eng, local_source) or not _readable(eng, owner_source):
        raise ConflictError("identity sources are not readable for this purpose")
    parents = [grant_record, local_source, owner_source, *citation_records]
    assertion = IdentityAssertion(
        grantee=grantee_namespace,
        keep=QualifiedEntityRef(
            namespace=grantee_namespace,
            id=keep,
            sources=(SourceRef(id=local_source.record_id, version=local_source.version),),
        ),
        absorb=QualifiedEntityRef(
            namespace=owner,
            id=absorb,
            sources=(SourceRef(id=owner_source.record_id, version=owner_source.version),),
        ),
        grant=grant,
        allowed_types=tuple(sorted(parsed.memory_types))
        if parsed.memory_types is not None
        else None,
        source_evidence=citations,
    )
    content = canonical_payload(assertion.model_dump(mode="json")).decode("utf-8")
    assertion_id = (
        "sidassert_"
        + hashlib.sha256(canonical_payload({"content": content, "principal": viewer})).hexdigest()[
            :32
        ]
    )
    existing: MemoryRecord | None = await storage.get_record(assertion_id)
    if existing is not None:
        ref = SourceRef(id=assertion_id, version=existing.version)
        if (
            _live(existing, ref)
            and existing.namespace == grantee_namespace
            and existing.content == content
            and existing.source.principal == viewer
            and (viewer is None or visible_to(existing, viewer))
            and eng._consent_ok(existing)
            and await _attested_assertion(storage, ref, _assertion_seal(existing))
            and await _assertion_sources_live(storage, assertion, grantee_namespace)
        ):
            return existing
        raise ConflictError("the same assertion identity was changed")
    # A hard-erased row has no current record; its canonical WRITE still keeps
    # the deterministic ID as a non-identifying audit receipt. It must not be
    # recreated by an exact retry after erasure.
    if await _assertion_id_seen(storage, assertion_id):
        raise ConflictError("a hard-erased identity assertion cannot be retried")
    record = MemoryRecord(
        record_id=assertion_id,
        namespace=grantee_namespace,
        memory_type="shared",
        content=content,
        attribute=ASSERTION_ATTRIBUTE,
        source=SourceInfo(
            role="user",
            channel="shared_identity_assertion",
            principal=viewer,
            parents=[ref.id for ref in citations],
        ),
        consent_tags=inherited_consent(
            (parent.consent_tags for parent in parents), eng._config().consent.untagged
        ),
        pii_tier=inherited_pii(parent.pii_tier for parent in parents),
    )
    record = restrict_to_parents(record, parents)
    await eng._append_and_project(
        MemoryEvent(
            kind=EventKind.WRITE,
            namespace=grantee_namespace,
            actor=actor,
            payload={
                "record": record.model_dump(mode="json"),
                ASSERTION_WRITE_ATTESTATION: True,
            },
        )
    )
    stable = _live(await storage.get_record(grant.id), grant)
    for ref in citations:
        stable = stable and _live(await storage.get_record(ref.id), ref)
    if not stable:
        raise ConflictError("assertion sources changed during commit")
    return record


async def create_binding(
    eng: Any,
    *,
    keep: str,
    absorb: str,
    grantee_namespace: str,
    grant: SourceRef,
    evidence: Sequence[SourceRef],
    actor: str = "user",
) -> SharedIdentityBinding:
    """Validate owned identities, scoped grant, and pinned local identity evidence."""
    from memspine.memories.associative.entity_index import entity_names

    storage = eng._require_started()
    if keep == absorb or not evidence:
        raise ConflictError("shared identity needs distinct entities and cited identity evidence")
    grant_record = await storage.get_record(grant.id)
    if not _live(grant_record, grant):
        raise ConflictError("the cited grant is not live at its pinned version")
    assert grant_record is not None
    parsed = parse_grant(grant_record)
    if parsed is None or parsed.grantee != grantee_namespace:
        raise ConflictError("the cited grant does not authorize this grantee")
    if not _readable(eng, grant_record):
        raise ConflictError("the cited grant is not readable for this purpose")
    owner = parsed.grantor
    if owner == grantee_namespace:
        raise ConflictError("a shared binding needs a foreign owner")
    # Resolve ownership through the actual index rows. An opaque ID string is
    # never treated as evidence of its namespace.
    local_names = await entity_names(storage, grantee_namespace, [keep])
    owner_names = await entity_names(storage, owner, [absorb])
    if keep not in local_names or absorb not in owner_names:
        raise ConflictError("both entities must exist in their respective owned indexes")
    local_sources = await _entity_sources(storage, grantee_namespace, keep)
    owner_sources = [
        source
        for source in await _entity_sources(storage, owner, absorb)
        if source.memory_type != "shared"
        and (parsed.memory_types is None or source.memory_type in parsed.memory_types)
    ]
    if not local_sources or not owner_sources:
        raise ConflictError("both entities need live owned sources inside the grant scope")
    refs = tuple(
        sorted(
            {(ref.id, ref.version): ref for ref in evidence}.values(),
            key=lambda ref: (ref.id, ref.version),
        )
    )
    local_source = min(local_sources, key=lambda r: (r.recorded_at, r.record_id))
    owner_source = min(owner_sources, key=lambda r: (r.recorded_at, r.record_id))
    if not _readable(eng, local_source) or not _readable(eng, owner_source):
        raise ConflictError("identity sources are not readable for this purpose")
    local = QualifiedEntityRef(
        namespace=grantee_namespace,
        id=keep,
        sources=(SourceRef(id=local_source.record_id, version=local_source.version),),
    )
    foreign = QualifiedEntityRef(
        namespace=owner,
        id=absorb,
        sources=(SourceRef(id=owner_source.record_id, version=owner_source.version),),
    )
    citations: list[SourceRef] = []
    assertion_digests: list[str] = []
    for ref in refs:
        record = await storage.get_record(ref.id)
        if not _live(record, ref) or record.namespace != grantee_namespace:
            raise ConflictError("identity assertion must be live and owned by the grantee")
        assert record is not None
        if not _readable(eng, record):
            raise ConflictError("identity assertion is not readable for this purpose")
        assertion = await _assertion(record, storage, ref)
        assertion_digests.append(_assertion_seal(record))
        if (
            assertion.grantee != grantee_namespace
            or assertion.keep != local
            or assertion.absorb != foreign
            or assertion.grant != grant
            or assertion.allowed_types
            != (tuple(sorted(parsed.memory_types)) if parsed.memory_types is not None else None)
        ):
            raise ConflictError("typed assertion does not match the qualified identity pair")
        for cite in assertion.source_evidence:
            source = await storage.get_record(cite.id)
            if not _live(source, cite) or source.namespace != grantee_namespace:
                raise ConflictError("assertion source citation is no longer live")
            if not _readable(eng, source):
                raise ConflictError("assertion source citation is not readable for this purpose")
            citations.append(cite)
    payload = {
        "grantee": grantee_namespace,
        "keep": keep,
        "absorb": absorb,
        "grant": grant.model_dump(mode="json"),
        "evidence": [ref.model_dump(mode="json") for ref in refs],
    }
    binding_id = "sid_" + hashlib.sha256(canonical_payload(payload)).hexdigest()[:32]
    binding = SharedIdentityBinding(
        id=binding_id,
        grantee=grantee_namespace,
        keep=local,
        absorb=foreign,
        grant=grant,
        allowed_types=tuple(sorted(parsed.memory_types))
        if parsed.memory_types is not None
        else None,
        evidence=refs,
        assertion_digests=tuple(assertion_digests),
        citations=tuple({(r.id, r.version): r for r in citations}.values()),
        known_at=datetime.now(UTC),
        lineage=tuple(
            dict.fromkeys(
                [
                    grant.id,
                    local_source.record_id,
                    owner_source.record_id,
                    *(ref.id for ref in refs),
                    *(ref.id for ref in citations),
                ]
            )
        ),
    )
    if not await binding_readable(eng, binding):
        raise ConflictError("identity sources are not readable for this purpose")
    previous = await _existing_binding(storage, binding_id)
    if previous is not None:
        if (
            previous != binding.model_copy(update={"known_at": previous.known_at})
            or not await binding_live(storage, previous)
            or not await binding_readable(eng, previous)
        ):
            raise ConflictError("the prior shared identity binding is no longer valid")
        return previous
    # The marker is canonical. GraphProjector alone materializes its edge.
    await eng._append_and_project(
        MemoryEvent(
            kind=EventKind.MARKER,
            namespace=grantee_namespace,
            actor=actor,
            payload={"marker": MARKER, "binding": binding.model_dump(mode="json")},
        )
    )
    if not await binding_live(storage, binding) or not await binding_readable(eng, binding):
        # Projector mutations must go through the canonical event door and its
        # graph-generation admission gate, including this race repair.
        await eng._append_and_project(
            MemoryEvent(
                kind=EventKind.MARKER,
                namespace=grantee_namespace,
                actor="system",
                payload={"marker": RECHECK_MARKER, "binding": binding.model_dump(mode="json")},
            )
        )
        raise ConflictError("grant or identity evidence changed during shared merge")
    return binding


async def visible_bindings(
    eng: Any, namespace: str, *, known_at: datetime | None = None
) -> list[SharedIdentityBinding]:
    """Read currently authorized paths visible by a known-time cutoff."""
    if known_at is not None and known_at.utcoffset() is None:
        raise ValueError("known_at must be timezone-aware")
    if eng._graph is None:
        return []
    storage = eng._require_started()
    found: dict[str, SharedIdentityBinding] = {}
    for edge in await eng._graph.edge_list(namespace):
        if edge.rel_type != "same_as" or edge.weight <= 0:
            continue
        for anchor in await eng._graph.edges_of(edge.src):
            if anchor.rel_type != IDENTITY_ANCHOR_REL or anchor.dst != edge.src:
                continue
            try:
                binding = SharedIdentityBinding.model_validate(anchor.properties["binding"])
            except Exception:
                continue
            if (
                anchor.src != identity_hub(binding.id)
                or binding.keep.id != edge.src
                or binding.absorb.id != edge.dst
                or binding.grantee != namespace
                or (known_at is not None and binding.known_at > known_at)
            ):
                continue
            if await binding_live(storage, binding) and await binding_readable(eng, binding):
                found[binding.id] = binding
    return list(found.values())


async def entity_records(
    eng: Any, entity_id: str, namespace: str, *, known_at: datetime | None = None
) -> list[MemoryRecord]:
    """A grantee's live local plus explicitly bound foreign entity records.

    The source IDs remain namespace-owned; this is a read-only assembled view.
    Historical reads conservatively omit updated source versions whose older
    content cannot be reconstructed from the current record row.
    """
    if known_at is not None and known_at.utcoffset() is None:
        raise ValueError("known_at must be timezone-aware")
    from memspine.api.ops_memory import _shared_record_view
    from memspine.trust.pipeline.erasure_state import visible_id
    from memspine.trust.privacy import current_principal
    from memspine.trust.visibility import visible_to

    storage = eng._require_started()
    index = entity_index_store_of(storage)
    viewer = current_principal()
    found: dict[str, MemoryRecord] = {}

    def current_at(record: MemoryRecord | None, owner: str) -> bool:
        return bool(
            record is not None
            and record.namespace == owner
            and record.status is RecordStatus.ACTIVATED
            and not record.quarantined
            and visible_id(eng, record.record_id)
            and (known_at is None or (record.version == 1 and record.recorded_at <= known_at))
            and (viewer is None or visible_to(record, viewer))
            and eng._consent_ok(record)
        )

    for row in await index.select(namespace, "link", entity_id=entity_id):
        record = await storage.get_record(row.key)
        if current_at(record, namespace):
            assert record is not None
            found[record.record_id] = eng._inflate.inflate(record)

    if eng._shared is None:
        return list(found.values())
    grants = await eng._shared.grants_to(namespace)
    for binding in await visible_bindings(eng, namespace, known_at=known_at):
        if binding.keep.id != entity_id:
            continue
        owner = binding.absorb.namespace
        for row in await index.select(owner, "link", entity_id=binding.absorb.id):
            record = await storage.get_record(row.key)
            if not current_at(record, owner):
                continue
            assert record is not None
            if (
                binding.allowed_types is not None
                and record.memory_type not in binding.allowed_types
            ):
                continue
            viewed = await _shared_record_view(eng, record, namespace, grants)
            if viewed is not None:
                found[viewed.record_id] = viewed
    return list(found.values())


async def cleanup_invalid_assertions(eng: Any) -> list[str]:
    """Erase stale typed identity copies, including after an interrupted erase.

    The assertion rows, unlike graph dependency hubs, survive a crash between
    owner-source erasure and cross-namespace cleanup. Startup calls this before
    serving reads. No two namespace locks are held at once.
    """
    if _CLEANUP_DEFERRED.get() or id(eng) in _CLEANUP_ACTIVE.get():
        return []
    lock = eng.__dict__.setdefault("_shared_identity_cleanup_lock", asyncio.Lock())
    async with lock:
        token = _CLEANUP_ACTIVE.set(_CLEANUP_ACTIVE.get() | {id(eng)})
        storage = eng._require_started()
        try:
            victims: list[tuple[str, str]] = []
            candidates: list[MemoryRecord] = []
            for namespace in await storage.list_namespaces():
                for record in await storage.list_records(namespace, "shared"):
                    if (
                        record.attribute != ASSERTION_ATTRIBUTE
                        or record.status is not RecordStatus.ACTIVATED
                    ):
                        continue
                    candidates.append(record)
            if not candidates:
                return []
            ids = {record.record_id for record in candidates}
            attestations: set[tuple[str, int, str]] = set()
            after = 0
            while True:
                batch = await storage.read_events(after_seq=after, limit=256)
                if not batch:
                    break
                for event in batch:
                    payload = event.payload
                    snapshot = payload.get("record")
                    if (
                        event.kind is EventKind.WRITE
                        and payload.get(ASSERTION_WRITE_ATTESTATION) is True
                        and isinstance(snapshot, dict)
                        and snapshot.get("record_id") in ids
                        and isinstance(snapshot.get("version"), int)
                    ):
                        try:
                            attested = MemoryRecord.model_validate(snapshot)
                        except Exception:
                            continue
                        attestations.add(
                            (
                                str(snapshot["record_id"]),
                                snapshot["version"],
                                _assertion_seal(attested),
                            )
                        )
                assert batch[-1].seq is not None
                after = batch[-1].seq
            for record in candidates:
                if (
                    record.record_id,
                    record.version,
                    _assertion_seal(record),
                ) not in attestations:
                    continue  # not an assertion emitted by the public operator verb
                try:
                    assertion = IdentityAssertion.model_validate(orjson.loads(record.content))
                except Exception:
                    victims.append((record.namespace, record.record_id))
                    continue
                if not await _assertion_sources_live(storage, assertion, record.namespace):
                    victims.append((record.namespace, record.record_id))
            erased: list[str] = []
            for namespace, record_id in sorted(set(victims)):
                current = await storage.get_record(record_id)
                if current is None or current.status is not RecordStatus.ACTIVATED:
                    continue
                await eng.forget(
                    record_id,
                    namespace=namespace,
                    hard=True,
                    actor="system",
                    reason="shared_identity_source_invalid",
                )
                erased.append(record_id)
            return erased
        finally:
            _CLEANUP_ACTIVE.reset(token)


async def _assertion_sources_live(
    storage: Any, assertion: IdentityAssertion, namespace: str
) -> bool:
    if assertion.grantee != namespace or assertion.keep.namespace != namespace:
        return False
    grant_record = await storage.get_record(assertion.grant.id)
    if not _live(grant_record, assertion.grant):
        return False
    assert grant_record is not None
    grant = parse_grant(grant_record)
    if (
        grant is None
        or grant.grantee != namespace
        or grant.grantor != assertion.absorb.namespace
        or grant.memory_types
        != (frozenset(assertion.allowed_types) if assertion.allowed_types is not None else None)
    ):
        return False
    for endpoint in (assertion.keep, assertion.absorb):
        for ref in endpoint.sources:
            record = await storage.get_record(ref.id)
            if not _live(record, ref) or record.namespace != endpoint.namespace:
                return False
            if endpoint is assertion.absorb and not grant_allows(
                namespace,
                record.namespace,
                record.memory_type,
                {grant.grantor: grant.memory_types},
            ):
                return False
    for ref in assertion.source_evidence:
        record = await storage.get_record(ref.id)
        if not _live(record, ref) or record.namespace != namespace:
            return False
    return True
