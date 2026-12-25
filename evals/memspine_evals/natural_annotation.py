"""RS-05 DEV-only, history-only annotation preparation.

No benchmark adapter, QA field, prediction, or scorer is used here. The only
payload reader is explicitly synthetic; a real LoCoMo history projection needs
a separate provenance review before it may be created.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

STATUS = "developmental_packet_not_independent_heldout_acceptance"
DEV_IDS = ("conv-26", "conv-30", "conv-41", "conv-42")
HELDOUT_IDS = ("conv-43", "conv-44", "conv-47", "conv-48", "conv-49", "conv-50")
SOURCE_SHA256 = "79fa87e90f04081343b8c8debecb80a9a6842b76a7aa537dc9fdf651ea698ff4"
SPLIT_FILE_SHA256 = "44b53bf0d4b58ac08ff2e3046b94171fc8da1962f5630196541e3b4959f760ae"
PROTOCOL_FILE_SHA256 = "f5c8ad1401ebf59ccf16075558a09398d3c6c9144aa53813f9a857edf8e7971f"
ROLE_ID_SHA256 = "2ceb6f3ad6b4a00a64df925946add22ed1be9ae45ed287a1b7002328b5da18b3"
AUTHORITY_SHA256 = {
    "evaluation_plan": "2093ed2e51ddb0f423981629bee1206589f25d67c3afe2d5a46000c237c8f449",
    "loop_metric_contract": "76218dd66519654b70ce74999a3c12871a0d7c56cba4bc8852fd6128ecad88f7",
}
SEED = "rs05-natural-dev-v1"
TARGET = 200
PER_CONVERSATION = 50
PRIOR_CONTEXT = 4


class AnnotationBoundaryError(ValueError):
    """A role, provenance, projection, or annotation guard failed."""


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _id_digest(ids: Iterable[str]) -> str:
    return hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()


@dataclass(frozen=True)
class DevBinding:
    role: str
    ids: tuple[str, ...]
    source_sha256: str
    split_file_sha256: str
    protocol_file_sha256: str
    authority_sha256: tuple[tuple[str, str], ...]


def bind_locomo_dev(
    source: Path, split_file: Path, protocol_file: Path, authorities: Mapping[str, Path]
) -> DevBinding:
    """Read only source bytes and split/protocol metadata; never decode source.

    The fixed literals prevent caller supplied expected hashes from authorizing
    a changed source or a benchmark blind alias.
    """
    if _digest(source) != SOURCE_SHA256:
        raise AnnotationBoundaryError("source bytes differ from pinned LoCoMo source")
    if _digest(split_file) != SPLIT_FILE_SHA256:
        raise AnnotationBoundaryError("split bytes differ from pinned split")
    if _digest(protocol_file) != PROTOCOL_FILE_SHA256:
        raise AnnotationBoundaryError("protocol bytes differ from pinned protocol")
    if set(authorities) != set(AUTHORITY_SHA256):
        raise AnnotationBoundaryError("authority set differs")
    for name, expected in AUTHORITY_SHA256.items():
        if _digest(authorities[name]) != expected:
            raise AnnotationBoundaryError(f"{name} bytes differ")
    split = json.loads(split_file.read_text(encoding="utf-8"))
    protocol = json.loads(protocol_file.read_text(encoding="utf-8"))
    if (
        split.get("dataset_id") != "locomo"
        or split.get("content_sha256") != SOURCE_SHA256
        or tuple(split.get("dev_items", ())) != DEV_IDS
        or tuple(split.get("heldout_items", ())) != HELDOUT_IDS
        or set(DEV_IDS) & set(HELDOUT_IDS)
        or _id_digest(DEV_IDS) != ROLE_ID_SHA256
    ):
        raise AnnotationBoundaryError("DEV membership or source provenance differs")
    spec = protocol.get("datasets", {}).get("locomo", {})
    if (
        spec.get("dataset_id") != "locomo"
        or spec.get("files") != {"data/locomo10.json": SOURCE_SHA256}
        or spec.get("role_id_sha256", {}).get("dev") != ROLE_ID_SHA256
        or spec.get("role_id_sha256", {}).get("heldout") != _id_digest(HELDOUT_IDS)
        or {k: v.get("sha256") for k, v in protocol.get("authority", {}).items()}
        != AUTHORITY_SHA256
    ):
        raise AnnotationBoundaryError("selected protocol provenance differs")
    return DevBinding(
        "dev",
        DEV_IDS,
        SOURCE_SHA256,
        SPLIT_FILE_SHA256,
        PROTOCOL_FILE_SHA256,
        tuple(sorted(AUTHORITY_SHA256.items())),
    )


def require_dev(binding: DevBinding) -> None:
    if binding != DevBinding(
        "dev",
        DEV_IDS,
        SOURCE_SHA256,
        SPLIT_FILE_SHA256,
        PROTOCOL_FILE_SHA256,
        tuple(sorted(AUTHORITY_SHA256.items())),
    ):
        raise AnnotationBoundaryError("unknown, altered, heldout, or blind binding")


def _space(data: bytes, pos: int) -> int:
    while pos < len(data) and data[pos] in b" \t\r\n":
        pos += 1
    return pos


def _string_end(data: bytes, pos: int) -> int:
    if pos >= len(data) or data[pos] != 34:
        raise AnnotationBoundaryError("expected JSON string")
    pos += 1
    while pos < len(data):
        if data[pos] == 92:
            pos += 2
        elif data[pos] == 34:
            return pos + 1
        else:
            pos += 1
    raise AnnotationBoundaryError("unterminated JSON string")


def _skip(data: bytes, pos: int) -> int:
    """Scan syntax as bytes; never decode a skipped value."""
    pos = _space(data, pos)
    if pos >= len(data):
        raise AnnotationBoundaryError("missing JSON value")
    if data[pos] == 34:
        return _string_end(data, pos)
    if data[pos] in (123, 91):
        opener = data[pos]
        closer = 125 if opener == 123 else 93
        pos += 1
        while True:
            pos = _space(data, pos)
            if pos >= len(data):
                raise AnnotationBoundaryError("unterminated JSON container")
            if data[pos] == closer:
                return pos + 1
            if opener == 123:
                pos = _string_end(data, pos)
                pos = _space(data, pos)
                if pos >= len(data) or data[pos] != 58:
                    raise AnnotationBoundaryError("expected JSON colon")
                pos += 1
            pos = _skip(data, pos)
            pos = _space(data, pos)
            if pos < len(data) and data[pos] == 44:
                pos += 1
                continue
            if pos < len(data) and data[pos] == closer:
                return pos + 1
            raise AnnotationBoundaryError("invalid JSON separator")
    end = pos
    while end < len(data) and data[end] not in b",]} \t\r\n":
        end += 1
    if end == pos:
        raise AnnotationBoundaryError("invalid JSON atom")
    return end


def _members(data: bytes) -> list[tuple[str, bytes]]:
    pos = _space(data, 0)
    if pos >= len(data) or data[pos] != 123:
        raise AnnotationBoundaryError("expected JSON object")
    pos += 1
    members: list[tuple[str, bytes]] = []
    seen: set[str] = set()
    while True:
        pos = _space(data, pos)
        if pos < len(data) and data[pos] == 125:
            pos += 1
            break
        end = _string_end(data, pos)
        key = json.loads(data[pos:end])
        if key in seen:
            raise AnnotationBoundaryError("duplicate JSON key")
        seen.add(key)
        pos = _space(data, end)
        if pos >= len(data) or data[pos] != 58:
            raise AnnotationBoundaryError("expected JSON colon")
        start = _space(data, pos + 1)
        pos = _skip(data, start)
        members.append((key, data[start:pos]))
        pos = _space(data, pos)
        if pos < len(data) and data[pos] == 44:
            pos += 1
            continue
        if pos < len(data) and data[pos] == 125:
            pos += 1
            break
        raise AnnotationBoundaryError("invalid JSON object separator")
    if _space(data, pos) != len(data):
        raise AnnotationBoundaryError("trailing JSON bytes")
    return members


def _elements(data: bytes) -> list[bytes]:
    pos = _space(data, 0)
    if pos >= len(data) or data[pos] != 91:
        raise AnnotationBoundaryError("expected JSON array")
    pos += 1
    elements = []
    while True:
        pos = _space(data, pos)
        if pos < len(data) and data[pos] == 93:
            pos += 1
            break
        start = pos
        pos = _skip(data, pos)
        elements.append(data[start:pos])
        pos = _space(data, pos)
        if pos < len(data) and data[pos] == 44:
            pos += 1
            continue
        if pos < len(data) and data[pos] == 93:
            pos += 1
            break
        raise AnnotationBoundaryError("invalid JSON array separator")
    if _space(data, pos) != len(data):
        raise AnnotationBoundaryError("trailing JSON bytes")
    return elements


@dataclass(frozen=True)
class HistoryMessage:
    conversation_id: str
    session_id: str
    message_id: str
    sender: str
    source_time: str
    reply_to: str | None
    text: str

    @property
    def qualified_id(self) -> str:
        return "/".join((self.conversation_id, self.session_id, self.message_id))


def read_synthetic_history_jsonl(
    lines: Iterable[bytes], *, role: str = "dev"
) -> list[HistoryMessage]:
    """Test-only projection boundary. No real benchmark input is accepted.

    Top-level values are scanned as bytes to find ``conversation_id`` in any
    property order. No history or QA value is decoded before that ID is
    authorized. Allowed rows decode only whitelisted history fields; QA and
    unknown values remain skipped bytes.
    """
    if role != "dev":
        raise AnnotationBoundaryError("heldout/blind projection refused")
    output: list[HistoryMessage] = []
    seen_conversations: set[str] = set()
    for raw in lines:
        members = _members(raw)
        identities = [value for key, value in members if key == "conversation_id"]
        if len(identities) != 1:
            raise AnnotationBoundaryError("missing conversation ID")
        conversation_id = json.loads(identities[0])
        if conversation_id not in DEV_IDS:
            # Only property names and structural byte delimiters were read.
            raise AnnotationBoundaryError("unknown or non-DEV conversation")
        if conversation_id in seen_conversations:
            raise AnnotationBoundaryError("duplicate conversation")
        seen_conversations.add(conversation_id)
        sessions = [value for key, value in members if key == "sessions"]
        if len(sessions) != 1:
            raise AnnotationBoundaryError("missing sessions")
        seen_sessions: set[str] = set()
        for session_raw in _elements(sessions[0]):
            session_members = _members(session_raw)
            safe_session = {
                key: value for key, value in session_members if key in {"session_id", "messages"}
            }
            if set(safe_session) != {"session_id", "messages"}:
                raise AnnotationBoundaryError("incomplete session")
            session_id = json.loads(safe_session["session_id"])
            if not isinstance(session_id, str) or not session_id or session_id in seen_sessions:
                raise AnnotationBoundaryError("invalid session ID")
            seen_sessions.add(session_id)
            for message_raw in _elements(safe_session["messages"]):
                message_members = _members(message_raw)
                fields = {
                    key: value
                    for key, value in message_members
                    if key in {"message_id", "sender", "source_time", "reply_to", "text"}
                }
                if set(fields) != {"message_id", "sender", "source_time", "reply_to", "text"}:
                    raise AnnotationBoundaryError("incomplete history message")
                values = {key: json.loads(value) for key, value in fields.items()}
                if (
                    not all(
                        isinstance(values[key], str) and values[key]
                        for key in ("message_id", "sender", "source_time")
                    )
                    or not isinstance(values["text"], str)
                    or (values["reply_to"] is not None and not isinstance(values["reply_to"], str))
                ):
                    raise AnnotationBoundaryError("invalid history field")
                output.append(HistoryMessage(conversation_id, session_id, **values))
    ids = [message.qualified_id for message in output]
    if len(ids) != len(set(ids)):
        raise AnnotationBoundaryError("duplicate qualified message ID")
    return output


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )


def _hash(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _clock(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise AnnotationBoundaryError("invalid source clock") from error
    if parsed.tzinfo is None:
        raise AnnotationBoundaryError("source clock has no offset")
    return parsed.astimezone(UTC)


def _order_key(source_time: str, qualified_id: str) -> tuple[datetime, str]:
    return (_clock(source_time), qualified_id)


def freeze_schedule(
    messages: Iterable[HistoryMessage], *, binding: DevBinding, seed: str = SEED
) -> dict[str, Any]:
    require_dev(binding)
    if seed != SEED:
        raise AnnotationBoundaryError("sample seed differs from frozen protocol")
    messages = list(messages)
    ids = [message.qualified_id for message in messages]
    if len(ids) != len(set(ids)) or any(
        message.conversation_id not in DEV_IDS for message in messages
    ):
        raise AnnotationBoundaryError("invalid DEV projection membership")
    for message in messages:
        _clock(message.source_time)
    selected = []
    available = {}
    for conversation_id in DEV_IDS:
        group = [m for m in messages if m.conversation_id == conversation_id]
        available[conversation_id] = len(group)
        ranked = sorted(
            group,
            key=lambda m: (
                hashlib.sha256(f"{seed}\n{SOURCE_SHA256}\n{m.qualified_id}".encode()).hexdigest(),
                m.qualified_id,
            ),
        )
        selected.extend(m.qualified_id for m in ranked[:PER_CONVERSATION])
    schedule = {
        "status": STATUS,
        "role": "dev",
        "seed": SEED,
        "source_sha256": SOURCE_SHA256,
        "split_file_sha256": SPLIT_FILE_SHA256,
        "protocol_file_sha256": PROTOCOL_FILE_SHA256,
        "authority_sha256": AUTHORITY_SHA256,
        "dev_ids": DEV_IDS,
        "target": TARGET,
        "per_conversation": PER_CONVERSATION,
        "prior_same_session_context": PRIOR_CONTEXT,
        "available": available,
        "selected_ids": sorted(selected),
    }
    schedule["schedule_sha256"] = _hash(schedule)
    return schedule


def make_unannotated_packet(
    messages: Iterable[HistoryMessage], schedule: Mapping[str, Any], *, binding: DevBinding
) -> dict[str, Any]:
    messages = list(messages)
    expected = freeze_schedule(messages, binding=binding)
    if dict(schedule) != expected:
        raise AnnotationBoundaryError("schedule was modified")
    by_id = {message.qualified_id: message for message in messages}
    rows = []
    for qualified_id in schedule["selected_ids"]:
        target = by_id[qualified_id]
        session = [
            m
            for m in messages
            if m.conversation_id == target.conversation_id and m.session_id == target.session_id
        ]
        session.sort(key=lambda m: _order_key(m.source_time, m.qualified_id))
        position = next(i for i, m in enumerate(session) if m.qualified_id == qualified_id)
        context = session[max(0, position - PRIOR_CONTEXT) : position]
        rows.append(
            {
                "qualified_id": qualified_id,
                "conversation_id": target.conversation_id,
                "session_id": target.session_id,
                "message_id": target.message_id,
                "sender": target.sender,
                "source_time": target.source_time,
                "reply_to": target.reply_to,
                "text": target.text,
                "prior_context": [
                    {
                        "qualified_id": m.qualified_id,
                        "sender": m.sender,
                        "source_time": m.source_time,
                        "reply_to": m.reply_to,
                        "text": m.text,
                    }
                    for m in context
                ],
                "omitted_prior_context": position > len(context),
                "context_complete_for_links": position <= PRIOR_CONTEXT,
                "annotation": None,
                "annotation_status": "UNANNOTATED",
            }
        )
    packet = {
        "status": STATUS,
        "role": "dev",
        "schedule_sha256": schedule["schedule_sha256"],
        "rows": rows,
    }
    packet["packet_sha256"] = _hash(packet)
    return packet


def validate_annotation_receipts(
    packet: Mapping[str, Any],
    schedule: Mapping[str, Any],
    rounds: Mapping[str, list[Mapping[str, Any]]],
    adjudications: Mapping[str, Mapping[str, Any]],
    *,
    expected_schedule_sha256: str,
    expected_packet_sha256: str,
) -> dict[str, Any]:
    """Check annotation structure under caller-supplied expected hashes.

    Two caller-controlled strings do not authenticate their origin. A caller
    may pass hashes of fabricated inputs and receive structural success.
    External source-projection proof and an independently pinned custodian
    anchor are separate prerequisites for any scoring acceptance.
    """
    if (
        packet.get("status") != STATUS
        or packet.get("role") != "dev"
        or (packet.get("schedule_sha256") != schedule.get("schedule_sha256"))
    ):
        raise AnnotationBoundaryError("packet provenance differs")
    schedule_body = dict(schedule)
    schedule_digest = schedule_body.pop("schedule_sha256", None)
    if (
        schedule_digest != expected_schedule_sha256
        or schedule_digest != _hash(schedule_body)
        or any(
            schedule.get(key) != expected
            for key, expected in {
                "status": STATUS,
                "role": "dev",
                "seed": SEED,
                "source_sha256": SOURCE_SHA256,
                "split_file_sha256": SPLIT_FILE_SHA256,
                "protocol_file_sha256": PROTOCOL_FILE_SHA256,
                "authority_sha256": AUTHORITY_SHA256,
                "dev_ids": DEV_IDS,
                "target": TARGET,
                "per_conversation": PER_CONVERSATION,
                "prior_same_session_context": PRIOR_CONTEXT,
            }.items()
        )
        or not isinstance(schedule.get("selected_ids"), list)
        or any(
            not isinstance(message_id, str) or message_id.split("/", 1)[0] not in DEV_IDS
            for message_id in schedule["selected_ids"]
        )
    ):
        raise AnnotationBoundaryError("schedule provenance differs")
    available = schedule.get("available")
    selected_ids = schedule["selected_ids"]
    if (
        not isinstance(available, dict)
        or set(available) != set(DEV_IDS)
        or any(type(count) is not int or count < 0 for count in available.values())
        or selected_ids != sorted(set(selected_ids))
        or any(
            sum(message_id.startswith(conversation_id + "/") for message_id in selected_ids)
            != min(PER_CONVERSATION, available[conversation_id])
            for conversation_id in DEV_IDS
        )
    ):
        raise AnnotationBoundaryError("scheduled DEV denominator differs")
    body = dict(packet)
    digest = body.pop("packet_sha256", None)
    if digest != expected_packet_sha256 or digest != _hash(body):
        raise AnnotationBoundaryError("packet bytes or provenance changed")
    rows = packet.get("rows")
    if not isinstance(rows, list) or [r.get("qualified_id") for r in rows] != schedule.get(
        "selected_ids"
    ):
        raise AnnotationBoundaryError("packet denominator differs")
    row_fields = {
        "qualified_id",
        "conversation_id",
        "session_id",
        "message_id",
        "sender",
        "source_time",
        "reply_to",
        "text",
        "prior_context",
        "omitted_prior_context",
        "context_complete_for_links",
        "annotation",
        "annotation_status",
    }
    if any(
        set(row) != row_fields
        or row["annotation"] is not None
        or row["annotation_status"] != "UNANNOTATED"
        for row in rows
    ):
        raise AnnotationBoundaryError("packet includes unapproved fields or generated labels")
    for row in rows:
        _validate_packet_row(row)
    if set(rounds) != {"annotator_1", "annotator_2"}:
        raise AnnotationBoundaryError("two independent annotation rounds required")
    per_round = {}
    for name, labels in rounds.items():
        if not isinstance(labels, list) or len(labels) != len(rows):
            raise AnnotationBoundaryError("incomplete annotation denominator")
        ids = [label.get("qualified_id") for label in labels]
        if len(ids) != len(set(ids)) or set(ids) != set(schedule["selected_ids"]):
            raise AnnotationBoundaryError("missing, duplicate, or extra annotation ID")
        per_round[name] = {label["qualified_id"]: label for label in labels}
    round_receipts: dict[str, dict[str, Any]] = {}
    disagreements = set()
    for row in rows:
        row_id = row["qualified_id"]
        row_identities = set()
        for name in rounds:
            label = per_round[name][row_id]
            receipt = label.get("receipt")
            if (
                not isinstance(receipt, dict)
                or set(receipt)
                != {"annotator_id", "method", "prediction_blind", "receipt_id", "completed_utc"}
                or receipt.get("method") != "human_manual"
                or (receipt.get("prediction_blind") is not True)
                or not isinstance(receipt.get("annotator_id"), str)
                or not receipt["annotator_id"]
                or not isinstance(receipt.get("receipt_id"), str)
                or not receipt["receipt_id"]
                or not isinstance(receipt.get("completed_utc"), str)
            ):
                raise AnnotationBoundaryError("independent human receipt missing")
            _clock(receipt["completed_utc"])
            if name in round_receipts and receipt != round_receipts[name]:
                raise AnnotationBoundaryError("round receipt identity changed across rows")
            round_receipts[name] = receipt
            row_identities.add(receipt["annotator_id"])
            _validate_label(row, label)
        if len(row_identities) != 2:
            raise AnnotationBoundaryError("same annotator in both rounds for one row")
        left = {
            k: v
            for k, v in per_round["annotator_1"][row_id].items()
            if k not in ("receipt", "qualified_id")
        }
        right = {
            k: v
            for k, v in per_round["annotator_2"][row_id].items()
            if k not in ("receipt", "qualified_id")
        }
        if left != right:
            disagreements.add(row_id)
    identities = {receipt["annotator_id"] for receipt in round_receipts.values()}
    if (
        len(identities) != 2
        or len({receipt["receipt_id"] for receipt in round_receipts.values()}) != 2
    ):
        raise AnnotationBoundaryError("annotators must have distinct identities")
    if set(adjudications) != disagreements:
        raise AnnotationBoundaryError("all and only disagreements need adjudication")
    for row_id, decision in adjudications.items():
        receipt = decision.get("adjudication_receipt")
        if (
            not isinstance(receipt, dict)
            or set(receipt) != {"adjudicator_id", "method", "receipt_id", "completed_utc"}
            or receipt.get("method") != "human_manual"
            or not isinstance(receipt.get("adjudicator_id"), str)
            or not receipt["adjudicator_id"]
            or receipt["adjudicator_id"] in identities
            or not isinstance(receipt.get("receipt_id"), str)
            or not receipt["receipt_id"]
            or not isinstance(receipt.get("completed_utc"), str)
            or not isinstance(decision.get("reason"), str)
            or not decision["reason"]
        ):
            raise AnnotationBoundaryError("independent adjudication receipt missing")
        _clock(receipt["completed_utc"])
        row = next(row for row in rows if row["qualified_id"] == row_id)
        _validate_label(row, decision)
    return {
        "status": STATUS,
        "role": "dev",
        "validation_scope": "structural_checks_only",
        "source_authenticated": False,
        "human_authorship_verified": False,
        "scoring_ready": False,
        "denominator": len(rows),
        "disagreement_count": len(disagreements),
        "packet_sha256": digest,
        "candidate_annotation_sha256": _hash({"rounds": rounds, "adjudications": adjudications}),
    }


def _validate_packet_row(row: Mapping[str, Any]) -> None:
    qualified = "/".join((row["conversation_id"], row["session_id"], row["message_id"]))
    if row["qualified_id"] != qualified or row["conversation_id"] not in DEV_IDS:
        raise AnnotationBoundaryError("packet row identity differs")
    if not isinstance(row["text"], str) or not isinstance(row["sender"], str) or not row["sender"]:
        raise AnnotationBoundaryError("packet history field invalid")
    target_order = _order_key(row["source_time"], row["qualified_id"])
    context = row["prior_context"]
    if (
        not isinstance(context, list)
        or len(context) > PRIOR_CONTEXT
        or type(row["omitted_prior_context"]) is not bool
        or type(row["context_complete_for_links"]) is not bool
        or row["omitted_prior_context"] == row["context_complete_for_links"]
    ):
        raise AnnotationBoundaryError("missing or inconsistent context boundary")
    ids = []
    order = []
    for item in context:
        if set(item) != {"qualified_id", "sender", "source_time", "reply_to", "text"}:
            raise AnnotationBoundaryError("unapproved context field")
        item_id = item["qualified_id"]
        if (
            not isinstance(item_id, str)
            or not item_id.startswith(f"{row['conversation_id']}/{row['session_id']}/")
            or item_id == qualified
        ):
            raise AnnotationBoundaryError("foreign or self context")
        if not isinstance(item["sender"], str) or not isinstance(item["text"], str):
            raise AnnotationBoundaryError("invalid context history field")
        item_order = _order_key(item["source_time"], item_id)
        if item_order >= target_order:
            raise AnnotationBoundaryError("non-prior context")
        ids.append(item_id)
        order.append(item_order)
    if len(ids) != len(set(ids)) or order != sorted(order):
        raise AnnotationBoundaryError("duplicate or unordered context")


def _validate_label(row: Mapping[str, Any], label: Mapping[str, Any]) -> None:
    allowed_label_fields = {
        "qualified_id",
        "uncertain",
        "reason",
        "supported",
        "unresolved",
        "negative",
        "receipt",
        "adjudication_receipt",
    }
    if set(label) - allowed_label_fields:
        raise AnnotationBoundaryError("unapproved label field")
    if label.get("qualified_id") != row["qualified_id"] or type(label.get("uncertain")) is not bool:
        raise AnnotationBoundaryError("label ID or uncertainty missing")
    if not isinstance(label.get("reason"), str) or (label["uncertain"] and not label["reason"]):
        raise AnnotationBoundaryError("uncertainty reason missing")
    for kind in ("supported", "unresolved", "negative"):
        spans = label.get(kind)
        if not isinstance(spans, list):
            raise AnnotationBoundaryError("incomplete span labels")
        for span in spans:
            if set(span) != {"start", "end", "text", "reason", "links"}:
                raise AnnotationBoundaryError("unapproved span field")
            start, end = span.get("start"), span.get("end")
            if (
                not isinstance(start, int)
                or isinstance(start, bool)
                or not isinstance(end, int)
                or (isinstance(end, bool) or start < 0 or end <= start or end > len(row["text"]))
                or span.get("text") != row["text"][start:end]
            ):
                raise AnnotationBoundaryError("invalid exact Unicode span")
            if not isinstance(span.get("reason"), str) or not span["reason"]:
                raise AnnotationBoundaryError("span reason missing")
            links = span.get("links")
            if not isinstance(links, list):
                raise AnnotationBoundaryError("link list missing")
            allowed = {context["qualified_id"]: context for context in row["prior_context"]}
            for link in links:
                if set(link) != {"kind", "target_id"}:
                    raise AnnotationBoundaryError("unapproved link field")
                target = allowed.get(link.get("target_id"))
                if target is None or link.get("kind") not in {
                    "identity",
                    "reply",
                    "temporal",
                    "correction_of",
                }:
                    raise AnnotationBoundaryError("unsupported, foreign, or omitted-context link")
                if _clock(target["source_time"]) > _clock(row["source_time"]) or (
                    link["kind"] == "reply" and row["reply_to"] != target["qualified_id"]
                ):
                    raise AnnotationBoundaryError("future, stale, or unproved reply link")
