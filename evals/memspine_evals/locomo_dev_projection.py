"""Strict byte-indexed LoCoMo DEV history projection; no QA value decoding.

The public entry points require the fixed selected-run binding.  The private
snapshot engine is used by synthetic tests only.  No adapter is imported.
"""

from __future__ import annotations

import hashlib
import json
import re
import struct
from dataclasses import dataclass, fields, is_dataclass, replace
from pathlib import Path

from .natural_annotation import (
    SOURCE_SHA256,
    AnnotationBoundaryError,
    bind_locomo_dev,
    require_dev,
)

_ATOM = re.compile(rb"(?:true|false|null|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)\Z")
_SESSION = re.compile(r"session_([1-9][0-9]*)\Z")
_CLOCK = re.compile(r"session_([1-9][0-9]*)_date_time\Z")
_DIA = re.compile(r"D([1-9][0-9]*):([1-9][0-9]*)\Z")
_WS = b" \t\r\n"
MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_CLOCK_BYTES = 64 * 1024
MAX_ID_DIGITS = 12


def _fail(reason: str) -> None:
    # Never include source values, byte fragments, or paths in exceptions.
    raise AnnotationBoundaryError(reason)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _identity_number(digits: str) -> int:
    if len(digits) > MAX_ID_DIGITS:
        _fail("identity digit limit")
    return int(digits)


@dataclass(frozen=True)
class ClockNumber:
    """Exact JSON numeric token; no float or unbounded int conversion."""

    literal: str
    integer_form: bool


@dataclass(frozen=True)
class Field:
    start: int
    end: int
    raw_sha256: str
    value: str | ClockNumber | bool | None


@dataclass(frozen=True)
class ProjectedTurn:
    sample_id: str
    session_id: str
    session_position: int
    turn_position: int
    dia_id: str
    qualified_id: str
    record_start: int
    record_end: int
    record_sha256: str
    fields: tuple[tuple[str, Field], ...]
    # No reply mapping exists in the adapter or source fields used here.
    reply_to: None = None


@dataclass(frozen=True)
class ProjectedSession:
    sample_id: str
    session_id: str
    session_position: int
    clock_present: bool
    clock: Field | None
    turns: tuple[ProjectedTurn, ...]


@dataclass(frozen=True)
class OrphanSessionClock:
    """Opaque source span for a clock property without a session property."""

    sample_id: str
    clock_key: str
    session_number: int
    value_start: int
    value_end: int
    raw_sha256: str
    reason: str


@dataclass(frozen=True)
class DevProjection:
    schema_version: int
    source_sha256: str
    source_revision_id: str
    split_sha256: str
    protocol_sha256: str
    sample_ids: tuple[str, ...]
    sample_records: tuple[tuple[str, int, int, str], ...]
    sessions: tuple[ProjectedSession, ...]
    orphan_session_clocks: tuple[OrphanSessionClock, ...]
    # A projection is not a v1 packet and cannot claim human/scoring gates.
    packet_v1_compatible: bool = False


