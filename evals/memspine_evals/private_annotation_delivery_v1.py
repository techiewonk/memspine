"""RS05 private, local custodian sequencing for a frozen V2 DEV packet.

Only a trusted custodian account may access this module's database or packet.
SQLite durability and the local hash chain do not provide host-owner immutability,
external receipt custody, identity verification, or human-authorship proof.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import uuid
from collections.abc import Callable, Mapping
from contextlib import closing
from pathlib import Path
from typing import Any, NoReturn, TypedDict, TypeVar, cast

from . import natural_annotation_v2 as v2

SCHEMA = "rs05_private_annotation_delivery_v1"
ROUNDS = ("round_1", "round_2", "adjudication")
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_INTERNAL_TOKEN = object()
_T = TypeVar("_T")


class _Cursor(TypedDict):
    ordinal: int
    stage: str
    pending: str | None


class _State(TypedDict):
    cursors: dict[str, _Cursor]
    cancelled: bool


def _initial_state() -> _State:
    return {
        "cursors": {r: {"ordinal": 0, "stage": "READY", "pending": None} for r in ROUNDS},
        "cancelled": False,
    }


class DeliveryError(Exception):
    """Static boundary code; never includes supplied data or SQL diagnostics."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _fail(code: str) -> NoReturn:
    raise DeliveryError(code) from None


def _json(value: Any) -> bytes:
    try:
        return json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError, OverflowError):
        _fail("INVALID_INPUT")


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _existing_uri(path: Path, mode: str) -> str:
    """Encode a local path for SQLite without its default create-on-open mode."""
    return Path(path).resolve(strict=False).as_uri() + "?mode=" + mode


def _strict(raw: bytes) -> dict[str, Any]:
    if type(raw) is not bytes:
        _fail("INVALID_RECEIPT")

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                _fail("INVALID_RECEIPT")
            result[key] = value
        return result

    def bad_constant(_: str) -> None:
        _fail("INVALID_RECEIPT")

    try:
        value = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=pairs,
            parse_constant=bad_constant,
        )
    except (UnicodeError, ValueError, TypeError):
        _fail("INVALID_RECEIPT")
    if type(value) is not dict:
        _fail("INVALID_RECEIPT")
    return cast(dict[str, Any], value)


def _pins(
    schedule: Mapping[str, Any], packet: Mapping[str, Any], schedule_pin: str, packet_pin: str
) -> None:
    try:
        schedule_digest = v2._digest(
            "schedule", {k: val for k, val in schedule.items() if k != "schedule_sha256"}
        )
        packet_digest = v2._digest(
            "packet", {k: val for k, val in packet.items() if k != "packet_sha256"}
        )
    except Exception:
        _fail("PIN_MISMATCH")
    if (
        type(schedule) is not dict
        or type(packet) is not dict
        or type(schedule_pin) is not str
        or type(packet_pin) is not str
        or not _HEX.fullmatch(schedule_pin)
        or not _HEX.fullmatch(packet_pin)
        or schedule.get("schedule_sha256") != schedule_pin
        or packet.get("packet_sha256") != packet_pin
        or packet.get("schedule_sha256") != schedule_pin
        or packet.get("schema") != v2.PACKET_SCHEMA
        or schedule.get("schema") != v2.SCHEDULE_SCHEMA
        or type(packet.get("rows")) is not list
        or packet.get("validation_scope") != "structural_checks_only"
        or packet.get("source_authenticated") is not False
        or packet.get("human_authorship_verified") is not False
        or packet.get("scoring_ready") is not False
        or schedule_digest != schedule_pin
        or packet_digest != packet_pin
    ):
        _fail("PIN_MISMATCH")


def _roster(roster: Mapping[str, Any]) -> None:
    if (
        type(roster) is not dict
        or set(roster) != set(ROUNDS)
        or any(type(roster[k]) is not str or not roster[k] for k in ROUNDS)
        or len(set(roster.values())) != 3
    ):
        _fail("INVALID_ROSTER")


def _snapshot(
    schedule: dict[str, Any], packet: dict[str, Any], roster: dict[str, str], run_id: str
) -> bytes:
    return _json(
        {
            "schema": SCHEMA,
            "run_id": run_id,
            "schedule": schedule,
            "packet": packet,
            "roster": roster,
        }
    )


