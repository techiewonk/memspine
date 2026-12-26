"""Synthetic actual-schema poison fixtures. Never open a benchmark source."""

from __future__ import annotations

import dataclasses
import hashlib
import json

import pytest
from memspine_evals import locomo_dev_projection as p
from memspine_evals.natural_annotation import AnnotationBoundaryError, DevBinding


def _fixture(
    *,
    first: bool = True,
    text: str = r"caf\u00e9 \ud83d\ude42",
    caption: str = "caption",
    clock: str | None = "May 4, 2024",
) -> bytes:
    conv = (
        '{"session_1":[{"text":"' + text + '","dia_id":"D1:1",'
        '"blip_caption":' + json.dumps(caption) + ',"speaker":"A",'
        '"unknown":{"deep":[{"value":"POISON_UNKNOWN"}]} }],'
        '"session_1_date_time":' + json.dumps(clock) + "}"
    )
    dev = (
        '{"conversation":' + conv + ',"qa":{"gold":"POISON_QA"},"sample_id":"conv-26"}'
        if first
        else '{"sample_id":"conv-26","qa":{"gold":"POISON_QA"},"conversation":' + conv + "}"
    )
    held = '{"conversation":{"session_1":[{"text":"POISON_HELDOUT"}]},"sample_id":"conv-43"}'
    return ("[" + held + "," + dev + "]").encode()


def _project(data: bytes):
    return p._project_snapshot(
        data, source_sha256=hashlib.sha256(data).hexdigest(), dev_ids=("conv-26",)
    )


def _orphan_fixture(orphan_values=(b'{"deep":["POISON_ORPHAN",null]}', b"false")):
    """Two selected records and intentionally unsorted orphan clock keys."""

    def record(sid, values):
        clocks = b",".join(
            b'"session_' + str(number).encode() + b'_date_time":' + value
            for number, value in values
        )
        return (
            b'{"sample_id":"' + sid.encode() + b'","conversation":{'
            b'"session_1":[],"session_1_date_time":"paired",'
            + clocks
            + b'},"qa":{"gold":"POISON_QA"}}'
        )

    return (
        b"["
        + record("conv-26", [(9, orphan_values[0]), (2, orphan_values[1])])
        + b","
        + record("conv-30", [(3, b"null")])
        + b"]"
    )


def test_v2_orphans_are_opaque_ordered_and_byte_exact(monkeypatch):
    data = _orphan_fixture()
    original_loads = p.json.loads
    original_field = p._Scanner.field
    original_clock_field = p._Scanner.clock_field

    def guarded_loads(value, *args, **kwargs):
        assert "POISON" not in value
        return original_loads(value, *args, **kwargs)

    def guarded_field(scanner, span, **kwargs):
        assert b"POISON_ORPHAN" not in scanner.data[span[0] : span[1]]
        return original_field(scanner, span, **kwargs)

    def guarded_clock_field(scanner, span):
        assert b"POISON_ORPHAN" not in scanner.data[span[0] : span[1]]
        return original_clock_field(scanner, span)

    monkeypatch.setattr(p.json, "loads", guarded_loads)
    monkeypatch.setattr(p._Scanner, "field", guarded_field)
    monkeypatch.setattr(p._Scanner, "clock_field", guarded_clock_field)
    projection = p._project_snapshot(
        data, source_sha256=hashlib.sha256(data).hexdigest(), dev_ids=("conv-26", "conv-30")
    )
    assert projection.schema_version == 2
    assert projection.packet_v1_compatible is False
    assert [
        (o.sample_id, o.clock_key, o.session_number) for o in projection.orphan_session_clocks
    ] == [
        ("conv-26", "session_2_date_time", 2),
        ("conv-26", "session_9_date_time", 9),
        ("conv-30", "session_3_date_time", 3),
    ]
    assert all(o.reason == "session_property_absent" for o in projection.orphan_session_clocks)
    for orphan in projection.orphan_session_clocks:
        assert (
            hashlib.sha256(data[orphan.value_start : orphan.value_end]).hexdigest()
            == orphan.raw_sha256
        )
        assert data[orphan.value_start : orphan.value_end] in (
            b"false",
            b"null",
            b'{"deep":["POISON_ORPHAN",null]}',
        )
    assert all(session.clock_present for session in projection.sessions)
    assert all(session.turns == () for session in projection.sessions)
    p._verify_snapshot(
        projection, data, expected_sha256=projection.source_sha256, dev_ids=("conv-26", "conv-30")
    )