class _Scanner:
    def __init__(self, data: bytes):
        self.data = data
        self.n = len(data)

    def ws(self, p: int, limit: int | None = None) -> int:
        boundary = self.n if limit is None else limit
        while p < boundary and self.data[p] in _WS:
            p += 1
        return p

    def string_end(self, p: int, limit: int | None = None) -> int:
        """Validate string syntax and UTF-8 bytes without decoding its value."""
        d = self.data
        boundary = self.n if limit is None else limit
        if p >= boundary or d[p] != 34:
            _fail("expected JSON string")
        p += 1
        while p < boundary:
            c = d[p]
            if c == 34:
                return p + 1
            if c < 32:
                _fail("control byte in JSON string")
            if c == 92:
                p += 1
                if p >= boundary:
                    _fail("truncated JSON escape")
                e = d[p]
                if e == 117:
                    first = d[p + 1 : p + 5]
                    if (
                        p + 5 > boundary
                        or len(first) != 4
                        or any(x not in b"0123456789abcdefABCDEF" for x in first)
                    ):
                        _fail("invalid JSON Unicode escape")
                    unit = int(first, 16)
                    if 0xD800 <= unit <= 0xDBFF:
                        second = d[p + 7 : p + 11]
                        if (
                            p + 11 > boundary
                            or d[p + 5 : p + 7] != b"\\u"
                            or len(second) != 4
                            or any(x not in b"0123456789abcdefABCDEF" for x in second)
                            or not 0xDC00 <= int(second, 16) <= 0xDFFF
                        ):
                            _fail("unpaired JSON surrogate")
                        p += 11
                        continue
                    if 0xDC00 <= unit <= 0xDFFF:
                        _fail("unpaired JSON surrogate")
                    p += 5
                    continue
                if e not in b'"\\/bfnrt':
                    _fail("invalid JSON escape")
            elif c >= 128:
                # Validate UTF-8 sequence shape and Unicode scalar range.
                # No code point or skipped string payload is constructed.
                if 0xC2 <= c <= 0xDF:
                    count = 2
                    second_min, second_max = 0x80, 0xBF
                elif c == 0xE0:
                    count = 3
                    second_min, second_max = 0xA0, 0xBF
                elif 0xE1 <= c <= 0xEC or 0xEE <= c <= 0xEF:
                    count = 3
                    second_min, second_max = 0x80, 0xBF
                elif c == 0xED:
                    count = 3
                    second_min, second_max = 0x80, 0x9F
                elif c == 0xF0:
                    count = 4
                    second_min, second_max = 0x90, 0xBF
                elif 0xF1 <= c <= 0xF3:
                    count = 4
                    second_min, second_max = 0x80, 0xBF
                elif c == 0xF4:
                    count = 4
                    second_min, second_max = 0x80, 0x8F
                else:
                    _fail("invalid JSON UTF-8")
                if (
                    p + count > boundary
                    or not second_min <= d[p + 1] <= second_max
                    or any(not 0x80 <= byte <= 0xBF for byte in d[p + 2 : p + count])
                ):
                    _fail("invalid JSON UTF-8")
                p += count
                continue
            p += 1
        _fail("unterminated JSON string")

    def skip(self, p: int, depth: int = 0, limit: int | None = None) -> int:
        if depth > 256:
            _fail("JSON nesting limit")
        boundary = self.n if limit is None else limit
        p = self.ws(p, boundary)
        if p >= boundary:
            _fail("missing JSON value")
        d = self.data
        c = d[p]
        if c == 34:
            return self.string_end(p, boundary)
        if c in (123, 91):
            obj = c == 123
            close = 125 if obj else 93
            seen_keys: set[str] = set()
            p = self.ws(p + 1, boundary)
            if p < boundary and d[p] == close:
                return p + 1
            while True:
                if obj:
                    key_end = self.string_end(p, boundary)
                    key = self.decode_string(p, key_end)
                    if key in seen_keys:
                        _fail("duplicate JSON key")
                    seen_keys.add(key)
                    p = key_end
                    p = self.ws(p, boundary)
                    if p >= boundary or d[p] != 58:
                        _fail("missing JSON colon")
                    p = self.ws(p + 1, boundary)
                p = self.skip(p, depth + 1, boundary)
                p = self.ws(p, boundary)
                if p >= boundary:
                    _fail("truncated JSON container")
                if d[p] == close:
                    return p + 1
                if d[p] != 44:
                    _fail("invalid JSON separator")
                p = self.ws(p + 1, boundary)
                if p >= boundary or d[p] == close:
                    _fail("trailing JSON comma")
        q = p
        while q < boundary and d[q] not in b",]} \t\r\n":
            q += 1
        if not _ATOM.fullmatch(d[p:q]):
            _fail("invalid JSON atom")
        return q

    def members(self, start: int, end: int) -> dict[str, tuple[int, int]]:
        if start < 0 or start >= end or end > self.n:
            _fail("invalid JSON range")
        d = self.data
        p = self.ws(start, end)
        if p >= end or d[p] != 123:
            _fail("expected JSON object")
        p = self.ws(p + 1, end)
        out: dict[str, tuple[int, int]] = {}
        if p < end and d[p] == 125:
            if self.ws(p + 1, end) != end:
                _fail("trailing JSON bytes")
            return out
        while True:
            key_end = self.string_end(p, end)
            key = self.decode_string(p, key_end)
            if key in out:
                _fail("duplicate JSON key")
            p = self.ws(key_end, end)
            if p >= end or d[p] != 58:
                _fail("missing JSON colon")
            value_start = self.ws(p + 1, end)
            value_end = self.skip(value_start, limit=end)
            out[key] = (value_start, value_end)
            p = self.ws(value_end, end)
            if p >= end:
                _fail("truncated JSON object")
            if d[p] == 125:
                if self.ws(p + 1, end) != end:
                    _fail("trailing JSON bytes")
                return out
            if d[p] != 44:
                _fail("invalid JSON separator")
            p = self.ws(p + 1, end)
            if p >= end or d[p] == 125:
                _fail("trailing JSON comma")

    def elements(self, start: int, end: int) -> list[tuple[int, int]]:
        if start < 0 or start >= end or end > self.n:
            _fail("invalid JSON range")
        d = self.data
        p = self.ws(start, end)
        if p >= end or d[p] != 91:
            _fail("expected JSON array")
        p = self.ws(p + 1, end)
        out = []
        if p < end and d[p] == 93:
            if self.ws(p + 1, end) != end:
                _fail("trailing JSON bytes")
            return out
        while True:
            q = self.skip(p, limit=end)
            out.append((p, q))
            p = self.ws(q, end)
            if p >= end:
                _fail("truncated JSON array")
            if d[p] == 93:
                if self.ws(p + 1, end) != end:
                    _fail("trailing JSON bytes")
                return out
            if d[p] != 44:
                _fail("invalid JSON separator")
            p = self.ws(p + 1, end)
            if p >= end or d[p] == 93:
                _fail("trailing JSON comma")

    def decode_string(self, start: int, end: int) -> str:
        try:
            value = json.loads(self.data[start:end].decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            _fail("invalid selected JSON string")
        if not isinstance(value, str) or any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
            _fail("invalid selected Unicode scalar")
        return value

    def field(self, span: tuple[int, int], *, nullable: bool = False) -> Field:
        a, b = span
        raw = self.data[a:b]
        if nullable and raw == b"null":
            value = None
        else:
            value = self.decode_string(a, b)
        return Field(a, b, _sha(raw), value)

    def clock_field(self, span: tuple[int, int]) -> Field:
        a, b = span
        raw = self.data[a:b]
        if len(raw) > MAX_CLOCK_BYTES:
            _fail("session clock size limit")
        if raw.startswith(b'"'):
            value = self.decode_string(a, b)
        elif raw == b"null":
            value = None
        elif raw == b"true":
            value = True
        elif raw == b"false":
            value = False
        elif _ATOM.fullmatch(raw):
            # _Scanner.skip has already validated JSON number syntax. Keep
            # the exact token, including integer form, sign and exponent.
            value = ClockNumber(raw.decode("ascii"), b"." not in raw and b"e" not in raw.lower())
        else:
            _fail("unsupported session clock value")
        return Field(a, b, _sha(raw), value)


def _project_snapshot(
    data: bytes, *, source_sha256: str, dev_ids: tuple[str, ...]
) -> DevProjection:
    """Two passes: identify every sample, then decode authorized histories only."""
    if len(data) > MAX_SOURCE_BYTES:
        _fail("source size limit")
    if _sha(data) != source_sha256:
        _fail("source snapshot hash mismatch")
    s = _Scanner(data)
    root = s.elements(0, len(data))
    indexed: dict[str, tuple[int, int, dict[str, tuple[int, int]]]] = {}
    for a, b in root:
        members = s.members(a, b)
        if "sample_id" not in members:
            _fail("missing explicit sample ID")
        sid = s.field(members["sample_id"]).value
        if sid in indexed:
            _fail("duplicate sample ID")
        indexed[sid] = (a, b, members)
    if not set(dev_ids) <= set(indexed) or len(set(dev_ids)) != len(dev_ids):
        _fail("DEV membership mismatch")
    sessions: list[ProjectedSession] = []
    orphan_session_clocks: list[OrphanSessionClock] = []
    sample_records = []
    all_turn_ids: set[str] = set()
    for sid in dev_ids:
        a, b, top = indexed[sid]
        sample_records.append((sid, a, b, _sha(data[a:b])))
        if "conversation" not in top:
            _fail("missing DEV conversation")
        conv = s.members(*top["conversation"])
        session_keys: dict[int, str] = {}
        clock_keys: dict[int, str] = {}
        for key in conv:
            m = _SESSION.fullmatch(key)
            c = _CLOCK.fullmatch(key)
            if m:
                number = _identity_number(m.group(1))
                if number in session_keys:
                    _fail("ambiguous session identity")
                session_keys[number] = key
            elif c:
                number = _identity_number(c.group(1))
                if number in clock_keys:
                    _fail("ambiguous session clock")
                clock_keys[number] = key
            elif re.fullmatch(r"session_0[0-9]*(?:_date_time)?", key):
                _fail("ambiguous session property")
        if not session_keys:
            _fail("missing session")
        for number in sorted(set(clock_keys) - set(session_keys)):
            clock_key = clock_keys[number]
            value_start, value_end = conv[clock_key]
            orphan_session_clocks.append(
                OrphanSessionClock(
                    sid,
                    clock_key,
                    number,
                    value_start,
                    value_end,
                    _sha(data[value_start:value_end]),
                    "session_property_absent",
                )
            )
        for number in sorted(session_keys):
            key = session_keys[number]
            clock_key = clock_keys.get(number)
            clock = s.clock_field(conv[clock_key]) if clock_key else None
            turns = []
            for turn_position, (a, b) in enumerate(s.elements(*conv[key]), 1):
                member = s.members(a, b)
                if not {"dia_id", "speaker", "text"} <= set(member):
                    _fail("missing required turn field")
                fields = {
                    name: s.field(member[name], nullable=name == "blip_caption")
                    for name in ("dia_id", "speaker", "text", "blip_caption")
                    if name in member
                }
                dia = fields["dia_id"].value
                match = _DIA.fullmatch(dia or "")
                if (
                    not match
                    or _identity_number(match.group(1)) != number
                    or _identity_number(match.group(2)) != turn_position
                ):
                    _fail("session and turn identity mismatch")
                qid = f"{sid}/{key}/{dia}"
                if qid in all_turn_ids:
                    _fail("duplicate qualified turn ID")
                all_turn_ids.add(qid)
                turns.append(
                    ProjectedTurn(
                        sid,
                        key,
                        number,
                        turn_position,
                        dia,
                        qid,
                        a,
                        b,
                        _sha(data[a:b]),
                        tuple(sorted(fields.items())),
                    )
                )
            sessions.append(
                ProjectedSession(sid, key, number, clock_key is not None, clock, tuple(turns))
            )
    return DevProjection(
        2,
        source_sha256,
        f"sha256:{source_sha256[:16]}",
        "",
        "",
        dev_ids,
        tuple(sample_records),
        tuple(sessions),
        tuple(orphan_session_clocks),
    )


def read_locomo_dev_projection(
    source: Path,
    split_file: Path,
    protocol_file: Path,
    authorities: dict[str, Path],
    *,
    role: str = "dev",
) -> DevProjection:
    """Project only pinned LoCoMo DEV from a verified raw-byte snapshot.

    Caller must independently arrange custody.  This function returns no QA,
    human approval, scoring decision, or packet-v1 claim.
    """
    if role != "dev":
        _fail("heldout or blind projection refused")
    binding = bind_locomo_dev(source, split_file, protocol_file, authorities)
    require_dev(binding)
    if Path(source).stat().st_size > MAX_SOURCE_BYTES:
        _fail("source size limit")
    raw = Path(source).read_bytes()  # raw snapshot, never whole-file JSON decoding
    projection = _project_snapshot(raw, source_sha256=SOURCE_SHA256, dev_ids=binding.ids)
    if _sha(Path(source).read_bytes()) != SOURCE_SHA256:
        _fail("source changed during projection")
    return replace(
        projection,
        split_sha256=binding.split_file_sha256,
        protocol_sha256=binding.protocol_file_sha256,
    )


def _same_typed_tree(actual: object, expected: object) -> bool:
    """Compare the complete projection schema and values without Python coercion.

    Python equality treats ``False == 0`` and ``1.0 == 1`` as true. Those are
    different JSON values and byte-offset types, so they cannot authenticate a
    selected source field or its provenance.
    """
    if type(actual) is not type(expected):
        return False
    if is_dataclass(expected):
        return all(
            _same_typed_tree(getattr(actual, field.name), getattr(expected, field.name))
            for field in fields(expected)
        )
    if type(expected) is tuple:
        return len(actual) == len(expected) and all(
            _same_typed_tree(a, e) for a, e in zip(actual, expected)
        )
    if type(expected) is float:
        return struct.pack("!d", actual) == struct.pack("!d", expected)
    if type(expected) in (str, int, bool, type(None)):
        return actual == expected
    return False


def _verify_snapshot(
    projection: DevProjection,
    data: bytes,
    *,
    expected_sha256: str,
    dev_ids: tuple[str, ...],
    expected_split_sha256: str = "",
    expected_protocol_sha256: str = "",
) -> None:
    """Rebuild and compare every typed field against actual selected bytes."""
    reference = _project_snapshot(data, source_sha256=expected_sha256, dev_ids=dev_ids)
    reference = replace(
        reference,
        split_sha256=expected_split_sha256,
        protocol_sha256=expected_protocol_sha256,
    )
    if not _same_typed_tree(projection, reference):
        _fail("projection differs from actual source bytes")


def verify_locomo_dev_projection(
    projection: DevProjection,
    source: Path,
    split_file: Path,
    protocol_file: Path,
    authorities: dict[str, Path],
    *,
    role: str = "dev",
) -> None:
    """Reject forged text even if its own manifest is self-hashed consistently."""
    if role != "dev":
        _fail("heldout or blind projection refused")
    binding = bind_locomo_dev(source, split_file, protocol_file, authorities)
    require_dev(binding)
    if Path(source).stat().st_size > MAX_SOURCE_BYTES:
        _fail("source size limit")
    raw = Path(source).read_bytes()
    _verify_snapshot(
        projection,
        raw,
        expected_sha256=SOURCE_SHA256,
        dev_ids=binding.ids,
        expected_split_sha256=binding.split_file_sha256,
        expected_protocol_sha256=binding.protocol_file_sha256,
    )
    if _sha(Path(source).read_bytes()) != SOURCE_SHA256:
        _fail("source changed during verification")
