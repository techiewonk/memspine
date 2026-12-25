"""Synthetic RS-05 boundary and annotation preparation tests only."""

import copy
from functools import partial
from pathlib import Path

import pytest
from memspine_evals.natural_annotation import (
    AUTHORITY_SHA256,
    DEV_IDS,
    PROTOCOL_FILE_SHA256,
    SOURCE_SHA256,
    SPLIT_FILE_SHA256,
    STATUS,
    AnnotationBoundaryError,
    DevBinding,
    HistoryMessage,
    _hash,
    bind_locomo_dev,
    freeze_schedule,
    make_unannotated_packet,
    read_synthetic_history_jsonl,
    require_dev,
    validate_annotation_receipts,
)


def _synthetic_line(conversation_id="conv-26", *, qa=b'"POISON_QA_ANSWER"'):
    history = (
        b'{"session_id":"s1","messages":[{"message_id":"m1",'
        b'"sender":"user","source_time":"2026-01-01T00:00:00Z",'
        b'"reply_to":null,"text":"caf\xc3\xa9 \xf0\x9f\x8c\x8d",'
        b'"answer":"POISON_IN_MESSAGE","gold":"POISON_GOLD"}]}'
    )
    return (
        b'{"conversation_id":"'
        + conversation_id.encode()
        + b'","qa":'
        + qa
        + b',"sessions":['
        + history
        + b"]}"
    )


def _messages(n=55):
    return [
        HistoryMessage(
            c, "s", f"m{i:03}", "user", f"2026-01-01T00:{i:02}Z", None, f"story {i} caf\u00e9"
        )
        for c in DEV_IDS
        for i in range(n)
    ]


def _binding():
    return DevBinding(
        "dev",
        DEV_IDS,
        SOURCE_SHA256,
        SPLIT_FILE_SHA256,
        PROTOCOL_FILE_SHA256,
        tuple(sorted(AUTHORITY_SHA256.items())),
    )


def _labels(packet, identity):
    return [
        {
            "qualified_id": row["qualified_id"],
            "uncertain": False,
            "reason": "",
            "supported": [],
            "unresolved": [],
            "negative": [],
            "receipt": {
                "annotator_id": identity,
                "method": "human_manual",
                "prediction_blind": True,
                "receipt_id": identity + "-receipt-1",
                "completed_utc": "2026-11-16T00:00:00Z",
            },
        }
        for row in packet["rows"]
    ]


def test_qa_and_unknown_payload_bytes_are_not_decoded():
    rows = read_synthetic_history_jsonl([_synthetic_line(qa=b'"\xffPOISON_QA"')])
    assert len(rows) == 1
    assert rows[0].text == "caf\u00e9 \U0001f30d"
    assert "POISON" not in repr(rows)
    with pytest.raises(AnnotationBoundaryError, match="non-DEV"):
        read_synthetic_history_jsonl([_synthetic_line("conv-43", qa=b"BROKEN_PAYLOAD")])
    reordered = _synthetic_line(qa=b'"\xffPOISON_QA"').replace(
        b'{"conversation_id":"conv-26","qa":"\xffPOISON_QA",',
        b'{"qa":"\xffPOISON_QA","conversation_id":"conv-26",',
    )
    assert read_synthetic_history_jsonl([reordered])[0].text == "caf\u00e9 \U0001f30d"
    with pytest.raises(AnnotationBoundaryError, match="non-DEV"):
        read_synthetic_history_jsonl([reordered.replace(b"conv-26", b"conv-43")])
    with pytest.raises(AnnotationBoundaryError, match="heldout/blind"):
        read_synthetic_history_jsonl([_synthetic_line()], role="blind")


def test_fixed_selection_is_repeatable_and_order_independent():
    messages = _messages()
    first = freeze_schedule(messages, binding=_binding())
    second = freeze_schedule(list(reversed(messages)), binding=_binding())
    assert first == second
    assert len(first["selected_ids"]) == 200
    assert first["status"] == STATUS and first["role"] == "dev"
    with pytest.raises(AnnotationBoundaryError):
        freeze_schedule(messages, binding=_binding(), seed="changed")
    with pytest.raises(AnnotationBoundaryError):
        freeze_schedule(
            messages + [HistoryMessage("conv-43", "s", "m", "u", "t", None, "x")],
            binding=_binding(),
        )