@pytest.mark.parametrize(
    "value",
    [
        b"null",
        b"true",
        b"false",
        b"0",
        b"-12.5e+2",
        b'"POISON_ORPHAN"',
        b'["POISON_ORPHAN",{"x":1}]',
        b'{"\\u006b":"POISON_ORPHAN"}',
    ],
)
def test_arbitrary_structurally_valid_orphan_value(value, monkeypatch):
    data = _orphan_fixture((value, b"1"))
    original_loads = p.json.loads

    def no_orphan_decode(raw, *args, **kwargs):
        assert raw != value and "POISON_ORPHAN" not in str(raw)
        return original_loads(raw, *args, **kwargs)

    monkeypatch.setattr(p.json, "loads", no_orphan_decode)
    projection = p._project_snapshot(
        data, source_sha256=hashlib.sha256(data).hexdigest(), dev_ids=("conv-26", "conv-30")
    )
    orphan = projection.orphan_session_clocks[1]
    assert data[orphan.value_start : orphan.value_end] == value


@pytest.mark.parametrize("layout", ["compact", "pretty", "crlf", "trailing"])
def test_orphan_offsets_across_layouts(layout):
    source = _orphan_fixture()
    if layout == "compact":
        data = source
    elif layout == "trailing":
        data = source + b" \t\r\n"
    else:
        data = json.dumps(json.loads(source), indent=2).encode()
        if layout == "crlf":
            data = data.replace(b"\n", b"\r\n")
    projection = p._project_snapshot(
        data, source_sha256=hashlib.sha256(data).hexdigest(), dev_ids=("conv-26", "conv-30")
    )
    for orphan in projection.orphan_session_clocks:
        assert (
            data[orphan.value_start : orphan.value_end]
            == data[orphan.value_start : orphan.value_end].strip()
        )
        assert (
            hashlib.sha256(data[orphan.value_start : orphan.value_end]).hexdigest()
            == orphan.raw_sha256
        )
    assert projection.orphan_session_clocks[0].clock_key == "session_2_date_time"


def test_empty_orphan_tuple_and_absent_paired_clock():
    ordinary = _project(_fixture())
    assert ordinary.schema_version == 2 and ordinary.orphan_session_clocks == ()
    data = _fixture().replace(b'"session_1_date_time":"May 4, 2024"', b'"other":null')
    projection = _project(data)
    assert projection.orphan_session_clocks == ()
    assert projection.sessions[0].clock_present is False
    assert projection.sessions[0].clock is None


@pytest.mark.parametrize(
    "bad",
    [
        b"null",
        b"{}",
        b'"x"',
        b"4",
        b"false",
    ],
)
def test_present_nonarray_session_never_becomes_orphan(bad):
    data = _orphan_fixture().replace(b'"session_1":[]', b'"session_1":' + bad, 1)
    with pytest.raises(AnnotationBoundaryError):
        p._project_snapshot(
            data, source_sha256=hashlib.sha256(data).hexdigest(), dev_ids=("conv-26", "conv-30")
        )


def test_all_clocks_without_any_session_fails():
    data = _orphan_fixture().replace(b'"session_1":[],"session_1_date_time":"paired",', b"", 1)
    with pytest.raises(AnnotationBoundaryError, match="missing session"):
        p._project_snapshot(
            data, source_sha256=hashlib.sha256(data).hexdigest(), dev_ids=("conv-26", "conv-30")
        )


@pytest.mark.parametrize(
    "key",
    [
        b"session_0",
        b"session_00",
        b"session_01",
        b"session_0_date_time",
        b"session_00_date_time",
        b"session_01_date_time",
    ],
)
def test_reserved_zero_and_leading_zero_aliases_fail(key):
    data = _orphan_fixture().replace(b"session_9_date_time", key, 1)
    with pytest.raises(AnnotationBoundaryError, match="ambiguous session property"):
        p._project_snapshot(
            data, source_sha256=hashlib.sha256(data).hexdigest(), dev_ids=("conv-26", "conv-30")
        )


@pytest.mark.parametrize(
    "bad",
    [
        b'"\\ud800"',
        b'"\\udc00"',
        b'"\\x"',
        b'"\xff"',
        b'{"a":1,"\\u0061":2}',
        b"[1,]",
        b"NaN",
        b"1e",
        b"[" * 258 + b"0" + b"]" * 258,
    ],
)
def test_malformed_orphan_json_fails_without_value_decoding(bad, monkeypatch):
    data = _orphan_fixture((bad, b"1"))
    original_loads = p.json.loads

    def no_value_decode(raw, *args, **kwargs):
        assert raw != bad
        return original_loads(raw, *args, **kwargs)

    monkeypatch.setattr(p.json, "loads", no_value_decode)
    with pytest.raises(AnnotationBoundaryError):
        p._project_snapshot(
            data, source_sha256=hashlib.sha256(data).hexdigest(), dev_ids=("conv-26", "conv-30")
        )


def test_escaped_orphan_key_normalizes_and_duplicate_fails():
    data = _orphan_fixture().replace(b"session_9_date_time", b"session_\\u0039_date_time", 1)
    projection = p._project_snapshot(
        data, source_sha256=hashlib.sha256(data).hexdigest(), dev_ids=("conv-26", "conv-30")
    )
    assert projection.orphan_session_clocks[1].clock_key == "session_9_date_time"
    duplicate = _orphan_fixture().replace(
        b'"session_9_date_time":', b'"session_9_date_time":null,"session_\\u0039_date_time":', 1
    )
    with pytest.raises(AnnotationBoundaryError, match="duplicate JSON key"):
        p._project_snapshot(
            duplicate,
            source_sha256=hashlib.sha256(duplicate).hexdigest(),
            dev_ids=("conv-26", "conv-30"),
        )


