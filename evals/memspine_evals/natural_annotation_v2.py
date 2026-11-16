"""RS05 DEV natural annotation packet V2. Synthetic construction is non-authorizing.

The public construction and validation paths independently verify the pinned
source through the V2 byte-indexed reader before mapping any supplied projection.
There is no dataset adapter, prediction, model, scorer, export, or network path.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from . import locomo_dev_projection as reader
from .natural_annotation import (
    AUTHORITY_SHA256,
    DEV_IDS,
    PROTOCOL_FILE_SHA256,
    SOURCE_SHA256,
    SPLIT_FILE_SHA256,
    AnnotationBoundaryError,
)

PACKET_SCHEMA = "rs05_natural_annotation_packet_v2"
SCHEDULE_SCHEMA = "rs05_natural_annotation_schedule_v2"
SEED = "rs05-natural-dev-v2"
STATUS = "developmental_packet_not_independent_heldout_acceptance"
STRATA = 5
QUOTA = 10
SAME_CONTEXT = 8
PREVIOUS_CONTEXT = 8
LINK_KINDS = frozenset({"identity", "reply", "temporal", "correction_of"})
SPAN_KINDS = frozenset({"supported", "unresolved", "negative"})
_OFFSET = re.compile(r"(?:Z|[+-](?:0[0-9]|1[0-4]):[0-5][0-9])\Z")


def _fail(reason: str) -> None:
    raise AnnotationBoundaryError(reason)


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _digest(domain: str, value: Any) -> str:
    """Domain-separated SHA-256 over exact UTF-8 canonical JSON."""
    return hashlib.sha256(
        b"RS05-V2\x00" + domain.encode("ascii") + b"\x00" + _canonical(value)
    ).hexdigest()


def _typed_equal(a: Any, b: Any) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_typed_equal(a[k], b[k]) for k in a)
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(_typed_equal(x, y) for x, y in zip(a, b))
    return bool(a == b)


def _receipt_instant(value: Any) -> datetime | None:
    """Parse declared receipt time only; never interpret a source clock."""
    if type(value) is not str or not _OFFSET.search(value):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _field(field: reader.Field | None) -> dict[str, Any] | None:
    if field is None:
        return None
    return {"byte_start": field.start, "byte_end": field.end, "raw_sha256": field.raw_sha256}


def _clock(session: reader.ProjectedSession) -> dict[str, Any]:
    if not session.clock_present:
        return {
            "state": "absent",
            "value_type": "absent",
            "raw_value": None,
            "field": None,
            "meaning": "shared_session_clock_not_event_time",
        }
    assert session.clock is not None
    value = session.clock.value
    raw: Any
    if value is None:
        state, kind, raw = "null", "null", None
    elif type(value) is bool:
        state, kind, raw = "other", "boolean", value
    elif isinstance(value, reader.ClockNumber):
        state, kind, raw = (
            "other",
            "number",
            {"literal": value.literal, "integer_form": value.integer_form},
        )
    elif type(value) is str:
        # Parse only for classification; retain the original string and bytes.
        try:
            parsed = (
                datetime.fromisoformat(value.replace("Z", "+00:00"))
                if _OFFSET.search(value)
                else None
            )
        except ValueError:
            parsed = None
        state = (
            "offset_aware_string"
            if parsed is not None and parsed.tzinfo is not None
            else "civil_raw_string"
        )
        kind, raw = "string", value
    else:
        _fail("unsupported clock type")
    return {
        "state": state,
        "value_type": kind,
        "raw_value": raw,
        "field": _field(session.clock),
        "meaning": "shared_session_clock_not_event_time",
    }


def _index(
    projection: reader.DevProjection,
) -> dict[str, list[tuple[reader.ProjectedSession, reader.ProjectedTurn]]]:
    if (
        type(projection) is not reader.DevProjection
        or projection.schema_version != 2
        or projection.packet_v1_compatible is not False
    ):
        _fail("V2 projection required")
    if (
        projection.source_sha256 != SOURCE_SHA256
        or projection.split_sha256 != SPLIT_FILE_SHA256
        or projection.protocol_sha256 != PROTOCOL_FILE_SHA256
        or projection.sample_ids != DEV_IDS
    ):
        _fail("unbound DEV projection")
    by_conv: dict[str, list[tuple[reader.ProjectedSession, reader.ProjectedTurn]]] = {
        cid: [] for cid in DEV_IDS
    }
    seen: set[str] = set()
    for session in projection.sessions:
        if (
            session.sample_id not in by_conv
            or type(session.session_position) is not int
            or session.session_position < 1
        ):
            _fail("invalid real session")
        for turn in session.turns:
            if (
                turn.qualified_id in seen
                or turn.sample_id != session.sample_id
                or turn.session_position != session.session_position
            ):
                _fail("invalid turn identity")
            seen.add(turn.qualified_id)
            by_conv[session.sample_id].append((session, turn))
    for cid, group in by_conv.items():
        order = [(t.session_position, t.turn_position) for _, t in group]
        if order != sorted(order) or len(order) != len(set(order)):
            _fail(f"non-numeric source order in {cid}")
    return by_conv


def _rank(domain: str, *parts: Any) -> str:
    return _digest(domain, [SEED, SOURCE_SHA256, *parts])


def _schedule(projection: reader.DevProjection) -> dict[str, Any]:
    by_conv = _index(projection)
    conversations = []
    all_ids: list[str] = []
    for cid in DEV_IDS:
        group = by_conv[cid]
        n = len(group)
        strata: list[dict[str, Any]] = []
        for i in range(STRATA):
            lo, hi = i * n // STRATA, (i + 1) * n // STRATA
            runs: list[dict[str, Any]] = []
            p = lo
            while p < hi:
                q = p + 1
                while q < hi and group[q][0].session_position == group[p][0].session_position:
                    q += 1
                first, last = group[p][1], group[q - 1][1]
                runs.append(
                    {
                        "start_index": p,
                        "end_index_exclusive": q,
                        "session_position": first.session_position,
                        "start_id": first.qualified_id,
                        "end_id": last.qualified_id,
                        "rank": _rank(
                            "run-rank", cid, i, p, q, first.qualified_id, last.qualified_id
                        ),
                        "window": None,
                    }
                )
                p = q
            remaining = QUOTA
            for run in sorted(runs, key=lambda r: (r["rank"], r["start_index"])):
                if not remaining:
                    break
                length = run["end_index_exclusive"] - run["start_index"]
                take = min(remaining, length)
                valid_starts = length - take + 1
                window_hash = _rank(
                    "window-start", cid, i, run["start_index"], run["end_index_exclusive"], take
                )
                offset = int(window_hash, 16) % valid_starts
                start = run["start_index"] + offset
                ids = [group[j][1].qualified_id for j in range(start, start + take)]
                run["window"] = {
                    "start_index": start,
                    "count": take,
                    "start_rank": window_hash,
                    "ids": ids,
                }
                all_ids.extend(ids)
                remaining -= take
            strata.append(
                {
                    "stratum": i,
                    "start_index": lo,
                    "end_index_exclusive": hi,
                    "quota": QUOTA,
                    "selected_count": QUOTA - remaining,
                    "shortfall": remaining,
                    "runs": runs,
                }
            )
        conversations.append(
            {
                "conversation_id": cid,
                "available": n,
                "selected_count": sum(s["selected_count"] for s in strata),
                "strata": strata,
            }
        )
    selected_set = set(all_ids)
    selected = [
        t.qualified_id for cid in DEV_IDS for _, t in by_conv[cid] if t.qualified_id in selected_set
    ]
    body = {
        "schema": SCHEDULE_SCHEMA,
        "seed": SEED,
        "selection_policy": "numeric_source_order_five_contiguous_strata_ranked_real_session_runs",
        "source_sha256": SOURCE_SHA256,
        "split_sha256": SPLIT_FILE_SHA256,
        "protocol_sha256": PROTOCOL_FILE_SHA256,
        "authority_sha256": AUTHORITY_SHA256,
        "reader_schema_version": 2,
        "reader_revision_id": projection.source_revision_id,
        "sample_records": [list(x) for x in projection.sample_records],
        "orphan_session_clocks": [
            {
                "sample_id": o.sample_id,
                "clock_key": o.clock_key,
                "session_number": o.session_number,
                "byte_start": o.value_start,
                "byte_end": o.value_end,
                "raw_sha256": o.raw_sha256,
                "reason": o.reason,
            }
            for o in projection.orphan_session_clocks
        ],
        "conversations": conversations,
        "selected_ids": selected,
        "selected_count": len(selected),
        "target_denominator": 4 * STRATA * QUOTA,
        "shortfall": 4 * STRATA * QUOTA - len(selected),
    }
    return {**body, "schedule_sha256": _digest("schedule", body)}


def _turn_record(session: reader.ProjectedSession, turn: reader.ProjectedTurn) -> dict[str, Any]:
    fields = dict(turn.fields)
    caption = fields.get("blip_caption")
    return {
        "qualified_id": turn.qualified_id,
        "conversation_id": turn.sample_id,
        "session_id": turn.session_id,
        "session_position": turn.session_position,
        "turn_position": turn.turn_position,
        "dia_id": turn.dia_id,
        "record": {
            "byte_start": turn.record_start,
            "byte_end": turn.record_end,
            "raw_sha256": turn.record_sha256,
        },
        "speaker": fields["speaker"].value,
        "speaker_field": _field(fields["speaker"]),
        "text": fields["text"].value,
        "text_field": _field(fields["text"]),
        "caption_state": "absent"
        if caption is None
        else "null"
        if caption.value is None
        else "empty"
        if caption.value == ""
        else "text",
        "caption": None if caption is None else caption.value,
        "caption_field": _field(caption),
        "dia_id_field": _field(fields["dia_id"]),
        "session_clock": _clock(session),
        "reply_to": None,
        "reply_state": "unknown_not_supplied",
    }


def _packet(projection: reader.DevProjection, schedule: Mapping[str, Any]) -> dict[str, Any]:
    expected = _schedule(projection)
    if not _typed_equal(dict(schedule), expected):
        _fail("schedule differs from reconstructed source order")
    by_conv = _index(projection)
    selected = set(expected["selected_ids"])
    rows = []
    exposures: set[str] = set()
    for cid in DEV_IDS:
        group = by_conv[cid]
        sessions = {s.session_position: s for s, _ in group}
        for idx, (session, turn) in enumerate(group):
            if turn.qualified_id not in selected:
                continue
            same = [
                (s, t) for s, t in group[:idx] if s.session_position == session.session_position
            ]
            prior_sessions = [
                p for p, s in sessions.items() if p < session.session_position and s.turns
            ]
            previous_position = max(prior_sessions) if prior_sessions else None
            previous = [(s, t) for s, t in group[:idx] if s.session_position == previous_position]
            shown_same, shown_previous = same[-SAME_CONTEXT:], previous[-PREVIOUS_CONTEXT:]
            contexts = shown_previous + shown_same
            exposures.update(t.qualified_id for _, t in contexts)
            rows.append(
                {
                    "target": _turn_record(session, turn),
                    "annotation_horizon": {
                        "meaning": "observed_through_inclusive_source_position_not_event_time",
                        "conversation_id": cid,
                        "session_position": turn.session_position,
                        "turn_position": turn.turn_position,
                    },
                    "context": [_turn_record(s, t) for s, t in contexts],
                    "context_scopes": {
                        "same_session": {
                            "eligible": len(same),
                            "displayed": len(shown_same),
                            "omitted": len(same) - len(shown_same),
                        },
                        "previous_nonempty_real_session": {
                            "session_position": previous_position,
                            "eligible": len(previous),
                            "displayed": len(shown_previous),
                            "omitted": len(previous) - len(shown_previous),
                        },
                    },
                    "link_scope": "displayed_prior_context_only",
                    "omitted_link_status": "context_limited_unresolved_unevaluable",
                    "annotation": None,
                    "annotation_status": "UNANNOTATED",
                }
            )
    body = {
        "schema": PACKET_SCHEMA,
        "status": STATUS,
        "role": "dev",
        "schedule_sha256": expected["schedule_sha256"],
        "source_sha256": SOURCE_SHA256,
        "rows": rows,
        "target_denominator": len(rows),
        "unique_context_exposure_count": len(exposures),
        "validation_scope": "structural_checks_only",
        "source_authenticated": False,
        "human_authorship_verified": False,
        "scoring_ready": False,
    }
    return {**body, "packet_sha256": _digest("packet", body)}


def build_verified_packet(
    projection: reader.DevProjection,
    source: Path,
    split_file: Path,
    protocol_file: Path,
    authorities: dict[str, Path],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Independently verify pinned source bytes before mapping a caller projection."""
    reader.verify_locomo_dev_projection(projection, source, split_file, protocol_file, authorities)
    schedule = _schedule(projection)
    packet = _packet(projection, schedule)
    reader.verify_locomo_dev_projection(projection, source, split_file, protocol_file, authorities)
    return schedule, packet