def test_packet_preserves_unicode_and_only_prior_same_session_context():
    messages = _messages(3)
    messages += [
        HistoryMessage("conv-26", "foreign", "m", "other", "2025-01-01T00:00:00Z", None, "foreign")
    ]
    schedule = freeze_schedule(messages, binding=_binding())
    packet = make_unannotated_packet(messages, schedule, binding=_binding())
    assert packet["role"] == "dev"
    assert all(
        row["annotation"] is None and row["annotation_status"] == "UNANNOTATED"
        for row in packet["rows"]
    )
    row = next(row for row in packet["rows"] if row["qualified_id"] == "conv-26/s/m002")
    assert [c["qualified_id"] for c in row["prior_context"]] == ["conv-26/s/m000", "conv-26/s/m001"]
    assert row["text"].endswith("caf\u00e9")
    assert not row["omitted_prior_context"]
    changed = copy.deepcopy(schedule)
    changed["selected_ids"].append("conv-43/s/m")
    with pytest.raises(AnnotationBoundaryError):
        make_unannotated_packet(messages, changed, binding=_binding())


def test_role_and_hash_tampering_fail_closed(tmp_path: Path):
    binding = DevBinding("dev", DEV_IDS, "bad", "split", "protocol", ())
    with pytest.raises(AnnotationBoundaryError):
        require_dev(binding)
    with pytest.raises(AnnotationBoundaryError):
        require_dev(DevBinding("heldout", DEV_IDS, "bad", "split", "protocol", ()))
    paths = [tmp_path / name for name in ("data", "split", "protocol", "plan", "metric")]
    for path in paths:
        path.write_bytes(b"tampered")
    with pytest.raises(AnnotationBoundaryError, match="source bytes"):
        bind_locomo_dev(
            paths[0],
            paths[1],
            paths[2],
            {"evaluation_plan": paths[3], "loop_metric_contract": paths[4]},
        )


def test_full_denominator_and_exact_spans_and_links():
    messages = _messages(2)
    schedule = freeze_schedule(messages, binding=_binding())
    packet = make_unannotated_packet(messages, schedule, binding=_binding())
    left = _labels(packet, "human-a")
    right = _labels(packet, "human-b")
    validate = partial(
        validate_annotation_receipts,
        expected_schedule_sha256=schedule["schedule_sha256"],
        expected_packet_sha256=packet["packet_sha256"],
    )
    result = validate(packet, schedule, {"annotator_1": left, "annotator_2": right}, {})
    assert result["denominator"] == 8 and result["disagreement_count"] == 0
    with pytest.raises(AnnotationBoundaryError, match="denominator"):
        validate(packet, schedule, {"annotator_1": left[:-1], "annotator_2": right}, {})
    altered = copy.deepcopy(left)
    altered[0]["qualified_id"] = altered[1]["qualified_id"]
    with pytest.raises(AnnotationBoundaryError, match="duplicate"):
        validate(packet, schedule, {"annotator_1": altered, "annotator_2": right}, {})
    altered = copy.deepcopy(left)
    altered[0]["supported"] = [{"start": 0, "end": 5, "text": "wrong", "reason": "x", "links": []}]
    with pytest.raises(AnnotationBoundaryError, match="span"):
        validate(packet, schedule, {"annotator_1": altered, "annotator_2": right}, {})
    altered = copy.deepcopy(left)
    altered[0]["negative"] = [
        {
            "start": 0,
            "end": 5,
            "text": "story",
            "reason": "x",
            "links": [{"kind": "identity", "target_id": "conv-43/s/m"}],
        }
    ]
    with pytest.raises(AnnotationBoundaryError, match="link"):
        validate(packet, schedule, {"annotator_1": altered, "annotator_2": right}, {})
    changed = copy.deepcopy(packet)
    changed["rows"][0]["text"] = "tampered"
    with pytest.raises(AnnotationBoundaryError, match="provenance"):
        validate(changed, schedule, {"annotator_1": left, "annotator_2": right}, {})
    changed = copy.deepcopy(packet)
    changed["rows"][0]["prior_context"] = [
        {
            "qualified_id": "conv-43/s/m",
            "sender": "user",
            "source_time": "2025-01-01T00:00:00Z",
            "reply_to": None,
            "text": "poison",
        }
    ]
    changed["packet_sha256"] = _hash(
        {key: value for key, value in changed.items() if key != "packet_sha256"}
    )
    with pytest.raises(AnnotationBoundaryError, match="provenance"):
        validate(changed, schedule, {"annotator_1": left, "annotator_2": right}, {})