def test_orphan_identity_digit_limit_and_no_clock_size_cap(monkeypatch):
    huge_key = b"session_" + b"9" * (p.MAX_ID_DIGITS + 1) + b"_date_time"
    data = _orphan_fixture().replace(b"session_9_date_time", huge_key, 1)
    with pytest.raises(AnnotationBoundaryError, match="identity digit limit"):
        p._project_snapshot(
            data, source_sha256=hashlib.sha256(data).hexdigest(), dev_ids=("conv-26", "conv-30")
        )
    # The 64 KiB clock decoder cap applies to paired clocks. Orphans stay opaque.
    large = _orphan_fixture((b'"' + b"X" * (p.MAX_CLOCK_BYTES + 1) + b'"', b"1"))
    projection = p._project_snapshot(
        large, source_sha256=hashlib.sha256(large).hexdigest(), dev_ids=("conv-26", "conv-30")
    )
    assert (
        projection.orphan_session_clocks[1].value_end
        - projection.orphan_session_clocks[1].value_start
        > p.MAX_CLOCK_BYTES
    )


@pytest.mark.parametrize(
    "field,replacement",
    [
        ("sample_id", "conv-99"),
        ("clock_key", "session_8_date_time"),
        ("session_number", 8),
        ("session_number", True),
        ("value_start", 0),
        ("value_start", 1.0),
        ("value_end", 0),
        ("value_end", False),
        ("raw_sha256", "0" * 64),
        ("reason", "other"),
    ],
)
def test_forged_orphan_fields_rejected(field, replacement):
    data = _orphan_fixture()
    projection = p._project_snapshot(
        data, source_sha256=hashlib.sha256(data).hexdigest(), dev_ids=("conv-26", "conv-30")
    )
    orphan = dataclasses.replace(projection.orphan_session_clocks[0], **{field: replacement})
    forged = dataclasses.replace(
        projection, orphan_session_clocks=(orphan,) + projection.orphan_session_clocks[1:]
    )
    with pytest.raises(AnnotationBoundaryError, match="actual source bytes"):
        p._verify_snapshot(
            forged, data, expected_sha256=projection.source_sha256, dev_ids=("conv-26", "conv-30")
        )


@pytest.mark.parametrize("attack", ["v1", "drop", "add", "reorder", "list", "missing"])
def test_forged_orphan_tuple_and_schema_rejected(attack):
    data = _orphan_fixture()
    projection = p._project_snapshot(
        data, source_sha256=hashlib.sha256(data).hexdigest(), dev_ids=("conv-26", "conv-30")
    )
    orphans = projection.orphan_session_clocks
    if attack == "v1":
        forged = dataclasses.replace(projection, schema_version=1)
    elif attack == "drop":
        forged = dataclasses.replace(projection, orphan_session_clocks=orphans[:-1])
    elif attack == "add":
        forged = dataclasses.replace(projection, orphan_session_clocks=orphans + orphans[:1])
    elif attack == "reorder":
        forged = dataclasses.replace(projection, orphan_session_clocks=tuple(reversed(orphans)))
    elif attack == "list":
        forged = dataclasses.replace(projection, orphan_session_clocks=list(orphans))
    else:
        forged = dataclasses.asdict(projection)
        del forged["orphan_session_clocks"]
    with pytest.raises(AnnotationBoundaryError, match="actual source bytes"):
        p._verify_snapshot(
            forged, data, expected_sha256=projection.source_sha256, dev_ids=("conv-26", "conv-30")
        )


