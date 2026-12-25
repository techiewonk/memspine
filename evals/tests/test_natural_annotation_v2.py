"""Synthetic only: fabricated LoCoMo-shaped values, never benchmark payloads."""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json

import pytest
from memspine_evals import locomo_dev_projection as reader
from memspine_evals import natural_annotation_v2 as v2
from memspine_evals.natural_annotation import AnnotationBoundaryError


def _source(*, count=65, sparse=False):
    samples = []
    for cid in v2.DEV_IDS:
        conversation = {}
        session_numbers = (2, 10, 20) if sparse else (1, 2, 3)
        for number in session_numbers:
            turns = []
            for i in range(1, count + 1):
                row = {
                    "dia_id": f"D{number}:{i}",
                    "speaker": "A" if i % 2 else "B",
                    "text": f"café 🙂 synthetic {cid} {number} {i}",
                }
                if i == 1:
                    row["blip_caption"] = None
                elif i == 2:
                    row["blip_caption"] = ""
                elif i == 3:
                    row["blip_caption"] = "caption only"
                turns.append(row)
            conversation[f"session_{number}"] = turns
            conversation[f"session_{number}_date_time"] = (
                None
                if number == session_numbers[0]
                else 2
                if number == session_numbers[1]
                else "May 4, 2024"
            )
        conversation["session_99_date_time"] = {"opaque": "ORPHAN_POISON"}
        samples.append(
            {"sample_id": cid, "conversation": conversation, "qa": {"gold": "QA_POISON"}}
        )
    samples.append(
        {"sample_id": "conv-43", "conversation": {"session_1": [{"text": "HELDOUT_POISON"}]}}
    )
    return json.dumps(samples, ensure_ascii=False, separators=(",", ":")).encode()


def _projection(*, count=65, sparse=False):
    source = _source(count=count, sparse=sparse)
    projection = reader._project_snapshot(
        source, source_sha256=hashlib.sha256(source).hexdigest(), dev_ids=v2.DEV_IDS
    )
    # A synthetic projection can exercise private structure only. Public functions
    # independently verify actual pinned bytes and must reject this stand-in.
    return dataclasses.replace(
        projection,
        source_sha256=v2.SOURCE_SHA256,
        split_sha256=v2.SPLIT_FILE_SHA256,
        protocol_sha256=v2.PROTOCOL_FILE_SHA256,
        source_revision_id="synthetic:never-authorizing",
    )


def _packet(**kwargs):
    projection = _projection(**kwargs)
    schedule = v2._schedule(projection)
    packet = v2._packet(projection, schedule)
    return projection, schedule, packet


def test_schedule_200_balanced_strata_and_numeric_visibility():
    _, schedule, packet = _packet(sparse=True)
    assert schedule["selected_count"] == packet["target_denominator"] == 200
    assert all(c["selected_count"] == 50 for c in schedule["conversations"])
    assert all(
        [s["selected_count"] for s in c["strata"]] == [10] * 5 for c in schedule["conversations"]
    )
    for c in schedule["conversations"]:
        for s in c["strata"]:
            windows = [r["window"] for r in s["runs"] if r["window"]]
            assert sum(w["count"] for w in windows) == 10
            assert all(w["count"] == len(w["ids"]) for w in windows)
    for row in packet["rows"]:
        t = row["target"]
        assert all(
            (x["session_position"], x["turn_position"])
            < (t["session_position"], t["turn_position"])
            for x in row["context"]
        )
        assert row["annotation_horizon"]["meaning"].endswith("not_event_time")
        assert t["reply_to"] is None and t["reply_state"] == "unknown_not_supplied"
    assert packet["unique_context_exposure_count"] > 0
    assert packet["source_authenticated"] is False and packet["scoring_ready"] is False


def test_shortfall_not_redistributed_and_empty_stratum():
    _, schedule, packet = _packet(count=1)
    assert schedule["selected_count"] == 12
    assert schedule["shortfall"] == 188
    assert packet["target_denominator"] == 12
    assert any(s["selected_count"] == 0 for c in schedule["conversations"] for s in c["strata"])