def _validate_structural(
    projection: reader.DevProjection,
    schedule: Mapping[str, Any],
    packet: Mapping[str, Any],
    *,
    expected_schedule_sha256: str,
    expected_packet_sha256: str,
) -> dict[str, Any]:
    """Synthetic-testable shape check; never authenticates source or humans."""
    expected_schedule = _schedule(projection)
    expected_packet = _packet(projection, expected_schedule)
    if (
        type(expected_schedule_sha256) is not str
        or type(expected_packet_sha256) is not str
        or expected_schedule_sha256 != expected_schedule["schedule_sha256"]
        or expected_packet_sha256 != expected_packet["packet_sha256"]
        or not _typed_equal(dict(schedule), expected_schedule)
        or not _typed_equal(dict(packet), expected_packet)
    ):
        _fail("packet, schedule, or custodian pin differs")
    return {
        "validation_scope": "structural_checks_only",
        "structural_checks_passed": True,
        "source_authenticated": False,
        "human_authorship_verified": False,
        "scoring_ready": False,
        "target_denominator": expected_packet["target_denominator"],
        "unique_context_exposure_count": expected_packet["unique_context_exposure_count"],
        "schedule_sha256": expected_schedule_sha256,
        "packet_sha256": expected_packet_sha256,
    }


def validate_verified_packet(
    projection: reader.DevProjection,
    source: Path,
    split_file: Path,
    protocol_file: Path,
    authorities: dict[str, Path],
    schedule: Mapping[str, Any],
    packet: Mapping[str, Any],
    *,
    expected_schedule_sha256: str,
    expected_packet_sha256: str,
) -> dict[str, Any]:
    """Validate exact reconstructible structure under separate custodian pins.

    Caller-supplied pins and structural success do not prove custody, human
    authorship, blind delivery, or scoring readiness.
    """
    reader.verify_locomo_dev_projection(projection, source, split_file, protocol_file, authorities)
    result = _validate_structural(
        projection,
        schedule,
        packet,
        expected_schedule_sha256=expected_schedule_sha256,
        expected_packet_sha256=expected_packet_sha256,
    )
    reader.verify_locomo_dev_projection(projection, source, split_file, protocol_file, authorities)
    result["byte_correspondence_receipt"] = {
        "scope": "selected_dev_fields_local_byte_correspondence_only",
        "reader_revision_id": projection.source_revision_id,
        "source_sha256": SOURCE_SHA256,
        "sample_records_sha256": _digest(
            "sample-records", [list(x) for x in projection.sample_records]
        ),
        "packet_sha256": expected_packet_sha256,
        "source_authenticated": False,
        "human_authorship_verified": False,
        "scoring_ready": False,
    }
    return result