def test_public_reader_preserves_orphans_and_verifies_binding(tmp_path, monkeypatch):
    data = _orphan_fixture()
    digest = hashlib.sha256(data).hexdigest()
    source = tmp_path / "synthetic-orphans.json"
    source.write_bytes(data)
    binding = DevBinding("dev", ("conv-26", "conv-30"), digest, "split", "protocol", ())
    monkeypatch.setattr(p, "SOURCE_SHA256", digest)
    monkeypatch.setattr(p, "bind_locomo_dev", lambda *a: binding)
    monkeypatch.setattr(p, "require_dev", lambda b: None)
    original_loads = p.json.loads
    original_field = p._Scanner.field
    original_clock_field = p._Scanner.clock_field

    def guarded_loads(raw, *args, **kwargs):
        assert "POISON" not in raw
        return original_loads(raw, *args, **kwargs)

    def guarded_field(scanner, span, **kwargs):
        assert b"POISON" not in scanner.data[span[0] : span[1]]
        return original_field(scanner, span, **kwargs)

    def guarded_clock_field(scanner, span):
        assert b"POISON" not in scanner.data[span[0] : span[1]]
        return original_clock_field(scanner, span)

    monkeypatch.setattr(p.json, "loads", guarded_loads)
    monkeypatch.setattr(p._Scanner, "field", guarded_field)
    monkeypatch.setattr(p._Scanner, "clock_field", guarded_clock_field)
    projection = p.read_locomo_dev_projection(source, tmp_path, tmp_path, {})
    assert projection.orphan_session_clocks and projection.split_sha256 == "split"
    p.verify_locomo_dev_projection(projection, source, tmp_path, tmp_path, {})
    for forged in (
        dataclasses.replace(projection, orphan_session_clocks=()),
        dataclasses.replace(projection, split_sha256="forged"),
        dataclasses.replace(projection, protocol_sha256="forged"),
    ):
        with pytest.raises(AnnotationBoundaryError, match="actual source bytes"):
            p.verify_locomo_dev_projection(forged, source, tmp_path, tmp_path, {})
    source.write_bytes(data + b" ")
    with pytest.raises(AnnotationBoundaryError, match="snapshot hash"):
        p.verify_locomo_dev_projection(projection, source, tmp_path, tmp_path, {})
    source.write_bytes(data)
    with pytest.raises(AnnotationBoundaryError, match="heldout"):
        p.verify_locomo_dev_projection(projection, source, tmp_path, tmp_path, {}, role="heldout")


@pytest.mark.parametrize("first", [True, False])
def test_property_order_and_source_ranges(monkeypatch, first):
    data = _fixture(first=first)
    original = p.json.loads

    def guarded(value, *args, **kwargs):
        assert "POISON" not in value
        return original(value, *args, **kwargs)

    monkeypatch.setattr(p.json, "loads", guarded)
    projection = _project(data)
    turn = projection.sessions[0].turns[0]
    fields = dict(turn.fields)
    assert fields["text"].value == "café 🙂"
    assert tuple(map(ord, fields["text"].value)) == (99, 97, 102, 233, 32, 128578)
    assert fields["blip_caption"].value == "caption"
    assert turn.reply_to is None
    assert turn.qualified_id == "conv-26/session_1/D1:1"
    for field in fields.values():
        assert hashlib.sha256(data[field.start : field.end]).hexdigest() == field.raw_sha256
    p._verify_snapshot(
        projection, data, expected_sha256=projection.source_sha256, dev_ids=("conv-26",)
    )


def test_forged_projection_with_self_consistent_claimed_hash_rejected():
    data = _fixture()
    original = _project(data)
    session = original.sessions[0]
    turn = session.turns[0]
    fields = dict(turn.fields)
    fields["text"] = dataclasses.replace(
        fields["text"], value="forged", raw_sha256=hashlib.sha256(b'"forged"').hexdigest()
    )
    forged_turn = dataclasses.replace(turn, fields=tuple(sorted(fields.items())))
    forged = dataclasses.replace(
        original, sessions=(dataclasses.replace(session, turns=(forged_turn,)),)
    )
    with pytest.raises(AnnotationBoundaryError, match="actual source bytes"):
        p._verify_snapshot(
            forged, data, expected_sha256=original.source_sha256, dev_ids=("conv-26",)
        )


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.replace(b'"sample_id":"conv-26"', b'"sample_id":"conv-43"'),
        lambda d: d.replace(
            b'"sample_id":"conv-26"', b'"sample_id":"conv-26","sample_id":"conv-26"'
        ),
        lambda d: d.replace(b'"D1:1"', b'"D2:1"'),
        lambda d: d[:-1],
        lambda d: d.replace(b'"speaker":"A"', b'"speaker":"A","speaker":"B"'),
    ],
)
def test_fail_closed(mutate):
    data = mutate(_fixture())
    with pytest.raises(AnnotationBoundaryError):
        _project(data)


def test_absent_clock_and_caption_and_large_skipped_values():
    data = _fixture(clock=None).replace(
        b'"session_1_date_time":null', b'"other":"' + b"X" * 100000 + b'"'
    )
    data = data.replace(b'"blip_caption":"caption",', b"")
    projection = _project(data)
    assert not projection.sessions[0].clock_present
    assert projection.sessions[0].clock is None
    assert "blip_caption" not in dict(projection.sessions[0].turns[0].fields)
    zero = _fixture().replace(b'"session_1_date_time":"May 4, 2024"', b'"session_1_date_time":0')
    zero_session = _project(zero).sessions[0]
    assert zero_session.clock_present
    assert zero_session.clock.value == p.ClockNumber("0", True)
    false_clock = _fixture().replace(
        b'"session_1_date_time":"May 4, 2024"', b'"session_1_date_time":false'
    )
    false_projection = _project(false_clock)
    assert type(false_projection.sessions[0].clock.value) is bool
    assert false_projection.sessions[0].clock.value is False
    p._verify_snapshot(
        false_projection,
        false_clock,
        expected_sha256=false_projection.source_sha256,
        dev_ids=("conv-26",),
    )


