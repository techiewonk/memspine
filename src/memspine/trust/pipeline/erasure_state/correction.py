"""Undoing a correction whose source was erased."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from memspine.services.graph.base import edge_weight
from memspine.services.graph.qualifiers import QUALIFIERS_PROP, ClaimState, edge_qualifiers
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.store.source_binding import source_binding
from memspine.trust.pipeline.erasure_state.markers import _marker, state, visible_id
from memspine.trust.pipeline.erasure_state.witness import (
    _correction_witness,
    _CorrectionWitness,
    _record_evidence_sources,
    _restore_writes_preserve_lifecycle,
)
from memspine.trust.restatement import valid_proof

#: marker of a claim that comes back once the claim that keeps it closed is erased too
_WAITING = "correction_restore_waiting"


async def prepare_window_correction_compensation(
    eng: Any, storage: Any, ns: str, successor_id: str
) -> None:
    """Persist an ID-only recovery intent before a fenced window successor is forgotten."""
    successor = await storage.get_record(successor_id)
    if (
        successor is None
        or successor.namespace != ns
        or successor.status not in (RecordStatus.ACTIVATED, RecordStatus.DELETED)
        or not visible_id(eng, successor_id)
        or len(set(successor.source.parents)) != 1
    ):
        return
    source_id = successor.source.parents[0]
    source = await storage.get_record(source_id)
    if (
        source is None
        or source.namespace != ns
        or source_id not in _record_evidence_sources(successor)
    ):
        return
    source_owner = source_binding(source).sender_id
    if not source_owner or not source_owner.strip():
        return
    matches: list[str] = []
    existing_intents: set[tuple[str, str, str]] = set()
    after = 0
    while True:
        batch = await storage.read_events(after_seq=after, limit=1000)
        if not batch:
            break
        for event in batch:
            if event.namespace == ns and event.kind is EventKind.MARKER:
                payload = event.payload
                if payload.get("marker") == "window_correction_compensation":
                    existing_intents.add(
                        (
                            str(payload.get("successor_id")),
                            str(payload.get("prior_id")),
                            str(payload.get("source_id")),
                        )
                    )
            if event.namespace != ns or event.kind is not EventKind.WRITE:
                continue
            snapshot = event.payload.get("record")
            relation = event.payload.get("correction")
            if (
                isinstance(snapshot, dict)
                and isinstance(relation, dict)
                and relation.get("reason") == "rule_claim_change"
                and relation.get("supersedes") == snapshot.get("record_id")
                and snapshot.get("evolve_to") == successor_id
                and isinstance(snapshot.get("record_id"), str)
            ):
                matches.append(str(snapshot["record_id"]))
        assert batch[-1].seq is not None
        after = batch[-1].seq
    for prior_id in dict.fromkeys(matches):  # one statement may have closed several claims
        if matches.count(prior_id) != 1 or (successor_id, prior_id, source_id) in existing_intents:
            continue
        prior = await storage.get_record(prior_id)
        if (
            prior is None
            or prior.namespace != ns
            or prior.status is not RecordStatus.ARCHIVED
            or prior.evolve_to != successor_id
            or not visible_id(eng, prior.record_id)
        ):
            continue
        await _marker(
            eng,
            ns,
            {
                "marker": "window_correction_compensation",
                "successor_id": successor_id,
                "prior_id": prior.record_id,
                "source_id": source_id,
            },
        )


async def _restore_window_compensation(
    eng: Any, storage: Any, ns: str, successor_id: str, prior_id: str, source_id: str
) -> None:
    if successor_id not in (state(eng).erased | state(eng).hidden):
        return
    source = await storage.get_record(source_id)
    if source is not None and source.namespace == ns:
        await _restore_erased_correction(
            eng, storage, ns, source, compensation=(prior_id, successor_id)
        )
    await _resume_restored_correction_edges(eng, storage, ns, successor_id)


async def resume_window_correction_compensation(
    eng: Any, storage: Any, ns: str, successor_id: str
) -> None:
    """Finish a compensation after successor forget, including an interrupted LINK append."""
    after = 0
    intents: set[tuple[str, str]] = set()
    while True:
        batch = await storage.read_events(after_seq=after, limit=1000)
        if not batch:
            break
        for event in batch:
            payload = event.payload
            if (
                event.namespace == ns
                and event.kind is EventKind.MARKER
                and payload.get("marker") == "window_correction_compensation"
                and payload.get("successor_id") == successor_id
                and isinstance(payload.get("prior_id"), str)
                and isinstance(payload.get("source_id"), str)
            ):
                intents.add((str(payload["prior_id"]), str(payload["source_id"])))
        assert batch[-1].seq is not None
        after = batch[-1].seq
    for prior_id, source_id in sorted(intents):
        await _restore_window_compensation(eng, storage, ns, successor_id, prior_id, source_id)


async def _restore_erased_correction(
    eng: Any,
    storage: Any,
    ns: str,
    correction: MemoryRecord | _CorrectionWitness,
    *,
    compensation: tuple[str, str] | None = None,
) -> bool:
    """Restore each claim whose sole closure is an erased rules correction.

    One message may have closed several claims (two facts, or one fact in two audiences); each
    is proven and restored on its own. The existing canonical WRITE event records both the exact target and successor. Requiring
    that proof and the pre-closure snapshot avoids guessing from graph lineage or a dangling
    ``evolve_to`` alone. Ambiguous, chained, changed or unsupported claims stay closed.
    """
    witness = (
        _correction_witness(correction) if isinstance(correction, MemoryRecord) else correction
    )
    if (
        witness is None
        or witness.namespace != ns
        or (
            witness.status is not RecordStatus.ACTIVATED
            and (compensation is None or witness.status is not RecordStatus.DELETED)
        )
    ):
        return False
    events: list[MemoryEvent] = []
    after = 0
    while True:
        batch = await storage.read_events(after_seq=after, limit=1000)
        if not batch:
            break
        events.extend(event for event in batch if event.namespace == ns)
        assert batch[-1].seq is not None
        after = batch[-1].seq

    closures: list[tuple[MemoryEvent, str, str]] = []
    for event in events:
        if event.kind is not EventKind.WRITE:
            continue
        snapshot = event.payload.get("record")
        relation = event.payload.get("correction")
        if not isinstance(snapshot, dict) or not isinstance(relation, dict):
            continue
        prior_id = snapshot.get("record_id")
        successor_id = snapshot.get("evolve_to")
        if (
            relation.get("reason") == "rule_claim_change"
            and relation.get("supersedes") == prior_id
            and isinstance(prior_id, str)
            and isinstance(successor_id, str)
        ):
            closures.append((event, prior_id, successor_id))
    undone: dict[str, int] = {}  # a closure that was already taken back no longer counts
    for event in events:
        restore = event.payload.get("correction_erasure_restore")
        if isinstance(restore, dict) and event.seq is not None:
            undone[str(restore.get("prior_id"))] = event.seq
    closures = [c for c in closures if (c[0].seq or 0) > undone.get(c[1], -1)]

    matches: list[tuple[MemoryEvent, str, str]] = []
    for entry in closures:
        successor_record = await storage.get_record(entry[2])
        if compensation is not None:
            if (entry[1], entry[2]) == compensation:
                matches.append(entry)
        elif (
            successor_record is not None
            and successor_record.namespace == ns
            and witness.record_id in _record_evidence_sources(successor_record)
        ):
            matches.append(entry)
    restored = False
    for match in matches:
        if sum(prior_id == match[1] for _, prior_id, _ in matches) == 1:
            restored |= await _restore_closed(
                eng, storage, ns, witness, events, closures, match, compensation is not None
            )
    # A claim that stayed closed because of a later one is tried again when that one is gone.
    for event in events:
        waits = event.payload
        if event.kind is not EventKind.MARKER or waits.get("marker") != _WAITING:
            continue
        pair = (waits.get("prior_id"), waits.get("successor_id"))
        if visible_id(eng, str(waits.get("blocker_id"))):
            continue
        for closed in closures:
            if closed[1:] == pair and closed not in matches:
                restored |= await _restore_closed(
                    eng, storage, ns, witness, events, closures, closed, True
                )
    return restored


def _negated(record: MemoryRecord) -> bool:
    assessment = (record.fingerprint.envelope or {}).get("assessment") or {}
    return bool(assessment.get("modality") == "negated")


def _same_kind_from(later: MemoryEvent, closed: MemoryEvent, source_id: str) -> bool:
    """``later`` closed a claim of the same person and kind as ``closed`` did, and that claim
    came from the message ``source_id``."""
    a, b = later.payload.get("record"), closed.payload.get("record")
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False

    def key(record: dict[str, Any]) -> tuple[Any, list[str]]:
        kinds = [t for t in record.get("tags") or [] if str(t).startswith("predicate:")]
        return record.get("entity"), kinds

    parents = (a.get("source") or {}).get("parents") or []
    return source_id in parents and bool(key(a)[1]) and key(a) == key(b)


def _said(record: MemoryRecord) -> datetime:
    time = (record.fingerprint.envelope or {}).get("time") or {}
    at = time.get("source_time")
    if isinstance(at, datetime):
        return at
    return datetime.fromisoformat(at) if isinstance(at, str) else record.valid_from


def _event_start(record: MemoryRecord) -> tuple[datetime, int] | None:
    """The stated start of what the claim says, and how many days it may be off."""
    time = (record.fingerprint.envelope or {}).get("time") or {}
    start = (time.get("event") or {}).get("start") or {}
    at = start.get("at")
    if at is None:
        return None
    days = {"year": 366, "month": 31, "week": 7, "day": 1}.get(str(start.get("precision")), 0)
    return (at if isinstance(at, datetime) else datetime.fromisoformat(at)), days


def _ended_since(ending: MemoryRecord, prior: MemoryRecord) -> bool:
    """``ending`` was said after ``prior`` and is not about an earlier time ("in 2015")."""
    if _said(ending) < _said(prior):
        return False
    ended, since = _event_start(ending), _event_start(prior)
    if ended is None:
        return True
    return ended[0] + timedelta(days=ended[1]) >= (since[0] if since else _said(prior))


def _value(record: MemoryRecord) -> str | None:
    found = ((record.fingerprint.envelope or {}).get("object") or {}).get("surface")
    return str(found).casefold() if found else None


async def _true_until(
    storage: Any, close_event: MemoryEvent, blocker_id: str
) -> dict[str, Any] | None:
    """A claim closed as never true, by a correction that is erased, was true after all until
    the claim that still keeps it closed (RM-168). The record with that end, if it needs one."""
    closed = close_event.payload["record"]
    current = await storage.get_record(closed["record_id"])
    blocker = await storage.get_record(blocker_id)
    if (
        current is None
        or blocker is None
        or current.status is not RecordStatus.ARCHIVED
        or current.valid_to != current.valid_from
        or _said(blocker) <= current.valid_from
    ):
        return None
    ended = current.model_copy(update={"valid_to": _said(blocker)})
    return dict(ended.model_dump(mode="json"))


async def _kept_closed_by(
    eng: Any,
    storage: Any,
    ns: str,
    witness: _CorrectionWitness,
    events: list[MemoryEvent],
    closures: list[tuple[MemoryEvent, str, str]],
    close_event: MemoryEvent,
    lost_id: str,
) -> str | None:
    """The live claim that still says the claim ``close_event`` closed is over, if any."""
    snapshot = close_event.payload["record"]
    prior_id = snapshot["record_id"]
    # "A to B", then "B to C": without the first move, C still came after A. Never revive A
    # while the claim that replaced its own successor stands either.
    for later, target_id, next_id in closures:
        if (
            (later.seq or 0) <= (close_event.seq or 0)
            or target_id == prior_id
            or next_id == lost_id
            or not (
                target_id == snapshot.get("evolve_to")
                or _same_kind_from(later, close_event, witness.record_id)
            )
        ):
            continue
        behind = [  # B itself may wait for a D, when "B to C" was erased before
            str(e.payload.get("blocker_id"))
            for e in events
            if e.kind is EventKind.MARKER
            and e.payload.get("marker") == _WAITING
            and e.payload.get("prior_id") == target_id
        ]
        for record_id in (next_id, *behind):
            if visible_id(eng, record_id):
                record = await storage.get_record(record_id)
                if record is not None and not _negated(record):  # "not in B" names no home
                    return record_id
    # "I no longer live in A", said after A and still standing
    prior = await storage.get_record(prior_id)
    if prior is None:
        return None
    kinds = {t for t in prior.tags if t.startswith("predicate:")}
    for record in await storage.list_records(ns, "semantic"):
        if (
            record.status is RecordStatus.ACTIVATED
            and record.entity == prior.entity
            and _negated(record)
            and kinds <= set(record.tags)
            and _value(record) == _value(prior)
            and _ended_since(record, prior)
            and visible_id(eng, record.record_id)
        ):
            return str(record.record_id)
    return None


async def _restore_closed(
    eng: Any,
    storage: Any,
    ns: str,
    witness: _CorrectionWitness,
    events: list[MemoryEvent],
    closures: list[tuple[MemoryEvent, str, str]],
    match: tuple[MemoryEvent, str, str],
    compensating: bool,
) -> bool:
    """Restore the one claim ``match`` closed, when every proof for it still holds."""
    correction_owner = witness.sender_id
    close_event, prior_id, successor_id = match
    close_seq = close_event.seq
    if close_seq is None:
        return False
    lost_id = successor_id if compensating else witness.record_id
    correction_lost = lost_id in (state(eng).erased | state(eng).hidden)
    if not correction_lost:
        return False
    successor = await storage.get_record(successor_id)
    if (
        (successor is None and not compensating)
        or (successor is not None and successor.namespace != ns)
        or (successor is not None and not successor.source.parents and not compensating)
        or visible_id(eng, successor_id)
    ):
        # The corrected claim still has independent surviving support; keep it as the
        # current value rather than exposing its superseded predecessor as a second winner.
        return False
    blocker = await _kept_closed_by(
        eng, storage, ns, witness, events, closures, close_event, lost_id
    )
    if blocker is not None:
        # Erasing also removes the trail to it, so what the claim waits for is noted, by id only.
        waits: dict[str, object] = {
            "marker": _WAITING,
            "prior_id": prior_id,
            "successor_id": successor_id,
            "blocker_id": blocker,
        }
        ended = await _true_until(storage, close_event, blocker)
        if ended is not None:
            waits["valid_to"] = ended["valid_to"]
        # The note first: a restore can only follow an end that it explains.
        if not any(waits.items() <= e.payload.items() for e in events):
            await _marker(eng, ns, waits)
        if ended is not None:
            await eng._append_and_project(
                MemoryEvent(
                    kind=EventKind.WRITE, namespace=ns, actor="system", payload={"record": ended}
                )
            )
            if eng._semantic is not None:
                eng._semantic.invalidate_index(ns)
        return False
    #: ends given to the claim since, by :func:`_true_until`
    ends = {
        e.payload.get("valid_to")
        for e in events
        if e.kind is EventKind.MARKER
        and e.payload.get("marker") == _WAITING
        and e.payload.get("prior_id") == prior_id
    } - {None}
    # Multiple recorded successors from this target do not establish a unique predecessor.
    if sum(target_id == prior_id for _, target_id, _ in closures) != 1:
        return False

    current = await storage.get_record(prior_id)
    if (
        current is None
        or current.namespace != ns
        or current.status is not RecordStatus.ARCHIVED
        or current.evolve_to != successor_id
        or current.quarantined
        or not visible_id(eng, prior_id)
    ):
        return False
    prior_writes = [
        (event, snapshot)
        for event in events
        if event.kind is EventKind.WRITE
        and (snapshot := event.payload.get("record")) is not None
        and isinstance(snapshot, dict)
        and snapshot.get("record_id") == prior_id
    ]
    if not prior_writes:
        return False
    close_snapshot = close_event.payload.get("record")
    if not isinstance(close_snapshot, dict):
        return False
    for event, snapshot in prior_writes:
        if event.seq is None or event.seq <= close_seq:
            continue
        snapshot_envelope = snapshot.get("fingerprint")
        snapshot_envelope = (
            snapshot_envelope.get("envelope") if isinstance(snapshot_envelope, dict) else None
        )
        if (
            snapshot.get("status") != RecordStatus.ARCHIVED.value
            or snapshot.get("evolve_to") != successor_id
            or snapshot.get("valid_to") not in {close_snapshot.get("valid_to"), *ends}
            or snapshot.get("superseded_at") != close_snapshot.get("superseded_at")
            or not isinstance(snapshot_envelope, dict)
            or snapshot_envelope.get("status") != "superseded"
        ):
            return False
    prior_snapshots: list[tuple[int, dict[str, Any]]] = []
    for event in events:
        if event.kind is not EventKind.WRITE or event.seq is None or event.seq >= close_seq:
            continue
        snapshot = event.payload.get("record")
        if isinstance(snapshot, dict) and snapshot.get("record_id") == prior_id:
            prior_snapshots.append((event.seq, snapshot))
    if not prior_snapshots:
        return False
    _, before = max(prior_snapshots, key=lambda item: item[0])
    if before.get("status") != RecordStatus.ACTIVATED.value:
        return False
    try:
        original = MemoryRecord.model_validate(before)
    except (TypeError, ValueError):
        return False
    # Independent support must still exist in the same owner scope.
    source_ids = tuple(dict.fromkeys(original.source.parents))
    if not source_ids:
        return False
    proof_sources = set(valid_proof(current))
    supported_ids = proof_sources or set(source_ids)
    if not supported_ids <= set(source_ids):
        return False
    if not proof_sources and len(supported_ids) != len(source_ids):
        return False
    if original.valid_to is not None or original.superseded_at is not None or original.evolve_to:
        # A finite interval or prior lifecycle closure is not reopened as current by erasure.
        return False
    live_support: set[str] = set()
    for source_id in supported_ids:
        source = await storage.get_record(source_id)
        if source is None or source.namespace != ns or source.quarantined:
            if not proof_sources:
                return False
            continue
        source_owner = source_binding(source).sender_id
        if (
            source.status.value not in ("deleted", "quarantined")
            and visible_id(eng, source_id)
            and source_owner
            and source_owner.strip() == correction_owner
        ):
            live_support.add(source_id)
        elif not proof_sources:
            return False
    if not live_support:
        return False
    closed = close_event.payload.get("record")
    if (
        not isinstance(closed, dict)
        or closed.get("record_id") != prior_id
        or closed.get("evolve_to") != current.evolve_to
        or closed.get("status") != RecordStatus.ARCHIVED.value
        or current.fingerprint.envelope is None
        or current.fingerprint.envelope.get("status") != "superseded"
    ):
        return False
    # The close event must still describe the current interval boundary. If another lifecycle
    # operation changed it, the old snapshot cannot safely reopen the record.
    raw_valid_to = closed.get("valid_to")
    if raw_valid_to is None:
        if current.valid_to is not None:
            return False
    else:
        try:
            expected_valid_to = datetime.fromisoformat(str(raw_valid_to).replace("Z", "+00:00"))
            known_ends = {expected_valid_to, *(datetime.fromisoformat(str(e)) for e in ends)}
            if current.valid_to not in known_ends:
                return False
        except ValueError:
            return False
    raw_superseded_at = closed.get("superseded_at")
    if raw_superseded_at is None:
        if current.superseded_at is not None:
            return False
    else:
        try:
            expected_superseded_at = datetime.fromisoformat(
                str(raw_superseded_at).replace("Z", "+00:00")
            )
            if expected_superseded_at != current.superseded_at:
                return False
        except ValueError:
            return False
    # Keep the current row's content, source and sanitized evidence. The historical
    # snapshot supplies lifecycle fields only, so another prior erasure cannot be undone.
    restored_envelope = {
        **dict(current.fingerprint.envelope or {}),
        "status": "active",
    }
    fingerprint_updates: dict[str, Any] = {"envelope": restored_envelope}
    proof = current.fingerprint.restatement_support
    if proof is not None:
        if valid_proof(current):
            from memspine.trust.restatement import claim_digest

            digest = claim_digest(restored_envelope)
            if digest is not None:
                fingerprint_updates["restatement_support"] = proof.model_copy(
                    update={"claim_digest": digest}
                )
            else:
                fingerprint_updates["restatement_support"] = None
        else:
            fingerprint_updates["restatement_support"] = None
    restored = current.model_copy(
        update={
            "status": RecordStatus.ACTIVATED,
            "valid_to": original.valid_to,
            "superseded_at": original.superseded_at,
            "evolve_to": original.evolve_to,
            "fingerprint": current.fingerprint.model_copy(update=fingerprint_updates),
        }
    )
    await eng._append_and_project(
        MemoryEvent(
            kind=EventKind.WRITE,
            namespace=ns,
            actor="system",
            payload={
                "record": restored.model_dump(mode="json"),
                "correction_erasure_restore": {
                    "erased_source": lost_id,
                    "prior_id": prior_id,
                },
            },
        )
    )
    await _reactivate_compiled_edges(eng, storage, ns, restored, allowed_evidence=live_support)
    if eng._semantic is not None:
        eng._semantic.invalidate_index(ns)
    return True


async def _reactivate_compiled_edges(
    eng: Any,
    storage: Any,
    ns: str,
    record: MemoryRecord,
    *,
    allowed_evidence: set[str] | None = None,
) -> None:
    """Append canonical LINK updates for this restored assertion, preserving its qualifiers."""
    graph = getattr(eng, "_graph", None)
    if graph is None or not eng._config().graph.edge_compiler:
        return
    candidates = allowed_evidence or set(valid_proof(record)) or set(record.source.parents)
    live_evidence: set[str] = set()
    for source_id in candidates:
        source = await storage.get_record(source_id)
        if (
            source is not None
            and source.namespace == ns
            and source.status.value not in ("deleted", "quarantined")
            and not source.quarantined
            and visible_id(eng, source_id)
        ):
            live_evidence.add(source_id)
    if not live_evidence:
        return
    for edge in await graph.edge_list(ns):
        props = edge.properties
        if props.get("compiled") != "edge_compiler" or props.get("record_id") != record.record_id:
            continue
        evidence = props.get("evidence_ids")
        if not isinstance(evidence, list | tuple) or not evidence:
            continue
        retained = [str(source_id) for source_id in evidence if str(source_id) in live_evidence]
        if not retained:
            continue
        qualifiers = edge_qualifiers(props)
        if qualifiers is None:
            continue
        updated = dict(props)
        roots = props.get("evidence_roots")
        if isinstance(roots, dict):
            updated["evidence_roots"] = {
                key: value for key, value in roots.items() if key in retained
            }
        updated["evidence_ids"] = retained
        valid_to = record.valid_to.isoformat() if record.valid_to is not None else None
        contested = bool(props.get("evidence_erased"))
        updated.update(
            closed=False,
            status="active",
            valid_to=valid_to,
            contested=contested,
        )
        updated[QUALIFIERS_PROP] = qualifiers.model_copy(
            update={
                "claim_state": ClaimState.CONTESTED if contested else ClaimState.CURRENT,
                "valid_to": record.valid_to,
                "valid_open_ended": record.valid_to is None and record.valid_from is not None,
                "evidence_ids": tuple(retained),
            }
        ).to_properties()
        weight = edge_weight(props)
        if props == updated and edge_weight(updated) == weight:
            continue
        await eng._append_and_project(
            MemoryEvent(
                kind=EventKind.LINK,
                namespace=ns,
                actor="system",
                payload={
                    "src": edge.src,
                    "dst": edge.dst,
                    "rel": edge.rel_type,
                    "weight": weight,
                    "reason": "edge_compiler",
                    "props": updated,
                },
            )
        )


async def _resume_restored_correction_edges(
    eng: Any, storage: Any, ns: str, erased_source: str
) -> None:
    """Finish missing target LINK events when the same erase operation is retried."""
    after = 0
    record_writes: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    restores: list[tuple[str, int]] = []
    while True:
        batch = await storage.read_events(after_seq=after, limit=1000)
        if not batch:
            break
        for event in batch:
            if event.namespace != ns or event.kind is not EventKind.WRITE:
                continue
            snapshot = event.payload.get("record")
            if (
                isinstance(snapshot, dict)
                and isinstance(snapshot.get("record_id"), str)
                and event.seq is not None
            ):
                record_writes.setdefault(str(snapshot["record_id"]), []).append(
                    (event.seq, snapshot)
                )
            restore = event.payload.get("correction_erasure_restore")
            if (
                isinstance(restore, dict)
                and restore.get("erased_source") == erased_source
                and isinstance(restore.get("prior_id"), str)
                and event.seq is not None
            ):
                restores.append((str(restore["prior_id"]), event.seq))
        assert batch[-1].seq is not None
        after = batch[-1].seq
    if erased_source not in (state(eng).erased | state(eng).hidden):
        return
    for prior_id, seq in restores:
        current = await storage.get_record(prior_id)
        if (
            current is not None
            and current.namespace == ns
            and current.status is RecordStatus.ACTIVATED
            and visible_id(eng, prior_id)
            and _restore_writes_preserve_lifecycle(
                record_writes.get(prior_id, []), seq, current.model_dump(mode="json")
            )
        ):
            await _reactivate_compiled_edges(eng, storage, ns, current)