def test_disagreement_requires_third_identity_and_reason():
    messages = _messages(1)
    schedule = freeze_schedule(messages, binding=_binding())
    packet = make_unannotated_packet(messages, schedule, binding=_binding())
    left, right = _labels(packet, "human-a"), _labels(packet, "human-b")
    validate = partial(
        validate_annotation_receipts,
        expected_schedule_sha256=schedule["schedule_sha256"],
        expected_packet_sha256=packet["packet_sha256"],
    )
    right[0]["uncertain"] = True
    right[0]["reason"] = "ambiguous sender"
    with pytest.raises(AnnotationBoundaryError, match="adjudication"):
        validate(packet, schedule, {"annotator_1": left, "annotator_2": right}, {})
    decision = {
        "qualified_id": right[0]["qualified_id"],
        "uncertain": True,
        "reason": "reviewed source",
        "supported": [],
        "unresolved": [],
        "negative": [],
        "adjudication_receipt": {
            "adjudicator_id": "human-c",
            "method": "human_manual",
            "receipt_id": "human-c-receipt-1",
            "completed_utc": "2026-11-16T00:00:00Z",
        },
    }
    result = validate(
        packet,
        schedule,
        {"annotator_1": left, "annotator_2": right},
        {right[0]["qualified_id"]: decision},
    )
    assert result["disagreement_count"] == 1


def test_original_expected_hash_rejects_self_rehashed_rows_and_text():
    messages = _messages(1)
    schedule = freeze_schedule(messages, binding=_binding())
    packet = make_unannotated_packet(messages, schedule, binding=_binding())
    validate = partial(
        validate_annotation_receipts,
        expected_schedule_sha256=schedule["schedule_sha256"],
        expected_packet_sha256=packet["packet_sha256"],
    )

    forged_schedule = copy.deepcopy(schedule)
    forged_packet = copy.deepcopy(packet)
    forged_schedule["selected_ids"].pop()
    forged_schedule["schedule_sha256"] = _hash(
        {key: value for key, value in forged_schedule.items() if key != "schedule_sha256"}
    )
    forged_packet["rows"].pop()
    forged_packet["schedule_sha256"] = forged_schedule["schedule_sha256"]
    forged_packet["packet_sha256"] = _hash(
        {key: value for key, value in forged_packet.items() if key != "packet_sha256"}
    )
    with pytest.raises(AnnotationBoundaryError, match="provenance"):
        validate(
            forged_packet,
            forged_schedule,
            {
                "annotator_1": _labels(forged_packet, "human-a"),
                "annotator_2": _labels(forged_packet, "human-b"),
            },
            {},
        )

    forged_packet = copy.deepcopy(packet)
    forged_packet["rows"][0]["text"] = "fabricated"
    forged_packet["packet_sha256"] = _hash(
        {key: value for key, value in forged_packet.items() if key != "packet_sha256"}
    )
    with pytest.raises(AnnotationBoundaryError, match="provenance"):
        validate(
            forged_packet,
            schedule,
            {
                "annotator_1": _labels(forged_packet, "human-a"),
                "annotator_2": _labels(forged_packet, "human-b"),
            },
            {},
        )

    # A self-declared replacement hash has no external trust origin. The
    # structural checker must explicitly report that it authenticated nothing.
    structural = validate_annotation_receipts(
        forged_packet,
        schedule,
        {
            "annotator_1": _labels(forged_packet, "human-a"),
            "annotator_2": _labels(forged_packet, "human-b"),
        },
        {},
        expected_schedule_sha256=schedule["schedule_sha256"],
        expected_packet_sha256=forged_packet["packet_sha256"],
    )
    assert structural["validation_scope"] == "structural_checks_only"
    assert structural["source_authenticated"] is False
    assert structural["human_authorship_verified"] is False
    assert structural["scoring_ready"] is False