def test_large_skipped_value_crosses_megabyte_boundary_and_is_stable(monkeypatch):
    data = _fixture().replace(b'"POISON_HELDOUT"', b'"' + b"Z" * (1 << 20) + b'POISON_HELDOUT"')
    original = p.json.loads

    def guarded(value, *args, **kwargs):
        assert "POISON" not in value
        assert len(value) < 1000
        return original(value, *args, **kwargs)

    monkeypatch.setattr(p.json, "loads", guarded)
    assert _project(data) == _project(data)


def test_changed_source_hash_rejected():
    data = _fixture()
    with pytest.raises(AnnotationBoundaryError, match="snapshot hash"):
        p._project_snapshot(
            data + b" ", source_sha256=hashlib.sha256(data).hexdigest(), dev_ids=("conv-26",)
        )


def test_nested_unknown_truncation_and_duplicate_sample():
    data = _fixture()
    for bad in (
        data.replace(b'"POISON_UNKNOWN"', b'"POISON_UNKNOWN'),
        data.replace(b'"POISON_UNKNOWN"', b'"POISON_UNKNOWN\\x"'),
        data.replace(b'"POISON_UNKNOWN"', b'"POISON_UNKNOWN",}'),
        data.replace(b"]", b",]", 1),
        data.replace(b'"sample_id":"conv-43"', b'"sample_id":"conv-26"'),
    ):
        with pytest.raises(AnnotationBoundaryError):
            _project(bad)


def test_source_change_between_snapshot_and_return(tmp_path, monkeypatch):
    data = _fixture()
    source = tmp_path / "synthetic.json"
    source.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    # The test substitutes only the authority binder, not the byte reader.
    from memspine_evals.natural_annotation import DevBinding

    binding = DevBinding("dev", ("conv-26",), digest, "split", "protocol", ())
    monkeypatch.setattr(p, "SOURCE_SHA256", digest)
    monkeypatch.setattr(p, "bind_locomo_dev", lambda *a: binding)
    monkeypatch.setattr(p, "require_dev", lambda b: None)
    original = type(source).read_bytes
    count = 0

    def changing_read(path):
        nonlocal count
        count += 1
        if count == 2:
            source.write_bytes(data + b" ")
        return original(path)

    monkeypatch.setattr(type(source), "read_bytes", changing_read)
    with pytest.raises(AnnotationBoundaryError, match="source changed"):
        p.read_locomo_dev_projection(source, tmp_path, tmp_path, {})