def validate_verified_receipts(
    projection: reader.DevProjection,
    source: Path,
    split_file: Path,
    protocol_file: Path,
    authorities: dict[str, Path],
    schedule: Mapping[str, Any],
    packet: Mapping[str, Any],
    rounds: Mapping[str, Any],
    adjudications: Mapping[str, Any],
    *,
    expected_schedule_sha256: str,
    expected_packet_sha256: str,
) -> dict[str, Any]:
    """Bind declared receipt structure to the exact reconstructed packet."""
    packet_result = validate_verified_packet(
        projection,
        source,
        split_file,
        protocol_file,
        authorities,
        schedule,
        packet,
        expected_schedule_sha256=expected_schedule_sha256,
        expected_packet_sha256=expected_packet_sha256,
    )
    receipt_result = validate_annotation_receipts(packet, rounds, adjudications)
    reader.verify_locomo_dev_projection(projection, source, split_file, protocol_file, authorities)
    return {**packet_result, "receipt_structure": receipt_result}


def validate_annotation_receipts(
    packet: Mapping[str, Any], rounds: Mapping[str, Any], adjudications: Mapping[str, Any]
) -> dict[str, Any]:
    """Check declaration structure only; synthetic receipts are never human proof."""
    if packet.get("schema") != PACKET_SCHEMA or type(packet.get("rows")) is not list:
        _fail("V2 packet required")
    ids = [r["target"]["qualified_id"] for r in packet["rows"]]
    if (
        len(ids) != len(set(ids))
        or type(rounds) is not dict
        or set(rounds) != {"round_1", "round_2"}
    ):
        _fail("receipt coverage")
    people: list[str] = []
    seen_receipt_hashes: set[str] = set()
    for round_name in ("round_1", "round_2"):
        receipts = rounds[round_name]
        if type(receipts) is not dict or set(receipts) != set(ids):
            _fail("receipt row coverage")
        identities = set()
        previous_completion: datetime | None = None
        for row in packet["rows"]:
            qid = row["target"]["qualified_id"]
            receipt = receipts[qid]
            if type(receipt) is not dict or set(receipt) != {
                "human_id",
                "method",
                "prediction_blind",
                "completed_at",
                "immutable_receipt_sha256",
                "annotation",
            }:
                _fail("receipt schema")
            who = receipt["human_id"]
            if (
                type(who) is not str
                or not who
                or receipt["method"] != "human_manual"
                or receipt["prediction_blind"] is not True
            ):
                _fail("receipt identity or method")
            completion = _receipt_instant(receipt["completed_at"])
            if completion is None:
                _fail("dated receipt required")
            assert completion is not None
            if previous_completion is not None and completion < previous_completion:
                _fail("declared completion precedes prior target in packet presentation order")
            previous_completion = completion
            if type(receipt["immutable_receipt_sha256"]) is not str or not re.fullmatch(
                r"[0-9a-f]{64}", receipt["immutable_receipt_sha256"]
            ):
                _fail("immutable receipt hash required")
            if receipt["immutable_receipt_sha256"] in seen_receipt_hashes:
                _fail("separate receipt hash required for each target and human")
            seen_receipt_hashes.add(receipt["immutable_receipt_sha256"])
            identities.add(who)
            _check_annotation(row, receipt["annotation"])
        if len(identities) != 1:
            _fail("stable human identity required")
        people.append(next(iter(identities)))
    if people[0] == people[1]:
        _fail("two distinct humans required")
    disagreements = {
        qid
        for qid in ids
        if not _typed_equal(
            rounds["round_1"][qid]["annotation"], rounds["round_2"][qid]["annotation"]
        )
    }
    if type(adjudications) is not dict or set(adjudications) != disagreements:
        _fail("every disagreement requires adjudication")
    adjudicator_ids: set[str] = set()
    for row in packet["rows"]:
        qid = row["target"]["qualified_id"]
        if qid not in disagreements:
            continue
        receipt = adjudications[qid]
        if type(receipt) is not dict or set(receipt) != {
            "human_id",
            "completed_at",
            "immutable_receipt_sha256",
            "reason",
            "annotation",
        }:
            _fail("adjudication schema")
        if (
            receipt["human_id"] in people
            or type(receipt["human_id"]) is not str
            or not receipt["human_id"]
        ):
            _fail("distinct third adjudicator required")
        adjudicator_ids.add(receipt["human_id"])
        adjudication_at = _receipt_instant(receipt["completed_at"])
        if type(receipt["reason"]) is not str or not receipt["reason"] or adjudication_at is None:
            _fail("dated reason required")
        if type(receipt["immutable_receipt_sha256"]) is not str or not re.fullmatch(
            r"[0-9a-f]{64}", receipt["immutable_receipt_sha256"]
        ):
            _fail("adjudication hash required")
        if receipt["immutable_receipt_sha256"] in seen_receipt_hashes:
            _fail("separate adjudication receipt hash required")
        seen_receipt_hashes.add(receipt["immutable_receipt_sha256"])
        assert adjudication_at is not None
        for round_name in ("round_1", "round_2"):
            annotator_at = _receipt_instant(rounds[round_name][qid]["completed_at"])
            assert annotator_at is not None  # Checked in the round loop above.
            if adjudication_at < annotator_at:
                _fail("adjudication precedes annotator completion")
        _check_annotation(row, receipt["annotation"])
    if len(adjudicator_ids) > 1:
        _fail("stable third adjudicator required")
    return {
        "validation_scope": "structural_checks_only",
        "structural_checks_passed": True,
        "source_authenticated": False,
        "human_authorship_verified": False,
        "scoring_ready": False,
        "target_denominator": len(ids),
        "disagreement_count": len(disagreements),
    }