def test_both_rounds_require_distinct_consistent_dated_receipts_per_row():
    messages = _messages(1)
    schedule = freeze_schedule(messages, binding=_binding())
    packet = make_unannotated_packet(messages, schedule, binding=_binding())
    validate = partial(
        validate_annotation_receipts,
        expected_schedule_sha256=schedule["schedule_sha256"],
        expected_packet_sha256=packet["packet_sha256"],
    )
    left, right = _labels(packet, "human-a"), _labels(packet, "human-b")
    right[0]["receipt"]["annotator_id"] = "human-a"
    with pytest.raises(AnnotationBoundaryError, match="same annotator"):
        validate(packet, schedule, {"annotator_1": left, "annotator_2": right}, {})
    right = _labels(packet, "human-b")
    right[0]["receipt"]["completed_utc"] = ""
    with pytest.raises(AnnotationBoundaryError):
        validate(packet, schedule, {"annotator_1": left, "annotator_2": right}, {})


def test_normalized_equal_clock_context_uses_qualified_id_tiebreak():
    messages = [
        message
        for c in DEV_IDS
        for message in (
            HistoryMessage(c, "s", "m0", "user", "2026-01-01T01:00:00+01:00", None, "earlier"),
            HistoryMessage(c, "s", "m1", "user", "2026-01-01T00:00:00Z", None, "target"),
            HistoryMessage(c, "s", "m9", "user", "2025-12-31T19:00:00-05:00", None, "later ID"),
        )
    ]
    schedule = freeze_schedule(messages, binding=_binding())
    packet = make_unannotated_packet(messages, schedule, binding=_binding())
    target = next(row for row in packet["rows"] if row["qualified_id"] == "conv-26/s/m1")
    assert [item["qualified_id"] for item in target["prior_context"]] == ["conv-26/s/m0"]

    def check(candidate):
        return validate_annotation_receipts(
            candidate,
            schedule,
            {
                "annotator_1": _labels(candidate, "human-a"),
                "annotator_2": _labels(candidate, "human-b"),
            },
            {},
            expected_schedule_sha256=schedule["schedule_sha256"],
            expected_packet_sha256=candidate["packet_sha256"],
        )

    assert check(packet)["validation_scope"] == "structural_checks_only"
    later = next(row for row in packet["rows"] if row["qualified_id"] == "conv-26/s/m9")
    for forged_context, expected_error in (
        (
            [
                {
                    "qualified_id": later["qualified_id"],
                    "sender": later["sender"],
                    "source_time": later["source_time"],
                    "reply_to": later["reply_to"],
                    "text": later["text"],
                }
            ],
            "non-prior context",
        ),
        (
            [
                {
                    "qualified_id": target["qualified_id"],
                    "sender": target["sender"],
                    "source_time": target["source_time"],
                    "reply_to": target["reply_to"],
                    "text": target["text"],
                }
            ],
            "foreign or self context",
        ),
        (
            [
                {
                    "qualified_id": "conv-26/s/m0",
                    "sender": "user",
                    "source_time": "2026-01-01T00:01:00Z",
                    "reply_to": None,
                    "text": "later clock",
                }
            ],
            "non-prior context",
        ),
    ):
        candidate = copy.deepcopy(packet)
        candidate_target = next(
            row for row in candidate["rows"] if row["qualified_id"] == "conv-26/s/m1"
        )
        candidate_target["prior_context"] = forged_context
        candidate["packet_sha256"] = _hash(
            {key: value for key, value in candidate.items() if key != "packet_sha256"}
        )
        with pytest.raises(AnnotationBoundaryError, match=expected_error):
            check(candidate)


def test_bounded_context_retains_omission_flags():
    messages = _messages(6)
    schedule = freeze_schedule(messages, binding=_binding())
    packet = make_unannotated_packet(messages, schedule, binding=_binding())
    row = next(row for row in packet["rows"] if row["qualified_id"] == "conv-26/s/m005")
    assert len(row["prior_context"]) == 4
    assert row["omitted_prior_context"] is True
    assert row["context_complete_for_links"] is False
    result = validate_annotation_receipts(
        packet,
        schedule,
        {"annotator_1": _labels(packet, "human-a"), "annotator_2": _labels(packet, "human-b")},
        {},
        expected_schedule_sha256=schedule["schedule_sha256"],
        expected_packet_sha256=packet["packet_sha256"],
    )
    assert result["scoring_ready"] is False