class PrivateAnnotationDelivery:
    """Custodian-only API. Call initialize for real packets; _synthetic only in tests."""

    def __init__(
        self,
        db_path: Path,
        schedule: dict[str, Any],
        packet: dict[str, Any],
        roster: dict[str, str],
        run_id: str,
        schedule_pin: str,
        packet_pin: str,
        *,
        _token: object = None,
    ):
        if _token is not _INTERNAL_TOKEN:
            _fail("PRIVATE_CONSTRUCTOR")
        self.db_path = Path(db_path)
        self.schedule = schedule
        self.packet = packet
        self.roster = roster
        self.run_id = run_id
        self.schedule_pin = schedule_pin
        self.packet_pin = packet_pin
        self.rows = packet["rows"]
        self.ids = [row["target"]["qualified_id"] for row in self.rows]
        self.by_id = dict(zip(self.ids, self.rows))

    @classmethod
    def initialize(
        cls,
        db_path: Path,
        projection: Any,
        source: Path,
        split_file: Path,
        protocol_file: Path,
        authorities: dict[str, Path],
        schedule: dict[str, Any],
        packet: dict[str, Any],
        *,
        expected_schedule_sha256: str,
        expected_packet_sha256: str,
        roster: dict[str, str],
        run_id: str,
    ) -> PrivateAnnotationDelivery:
        _pins(schedule, packet, expected_schedule_sha256, expected_packet_sha256)
        _roster(roster)
        if type(run_id) is not str or not run_id:
            _fail("INVALID_RUN")
        try:
            v2.validate_verified_packet(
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
        except Exception:
            _fail("V2_VERIFICATION_FAILED")
        return cls._create(
            db_path,
            schedule,
            packet,
            roster,
            run_id,
            expected_schedule_sha256,
            expected_packet_sha256,
        )

    @classmethod
    def _synthetic(
        cls,
        db_path: Path,
        schedule: dict[str, Any],
        packet: dict[str, Any],
        *,
        expected_schedule_sha256: str,
        expected_packet_sha256: str,
        roster: dict[str, str],
        run_id: str = "SYNTHETIC_TEST_ONLY",
    ) -> PrivateAnnotationDelivery:
        """Private test fixture constructor; never a public authorization path."""
        _pins(schedule, packet, expected_schedule_sha256, expected_packet_sha256)
        _roster(roster)
        if type(run_id) is not str or not run_id:
            _fail("INVALID_RUN")
        return cls._create(
            db_path,
            schedule,
            packet,
            roster,
            run_id,
            expected_schedule_sha256,
            expected_packet_sha256,
        )

    @classmethod
    def _create(
        cls,
        db_path: Path,
        schedule: dict[str, Any],
        packet: dict[str, Any],
        roster: dict[str, str],
        run_id: str,
        schedule_pin: str,
        packet_pin: str,
    ) -> PrivateAnnotationDelivery:
        ids = [r["target"]["qualified_id"] for r in packet["rows"]]
        if (
            len(ids) != len(set(ids))
            or schedule.get("selected_ids") != ids
            or packet.get("target_denominator") != len(ids)
        ):
            _fail("PACKET_ORDER")
        target_path = Path(db_path)
        obj = cls(
            target_path,
            schedule,
            packet,
            roster,
            run_id,
            schedule_pin,
            packet_pin,
            _token=_INTERNAL_TOKEN,
        )
        raw = _snapshot(schedule, packet, roster, run_id)
        temp_path: Path | None = None
        try:
            fd, temp_name = tempfile.mkstemp(
                prefix=".rs05-init-", suffix=".sqlite", dir=target_path.parent
            )
            temp_path = Path(temp_name)
            os.close(fd)
            staging = cls(
                temp_path,
                schedule,
                packet,
                roster,
                run_id,
                schedule_pin,
                packet_pin,
                _token=_INTERNAL_TOKEN,
            )
            with closing(staging._connect()) as con:
                with con:
                    con.execute("BEGIN IMMEDIATE")
                    con.execute(
                        "CREATE TABLE meta (id INTEGER PRIMARY KEY CHECK(id=1), snapshot BLOB NOT NULL, digest TEXT NOT NULL, state BLOB NOT NULL)"
                    )
                    con.execute(
                        "CREATE TABLE events (seq INTEGER PRIMARY KEY, body BLOB NOT NULL, prev_hash TEXT NOT NULL, event_hash TEXT NOT NULL UNIQUE)"
                    )
                    con.execute(
                        "CREATE TABLE deliveries (delivery_id TEXT PRIMARY KEY, round_id TEXT NOT NULL, ordinal INTEGER NOT NULL, target_id TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE, payload BLOB NOT NULL, payload_sha256 TEXT NOT NULL, receipt BLOB, receipt_sha256 TEXT UNIQUE, custody BLOB, UNIQUE(round_id,ordinal))"
                    )
                    con.execute(
                        "CREATE TABLE requests (request_id TEXT PRIMARY KEY, round_id TEXT NOT NULL, delivery_id TEXT NOT NULL REFERENCES deliveries(delivery_id))"
                    )
                    state = _initial_state()
                    con.execute("INSERT INTO meta VALUES (1,?,?,?)", (raw, _sha(raw), _json(state)))
            # A same-directory hard link publishes the committed database only
            # when the destination is absent. Existing stores are never adopted.
            os.link(temp_path, target_path)
        except (sqlite3.Error, OSError):
            _fail("STORE_FAILURE")
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass
        return obj

    @classmethod
    def reopen(
        cls,
        db_path: Path,
        *,
        expected_schedule_sha256: str,
        expected_packet_sha256: str,
        roster: dict[str, str],
        run_id: str,
    ) -> PrivateAnnotationDelivery:
        _roster(roster)
        try:
            with closing(sqlite3.connect(_existing_uri(Path(db_path), "ro"), uri=True)) as con:
                raw, digest, _ = con.execute(
                    "SELECT snapshot,digest,state FROM meta WHERE id=1"
                ).fetchone()
            if type(raw) is not bytes or _sha(raw) != digest:
                _fail("STORE_TAMPERED")
            snap = _strict(raw)
            if (
                set(snap) != {"schema", "run_id", "schedule", "packet", "roster"}
                or snap["schema"] != SCHEMA
            ):
                _fail("STORE_TAMPERED")
            if snap["roster"] != roster or snap["run_id"] != run_id:
                _fail("ROSTER_MISMATCH")
            schedule, packet = snap["schedule"], snap["packet"]
            _pins(schedule, packet, expected_schedule_sha256, expected_packet_sha256)
            obj = cls(
                db_path,
                schedule,
                packet,
                roster,
                run_id,
                expected_schedule_sha256,
                expected_packet_sha256,
                _token=_INTERNAL_TOKEN,
            )
            with closing(obj._connect()) as con:
                with con:
                    con.execute("BEGIN IMMEDIATE")
                    obj._audit(con)
            return obj
        except DeliveryError:
            raise
        except (sqlite3.Error, OSError, TypeError, ValueError, AttributeError, KeyError):
            _fail("STORE_TAMPERED")

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(_existing_uri(self.db_path, "rw"), timeout=30, uri=True)
        try:
            con.execute("PRAGMA busy_timeout=30000")
        except BaseException:
            con.close()
            raise
        return con

    def _append(self, con: sqlite3.Connection, event: dict[str, Any]) -> None:
        seq, prev = (
            con.execute("SELECT seq,event_hash FROM events ORDER BY seq DESC LIMIT 1").fetchone()
            if con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            else (0, "0" * 64)
        )
        body = _json(event)
        digest = _sha(bytes.fromhex(prev) + body)
        con.execute("INSERT INTO events VALUES (?,?,?,?)", (seq + 1, body, prev, digest))

    def _targets(self, round_num: int, con: sqlite3.Connection) -> list[str]:
        if round_num < 2:
            return self.ids
        annotations: dict[str, dict[str, Any]] = {}
        for round_id, target, raw in con.execute(
            "SELECT round_id,target_id,receipt FROM deliveries WHERE round_id IN ('round_1','round_2')"
        ):
            if raw is None:
                _fail("STORE_TAMPERED")
            annotations.setdefault(round_id, {})[target] = _strict(raw)["annotation"]
        if any(set(annotations.get(r, {})) != set(self.ids) for r in ROUNDS[:2]):
            _fail("STORE_TAMPERED")
        return [
            qid
            for qid in self.ids
            if not v2._typed_equal(annotations["round_1"][qid], annotations["round_2"][qid])
        ]

    def _audit(self, con: sqlite3.Connection) -> _State:
        raw, digest, state_raw = con.execute(
            "SELECT snapshot,digest,state FROM meta WHERE id=1"
        ).fetchone()
        expected = _snapshot(self.schedule, self.packet, self.roster, self.run_id)
        if raw != expected or digest != _sha(expected):
            _fail("STORE_TAMPERED")
        state = _initial_state()
        prev = "0" * 64
        expected_deliveries: dict[str, dict[str, Any]] = {}
        expected_requests: dict[str, tuple[str, str]] = {}
        completed: dict[str, str] = {}
        custodied: dict[str, str] = {}
        for n, (seq, body, prev_hash, event_hash) in enumerate(
            con.execute("SELECT seq,body,prev_hash,event_hash FROM events ORDER BY seq"), 1
        ):
            if seq != n or prev_hash != prev or event_hash != _sha(bytes.fromhex(prev) + body):
                _fail("STORE_TAMPERED")
            prev = event_hash
            e = _strict(body)
            kind = e.get("kind")
            if kind == "cancel" and not state["cancelled"]:
                state["cancelled"] = True
            elif kind == "resume" and state["cancelled"]:
                state["cancelled"] = False
            elif kind == "present" and not state["cancelled"]:
                rnd = e.get("round")
                if rnd not in ROUNDS:
                    _fail("STORE_TAMPERED")
                cursor = state["cursors"][rnd]
                if cursor["stage"] != "READY" or (
                    rnd == "adjudication" and not self._rounds_custodied(con)
                ):
                    _fail("STORE_TAMPERED")
                targets = self._targets(ROUNDS.index(rnd), con)
                if (
                    cursor["ordinal"] >= len(targets)
                    or e.get("ordinal") != cursor["ordinal"]
                    or e.get("target") != targets[cursor["ordinal"]]
                    or type(e.get("request_id")) is not str
                    or e["request_id"] in expected_requests
                ):
                    _fail("STORE_TAMPERED")
                cursor["stage"], cursor["pending"] = "PRESENTED", e.get("delivery_id")
                expected_deliveries[e["delivery_id"]] = e
                expected_requests[e["request_id"]] = (rnd, e["delivery_id"])
            elif kind == "alias" and not state["cancelled"]:
                rnd = e.get("round")
                req = e.get("request_id")
                if (
                    rnd not in ROUNDS
                    or type(req) is not str
                    or req in expected_requests
                    or state["cursors"][rnd]["pending"] != e.get("delivery_id")
                    or state["cursors"][rnd]["stage"] not in {"PRESENTED", "RECEIPT_COMMITTED"}
                ):
                    _fail("STORE_TAMPERED")
                expected_requests[req] = (rnd, e["delivery_id"])
            elif kind == "complete" and e.get("delivery_id") in expected_deliveries:
                cursor = state["cursors"][expected_deliveries[e["delivery_id"]]["round"]]
                if cursor["stage"] != "PRESENTED" or cursor["pending"] != e["delivery_id"]:
                    _fail("STORE_TAMPERED")
                if type(e.get("receipt_sha256")) is not str or not _HEX.fullmatch(
                    e["receipt_sha256"]
                ):
                    _fail("STORE_TAMPERED")
                completed[e["delivery_id"]] = e["receipt_sha256"]
                cursor["stage"] = "RECEIPT_COMMITTED"
            elif kind == "custody" and e.get("delivery_id") in expected_deliveries:
                rnd = expected_deliveries[e["delivery_id"]]["round"]
                cursor = state["cursors"][rnd]
                if cursor["stage"] != "RECEIPT_COMMITTED" or cursor["pending"] != e["delivery_id"]:
                    _fail("STORE_TAMPERED")
                if type(e.get("custody_sha256")) is not str or not _HEX.fullmatch(
                    e["custody_sha256"]
                ):
                    _fail("STORE_TAMPERED")
                custodied[e["delivery_id"]] = e["custody_sha256"]
                cursor["stage"] = "READY"
                cursor["pending"] = None
                cursor["ordinal"] += 1
                targets = self._targets(ROUNDS.index(rnd), con)
                if cursor["ordinal"] == len(targets):
                    cursor["stage"] = "COMPLETE"
            else:
                _fail("STORE_TAMPERED")
        if state_raw != _json(state):
            _fail("STORE_TAMPERED")
        requests = list(con.execute("SELECT request_id,round_id,delivery_id FROM requests"))
        if len(requests) != len(expected_requests) or any(
            expected_requests.get(req) != (rnd, did) for req, rnd, did in requests
        ):
            _fail("STORE_TAMPERED")
        actual = list(
            con.execute(
                "SELECT delivery_id,round_id,ordinal,target_id,request_id,payload,payload_sha256,receipt,receipt_sha256,custody FROM deliveries"
            )
        )
        if len(actual) != len(expected_deliveries):
            _fail("STORE_TAMPERED")
        for (
            did,
            rnd,
            ordinal,
            target,
            req,
            payload,
            payload_digest,
            receipt,
            receipt_digest,
            custody,
        ) in actual:
            row_event = expected_deliveries.get(did)
            if (
                row_event is None
                or (rnd, ordinal, target, req)
                != (
                    row_event["round"],
                    row_event["ordinal"],
                    row_event["target"],
                    row_event["request_id"],
                )
                or payload_digest != _sha(payload)
            ):
                _fail("STORE_TAMPERED")
            expected_payload = self._payload(rnd, target, did, con)
            if payload != expected_payload:
                _fail("STORE_TAMPERED")
            if (receipt is None) != (receipt_digest is None) or (
                receipt is not None and receipt_digest != _sha(receipt)
            ):
                _fail("STORE_TAMPERED")
            if (receipt_digest is None) != (did not in completed) or (
                receipt_digest is not None and completed[did] != receipt_digest
            ):
                _fail("STORE_TAMPERED")
            if custody is not None and receipt is None:
                _fail("STORE_TAMPERED")
            if (custody is None) != (did not in custodied) or (
                custody is not None and custodied[did] != _sha(custody)
            ):
                _fail("STORE_TAMPERED")
            if receipt is not None:
                self._validate_stored_receipt(rnd, target, did, receipt)
        return state

    def _validate_stored_receipt(self, rnd: str, target: str, did: str, raw: bytes) -> None:
        receipt = _strict(raw)
        common = {
            "schema",
            "run_id",
            "packet_sha256",
            "schedule_sha256",
            "round_id",
            "target_id",
            "delivery_id",
            "human_id",
            "completed_at",
            "annotation",
        }
        fields = common | ({"reason"} if rnd == "adjudication" else {"method", "prediction_blind"})
        if (
            set(receipt) != fields
            or any(type(receipt.get(k)) is not str for k in common - {"annotation"})
            or any(
                receipt.get(k) != val
                for k, val in {
                    "schema": SCHEMA,
                    "run_id": self.run_id,
                    "packet_sha256": self.packet_pin,
                    "schedule_sha256": self.schedule_pin,
                    "round_id": rnd,
                    "target_id": target,
                    "delivery_id": did,
                    "human_id": self.roster[rnd],
                }.items()
            )
            or v2._receipt_instant(receipt.get("completed_at")) is None
        ):
            _fail("STORE_TAMPERED")
        if rnd == "adjudication":
            if type(receipt["reason"]) is not str or not receipt["reason"]:
                _fail("STORE_TAMPERED")
        elif receipt["method"] != "human_manual" or receipt["prediction_blind"] is not True:
            _fail("STORE_TAMPERED")
        try:
            v2._check_annotation(self.by_id[target], receipt["annotation"])
        except Exception:
            _fail("STORE_TAMPERED")

    def _rounds_custodied(self, con: sqlite3.Connection) -> bool:
        for rnd in ROUNDS[:2]:
            rows = list(
                con.execute("SELECT target_id,custody FROM deliveries WHERE round_id=?", (rnd,))
            )
            if len(rows) != len(self.ids) or any(c is None for _, c in rows):
                return False
        return True

    def _payload(
        self, round_id: str, target: str, delivery_id: str, con: sqlite3.Connection
    ) -> bytes:
        row = self.by_id[target]
        view = {
            "schema": SCHEMA,
            "run_id": self.run_id,
            "packet_sha256": self.packet_pin,
            "schedule_sha256": self.schedule_pin,
            "round_id": round_id,
            "target_id": target,
            "delivery_id": delivery_id,
            "human_id": self.roster[round_id],
            "target": row["target"],
            "context": row["context"],
            "annotation_horizon": row["annotation_horizon"],
            "context_scopes": row["context_scopes"],
            "link_scope": row["link_scope"],
            "omitted_link_status": row["omitted_link_status"],
        }
        if round_id == "adjudication":
            view["annotations"] = {
                rnd: _strict(
                    con.execute(
                        "SELECT receipt FROM deliveries WHERE round_id=? AND target_id=?",
                        (rnd, target),
                    ).fetchone()[0]
                )["annotation"]
                for rnd in ROUNDS[:2]
            }
        return _json(view)

    def _locked(self, fn: Callable[[sqlite3.Connection, _State], _T]) -> _T:
        try:
            with closing(self._connect()) as con:
                with con:
                    con.execute("BEGIN IMMEDIATE")
                    state = self._audit(con)
                    result = fn(con, state)
                    con.execute("UPDATE meta SET state=? WHERE id=1", (_json(state),))
                    return result
        except DeliveryError:
            raise
        except (
            sqlite3.Error,
            OSError,
            TypeError,
            ValueError,
            KeyError,
            IndexError,
            AttributeError,
        ):
            _fail("STORE_TAMPERED")

    def status(self) -> dict[str, Any]:
        def op(con: sqlite3.Connection, s: _State) -> dict[str, Any]:
            active = next((r for r in ROUNDS[:2] if s["cursors"][r]["stage"] != "COMPLETE"), None)
            if active is None and self._rounds_custodied(con) and self._targets(2, con):
                active = (
                    "adjudication" if s["cursors"]["adjudication"]["stage"] != "COMPLETE" else None
                )
            cursor = s["cursors"][active] if active else None
            return {
                "schema": SCHEMA,
                "state": cursor["stage"] if cursor else "COMPLETE",
                "round_id": active,
                "ordinal": cursor["ordinal"] if cursor else 0,
                "rounds": {
                    r: {"state": c["stage"], "ordinal": c["ordinal"]}
                    for r, c in s["cursors"].items()
                },
                "cancelled": s["cancelled"],
                "validation_scope": "structural_checks_only",
                "source_authenticated": False,
                "human_authorship_verified": False,
                "scoring_ready": False,
            }

        return self._locked(op)

    def cancel(self) -> None:
        def op(con: sqlite3.Connection, s: _State) -> None:
            if not s["cancelled"]:
                self._append(con, {"kind": "cancel"})
                s["cancelled"] = True

        self._locked(op)

    def resume(self) -> None:
        def op(con: sqlite3.Connection, s: _State) -> None:
            if s["cancelled"]:
                self._append(con, {"kind": "resume"})
                s["cancelled"] = False

        self._locked(op)

    def deliver(self, round_id: str, request_id: str) -> bytes:
        if type(round_id) is not str or type(request_id) is not str or not request_id:
            _fail("INVALID_REQUEST")

        def op(con: sqlite3.Connection, s: _State) -> bytes:
            if s["cancelled"]:
                _fail("CANCELLED")
            prior = con.execute(
                "SELECT round_id,delivery_id FROM requests WHERE request_id=?", (request_id,)
            ).fetchone()
            if prior is not None:
                if prior[0] != round_id:
                    _fail("REQUEST_CONFLICT")
                return cast(
                    bytes,
                    con.execute(
                        "SELECT payload FROM deliveries WHERE delivery_id=?", (prior[1],)
                    ).fetchone()[0],
                )
            if round_id not in ROUNDS or (
                round_id == "adjudication" and not self._rounds_custodied(con)
            ):
                _fail("ROUND_NOT_READY")
            cursor = s["cursors"][round_id]
            if cursor["stage"] in {"PRESENTED", "RECEIPT_COMMITTED"}:
                existing = con.execute(
                    "SELECT payload FROM deliveries WHERE delivery_id=?", (cursor["pending"],)
                ).fetchone()
                con.execute(
                    "INSERT INTO requests VALUES (?,?,?)", (request_id, round_id, cursor["pending"])
                )
                self._append(
                    con,
                    {
                        "kind": "alias",
                        "round": round_id,
                        "delivery_id": cursor["pending"],
                        "request_id": request_id,
                    },
                )
                return cast(bytes, existing[0])
            if cursor["stage"] != "READY":
                _fail("ROUND_NOT_READY")
            targets = self._targets(ROUNDS.index(round_id), con)
            if cursor["ordinal"] >= len(targets):
                _fail("ROUND_NOT_READY")
            target = targets[cursor["ordinal"]]
            did = uuid.uuid4().hex
            payload = self._payload(round_id, target, did, con)
            con.execute(
                "INSERT INTO deliveries VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    did,
                    round_id,
                    cursor["ordinal"],
                    target,
                    request_id,
                    payload,
                    _sha(payload),
                    None,
                    None,
                    None,
                ),
            )
            con.execute("INSERT INTO requests VALUES (?,?,?)", (request_id, round_id, did))
            self._append(
                con,
                {
                    "kind": "present",
                    "round": round_id,
                    "ordinal": cursor["ordinal"],
                    "target": target,
                    "delivery_id": did,
                    "request_id": request_id,
                },
            )
            cursor["stage"], cursor["pending"] = "PRESENTED", did
            return payload

        return self._locked(op)

    def complete(self, delivery_id: str, raw_receipt_bytes: bytes) -> str:
        if type(delivery_id) is not str:
            _fail("INVALID_REQUEST")
        receipt = _strict(raw_receipt_bytes)
        digest = _sha(raw_receipt_bytes)

        def op(con: sqlite3.Connection, s: _State) -> str:
            if s["cancelled"]:
                _fail("CANCELLED")
            row = con.execute(
                "SELECT round_id,target_id,receipt,receipt_sha256 FROM deliveries WHERE delivery_id=?",
                (delivery_id,),
            ).fetchone()
            if row is None:
                _fail("DELIVERY_NOT_FOUND")
            rnd, target, prior, prior_digest = row
            if prior is not None:
                if prior == raw_receipt_bytes and prior_digest == digest:
                    return digest
                _fail("RECEIPT_CONFLICT")
            cursor = s["cursors"][rnd]
            if cursor["pending"] != delivery_id or cursor["stage"] != "PRESENTED":
                _fail("DELIVERY_NOT_PENDING")
            common = {
                "schema",
                "run_id",
                "packet_sha256",
                "schedule_sha256",
                "round_id",
                "target_id",
                "delivery_id",
                "human_id",
                "completed_at",
                "annotation",
            }
            fields = common | (
                {"reason"} if rnd == "adjudication" else {"method", "prediction_blind"}
            )
            if (
                set(receipt) != fields
                or any(type(receipt.get(k)) is not str for k in common - {"annotation"})
                or any(
                    receipt.get(k) != val
                    for k, val in {
                        "schema": SCHEMA,
                        "run_id": self.run_id,
                        "packet_sha256": self.packet_pin,
                        "schedule_sha256": self.schedule_pin,
                        "round_id": rnd,
                        "target_id": target,
                        "delivery_id": delivery_id,
                        "human_id": self.roster[rnd],
                    }.items()
                )
                or v2._receipt_instant(receipt.get("completed_at")) is None
            ):
                _fail("INVALID_RECEIPT")
            if rnd == "adjudication":
                if (
                    type(receipt["reason"]) is not str
                    or not receipt["reason"]
                    or not self._rounds_custodied(con)
                ):
                    _fail("INVALID_RECEIPT")
                for prior_rnd in ROUNDS[:2]:
                    raw = con.execute(
                        "SELECT receipt FROM deliveries WHERE round_id=? AND target_id=?",
                        (prior_rnd, target),
                    ).fetchone()[0]
                    current_at = v2._receipt_instant(receipt["completed_at"])
                    prior_at = v2._receipt_instant(_strict(raw)["completed_at"])
                    if current_at is None or prior_at is None:
                        _fail("STORE_TAMPERED")
                    if current_at < prior_at:
                        _fail("CHRONOLOGY")
            elif (
                receipt.get("method") != "human_manual"
                or receipt.get("prediction_blind") is not True
            ):
                _fail("INVALID_RECEIPT")
            try:
                v2._check_annotation(self.by_id[target], receipt["annotation"])
            except Exception:
                _fail("INVALID_ANNOTATION")
            previous = (
                con.execute(
                    "SELECT receipt FROM deliveries WHERE round_id=? AND ordinal=?",
                    (rnd, cursor["ordinal"] - 1),
                ).fetchone()
                if cursor["ordinal"]
                else None
            )
            if previous:
                current_at = v2._receipt_instant(receipt["completed_at"])
                prior_at = v2._receipt_instant(_strict(previous[0])["completed_at"])
                if current_at is None or prior_at is None:
                    _fail("STORE_TAMPERED")
                if current_at < prior_at:
                    _fail("CHRONOLOGY")
            if con.execute("SELECT 1 FROM deliveries WHERE receipt_sha256=?", (digest,)).fetchone():
                _fail("RECEIPT_CONFLICT")
            con.execute(
                "UPDATE deliveries SET receipt=?,receipt_sha256=? WHERE delivery_id=?",
                (raw_receipt_bytes, digest, delivery_id),
            )
            self._append(
                con, {"kind": "complete", "delivery_id": delivery_id, "receipt_sha256": digest}
            )
            cursor["stage"] = "RECEIPT_COMMITTED"
            return digest

        return self._locked(op)

    def confirm_custody(self, delivery_id: str, custody_evidence: dict[str, str]) -> None:
        if (
            type(delivery_id) is not str
            or type(custody_evidence) is not dict
            or set(custody_evidence)
            != {"receipt_sha256", "archive_reference", "confirmed_by", "custody_confirmation_scope"}
            or any(type(v) is not str or not v for v in custody_evidence.values())
            or custody_evidence["custody_confirmation_scope"] != "trusted_custodian_declaration"
        ):
            _fail("INVALID_CUSTODY")

        def op(con: sqlite3.Connection, s: _State) -> None:
            if s["cancelled"]:
                _fail("CANCELLED")
            row = con.execute(
                "SELECT round_id,receipt_sha256,custody FROM deliveries WHERE delivery_id=?",
                (delivery_id,),
            ).fetchone()
            if row is None:
                _fail("DELIVERY_NOT_FOUND")
            rnd, receipt_digest, prior_custody = row
            cursor = s["cursors"][rnd]
            if cursor["pending"] != delivery_id or cursor["stage"] != "RECEIPT_COMMITTED":
                if prior_custody == _json(custody_evidence):
                    return
                _fail("CUSTODY_CONFLICT")
            if custody_evidence["receipt_sha256"] != receipt_digest:
                _fail("CUSTODY_HASH_MISMATCH")
            con.execute(
                "UPDATE deliveries SET custody=? WHERE delivery_id=?",
                (_json(custody_evidence), delivery_id),
            )
            self._append(
                con,
                {
                    "kind": "custody",
                    "delivery_id": delivery_id,
                    "custody_sha256": _sha(_json(custody_evidence)),
                },
            )
            cursor["stage"], cursor["pending"] = "READY", None
            cursor["ordinal"] += 1
            targets = self._targets(ROUNDS.index(rnd), con)
            if cursor["ordinal"] == len(targets):
                cursor["stage"] = "COMPLETE"

        self._locked(op)

    def export_v2_receipts(
        self,
        *,
        projection: Any,
        source: Path,
        split_file: Path,
        protocol_file: Path,
        authorities: dict[str, Path],
    ) -> dict[str, Any]:
        def op(con: sqlite3.Connection, s: _State) -> dict[str, Any]:
            if (
                s["cancelled"]
                or not self._rounds_custodied(con)
                or any(s["cursors"][r]["stage"] != "COMPLETE" for r in ROUNDS[:2])
                or (self._targets(2, con) and s["cursors"]["adjudication"]["stage"] != "COMPLETE")
            ):
                _fail("EXPORT_NOT_READY")
            rounds: dict[str, dict[str, Any]] = {r: {} for r in ROUNDS[:2]}
            adjudications = {}
            original_bytes = {}
            for did, rnd, target, raw, digest, custody in con.execute(
                "SELECT delivery_id,round_id,target_id,receipt,receipt_sha256,custody FROM deliveries"
            ):
                if raw is None or custody is None or _sha(raw) != digest:
                    _fail("STORE_TAMPERED")
                receipt = _strict(raw)
                original_bytes[did] = raw
                if rnd == "adjudication":
                    adjudications[target] = {
                        "human_id": receipt["human_id"],
                        "completed_at": receipt["completed_at"],
                        "immutable_receipt_sha256": digest,
                        "reason": receipt["reason"],
                        "annotation": receipt["annotation"],
                    }
                else:
                    rounds[rnd][target] = {
                        "human_id": receipt["human_id"],
                        "method": receipt["method"],
                        "prediction_blind": receipt["prediction_blind"],
                        "completed_at": receipt["completed_at"],
                        "immutable_receipt_sha256": digest,
                        "annotation": receipt["annotation"],
                    }
            try:
                verification = v2.validate_verified_receipts(
                    projection,
                    source,
                    split_file,
                    protocol_file,
                    authorities,
                    self.schedule,
                    self.packet,
                    rounds,
                    adjudications,
                    expected_schedule_sha256=self.schedule_pin,
                    expected_packet_sha256=self.packet_pin,
                )
            except Exception:
                _fail("V2_EXPORT_VERIFICATION_FAILED")
            return {
                "rounds": rounds,
                "adjudications": adjudications,
                "original_receipt_bytes": original_bytes,
                "verification": verification,
                "validation_scope": "structural_checks_only",
                "source_authenticated": False,
                "human_authorship_verified": False,
                "scoring_ready": False,
            }

        return self._locked(op)