def test_role_rejected_before_read(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("must reject before any file read")

    monkeypatch.setattr(p, "bind_locomo_dev", forbidden)
    with pytest.raises(AnnotationBoundaryError, match="heldout"):
        p.read_locomo_dev_projection(None, None, None, {}, role="heldout")


def _forged_typed_projection(projection, attack):
    session = projection.sessions[0]
    turn = session.turns[0]
    if attack == "schema_version":
        return dataclasses.replace(projection, schema_version=99)
    if attack == "schema_bool":
        return dataclasses.replace(projection, schema_version=True)
    if attack == "field_start_float":
        fields = dict(turn.fields)
        fields["text"] = dataclasses.replace(fields["text"], start=float(fields["text"].start))
        turn = dataclasses.replace(turn, fields=tuple(sorted(fields.items())))
    elif attack == "clock_false_for_zero":
        session = dataclasses.replace(
            session, clock=dataclasses.replace(session.clock, value=False)
        )
    elif attack == "session_position_bool":
        session = dataclasses.replace(session, session_position=True)
    elif attack == "turn_position_float":
        turn = dataclasses.replace(turn, turn_position=float(turn.turn_position))
    elif attack == "sample_record_start_float":
        sid, start, end, digest = projection.sample_records[0]
        return dataclasses.replace(projection, sample_records=((sid, float(start), end, digest),))
    else:
        raise AssertionError("unknown test mutation")
    if attack in ("field_start_float", "turn_position_float"):
        session = dataclasses.replace(session, turns=(turn,))
    return dataclasses.replace(projection, sessions=(session,))


@pytest.mark.parametrize(
    "attack",
    [
        "schema_version",
        "schema_bool",
        "field_start_float",
        "clock_false_for_zero",
        "session_position_bool",
        "turn_position_float",
        "sample_record_start_float",
    ],
)
def test_typed_source_correspondence_private_and_public(tmp_path, monkeypatch, attack):
    data = _fixture().replace(b'"session_1_date_time":"May 4, 2024"', b'"session_1_date_time":0')
    digest = hashlib.sha256(data).hexdigest()
    original = _project(data)
    assert original.sessions[0].clock.value == p.ClockNumber("0", True)
    forged = _forged_typed_projection(original, attack)
    with pytest.raises(AnnotationBoundaryError, match="actual source bytes"):
        p._verify_snapshot(forged, data, expected_sha256=digest, dev_ids=("conv-26",))

    source = tmp_path / "synthetic-only.json"
    source.write_bytes(data)
    binding = DevBinding("dev", ("conv-26",), digest, "split", "protocol", ())
    monkeypatch.setattr(p, "SOURCE_SHA256", digest)
    monkeypatch.setattr(p, "bind_locomo_dev", lambda *a: binding)
    monkeypatch.setattr(p, "require_dev", lambda b: None)
    valid_public = dataclasses.replace(original, split_sha256="split", protocol_sha256="protocol")
    p.verify_locomo_dev_projection(valid_public, source, tmp_path, tmp_path, {})
    forged_public = dataclasses.replace(forged, split_sha256="split", protocol_sha256="protocol")
    with pytest.raises(AnnotationBoundaryError, match="actual source bytes"):
        p.verify_locomo_dev_projection(forged_public, source, tmp_path, tmp_path, {})


@pytest.mark.parametrize("source_number,forged_number", [("-0.0", "0.0"), ("0.0", "-0.0")])
def test_signed_zero_source_clock_private_and_public(
    tmp_path, monkeypatch, source_number, forged_number
):
    data = _fixture().replace(
        b'"session_1_date_time":"May 4, 2024"',
        b'"session_1_date_time":' + source_number.encode(),
    )
    digest = hashlib.sha256(data).hexdigest()
    original = _project(data)
    assert original.sessions[0].clock.value == p.ClockNumber(source_number, False)
    session = original.sessions[0]
    forged_session = dataclasses.replace(
        session,
        clock=dataclasses.replace(session.clock, value=p.ClockNumber(forged_number, False)),
    )
    forged = dataclasses.replace(original, sessions=(forged_session,))
    with pytest.raises(AnnotationBoundaryError, match="actual source bytes"):
        p._verify_snapshot(forged, data, expected_sha256=digest, dev_ids=("conv-26",))

    source = tmp_path / "synthetic-signed-zero.json"
    source.write_bytes(data)
    binding = DevBinding("dev", ("conv-26",), digest, "split", "protocol", ())
    monkeypatch.setattr(p, "SOURCE_SHA256", digest)
    monkeypatch.setattr(p, "bind_locomo_dev", lambda *a: binding)
    monkeypatch.setattr(p, "require_dev", lambda b: None)
    valid = dataclasses.replace(original, split_sha256="split", protocol_sha256="protocol")
    p.verify_locomo_dev_projection(valid, source, tmp_path, tmp_path, {})
    forged_public = dataclasses.replace(forged, split_sha256="split", protocol_sha256="protocol")
    with pytest.raises(AnnotationBoundaryError, match="actual source bytes"):
        p.verify_locomo_dev_projection(forged_public, source, tmp_path, tmp_path, {})


@pytest.mark.parametrize("source_number", ["1.25", "-2.5e3", "1e999", "-1e-999"])
def test_numeric_clock_exact_literal_not_float(source_number):
    data = _fixture().replace(
        b'"session_1_date_time":"May 4, 2024"',
        b'"session_1_date_time":' + source_number.encode(),
    )
    projection = _project(data)
    value = projection.sessions[0].clock.value
    assert value == p.ClockNumber(source_number, False)
    p._verify_snapshot(
        projection, data, expected_sha256=projection.source_sha256, dev_ids=("conv-26",)
    )


@pytest.mark.parametrize("bad_number", ["NaN", "Infinity", "-Infinity"])
def test_nonstandard_json_number_rejected(bad_number):
    data = _fixture().replace(
        b'"session_1_date_time":"May 4, 2024"',
        b'"session_1_date_time":' + bad_number.encode(),
    )
    with pytest.raises(AnnotationBoundaryError):
        _project(data)


def test_long_valid_integer_clock_and_forged_values_private_public(tmp_path, monkeypatch):
    token = "9" * 5001
    data = _fixture().replace(
        b'"session_1_date_time":"May 4, 2024"', b'"session_1_date_time":' + token.encode()
    )
    digest = hashlib.sha256(data).hexdigest()
    original = _project(data)
    assert original.sessions[0].clock.value == p.ClockNumber(token, True)
    clock = original.sessions[0].clock
    session = original.sessions[0]
    source = tmp_path / "synthetic-long-clock.json"
    source.write_bytes(data)
    binding = DevBinding("dev", ("conv-26",), digest, "split", "protocol", ())
    monkeypatch.setattr(p, "SOURCE_SHA256", digest)
    monkeypatch.setattr(p, "bind_locomo_dev", lambda *a: binding)
    monkeypatch.setattr(p, "require_dev", lambda b: None)
    valid = dataclasses.replace(original, split_sha256="split", protocol_sha256="protocol")
    p.verify_locomo_dev_projection(valid, source, tmp_path, tmp_path, {})
    for forged_value in (
        p.ClockNumber(token[:-1] + "8", True),
        p.ClockNumber("-" + token, True),
        token,
    ):
        forged_session = dataclasses.replace(
            session, clock=dataclasses.replace(clock, value=forged_value)
        )
        forged = dataclasses.replace(original, sessions=(forged_session,))
        with pytest.raises(AnnotationBoundaryError, match="actual source bytes"):
            p._verify_snapshot(forged, data, expected_sha256=digest, dev_ids=("conv-26",))
        forged_public = dataclasses.replace(
            forged, split_sha256="split", protocol_sha256="protocol"
        )
        with pytest.raises(AnnotationBoundaryError, match="actual source bytes"):
            p.verify_locomo_dev_projection(forged_public, source, tmp_path, tmp_path, {})


def test_explicit_resource_limits_fail_as_boundary_errors(monkeypatch):
    data = _fixture()
    monkeypatch.setattr(p, "MAX_SOURCE_BYTES", len(data) - 1)
    with pytest.raises(AnnotationBoundaryError, match="source size limit"):
        _project(data)
    monkeypatch.setattr(p, "MAX_SOURCE_BYTES", 64 * 1024 * 1024)
    too_long = "9" * (p.MAX_CLOCK_BYTES + 1)
    data = _fixture().replace(
        b'"session_1_date_time":"May 4, 2024"',
        b'"session_1_date_time":' + too_long.encode(),
    )
    with pytest.raises(AnnotationBoundaryError, match="session clock size limit"):
        _project(data)


@pytest.mark.parametrize(
    "name,old,new",
    [
        ("qa_invalid_utf8", b"POISON_QA", b"\xff"),
        ("heldout_invalid_utf8", b"POISON_HELDOUT", b"\xff"),
        ("unknown_invalid_utf8", b"POISON_UNKNOWN", b"\xff"),
        ("qa_duplicate_nested", b'"gold":"POISON_QA"', b'"gold":"x","gold":"y"'),
        (
            "unknown_duplicate_nested",
            b'"value":"POISON_UNKNOWN"',
            b'"value":"x","value":"y"',
        ),
        (
            "heldout_duplicate_nested",
            b'"text":"POISON_HELDOUT"',
            b'"text":"x","text":"y"',
        ),
        (
            "escaped_equivalent_duplicate_key",
            b'"gold":"POISON_QA"',
            b'"gold":"x","\\u0067old":"y"',
        ),
        ("qa_unpaired_surrogate", b"POISON_QA", b"\\ud800"),
        ("unknown_unpaired_surrogate", b"POISON_UNKNOWN", b"\\udc00"),
        ("heldout_overlong_utf8", b"POISON_HELDOUT", b"\xc0\xaf"),
    ],
)
def test_skipped_json_structure_rejects_without_value_decode(tmp_path, monkeypatch, name, old, new):
    data = _fixture().replace(old, new)
    assert data != _fixture(), name
    digest = hashlib.sha256(data).hexdigest()
    original_loads = p.json.loads

    def metadata_only_loads(value, *args, **kwargs):
        assert "POISON" not in value
        return original_loads(value, *args, **kwargs)

    monkeypatch.setattr(p.json, "loads", metadata_only_loads)
    with pytest.raises(AnnotationBoundaryError):
        _project(data)

    source = tmp_path / "synthetic-malformed.json"
    source.write_bytes(data)
    binding = DevBinding("dev", ("conv-26",), digest, "split", "protocol", ())
    monkeypatch.setattr(p, "SOURCE_SHA256", digest)
    monkeypatch.setattr(p, "bind_locomo_dev", lambda *a: binding)
    monkeypatch.setattr(p, "require_dev", lambda b: None)
    with pytest.raises(AnnotationBoundaryError):
        p.read_locomo_dev_projection(source, tmp_path, tmp_path, {})


def test_valid_unicode_in_skipped_values_is_scanned_without_decoding(monkeypatch):
    data = _fixture().replace(b"POISON_QA", "🙂".encode() + b"\\ud83d\\ude42")
    original_loads = p.json.loads

    def metadata_only_loads(value, *args, **kwargs):
        assert "🙂" not in value
        return original_loads(value, *args, **kwargs)

    monkeypatch.setattr(p.json, "loads", metadata_only_loads)
    assert _project(data).sessions[0].turns[0].dia_id == "D1:1"


@pytest.mark.parametrize("kind", ["session", "dia"])
def test_huge_selected_identity_categorized_private_and_public(tmp_path, monkeypatch, kind):
    digits = b"9" * 5001
    data = _fixture()
    if kind == "session":
        data = data.replace(b"session_1", b"session_" + digits)
    else:
        data = data.replace(b'"D1:1"', b'"D1:' + digits + b'"')
    digest = hashlib.sha256(data).hexdigest()
    with pytest.raises(AnnotationBoundaryError, match="identity digit limit"):
        _project(data)
    source = tmp_path / "synthetic-huge-id.json"
    source.write_bytes(data)
    binding = DevBinding("dev", ("conv-26",), digest, "split", "protocol", ())
    monkeypatch.setattr(p, "SOURCE_SHA256", digest)
    monkeypatch.setattr(p, "bind_locomo_dev", lambda *a: binding)
    monkeypatch.setattr(p, "require_dev", lambda b: None)
    with pytest.raises(AnnotationBoundaryError, match="identity digit limit"):
        p.read_locomo_dev_projection(source, tmp_path, tmp_path, {})


def _history_semantics(projection):
    return tuple(
        (
            session.sample_id,
            session.session_id,
            session.session_position,
            session.clock_present,
            None if session.clock is None else session.clock.value,
            tuple(
                (
                    turn.dia_id,
                    turn.turn_position,
                    tuple((name, field.value) for name, field in turn.fields),
                )
                for turn in session.turns
            ),
        )
        for session in projection.sessions
    )


@pytest.mark.parametrize("layout", ["compact", "indent", "tabs", "crlf", "mixed", "trailing"])
def test_synthetic_whitespace_metamorphic_offsets_and_no_value_decode(monkeypatch, layout):
    synthetic = json.loads(_fixture())
    if layout == "compact":
        data = json.dumps(synthetic, separators=(",", ":")).encode()
    elif layout == "indent":
        data = json.dumps(synthetic, indent=2).encode()
    elif layout == "tabs":
        data = json.dumps(synthetic, indent="\t").encode()
    elif layout == "crlf":
        data = json.dumps(synthetic, indent=2).replace("\n", "\r\n").encode()
    elif layout == "mixed":
        data = json.dumps(synthetic, indent=2).replace("\n", "\r\n\t").encode()
    else:
        data = json.dumps(synthetic, indent=2).encode() + b" \t\r\n"
    original_loads = p.json.loads

    def metadata_only_loads(value, *args, **kwargs):
        assert "POISON" not in value
        return original_loads(value, *args, **kwargs)

    monkeypatch.setattr(p.json, "loads", metadata_only_loads)
    projected = _project(data)
    baseline = _project(_fixture())
    assert _history_semantics(projected) == _history_semantics(baseline)
    p._verify_snapshot(
        projected, data, expected_sha256=projected.source_sha256, dev_ids=("conv-26",)
    )
    for sid, start, end, digest in projected.sample_records:
        assert sid == "conv-26"
        assert hashlib.sha256(data[start:end]).hexdigest() == digest
    for session in projected.sessions:
        for turn in session.turns:
            assert (
                hashlib.sha256(data[turn.record_start : turn.record_end]).hexdigest()
                == turn.record_sha256
            )
            for _, field in turn.fields:
                assert hashlib.sha256(data[field.start : field.end]).hexdigest() == field.raw_sha256


def test_pretty_public_reader_and_verifier_synthetic_binding(tmp_path, monkeypatch):
    data = json.dumps(json.loads(_fixture()), indent=2).encode() + b"\r\n\t"
    digest = hashlib.sha256(data).hexdigest()
    source = tmp_path / "synthetic-pretty.json"
    source.write_bytes(data)
    binding = DevBinding("dev", ("conv-26",), digest, "split", "protocol", ())
    monkeypatch.setattr(p, "SOURCE_SHA256", digest)
    monkeypatch.setattr(p, "bind_locomo_dev", lambda *a: binding)
    monkeypatch.setattr(p, "require_dev", lambda b: None)
    original_loads = p.json.loads

    def metadata_only_loads(value, *args, **kwargs):
        assert "POISON" not in value
        return original_loads(value, *args, **kwargs)

    monkeypatch.setattr(p.json, "loads", metadata_only_loads)
    projected = p.read_locomo_dev_projection(source, tmp_path, tmp_path, {})
    assert projected.sample_ids == ("conv-26",)
    p.verify_locomo_dev_projection(projected, source, tmp_path, tmp_path, {})


@pytest.mark.parametrize(
    "bad",
    [
        lambda d: d + b"{}",
        lambda d: d + b"]",
        lambda d: d.replace(b'"sample_id":"conv-26"}]', b'"sample_id":"conv-26"},]'),
        lambda d: d.replace(b'"sample_id":"conv-26"}', b'"sample_id":"conv-26"}{}'),
        lambda d: d.replace(b'"sample_id":"conv-26"}', b'"sample_id":"conv-26"}\v'),
    ],
)
def test_malformed_extra_tokens_delimiters_and_trailing_comma_still_reject(bad):
    data = bad(_fixture())
    with pytest.raises(AnnotationBoundaryError):
        _project(data)


def test_bounded_subrange_does_not_consume_outer_whitespace_or_tokens():
    scanner = p._Scanner(b"{} \r\n{}")
    assert scanner.members(0, 2) == {}
    with pytest.raises(AnnotationBoundaryError, match="trailing JSON bytes"):
        scanner.members(0, 7)
    scanner = p._Scanner(b"[] \r\n[]")
    assert scanner.elements(0, 2) == []
    with pytest.raises(AnnotationBoundaryError, match="trailing JSON bytes"):
        scanner.elements(0, 7)
    for reader in (scanner.members, scanner.elements):
        with pytest.raises(AnnotationBoundaryError, match="invalid JSON range"):
            reader(0, scanner.n + 1)
