"""Trust: erasure moved out of the engine (F-12)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any

from memspine.config import constants
from memspine.core.policies.retention import RetentionPolicy
from memspine.exceptions import ConflictError, MemspineError, StorageError
from memspine.models.encoders.query.shape import content_words
from memspine.models.encoders.query.temporal_query import forget_mentions
from memspine.observability import tap
from memspine.observability.logging import EVENT_FORGET, get_logger
from memspine.scope import system_scope
from memspine.services.storage.intake_port import intake_ledger_of
from memspine.services.storage.records_port import RecordsStore
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.store.scope import validate_namespace
from memspine.store.semantic_cap import SemanticCapAcceptance, SemanticCapAttempt
from memspine.trust.erasure import redact_record, retained_fields
from memspine.trust.person_erasure import person_of, senders_of
from memspine.trust.pipeline import erasure_state as erasure
from memspine.trust.pipeline.audit_chain import MARKER_AUDIT
from memspine.trust.pipeline.state import _as_options_dict
from memspine.trust.visibility import restrict_to_parents

_log = get_logger(__name__)


async def forget(
    eng: Any,
    record_id: str,
    namespace: str = "default",
    hard: bool = False,
    cascade: bool | None = None,
    *,
    actor: str = "user",
    reason: str | None = None,
    semantic_cap_attempt: SemanticCapAttempt | None = None,
) -> SemanticCapAcceptance | None:
    """Forget one memory (M7).

    Soft (default): FORGET event → status=DELETED in the read model,
    vector row removed; the log keeps the history.

    Hard (``hard=True``, the P4 cascade): the row leaves the read model
    entirely AND every log payload carrying its identifying data is
    redacted — GDPR-erasure semantics in an append-only design. Legal holds
    block it. The erased text's embedding and extraction cache entries are
    purged and a SQLite WAL is checkpointed (#43).

    ``cascade`` (default: the value of ``hard``) also forgets, the same way,
    every record of the namespace derived from this one through
    ``source.parents`` (mined facts, cues, reflections), transitively. A
    derived record repeats the erased content, so erasure is not complete
    without it (#43).

    ``actor`` and ``reason`` (#49) are recorded in a ``memory.audit`` event
    under ``audit.actions``.
    """
    for text in await _other_texts(eng, record_id, validate_namespace(namespace)):
        await _forget_one(eng, text, namespace, hard, cascade, actor=actor, reason=reason)
    return await _forget_one(
        eng,
        record_id,
        namespace,
        hard,
        cascade,
        actor=actor,
        reason=reason,
        semantic_cap_attempt=semantic_cap_attempt,
    )


async def _forget_one(
    eng: Any,
    record_id: str,
    namespace: str,
    hard: bool,
    cascade: bool | None,
    *,
    actor: str,
    reason: str | None,
    semantic_cap_attempt: SemanticCapAttempt | None = None,
) -> SemanticCapAcceptance | None:
    if hard:  # Hard erasure always plans over lineage, hides and purges.
        return await erasure.forget(
            eng,
            record_id,
            namespace,
            cascade,
            actor=actor,
            reason=reason,
            semantic_cap_attempt=semantic_cap_attempt,
        )
    if semantic_cap_attempt is not None:
        raise ValueError("semantic cap acceptance requires a hard forget")
    storage = eng._require_started()
    ns = validate_namespace(namespace)
    # Same per-namespace lock as write(): a hard delete's read-hold-check-
    # redact sequence must not interleave with a concurrent write or its
    # corroboration read-modify-write on the same record.
    async with eng._write_locks.setdefault(ns, asyncio.Lock()):
        ids = [record_id]
        if hard if cascade is None else cascade:
            ids.extend(await eng._descendants(storage, ns, [record_id]))
        elif cascade is None:  # FU-HARDERASE: a soft forget still hides the turn's window facts
            ids.extend(await _sole_source_window_facts(storage, ns, record_id))
        hidden = await storage.get_record(record_id)
        await eng._forget_many(storage, ns, ids, hard)
        if hidden is not None:
            from memspine.trust.claim_disputes import reconcile_after_removal
            from memspine.trust.pipeline.erasure_state import restore_after_hiding

            await restore_after_hiding(eng, storage, ns, hidden)
            await reconcile_after_removal(eng, storage, ns)
    await eng._audit_action("forget", ns, ids, actor=actor, reason=reason, hard=hard)
    return None


async def _other_texts(eng: Any, record_id: str, ns: str) -> list[str]:
    """ADR-107: the other texts of the message ``record_id``, the oldest first. The text its
    message id names takes all of them, held-back ones included; an older one only those before
    it."""
    storage = eng._require_started()
    record = await storage.get_record(record_id)
    message = record.source.message if record is not None else None
    message_id = message.get("message_id") if isinstance(message, dict) else None
    if (
        record is None
        or record.namespace != ns
        or record.source.parents
        or not message_id
        or not record.source.message_id
    ):
        return []
    texts = [
        r
        for r in await storage.list_session_records(ns, record.source.message_id)
        if r.record_id != record_id
        and r.status is not RecordStatus.DELETED
        and not r.source.parents
        and (r.source.message or {}).get("message_id") == message_id
    ]
    if not texts:
        return []
    ledger = intake_ledger_of(storage)
    named = await ledger.lookup_messages(ns, [message_id]) if ledger is not None else {}
    if named.get(message_id, {}).get("record_id") != record_id:
        before = {r.evolve_to: r for r in texts if constants.EDITED_TAG in r.tags}
        texts, at = [], record_id
        while (earlier := before.pop(at, None)) is not None:
            texts.append(earlier)
            at = earlier.record_id
    return [r.record_id for r in sorted(texts, key=lambda r: r.recorded_at)]


async def _sole_source_window_facts(storage: RecordsStore, ns: str, record_id: str) -> list[str]:
    """FU-HARDERASE: live window facts (mined verbatim from turns; tag ``window_fact``) whose only
    parent is ``record_id``. A soft forget has no cascade by default (generic derived records,
    summaries and cues stay), but a window fact repeats the forgotten turn's content, so it must
    stop being served with it. A fact that also cites another turn that is still there is kept."""
    out: list[str] = []
    for child in await storage.list_children(ns, [record_id]):
        if child.status is RecordStatus.DELETED or "window_fact" not in child.tags:
            continue
        others = [
            await storage.get_record(parent)
            for parent in map(str, child.source.parents)
            if parent != record_id
        ]
        if all(
            o is None or o.status is RecordStatus.DELETED or constants.EDITED_TAG in o.tags
            for o in others
        ):
            out.append(child.record_id)
    return out


async def erase_subject(
    eng: Any,
    subject: str,
    namespace: str = "default",
    *,
    actor: str = "user",
    reason: str | None = None,
    names: Sequence[str] = (),
) -> list[str]:
    """ADR-106 (PRIV-02): erase one person from ``namespace``.

    Deleted for good, with everything made from it: what the person said, what
    only they could see, and every fact about them. What other people said
    stays, with the name replaced by ``[removed person]`` in the records, the
    event log and every index; no fact is made from such a text again.

    ``names`` adds names others use for the person, such as a nickname.
    ``subject`` is the sender id or the whole name; one that could mean
    somebody else is refused, and so is a record under legal hold, before
    anything changes. ``actor`` and ``reason`` go into a ``memory.audit``
    event under ``audit.actions`` (record ids only, never the name). Returns
    the deleted record ids. Safe to repeat after a crash: the name leaves the
    other texts first, while the person's own messages still tell it."""
    storage = eng._require_started()
    ns = validate_namespace(namespace)
    async with eng._write_locks.setdefault(ns, asyncio.Lock()):
        records = [_inflated(eng, r) for r in await storage.list_records(ns)]
        logged, unfinished = await _logged_messages(storage, ns)
        senders = senders_of([*logged, *(r.source.message for r in records)])
        # only what other people said tells whether the id is also a word
        person = person_of(subject, senders, also=names)
        said = [r.content for r in records if not r.source.parents and not person.owns(r)]
        person = person_of(subject, senders, also=names, texts=said)
        seeds = [
            r.record_id
            for r in records
            # a fact or summary that names the person is about them; a message is not
            if person.owns(r) or (r.source.parents and person.named_in(r.content))
        ]
        # ``unfinished``: rows an erase deleted before it crashed; their text is still in the log
        ids = list(
            dict.fromkeys([*seeds, *await eng._descendants(storage, ns, seeds), *unfinished])
        )
        gone = set(ids)
        others = [r for r in records if r.record_id not in gone]
        texts = {r.record_id: r.content for r in others if person.named_in(r.content)}
        changed: dict[str, dict[str, Any]] = {}
        by_id = {r.record_id: r for r in records}
        for record in others:
            reopened = _reopened(record, by_id.get(record.evolve_to or ""), gone)
            snapshot = (reopened or record).model_dump(mode="json")
            touched = person.scrub(snapshot, texts)
            if reopened is not None:
                snapshot.pop("invalid_at", None)
            if touched or reopened is not None:
                changed[record.record_id] = snapshot
        for record_id in (*ids, *changed):  # scope and legal hold, before anything changes
            await eng._forget_target(storage, ns, record_id, True)

        def scrub(payload: Any, skip: Collection[str] = gone) -> bool:
            if isinstance(payload, Mapping) and payload.get("marker") == MARKER_AUDIT:
                return False  # a sealed entry: a change would break the chain
            return person.scrub(payload, texts, skip=skip)

        await _take_out(eng, storage, ns, texts, changed, scrub, person.actor)
        await eng._purge_caches(
            [
                text
                for r in records
                if r.record_id in gone or r.record_id in texts
                for text in eng._erasable_texts(r)
            ]
        )
        await eng._forget_many(storage, ns, ids, hard=True, subject_names=[subject])
        # what still names them in the deleted records' events
        await storage.rewrite_event_payloads(
            lambda p: scrub(p, ()), namespace=ns, actor=person.actor
        )
        await _drop_old_copies(eng, storage, ns, "")
        eng._session_people.clear()
    await eng._audit_action("erase_subject", ns, ids, actor=actor, reason=reason)
    await compact_sql(eng)
    return ids


def _reopened(
    record: MemoryRecord, successor: MemoryRecord | None, gone: Collection[str]
) -> MemoryRecord | None:
    """``record`` as it holds again once ``successor``, the erased person's correction of it, is
    gone. Only when that correction was itself still current: after a later correction, a move or
    a forget it stays closed. Whoever could not see the correction does not see the record."""
    if (
        successor is None
        or successor.record_id not in gone
        or record.status is not RecordStatus.ARCHIVED
        or successor.status is not RecordStatus.ACTIVATED
        or successor.quarantined
        or successor.evolve_to is not None
        or successor.valid_to is not None
    ):
        return None
    current = {
        "status": RecordStatus.ACTIVATED,
        "evolve_to": None,
        "valid_to": None,
        "superseded_at": None,
    }
    return restrict_to_parents(record, [successor]).model_copy(update=current)


def _inflated(eng: Any, record: MemoryRecord) -> MemoryRecord:
    try:
        inflated: MemoryRecord = eng._inflate.inflate(record)
    except StorageError:
        return record
    return inflated


async def _logged_messages(
    storage: RecordsStore, ns: str
) -> tuple[list[dict[str, Any]], list[str]]:
    """The message envelopes the log still tells, and the ids of hard-forgotten records whose text
    is still in it (an erase that did not finish)."""
    messages: dict[str, dict[str, Any]] = {}
    texts: set[str] = set()
    erased: dict[str, None] = {}
    after = 0
    while batch := await storage.read_events(after_seq=after):
        for event in batch:
            if event.namespace != ns:
                continue
            payload = event.payload or {}
            if event.kind is EventKind.FORGET and payload.get("hard"):
                erased[str(payload.get("record_id"))] = None
            elif event.kind is EventKind.WRITE:
                snapshot = payload.get("record") or {}
                record_id = str(snapshot.get("record_id"))
                if snapshot.get("content") or snapshot.get("content_zstd"):
                    texts.add(record_id)
                message = (snapshot.get("source") or {}).get("message")
                if isinstance(message, dict):
                    messages[record_id] = message
        assert batch[-1].seq is not None
        after = batch[-1].seq
    return list(messages.values()), [i for i in erased if i in texts]


async def _take_out(
    eng: Any,
    storage: RecordsStore,
    ns: str,
    texts: Collection[str],
    changed: Mapping[str, dict[str, Any]],
    scrub: Callable[[Any], bool],
    actor: Callable[[str], str],
) -> None:
    """Replace the person's name in what stays (lock held): the log, the message identities, then
    each record."""

    for record_id in texts:
        if eng._windows is not None:  # an open window still holds the old text
            await eng._windows.on_forget(ns, record_id)
    await storage.rewrite_event_payloads(scrub, namespace=ns, actor=actor)
    ledger = intake_ledger_of(storage)
    if ledger is not None:
        await ledger.rewrite_message_identities(ns, scrub)
    for snapshot in changed.values():
        await eng._append_and_project(
            MemoryEvent(
                kind=EventKind.WRITE, namespace=ns, actor="system", payload={"record": snapshot}
            )
        )


async def erase_namespace(
    eng: Any, namespace: str, *, actor: str = "user", reason: str | None = None
) -> list[str]:
    """#43 per-namespace erasure: hard-forget every record of ``namespace``
    (any type and status) in one log pass. A legal hold on the namespace
    refuses the whole call before anything is touched. ``actor`` and
    ``reason`` go into a ``memory.audit`` event under ``audit.actions``.
    Returns the ids."""
    storage = eng._require_started()
    ns = validate_namespace(namespace)
    async with eng._write_locks.setdefault(ns, asyncio.Lock()):
        ids = [r.record_id for r in await storage.list_records(ns)]
        await eng._forget_many(storage, ns, ids, hard=True)
        documents = getattr(eng, "_documents", None)
        if documents is not None:  # ADR-081: every document of the namespace goes too
            await documents.erase_namespace(ns)
        erase_assets = getattr(eng, "_erase_assets", None)
        if erase_assets is not None:  # RM-113 item 18: the namespace's asset rows go too
            await erase_assets(ns, None)
        drop = getattr(eng._vector, "drop_namespace", None)
        if drop is not None:  # I4: per-namespace tables: the user's table goes too
            await drop(ns)
        await eng._forget_learned_aliases(ns)  # RM-18: the namespace's learned aliases go too
    await eng._audit_action("erase_namespace", ns, ids, actor=actor, reason=reason)
    await compact_sql(eng)
    return ids


async def _descendants(eng: Any, storage: RecordsStore, ns: str, seeds: Sequence[str]) -> list[str]:
    """Every record of ``ns`` derived from ``seeds``, transitively, in discovery
    order (seeds excluded), that is still in the read model.

    Derivation is read from ``source.parents`` and, for summaries written
    before they carried parents, from the ``member_record_ids`` their WRITE
    (``consolidation``/``reflection``) and CONSOLIDATE events name. A summary
    of a forgotten member is forgotten with it (cascade), never re-derived."""
    members_of = await eng._log_derivations(storage, ns)
    seen = set(seeds)
    found: list[str] = []
    frontier = list(seeds)
    while frontier:
        children = [c.record_id for c in await storage.list_children(ns, frontier)]
        children += [child for parent in frontier for child in members_of.get(parent, ())]
        frontier = [c for c in dict.fromkeys(children) if c not in seen]
        seen.update(frontier)
        found.extend(frontier)
    present: list[str] = []
    for record_id in found:
        record = await storage.get_record(record_id)
        if record is not None and record.namespace == ns:
            present.append(record_id)
    return present


async def _log_derivations(storage: RecordsStore, ns: str) -> dict[str, list[str]]:
    """parent id -> ids of the records of ``ns`` whose log events name it: in
    a WRITE snapshot's ``source.parents`` or a ``member_record_ids`` list
    (one pass over the log)."""
    children: dict[str, list[str]] = {}

    def link(members: object, child: object) -> None:
        if isinstance(members, list) and isinstance(child, str) and child:
            for member in members:
                children.setdefault(str(member), []).append(child)

    after = 0
    while True:
        batch = await storage.read_events(after_seq=after)
        if not batch:
            return children
        for event in batch:
            if event.namespace != ns:
                continue
            payload = event.payload or {}
            if event.kind is EventKind.WRITE:
                snapshot = payload.get("record")
                child = snapshot.get("record_id") if isinstance(snapshot, dict) else None
                source = snapshot.get("source") if isinstance(snapshot, dict) else None
                if isinstance(source, dict):
                    # The log keeps lineage after the row is gone, so the walk
                    # crosses an already-erased intermediate record.
                    link(source.get("parents"), child)
                for key in ("consolidation", "reflection"):
                    derivation = payload.get(key)
                    if isinstance(derivation, dict):
                        link(derivation.get("member_record_ids"), child)
            elif event.kind is EventKind.CONSOLIDATE:
                link(payload.get("member_record_ids"), payload.get("summary_record_id"))
        assert batch[-1].seq is not None
        after = batch[-1].seq


async def _forget_many(
    eng: Any,
    storage: RecordsStore,
    ns: str,
    record_ids: Sequence[str],
    hard: bool,
    *,
    subject_names: Sequence[str] = (),
) -> None:
    """Forget ``record_ids`` (lock held). Hard: every legal hold is checked
    before the first FORGET, the log is redacted for all ids in one pass, then
    caches are purged and the WAL checkpointed. The same pass renames, in the
    community-partition markers, the entity node ids of ``subject_names`` and
    of the erased records' entities that no longer have a graph edge."""
    ids = list(dict.fromkeys(record_ids))
    records: list[MemoryRecord | None] = []
    for rid in ids:
        records.append(await eng._forget_target(storage, ns, rid, hard))
    if hard:
        # Every scope and legal hold is checked before a retained graph copy is
        # retired. This must precede registry barriers, manifests, and redaction.
        await eng._prepare_graph_erasure()
    if not ids:
        return
    if hard:
        # Scope and legal holds have passed. This canonical ID-only barrier commits
        # before the first forget/delete/scrub, so another process's guarded
        # resolver append either precedes this barrier (and is scrubbed below)
        # or observes it and rejects the whole contribution.
        await storage.begin_registry_erasure(ns, ids)
        # Tombstone message identities while their source envelopes and intake
        # write tags are still available. A raw turn can be erased before the
        # intake apply maps its record ID; matching its immutable write ID
        # closes that gap. Both calls are idempotent on a crash/retry after the
        # barrier, and neither runs before scope/legal-hold validation.

        ledger = intake_ledger_of(storage)
        if ledger is not None:
            claims: list[tuple[str, str]] = []
            for record in records:
                if record is None or not record.source.message:
                    continue
                message_id = record.source.message.get("message_id")
                write_ids = [
                    tag.removeprefix(constants.IDEM_TAG_PREFIX)
                    for tag in record.tags
                    if tag.startswith(constants.IDEM_TAG_PREFIX)
                ]
                if isinstance(message_id, str) and message_id and len(write_ids) == 1:
                    claims.append((message_id, write_ids[0]))
            await ledger.tombstone_records(ids)
            await ledger.tombstone_unmapped_messages(ns, claims)
    texts = [t for r in records if r is not None for t in eng._erasable_texts(r)]
    # Source-addressed evidence copies can live on a different surviving claim. Write a sanitized
    # snapshot through the event path before forgetting the source, so restart/replay cannot restore
    # the erased quote. The log redactor below applies the same operation to historical snapshots.
    for survivor in await storage.list_records(ns):
        env = survivor.fingerprint.envelope
        if not isinstance(env, dict):
            continue
        clean_env = dict(env)
        changed = False
        for rid in ids:
            changed |= redact_record(clean_env, rid)
        if not changed:
            continue
        clean = survivor.model_copy(
            update={"fingerprint": survivor.fingerprint.model_copy(update={"envelope": clean_env})}
        )
        await eng._append_and_project(
            MemoryEvent(
                kind=EventKind.WRITE,
                namespace=ns,
                actor="system",
                payload={"record": clean.model_dump(mode="json")},
            )
        )
    for rid in ids:
        await eng._forget_locked(storage, ns, rid, hard, redact=False)
    await eng._scrub_profile_cards(
        ns, ids, hard, storage=storage
    )  # FU-CLOSE: card entries leave with their turn
    if not hard:
        return
    names = [*subject_names, *(r.entity for r in records if r is not None and r.entity)]
    renames = await eng._erased_entity_nodes(ns, names, forced=subject_names)
    redacted = (
        await storage.redact_event_payloads(ids, node_renames=renames)
        if renames
        else await storage.redact_event_payloads(ids)
    )
    redacted += await _scrub_alias_markers(storage, ns, ids)
    redacted += await _scrub_resolver_markers(storage, ns, ids)
    redacted += await _scrub_shared_identity_markers(storage, ids)
    resolve = eng.__dict__.get("_entity_resolve_stage")
    if resolve is not None:
        await resolve.forget_sources(ids)
    # D-18: the hard-delete cascade escalates to alert severity.
    _log.error(
        EVENT_FORGET,
        namespace=ns,
        record_id=ids[0],
        hard=True,
        cascaded=len(ids) - 1,
        redacted=len(redacted),
    )
    await eng._purge_caches(texts)
    # ADR-095 (logs and traces): engine-owned tap sinks drop every trace naming an erased id.
    tap.erase_records(ids)  # a no-op with no tap state open
    # ADR-081 storage.documents: documents whose last referencing record was erased go too.
    documents = getattr(eng, "_documents", None)
    if documents is not None:
        await documents.erase_records(ns, ids)
    # RM-113 item 18: the erased records' asset rows go too (and bytes no row references).
    erase_assets = getattr(eng, "_erase_assets", None)
    if erase_assets is not None:
        await erase_assets(ns, ids)
    await _drop_old_copies(eng, storage, ns, ids[0])


async def _drop_old_copies(eng: Any, storage: RecordsStore, ns: str, record_id: str) -> None:
    """Drop what the stores keep of deleted or replaced rows."""
    # The vector delete only marks rows deleted; the purge drops their bytes
    # and the older table versions that still return them (verify_forget
    # reports vector history unproven when it did not run).
    purge = getattr(eng._vector, "purge_deleted", None)
    if callable(purge) and not await purge():
        _log.warning("memory.forget_vector_purge_incomplete", namespace=ns, record_id=record_id)
    if not await _purge_lexical(eng, storage):
        _log.warning("memory.forget_lexical_purge_incomplete", namespace=ns, record_id=record_id)
    if not await compact_graph(eng):
        _log.warning("memory.forget_graph_compact_incomplete", namespace=ns, record_id=record_id)
    if not await compact_cache(eng):
        _log.warning("memory.forget_cache_compact_incomplete", namespace=ns, record_id=record_id)
    if eng._sql is not None:
        await eng._sql.checkpoint()


def _is_sqlite_file(eng: Any) -> bool:
    """One forgotten record leaves the file as it is; see :func:`compact_sql`."""
    sql = eng._sql
    return callable(getattr(getattr(sql, "connector", None), "compact", None)) and not sql.is_memory


def _is_ladybug(eng: Any) -> bool:
    return "ladybug" in type(getattr(eng, "_graph", None)).__name__.lower()


async def compact_graph(eng: Any) -> bool:
    """ADR-095 (graph and mention projections): an embedded graph whose deletes leave strings
    in its file pages (LadybugDB) rewrites its database after the purge (the store's
    ``compact``, a no-op when nothing was deleted since the last one). Returns False when the
    rewrite failed."""
    compact = getattr(getattr(eng, "_graph", None), "compact", None)
    if not callable(compact):
        return True
    try:
        return bool(await compact())
    except Exception as exc:  # never fails the erasure: the strings stay until the next one
        _log.warning("memory.forget_graph_compact_failed", error=type(exc).__name__)
        return False


async def compact_sql(eng: Any) -> bool:
    """After a whole erase: the SQLite file is written anew, so no stale copy of an erased row
    stays in its unused space. Returns False when that failed (another process holds the file)."""
    compact = getattr(getattr(eng._sql, "connector", None), "compact", None)
    if not callable(compact):
        return True
    try:
        await compact()
    except Exception as exc:  # never fails the erasure: no read returns those bytes
        _log.warning("memory.forget_sql_compact_failed", error=type(exc).__name__)
        return False
    return True


async def compact_cache(eng: Any) -> bool:
    """ADR-095 (caches copy class): a disk KV cache deletes a key only logically, and the key
    carries the erased text's hash; compact its files after the purge (the KV's ``compact``, a
    no-op when nothing was deleted since the last one). Returns False when it failed."""
    compact = getattr(getattr(eng, "_cache", None), "compact", None)
    if not callable(compact):
        return True
    try:
        return bool(await compact())
    except Exception as exc:  # never fails the erasure: the key stays until the next one
        _log.warning("memory.forget_cache_compact_failed", error=type(exc).__name__)
        return False


async def _purge_lexical(eng: Any, storage: RecordsStore) -> bool:
    """ADR-095 (lexical copy class): a Tantivy delete only tombstones the document, so the
    erased record's terms stay in its segment until a merge the binding cannot force. When the
    index holds tombstoned documents, rebuild the lexical projection from the (now redacted)
    log: every old segment ends fully deleted and is dropped at commit. One pass over the log,
    like the vector purge's table rewrite. Returns False when the log cannot be replayed
    (rolling or ephemeral, D-45): the terms then stay until a merge."""
    lexical = getattr(eng, "_lexical", None)
    if lexical is None or not getattr(lexical, "holds_deleted_terms", False):
        return True
    from memspine.exceptions import RebuildUnavailableError
    from memspine.services.lexical.projector import LexicalProjector
    from memspine.store.replay import rebuild

    for projector in eng._projectors:
        if isinstance(projector, LexicalProjector) and projector.store is lexical:
            try:
                await rebuild(storage, projector)
            except RebuildUnavailableError:
                return False
            lost = eng.__dict__.get("_erasure_state")
            if lost is not None:  # the replay re-feeds erasure-hidden dependants: drop them again
                for rid in sorted(lost.hidden):
                    await lexical.delete(rid)
            return True
    return False


async def _scrub_alias_markers(
    storage: RecordsStore, namespace: str, record_ids: Sequence[str]
) -> list[int]:
    """ADR-095 (entity name index copy class): the alias text of every ``entity_index.alias``
    marker citing an erased record leaves the log (the alias was read from that evidence; the
    projector undid the alias on the hard FORGET). Returns the rewritten seqs."""
    from memspine.memories.associative.entity_index import ALIAS_MARKER, scrub_alias_marker

    erased = set(record_ids)
    seqs: list[int] = await storage.scrub_marker_payloads(
        ALIAS_MARKER, lambda payload: scrub_alias_marker(payload, erased), namespace=namespace
    )
    return seqs


async def _scrub_resolver_markers(
    storage: RecordsStore, namespace: str, record_ids: Sequence[str]
) -> list[int]:
    """Erase source-bound resolver labels from historical marker payloads."""
    from memspine.store.registry_evidence import ENTITY_MARKERS, scrub_registry_marker

    erased = set(record_ids)
    rewritten: list[int] = []
    for marker in ENTITY_MARKERS:
        rewritten.extend(
            await storage.scrub_marker_payloads(
                marker, lambda payload: scrub_registry_marker(payload, erased), namespace=namespace
            )
        )
    return rewritten


async def _scrub_shared_identity_markers(
    storage: RecordsStore, record_ids: Sequence[str]
) -> list[int]:
    """Erase cross-namespace copies of RM-55's source-qualified bindings.

    Hard erasure is rare and must find even an unprojected marker whose hub was
    never built. The log's namespace list, not a graph scan, bounds this sweep.
    """
    from memspine.memories.shared.shared_identity import (
        ASSERTION_MARKER,
        MARKER,
        scrub_assertion_marker,
        scrub_binding_marker,
    )

    erased = set(record_ids)
    rewritten: list[int] = []
    for namespace in await storage.list_namespaces():
        rewritten.extend(
            await storage.scrub_marker_payloads(
                MARKER,
                lambda payload: scrub_binding_marker(payload, erased),
                namespace=namespace,
            )
        )
        rewritten.extend(
            await storage.scrub_marker_payloads(
                ASSERTION_MARKER,
                lambda payload: scrub_assertion_marker(payload, erased),
                namespace=namespace,
            )
        )
    return rewritten


async def _erased_entity_nodes(
    eng: Any, ns: str, names: Sequence[str], *, forced: Sequence[str] = ()
) -> dict[str, str]:
    """Entity node id -> replacement id for the erased ``names`` in partition markers (KB-12).

    RM-130 (ADR-089): entity ids are opaque (``ent:<ns>:<uuid7>``) and never spell a name, so a
    partition marker holds nothing to rename: always empty. The names live in the entity name
    index, whose rows go with the erased records' links (the ``entity_index`` projector)."""
    del eng, ns, names, forced
    return {}


async def _forget_target(
    eng: Any, storage: RecordsStore, ns: str, record_id: str, hard: bool
) -> MemoryRecord | None:
    """The record to forget after the scope and legal-hold checks; None when
    a hard forget finds no row (an idempotent retry of the log redaction)."""
    record = await storage.get_record(record_id)
    # SEC-C2/ADR-018: forget is scoped to the caller's namespace. A grantee
    # who learned a foreign record_id via shared_search must not be able to
    # delete the grantor's data by passing its own namespace.
    #
    # - A record that EXISTS in another namespace ALWAYS raises the ADR-014
    #   anti-oracle error (same shape as _require_watch) and is NOT touched
    #   — this closes the IDOR for both soft and hard paths.
    # - A record ABSENT from the read model: the SOFT path raises the SAME
    #   anti-oracle error (missing and foreign are indistinguishable, so a
    #   leaked id is no existence oracle). The HARD path instead proceeds as
    #   an idempotent no-op: a hard delete removes the row during projection,
    #   but its LOG redaction may still need a retry after a mid-operation
    #   failure (M7 durability) — a second hard forget of the now-absent row
    #   must complete the erasure, never raise.
    if record is None:
        if not hard:
            raise ConflictError(f"no such record {record_id!r} in namespace {ns!r}")
        return None
    if record.namespace != ns:
        raise ConflictError(f"no such record {record_id!r} in namespace {ns!r}")
    if hard:
        retention = RetentionPolicy.bind(
            _as_options_dict(eng._memory_policy(eng._config(), record.memory_type).get("retention"))
        )
        if retention.on_legal_hold(record):
            raise MemspineError(
                f"record {record_id} is under legal hold — hard delete refused (M7)"
            )
    return record


def _erasable_texts(eng: Any, record: MemoryRecord) -> list[str]:
    """The texts of ``record`` a cache may be keyed on: its (inflated) content
    and every archived version."""
    texts = [h.content for h in record.history if h.content]
    try:
        texts.append(eng._inflate.inflate(record).content)
    except StorageError:
        texts.append(record.content)
    return [t for t in dict.fromkeys(texts) if t]


async def _purge_caches(eng: Any, texts: Sequence[str]) -> None:
    """#43: drop the embedding and extraction cache entries of erased texts, and
    the read-side caches keyed by text (N60 sentence vectors, N30 date spans)."""
    erased = set(texts)
    for key in [k for k in eng._sentence_vectors if k[1] in erased]:
        del eng._sentence_vectors[key]
    forget_mentions(erased)
    # ADR-095: query vectors are keyed by the query, which may name an erased subject: all go.
    forget_queries = getattr(eng._embedder, "forget_queries", None)
    if callable(forget_queries) and not await forget_queries():
        _log.warning("memory.forget_query_vectors_kept", reason="kv_without_delete_prefix")
    forget_embedding = getattr(eng._embedder, "forget", None)
    for text in texts:
        if callable(forget_embedding):
            await forget_embedding(text)
        if eng._cached_extractor is not None:
            await eng._cached_extractor.forget(text)
    # ADR-095 (resolver name caches): the W2-09 resolver's decision and name-vector caches.
    resolve = eng.__dict__.get("_entity_resolve_stage")
    if resolve is not None:
        await resolve.forget_names(forget_embedding if callable(forget_embedding) else None)


async def _forget_locked(
    eng: Any, storage: RecordsStore, ns: str, record_id: str, hard: bool, *, redact: bool = True
) -> None:
    """Forget one record (lock held): FORGET event, log redaction when
    ``redact`` and hard, and the memory types' delete hooks."""
    await eng._forget_target(storage, ns, record_id, hard)
    await eng._append_and_project(
        MemoryEvent(
            kind=EventKind.FORGET,
            namespace=ns,
            actor="user",
            payload={"record_id": record_id, "hard": hard},
        )
    )
    if eng._config().graph.edge_compiler:  # F-02c: its compiled graph edges go with it
        await eng._retract_compiled_edges(ns, [record_id])
    if hard and redact:
        redacted = await storage.redact_event_payloads(record_id)
        redacted += await _scrub_alias_markers(storage, ns, [record_id])
        redacted += await _scrub_resolver_markers(storage, ns, [record_id])
        resolve = eng.__dict__.get("_entity_resolve_stage")
        if resolve is not None:
            await resolve.forget_sources([record_id])
        # D-18: the hard-delete cascade escalates to alert severity.
        _log.error(
            EVENT_FORGET, namespace=ns, record_id=record_id, hard=True, redacted=len(redacted)
        )
    # M7 delete hooks: every enabled memory type drops derived state that
    # references the record (e.g. the semantic LSH cache stops probing it).
    for memory in (
        eng._working,
        eng._semantic,
        eng._episodic,
        eng._resource,
        eng._procedural,
        eng._reflective,
        eng._associative,
        eng._prospective,
        eng._shared,
    ):
        if memory is not None:
            await memory.on_forget(ns, record_id)
    if eng._windows is not None:
        # W1: leaves its open window, cancels queued / running windows that held it,
        # drops pending call-1 edges that cite it and purges cached replies (lock held).
        await eng._windows.on_forget(ns, record_id)
    _log.info(EVENT_FORGET, namespace=ns, record_id=record_id)


async def verify_forget(
    eng: Any, record_id: str, namespace: str = "default", *, probe: str | None = None
) -> dict[str, object]:
    """M7 ``forget --verify``: prove erasure across every store we own.

    Uses the SAME payload walker as the redactor (``retained_fields`` ↔
    ``redact_record``) so the proof cannot share a blind spot with the
    erasure. Every identifying field counts (#2): content, fingerprint, fact
    key, tags, history and dedup sketches; ``log_retained_fields`` names
    those still found. A record derived from this one (``source.parents``)
    that is still in the read model (found transitively, see
    :meth:`_descendants`) also keeps ``clean`` false. An unverifiable vector
    backend, a vector table whose older versions were not purged, and an
    ephemeral (unpersisted) log are reported as *unproven*, never silently as
    clean. ``residual_risks`` names what the proof cannot cover (deleted
    terms in an unmerged Tantivy segment).

    SEC-C2/ADR-018: scoped to ``namespace``. A record that still exists in
    another namespace raises the anti-oracle error — a caller must not probe
    erasure state of a namespace it does not own. (Post-hard-delete the row
    is absent, which is the normal verify path and proceeds.)
    """
    storage = eng._require_started()
    existing = await storage.get_record(record_id)
    if existing is not None and existing.namespace != namespace:
        raise ConflictError(f"no such record {record_id!r} in namespace {namespace!r}")
    record_absent = existing is None
    vector_absent: bool | None = None
    exists = getattr(eng._vector, "exists", None)
    if callable(exists):
        vector_absent = not await exists(record_id)
    # A deleted vector can survive in older table versions until purged.
    # None => the backend cannot prove its history clean (unproven).
    vector_history_absent: bool | None = None
    history_absent = getattr(eng._vector, "history_absent", None)
    if callable(history_absent):
        vector_history_absent = await history_absent(record_id)
    # The Tantivy lexical index holds raw content when hybrid is on, so
    # erasure is not proven until it too is inspected. None => no lexical store
    # is owned (hybrid off) — nothing to erase, so it cannot block ``clean``.
    lexical_absent: bool | None = None
    if eng._lexical is not None:
        lexical_absent = not await eng._lexical.exists(record_id)
    descendants = await eng._descendants(storage, validate_namespace(namespace), [record_id])
    # F4: under ``privacy.erasure`` a dependant is not a leak when it is kept (another live
    # parent) or hidden and queued for re-derivation; only a ``leaked`` one blocks ``clean``.
    split = await erasure.classify_descendants(eng, storage, record_id, descendants)
    blocking = split["leaked"]
    log_verifiable = storage.can_rebuild  # ephemeral persists nothing to prove
    retained: set[str] = set()
    after = 0
    while log_verifiable:
        batch = await storage.read_events(after_seq=after)
        if not batch:
            break
        for event in batch:
            retained |= retained_fields(event.payload, record_id)
        assert batch[-1].seq is not None
        after = batch[-1].seq
    log_clean = not retained
    # W14 (plan v3.2): erasure proven on RECALL, not only on the stores: the
    # erased text, searched for, must bring back no record holding it or a
    # near-duplicate (a copy, a derived summary, a re-statement) in this namespace.
    residual: list[str] | None = None
    if probe is not None and probe.strip():
        wanted = content_words(probe)
        residual = []
        with system_scope():
            probe_hits = await eng.search(
                probe, namespace=namespace, top_k=constants.RESIDUAL_PROBE_TOP_K
            )
        for hit, _ in probe_hits:
            words = content_words(hit.content)
            overlap = len(wanted & words) / max(1, len(wanted))
            if probe.strip().lower() in hit.content.lower() or (
                wanted and overlap >= constants.RESIDUAL_PROBE_OVERLAP
            ):
                residual.append(hit.record_id)
    clean = (
        record_absent
        and log_verifiable
        and log_clean
        and not residual
        and not blocking
        and vector_absent is True
        and vector_history_absent is True
        and lexical_absent is not False  # True (absent) or None (no store) both pass
    )
    return {
        "record_id": record_id,
        "record_absent": record_absent,
        "vector_absent": vector_absent,  # None => backend cannot prove it
        "vector_history_absent": vector_history_absent,  # None => unproven
        "lexical_absent": lexical_absent,  # None => no lexical store owned
        # Tantivy drops a deleted document's terms from its inverted index only
        # when its segment is merged, which the engine cannot force: the
        # document (and its id) is gone, but its terms can linger on disk.
        "residual_risks": [
            *(["lexical_terms_until_segment_merge"] if eng._lexical is not None else []),
            *(["sqlite_unused_file_space"] if _is_sqlite_file(eng) else []),
            # RM-223: LadybugDB writes uninitialised program memory into its file
            *(["graph_file_program_memory"] if _is_ladybug(eng) else []),
        ],
        "log_verifiable": log_verifiable,
        "log_redacted": log_clean,
        "log_retained_fields": sorted(retained),
        "descendants_remaining": descendants,
        # Hidden dependants awaiting re-derivation are not leaks.
        "descendants_hidden_pending_rederive": split["hidden_pending_rederive"],
        "descendants_kept": split["kept"],
        "descendants_leaked": split["leaked"],
        # W14: records the probe still recalls (None: no probe given).
        "residual_recall": residual,
        "clean": clean,
    }


async def _derived_parents_gone(
    eng: Any, namespace: str, parents: Sequence[str], site: str
) -> bool:
    """I72: True (and audited) when any parent of a derived deposit is no longer live.

    Called with the namespace lock held, immediately before a sleep-stage deposit:
    the stage read its parents, awaited an LLM call outside the lock, and a hard
    forget (and its cascade) may have run in between. A parent that is missing,
    erased, archived or quarantined means the derived text may restate erased
    content, so the deposit is skipped, never written. The skip is logged and,
    under ``audit.actions``, recorded as a ``derived_deposit_skipped`` audit event
    naming the site and the vanished parent ids (ids only, never content)."""
    storage = eng._require_started()
    gone: list[str] = []
    for parent_id in dict.fromkeys(parents):
        parent = await storage.get_record(parent_id)
        if (
            parent is None
            or parent.status is not RecordStatus.ACTIVATED
            or parent.quarantined
            or not erasure.visible_id(eng, parent_id)  # T5-04: erased or hidden by a plan
        ):
            gone.append(parent_id)
    if not gone:
        return False
    _log.warning("memory.derived_deposit_skipped", namespace=namespace, site=site, gone=gone)
    await eng._audit_action(
        "derived_deposit_skipped",
        namespace,
        gone,
        actor="system",
        reason="parent_not_live",
        site=site,
    )
    return True