def test_exact_text_caption_clock_orphans_and_fields():
    projection, schedule, packet = _packet(count=8)
    assert len(schedule["orphan_session_clocks"]) == 4
    all_turns = {t.qualified_id: t for session in projection.sessions for t in session.turns}
    for row in packet["rows"]:
        t = row["target"]
        assert t["text"] == dict(all_turns[t["qualified_id"]].fields)["text"].value
        assert t["caption_state"] in {"absent", "null", "empty", "text"}
        assert t["session_clock"]["meaning"] == "shared_session_clock_not_event_time"
        assert t["text_field"]["byte_end"] > t["text_field"]["byte_start"]
    assert {r["target"]["caption_state"] for r in packet["rows"]} == {
        "absent",
        "null",
        "empty",
        "text",
    }
    assert {r["target"]["session_clock"]["state"] for r in packet["rows"]} == {
        "null",
        "other",
        "civil_raw_string",
    }


@pytest.mark.parametrize(
    "value,state,kind",
    [
        (None, "null", "null"),
        ("", "civil_raw_string", "string"),
        ("2024-05-04T09:00:00+05:30", "offset_aware_string", "string"),
        ("May 4, 2024", "civil_raw_string", "string"),
        (reader.ClockNumber("-12.5e+2", False), "other", "number"),
        (True, "other", "boolean"),
    ],
)
def test_clock_type_preserved_without_epoch_or_timezone_guess(value, state, kind):
    session = _projection(count=1).sessions[0]
    changed = dataclasses.replace(
        session, clock_present=True, clock=reader.Field(1, 5, "a" * 64, value)
    )
    result = v2._clock(changed)
    assert result["state"] == state and result["value_type"] == kind
    assert result["field"]["byte_start"] == 1
    assert "epoch" not in result and "utc" not in result
    if isinstance(value, reader.ClockNumber):
        assert result["raw_value"] == {"literal": "-12.5e+2", "integer_form": False}
    absent = v2._clock(dataclasses.replace(session, clock_present=False, clock=None))
    assert absent["state"] == "absent" and absent["field"] is None


def test_previous_nonempty_session_and_scope_counts():
    _, _, packet = _packet(count=10, sparse=True)
    row = next(r for r in packet["rows"] if r["target"]["session_position"] == 10)
    scope = row["context_scopes"]
    assert scope["previous_nonempty_real_session"]["session_position"] == 2
    assert scope["previous_nonempty_real_session"]["eligible"] == 10
    assert scope["previous_nonempty_real_session"]["displayed"] == 8
    assert scope["previous_nonempty_real_session"]["omitted"] == 2
    assert all(c["conversation_id"] == row["target"]["conversation_id"] for c in row["context"])


@pytest.mark.parametrize(
    "path,value",
    [
        (("target_denominator",), False),
        (("rows", 0, "target", "text"), "forged"),
        (("rows", 0, "target", "caption_state"), "forged"),
        (("rows", 0, "context", 0, "turn_position"), 999),
        (("rows", 0, "target", "session_clock", "state"), "offset_aware_string"),
        (("source_authenticated",), True),
    ],
)
def test_typed_forged_packet_rejected(path, value):
    projection, schedule, packet = _packet()
    forged = copy.deepcopy(packet)
    node = forged
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    forged["packet_sha256"] = v2._digest(
        "packet", {k: v for k, v in forged.items() if k != "packet_sha256"}
    )
    with pytest.raises(AnnotationBoundaryError):
        v2._validate_structural(
            projection,
            schedule,
            forged,
            expected_schedule_sha256=schedule["schedule_sha256"],
            expected_packet_sha256=forged["packet_sha256"],
        )


def test_schedule_drop_and_self_rehash_rejected():
    projection, schedule, packet = _packet()
    bad = copy.deepcopy(schedule)
    bad["selected_ids"].pop()
    bad["schedule_sha256"] = v2._digest(
        "schedule", {k: v for k, v in bad.items() if k != "schedule_sha256"}
    )
    with pytest.raises(AnnotationBoundaryError):
        v2._validate_structural(
            projection,
            bad,
            packet,
            expected_schedule_sha256=bad["schedule_sha256"],
            expected_packet_sha256=packet["packet_sha256"],
        )