def _check_annotation(row: Mapping[str, Any], annotation: Any) -> None:
    if type(annotation) is not dict or set(annotation) != SPAN_KINDS:
        _fail("annotation lists required")
    text = row["target"]["text"]
    context = {item["qualified_id"]: item for item in row["context"]}
    for kind in SPAN_KINDS:
        spans = annotation[kind]
        if type(spans) is not list:
            _fail("span list required")
        for span in spans:
            if type(span) is not dict or set(span) != {
                "start",
                "end",
                "text",
                "field",
                "reason",
                "uncertain",
                "links",
            }:
                _fail("span schema")
            a, b = span["start"], span["end"]
            if (
                type(a) is not int
                or type(b) is not int
                or not (0 <= a < b <= len(text))
                or span["field"] != "text"
                or span["text"] != text[a:b]
            ):
                _fail("text-only exact Unicode span required")
            if (
                type(span["reason"]) is not str
                or not span["reason"]
                or type(span["uncertain"]) is not bool
                or type(span["links"]) is not list
            ):
                _fail("span reason, uncertainty, and links required")
            if kind == "unresolved" and span["uncertain"] is not True:
                _fail("unresolved span must mark uncertainty")
            for link in span["links"]:
                if type(link) is not dict or set(link) != {
                    "kind",
                    "qualified_id",
                    "reason",
                    "evidence_level",
                }:
                    _fail("link schema")
                if (
                    type(link["kind"]) is not str
                    or type(link["qualified_id"]) is not str
                    or type(link["evidence_level"]) is not str
                    or type(link["reason"]) is not str
                    or link["kind"] not in LINK_KINDS
                    or link["qualified_id"] not in context
                    or not link["reason"]
                ):
                    _fail("link outside displayed prior context")
                if link["evidence_level"] not in {
                    "supported_text_relation",
                    "observation_only",
                    "unknown_event_time",
                }:
                    _fail("link evidence level")
                if link["kind"] == "temporal" and link["evidence_level"] == "observation_only":
                    _fail("source order cannot establish event order")
                if link["kind"] == "reply" and link["evidence_level"] != "supported_text_relation":
                    _fail("reply identity not supplied by source")