def test_public_api_reverifies_before_mapping(monkeypatch):
    projection = _projection()

    def stop(*args, **kwargs):
        raise AnnotationBoundaryError("source verification invoked")

    monkeypatch.setattr(reader, "verify_locomo_dev_projection", stop)
    with pytest.raises(AnnotationBoundaryError, match="verification invoked"):
        v2.build_verified_packet(projection, None, None, None, {})
    schedule = v2._schedule(projection)
    packet = v2._packet(projection, schedule)
    with pytest.raises(AnnotationBoundaryError, match="verification invoked"):
        v2.validate_verified_packet(
            projection,
            None,
            None,
            None,
            {},
            schedule,
            packet,
            expected_schedule_sha256=schedule["schedule_sha256"],
            expected_packet_sha256=packet["packet_sha256"],
        )


def test_public_api_reverifies_after_mapping(monkeypatch):
    projection = _projection()
    calls = []

    def changed(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise AnnotationBoundaryError("source changed after mapping")

    monkeypatch.setattr(reader, "verify_locomo_dev_projection", changed)
    with pytest.raises(AnnotationBoundaryError, match="changed after mapping"):
        v2.build_verified_packet(projection, None, None, None, {})
    assert len(calls) == 2
    calls.clear()
    schedule = v2._schedule(projection)
    packet = v2._packet(projection, schedule)
    with pytest.raises(AnnotationBoundaryError, match="changed after mapping"):
        v2.validate_verified_packet(
            projection,
            None,
            None,
            None,
            {},
            schedule,
            packet,
            expected_schedule_sha256=schedule["schedule_sha256"],
            expected_packet_sha256=packet["packet_sha256"],
        )
    assert len(calls) == 2


def test_byte_correspondence_receipt_is_bounded(monkeypatch):
    projection, schedule, packet = _packet(count=1)
    calls = []
    monkeypatch.setattr(reader, "verify_locomo_dev_projection", lambda *a, **k: calls.append(1))
    result = v2.validate_verified_packet(
        projection,
        None,
        None,
        None,
        {},
        schedule,
        packet,
        expected_schedule_sha256=schedule["schedule_sha256"],
        expected_packet_sha256=packet["packet_sha256"],
    )
    assert len(calls) == 2
    assert (
        result["byte_correspondence_receipt"]["scope"]
        == "selected_dev_fields_local_byte_correspondence_only"
    )
    for key in ("source_authenticated", "human_authorship_verified", "scoring_ready"):
        assert result[key] is False and result["byte_correspondence_receipt"][key] is False


def test_structural_verdict_never_upgrades():
    projection, schedule, packet = _packet()
    verdict = v2._validate_structural(
        projection,
        schedule,
        packet,
        expected_schedule_sha256=schedule["schedule_sha256"],
        expected_packet_sha256=packet["packet_sha256"],
    )
    assert verdict == {
        "validation_scope": "structural_checks_only",
        "structural_checks_passed": True,
        "source_authenticated": False,
        "human_authorship_verified": False,
        "scoring_ready": False,
        "target_denominator": 200,
        "unique_context_exposure_count": packet["unique_context_exposure_count"],
        "schedule_sha256": schedule["schedule_sha256"],
        "packet_sha256": packet["packet_sha256"],
    }


def _annotation():
    return {"supported": [], "unresolved": [], "negative": []}


def test_unicode_span_caption_separation_and_prior_link():
    _, _, packet = _packet(count=4)
    row = next(r for r in packet["rows"] if r["context"] and "🙂" in r["target"]["text"])
    start = row["target"]["text"].index("🙂")
    span = {
        "start": start,
        "end": start + 1,
        "text": "🙂",
        "field": "text",
        "reason": "synthetic",
        "uncertain": False,
        "links": [
            {
                "kind": "identity",
                "qualified_id": row["context"][0]["qualified_id"],
                "reason": "synthetic",
                "evidence_level": "supported_text_relation",
            }
        ],
    }
    annotation = _annotation()
    annotation["supported"].append(span)
    v2._check_annotation(row, annotation)
    bad = copy.deepcopy(annotation)
    bad["supported"][0]["field"] = "blip_caption"
    with pytest.raises(AnnotationBoundaryError):
        v2._check_annotation(row, bad)
    bad = copy.deepcopy(annotation)
    bad["supported"][0]["links"][0]["qualified_id"] = row["target"]["qualified_id"]
    with pytest.raises(AnnotationBoundaryError):
        v2._check_annotation(row, bad)
    bad = copy.deepcopy(annotation)
    bad["supported"][0]["links"][0]["qualified_id"] = "conv-43/session_1/D1:1"
    with pytest.raises(AnnotationBoundaryError):
        v2._check_annotation(row, bad)


def test_synthetic_receipts_never_human_proof_and_adjudication_coverage():
    _, _, packet = _packet(count=1)
    ids = [r["target"]["qualified_id"] for r in packet["rows"]]

    def receipt(who, qid):
        return {
            "human_id": who,
            "method": "human_manual",
            "prediction_blind": True,
            "completed_at": "2026-11-17T10:00:00+05:30",
            "immutable_receipt_sha256": hashlib.sha256(f"{who}:{qid}".encode()).hexdigest(),
            "annotation": _annotation(),
        }

    rounds = {
        "round_1": {qid: receipt("human-a", qid) for qid in ids},
        "round_2": {qid: receipt("human-b", qid) for qid in ids},
    }
    verdict = v2.validate_annotation_receipts(packet, rounds, {})
    assert verdict["human_authorship_verified"] is False
    assert verdict["source_authenticated"] is False
    assert verdict["scoring_ready"] is False
    bad = copy.deepcopy(rounds)
    bad["round_2"][ids[0]]["human_id"] = "human-a"
    with pytest.raises(AnnotationBoundaryError):
        v2.validate_annotation_receipts(packet, bad, {})
    bad = copy.deepcopy(rounds)
    bad["round_2"][ids[0]]["completed_at"] = "junk+00:00"
    with pytest.raises(AnnotationBoundaryError):
        v2.validate_annotation_receipts(packet, bad, {})
    bad = copy.deepcopy(rounds)
    bad["round_2"][ids[0]]["annotation"]["negative"].append(
        {
            "start": 0,
            "end": 1,
            "text": packet["rows"][0]["target"]["text"][:1],
            "field": "text",
            "reason": "synthetic",
            "uncertain": False,
            "links": [],
        }
    )
    with pytest.raises(AnnotationBoundaryError, match="adjudication"):
        v2.validate_annotation_receipts(packet, bad, {})
    adjudications = {
        ids[0]: {
            "human_id": "human-c",
            "completed_at": "2026-11-17T11:00:00+05:30",
            "immutable_receipt_sha256": "b" * 64,
            "reason": "synthetic difference",
            "annotation": _annotation(),
        }
    }
    assert v2.validate_annotation_receipts(packet, bad, adjudications)["disagreement_count"] == 1
    bad_hash = copy.deepcopy(rounds)
    bad_hash["round_1"][ids[0]]["immutable_receipt_sha256"] = int("1" * 64)
    with pytest.raises(AnnotationBoundaryError, match="hash"):
        v2.validate_annotation_receipts(packet, bad_hash, {})


def test_receipts_require_exact_coverage_and_one_distinct_third_human_for_all_disagreements():
    _, _, packet = _packet(count=1)
    ids = [r["target"]["qualified_id"] for r in packet["rows"]]

    def human(who, qid):
        return {
            "human_id": who,
            "method": "human_manual",
            "prediction_blind": True,
            "completed_at": "2026-11-17T10:00:00+05:30",
            "immutable_receipt_sha256": hashlib.sha256(f"{who}:{qid}".encode()).hexdigest(),
            "annotation": _annotation(),
        }

    rounds = {
        "round_1": {qid: human("human-a", qid) for qid in ids},
        "round_2": {qid: human("human-b", qid) for qid in ids},
    }
    missing = copy.deepcopy(rounds)
    del missing["round_1"][ids[-1]]
    with pytest.raises(AnnotationBoundaryError, match="coverage"):
        v2.validate_annotation_receipts(packet, missing, {})

    for index in (0, 1):
        rounds["round_2"][ids[index]]["annotation"]["negative"].append(
            {
                "start": 0,
                "end": 1,
                "text": packet["rows"][index]["target"]["text"][:1],
                "field": "text",
                "reason": "synthetic",
                "uncertain": False,
                "links": [],
            }
        )

    def adjudication(who, qid):
        return {
            "human_id": who,
            "completed_at": "2026-11-17T11:00:00+05:30",
            "immutable_receipt_sha256": hashlib.sha256(
                f"{who}:{qid}:adjudication".encode()
            ).hexdigest(),
            "reason": "synthetic resolution",
            "annotation": _annotation(),
        }

    one = {ids[0]: adjudication("human-c", ids[0])}
    with pytest.raises(AnnotationBoundaryError, match="every disagreement"):
        v2.validate_annotation_receipts(packet, rounds, one)
    both = {ids[0]: adjudication("human-c", ids[0]), ids[1]: adjudication("human-c", ids[1])}
    assert v2.validate_annotation_receipts(packet, rounds, both)["disagreement_count"] == 2
    same_as_annotator = copy.deepcopy(both)
    same_as_annotator[ids[0]]["human_id"] = "human-a"
    with pytest.raises(AnnotationBoundaryError, match="distinct third"):
        v2.validate_annotation_receipts(packet, rounds, same_as_annotator)
    split_third_humans = copy.deepcopy(both)
    split_third_humans[ids[1]]["human_id"] = "human-d"
    with pytest.raises(AnnotationBoundaryError, match="stable third"):
        v2.validate_annotation_receipts(packet, rounds, split_third_humans)
    bad_date = copy.deepcopy(both)
    bad_date[ids[1]]["completed_at"] = "2026-11-17T11:00:00"
    with pytest.raises(AnnotationBoundaryError, match="dated reason"):
        v2.validate_annotation_receipts(packet, rounds, bad_date)


def _unique_receipt_matrix():
    _, _, packet = _packet(count=1)
    ids = [row["target"]["qualified_id"] for row in packet["rows"]]
    rounds = {}
    for round_name, who, when in (
        ("round_1", "human-a", "2026-11-17T10:00:00+05:30"),
        ("round_2", "human-b", "2026-11-17T12:00:00+05:30"),
    ):
        rounds[round_name] = {
            qid: {
                "human_id": who,
                "method": "human_manual",
                "prediction_blind": True,
                "completed_at": when,
                "immutable_receipt_sha256": hashlib.sha256(
                    f"{round_name}:{qid}".encode()
                ).hexdigest(),
                "annotation": _annotation(),
            }
            for qid in ids
        }
    for index in (0, 1):
        rounds["round_2"][ids[index]]["annotation"]["negative"].append(
            {
                "start": 0,
                "end": 1,
                "text": packet["rows"][index]["target"]["text"][:1],
                "field": "text",
                "reason": "synthetic",
                "uncertain": False,
                "links": [],
            }
        )
    adjudications = {
        qid: {
            "human_id": "human-c",
            "completed_at": "2026-11-17T12:00:00+05:30",
            "immutable_receipt_sha256": hashlib.sha256(f"third:{qid}".encode()).hexdigest(),
            "reason": "synthetic resolution",
            "annotation": _annotation(),
        }
        for qid in ids[:2]
    }
    return packet, ids, rounds, adjudications


@pytest.mark.parametrize(
    "duplicate_case",
    [
        "all_annotation_receipts",
        "within_round_across_targets",
        "across_round_same_target",
        "across_round_across_targets",
        "adjudication_to_annotation",
        "two_adjudications",
    ],
)
def test_declared_receipt_hashes_unique_globally(duplicate_case):
    packet, ids, rounds, adjudications = _unique_receipt_matrix()
    assert v2.validate_annotation_receipts(packet, rounds, adjudications)["disagreement_count"] == 2
    if duplicate_case == "all_annotation_receipts":
        for round_name in rounds:
            for receipt in rounds[round_name].values():
                receipt["immutable_receipt_sha256"] = "f" * 64
    elif duplicate_case == "within_round_across_targets":
        rounds["round_1"][ids[1]]["immutable_receipt_sha256"] = rounds["round_1"][ids[0]][
            "immutable_receipt_sha256"
        ]
    elif duplicate_case == "across_round_same_target":
        rounds["round_2"][ids[0]]["immutable_receipt_sha256"] = rounds["round_1"][ids[0]][
            "immutable_receipt_sha256"
        ]
    elif duplicate_case == "across_round_across_targets":
        rounds["round_2"][ids[1]]["immutable_receipt_sha256"] = rounds["round_1"][ids[0]][
            "immutable_receipt_sha256"
        ]
    elif duplicate_case == "adjudication_to_annotation":
        adjudications[ids[0]]["immutable_receipt_sha256"] = rounds["round_2"][ids[0]][
            "immutable_receipt_sha256"
        ]
    else:
        adjudications[ids[1]]["immutable_receipt_sha256"] = adjudications[ids[0]][
            "immutable_receipt_sha256"
        ]
    with pytest.raises(AnnotationBoundaryError, match="separate .*receipt hash"):
        v2.validate_annotation_receipts(packet, rounds, adjudications)


@pytest.mark.parametrize(
    "adjudication_time,valid",
    [
        ("2026-11-17T09:00:00+05:30", False),  # Before both humans.
        ("2026-11-17T11:00:00+05:30", False),  # After first, before second.
        ("2026-11-17T06:30:00Z", True),  # Equal to second by aware instant.
        ("2026-11-17T12:00:00+05:30", True),  # Equal coarse timestamp.
        ("2026-11-17T12:01:00+05:30", True),
    ],
)
def test_adjudication_follows_both_declared_human_completions(adjudication_time, valid):
    packet, ids, rounds, adjudications = _unique_receipt_matrix()
    adjudications[ids[0]]["completed_at"] = adjudication_time
    if valid:
        result = v2.validate_annotation_receipts(packet, rounds, adjudications)
        assert result["human_authorship_verified"] is False
        assert result["scoring_ready"] is False
    else:
        with pytest.raises(AnnotationBoundaryError, match="precedes annotator completion"):
            v2.validate_annotation_receipts(packet, rounds, adjudications)


@pytest.mark.parametrize("round_name", ["round_1", "round_2"])
@pytest.mark.parametrize("first_index,second_index", [(0, 1), (1, 2), (2, 3)])
def test_human_round_declared_completions_follow_global_packet_presentation_order(
    round_name, first_index, second_index
):
    packet, ids, rounds, adjudications = _unique_receipt_matrix()
    assert first_index + 1 == second_index
    assert [row["target"]["qualified_id"] for row in packet["rows"]] == ids
    # The last pair crosses the first DEV conversation boundary; every pair
    # remains adjacent in the actual packet presentation sequence.
    if first_index == 2:
        assert (
            packet["rows"][2]["target"]["conversation_id"]
            != packet["rows"][3]["target"]["conversation_id"]
        )
    baseline_hour = 10 if round_name == "round_1" else 12
    rounds[round_name][ids[first_index]]["completed_at"] = (
        f"2026-11-17T{baseline_hour + 1:02d}:00:00+05:30"
    )
    rounds[round_name][ids[second_index]]["completed_at"] = (
        f"2026-11-17T{baseline_hour:02d}:00:00+05:30"
    )
    with pytest.raises(AnnotationBoundaryError, match="packet presentation order"):
        v2.validate_annotation_receipts(packet, rounds, adjudications)


def test_human_round_allows_equal_and_offset_normalized_later_instants():
    packet, ids, rounds, adjudications = _unique_receipt_matrix()
    assert (
        v2.validate_annotation_receipts(packet, rounds, adjudications)["structural_checks_passed"]
        is True
    )

    # Equal instant, lexical ISO strings differ; the next target may complete
    # at the same coarse recorded instant.
    rounds["round_1"][ids[1]]["completed_at"] = "2026-11-17T04:30:00Z"
    assert (
        v2.validate_annotation_receipts(packet, rounds, adjudications)["structural_checks_passed"]
        is True
    )

    # The second timestamp is lexically earlier yet its aware instant is later.
    rounds["round_1"][ids[0]]["completed_at"] = "2026-11-17T11:00:00+05:30"
    rounds["round_1"][ids[1]]["completed_at"] = "2026-11-17T06:00:00Z"
    for qid in ids[2:]:
        rounds["round_1"][qid]["completed_at"] = "2026-11-17T12:00:00+05:30"
    result = v2.validate_annotation_receipts(packet, rounds, adjudications)
    assert result["validation_scope"] == "structural_checks_only"
    assert result["human_authorship_verified"] is False
    assert result["scoring_ready"] is False


def test_unhashable_forged_link_fails_closed():
    _, _, packet = _packet(count=2)
    row = next(r for r in packet["rows"] if r["context"])
    annotation = _annotation()
    annotation["supported"].append(
        {
            "start": 0,
            "end": 1,
            "text": row["target"]["text"][:1],
            "field": "text",
            "reason": "synthetic",
            "uncertain": False,
            "links": [
                {
                    "kind": [],
                    "qualified_id": row["context"][0]["qualified_id"],
                    "reason": "synthetic",
                    "evidence_level": "supported_text_relation",
                }
            ],
        }
    )
    with pytest.raises(AnnotationBoundaryError):
        v2._check_annotation(row, annotation)
