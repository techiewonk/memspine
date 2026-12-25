"""Synthetic private custodian tests; no benchmark source or human receipts."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import sqlite3
import traceback
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor

import pytest
from memspine_evals import natural_annotation_v2 as v2
from memspine_evals import private_annotation_delivery_v1 as delivery_module
from memspine_evals.private_annotation_delivery_v1 import DeliveryError
from memspine_evals.private_annotation_delivery_v1 import PrivateAnnotationDelivery as Delivery
from test_natural_annotation_v2 import _packet

ROSTER = {"round_1": "synthetic-a", "round_2": "synthetic-b", "adjudication": "synthetic-c"}


def fixture(tmp_path, *, count=1, sparse=False):
    projection, schedule, packet = _packet(count=count, sparse=sparse)
    db = tmp_path / "private.sqlite"
    kwargs = {
        "expected_schedule_sha256": schedule["schedule_sha256"],
        "expected_packet_sha256": packet["packet_sha256"],
        "roster": ROSTER,
        "run_id": "SYNTHETIC_TEST_ONLY",
    }
    obj = Delivery._synthetic(db, schedule, packet, **kwargs)
    return obj, projection, db, kwargs


def receipt(payload, *, annotation=None, time="2026-01-01T00:00:00Z"):
    d = json.loads(payload)
    result = {
        k: d[k]
        for k in (
            "schema",
            "run_id",
            "packet_sha256",
            "schedule_sha256",
            "round_id",
            "target_id",
            "delivery_id",
            "human_id",
        )
    }
    result.update(
        completed_at=time,
        annotation=annotation or {"supported": [], "unresolved": [], "negative": []},
    )
    if d["round_id"] == "adjudication":
        result["reason"] = "synthetic adjudication"
    else:
        result.update(method="human_manual", prediction_blind=True)
    return json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()


def custody(digest):
    return {
        "receipt_sha256": digest,
        "archive_reference": "synthetic-archive-entry",
        "confirmed_by": "synthetic-custodian",
        "custody_confirmation_scope": "trusted_custodian_declaration",
    }


def step(obj, round_id, request_id, *, annotation=None, time="2026-01-01T00:00:00Z"):
    payload = obj.deliver(round_id, request_id)
    raw = receipt(payload, annotation=annotation, time=time)
    digest = obj.complete(json.loads(payload)["delivery_id"], raw)
    obj.confirm_custody(json.loads(payload)["delivery_id"], custody(digest))
    return payload, raw, digest


def test_public_initializer_really_calls_v2_verifier(tmp_path, monkeypatch):
    projection, schedule, packet = _packet(count=1)
    with pytest.raises(DeliveryError, match="^PRIVATE_CONSTRUCTOR$"):
        Delivery(
            tmp_path / "direct.sqlite",
            schedule,
            packet,
            ROSTER,
            "test",
            schedule["schedule_sha256"],
            packet["packet_sha256"],
        )
    called = []

    def reject(*args, **kwargs):
        called.append(True)
        raise RuntimeError("private detail must not leak")

    monkeypatch.setattr(v2, "validate_verified_packet", reject)
    with pytest.raises(DeliveryError, match="^V2_VERIFICATION_FAILED$"):
        Delivery.initialize(
            tmp_path / "x.sqlite",
            projection,
            None,
            None,
            None,
            {},
            schedule,
            packet,
            expected_schedule_sha256=schedule["schedule_sha256"],
            expected_packet_sha256=packet["packet_sha256"],
            roster=ROSTER,
            run_id="test",
        )
    assert called


def test_order_allowlist_retry_and_round_gate(tmp_path):
    obj, _, db, kwargs = fixture(tmp_path, count=2, sparse=True)
    first = obj.deliver("round_1", "request-1")
    d = json.loads(first)
    assert d["target_id"] == obj.packet["rows"][0]["target"]["qualified_id"]
    assert d["target"]["session_position"] == 2
    assert "QA_POISON" not in first.decode() and "HELDOUT_POISON" not in first.decode()
    assert "ORPHAN_POISON" not in first.decode()
    assert "selected_ids" not in first.decode() and "round_2" not in first.decode()
    assert obj.deliver("round_1", "request-1") == first
    assert obj.deliver("round_1", "other") == first
    peer = obj.deliver("round_2", "peer-1")
    assert json.loads(peer)["target_id"] == d["target_id"]
    assert "annotations" not in json.loads(peer)
    obj.cancel()
    with pytest.raises(DeliveryError, match="^CANCELLED$"):
        obj.deliver("round_1", "request-1")
    obj = Delivery.reopen(db, **kwargs)
    obj.resume()
    assert obj.deliver("round_1", "request-1") == first
    digest = obj.complete(d["delivery_id"], receipt(first))
    assert obj.status()["state"] == "RECEIPT_COMMITTED"
    assert obj.deliver("round_1", "other") == first
    with pytest.raises(DeliveryError, match="^CUSTODY_HASH_MISMATCH$"):
        obj.confirm_custody(d["delivery_id"], custody("0" * 64))
    assert obj.status()["state"] == "RECEIPT_COMMITTED"
    obj.confirm_custody(d["delivery_id"], custody(digest))
    assert obj.deliver("round_1", "request-1") == first
    assert obj.complete(d["delivery_id"], receipt(first)) == digest
    assert json.loads(obj.deliver("round_1", "request-2"))["target_id"] == obj.ids[1]


@pytest.mark.parametrize(
    "mutation",
    [
        lambda d: d.update(prediction_blind=1),
        lambda d: d.update(extra="x"),
        lambda d: d.update(target_id="wrong"),
        lambda d: d.update(completed_at="2026-01-01"),
        lambda d: d.update(annotation={"supported": [{}], "unresolved": [], "negative": []}),
    ],
)
def test_strict_receipt_rejection(tmp_path, mutation):
    obj, _, _, _ = fixture(tmp_path)
    p = obj.deliver("round_1", "one")
    d = json.loads(receipt(p))
    mutation(d)
    with pytest.raises(DeliveryError):
        obj.complete(json.loads(p)["delivery_id"], json.dumps(d).encode())
    assert obj.status()["state"] == "PRESENTED"


def test_duplicate_keys_nonfinite_and_exact_raw_bytes(tmp_path):
    obj, _, db, kwargs = fixture(tmp_path)
    p = obj.deliver("round_1", "one")
    did = json.loads(p)["delivery_id"]
    good = receipt(p)
    with pytest.raises(DeliveryError, match="^INVALID_RECEIPT$"):
        obj.complete(did, good[:-1] + b',"annotation":{}}')
    with pytest.raises(DeliveryError, match="^INVALID_RECEIPT$"):
        obj.complete(did, good[:-1] + b',"x":NaN}')
    digest = obj.complete(did, good)
    assert obj.complete(did, good) == digest
    with pytest.raises(DeliveryError, match="^RECEIPT_CONFLICT$"):
        obj.complete(did, json.dumps(json.loads(good), indent=2).encode())
    assert Delivery.reopen(db, **kwargs).status()["state"] == "RECEIPT_COMMITTED"


def test_full_synthetic_disagreement_and_v2_export(tmp_path, monkeypatch):
    obj, projection, db, kwargs = fixture(tmp_path)
    first = {}
    for i, qid in enumerate(obj.ids):
        p, raw, digest = step(obj, "round_1", f"a-{i}")
        first[qid] = json.loads(p)["target_id"]
    assert obj.status()["round_id"] == "round_2"
    for i, qid in enumerate(obj.ids):
        annotation = None
        if i == 0:
            text = obj.by_id[qid]["target"]["text"]
            annotation = {
                "supported": [
                    {
                        "start": 0,
                        "end": 4,
                        "text": text[:4],
                        "field": "text",
                        "reason": "synthetic",
                        "uncertain": False,
                        "links": [],
                    }
                ],
                "unresolved": [],
                "negative": [],
            }
        step(obj, "round_2", f"b-{i}", annotation=annotation)
    assert obj.status()["round_id"] == "adjudication"
    p = obj.deliver("adjudication", "c-0")
    d = json.loads(p)
    assert d["target_id"] == obj.ids[0]
    assert set(d["annotations"]) == {"round_1", "round_2"}
    digest = obj.complete(d["delivery_id"], receipt(p))
    obj.confirm_custody(d["delivery_id"], custody(digest))
    assert obj.status()["state"] == "COMPLETE"
    monkeypatch.setattr(
        v2,
        "validate_verified_receipts",
        lambda *a, **kw: v2.validate_annotation_receipts(a[6], a[7], a[8]),
    )
    result = Delivery.reopen(db, **kwargs).export_v2_receipts(
        projection=projection, source=None, split_file=None, protocol_file=None, authorities={}
    )
    assert result["verification"]["disagreement_count"] == 1
    assert len(result["original_receipt_bytes"]) == 2 * len(obj.ids) + 1
    assert result["scoring_ready"] is False


def test_tamper_and_independent_reopen_pins(tmp_path):
    obj, _, db, kwargs = fixture(tmp_path)
    p = obj.deliver("round_1", "one")
    with pytest.raises(DeliveryError, match="^PIN_MISMATCH$"):
        Delivery.reopen(db, **{**kwargs, "expected_packet_sha256": "0" * 64})
    with pytest.raises(DeliveryError, match="^ROSTER_MISMATCH$"):
        Delivery.reopen(db, **{**kwargs, "roster": {**ROSTER, "round_1": "other"}})
    with sqlite3.connect(db) as con:
        con.execute("UPDATE deliveries SET payload=?", (b"tampered",))
    with pytest.raises(DeliveryError, match="^STORE_TAMPERED$"):
        Delivery.reopen(db, **kwargs)


@pytest.mark.parametrize(
    "column,table",
    [
        ("event_hash", "events"),
        ("state", "meta"),
        ("digest", "meta"),
        ("receipt_sha256", "deliveries"),
    ],
)
def test_reopen_rejects_tampered_chain_state_pin_or_receipt(tmp_path, column, table):
    obj, _, db, kwargs = fixture(tmp_path)
    p = obj.deliver("round_1", "one")
    did = json.loads(p)["delivery_id"]
    obj.complete(did, receipt(p))
    with sqlite3.connect(db) as con:
        con.execute(
            f"UPDATE {table} SET {column}=?" + (" WHERE seq=1" if table == "events" else ""),
            ("0" * 64 if column != "state" else b"{}",),
        )
    with pytest.raises(DeliveryError, match="^STORE_TAMPERED$"):
        Delivery.reopen(db, **kwargs)


def test_invalid_link_and_cancel_after_completion(tmp_path):
    obj, _, db, kwargs = fixture(tmp_path)
    p = obj.deliver("round_1", "one")
    d = json.loads(p)
    target_text = d["target"]["text"]
    bad = {
        "supported": [
            {
                "start": 0,
                "end": 4,
                "text": target_text[:4],
                "field": "text",
                "reason": "synthetic",
                "uncertain": False,
                "links": [
                    {
                        "kind": "identity",
                        "qualified_id": "future-target",
                        "reason": "synthetic",
                        "evidence_level": "observation_only",
                    }
                ],
            }
        ],
        "unresolved": [],
        "negative": [],
    }
    with pytest.raises(DeliveryError, match="^INVALID_ANNOTATION$"):
        obj.complete(d["delivery_id"], receipt(p, annotation=bad))
    raw = receipt(p)
    digest = obj.complete(d["delivery_id"], raw)
    obj.cancel()
    obj = Delivery.reopen(db, **kwargs)
    assert obj.status()["state"] == "RECEIPT_COMMITTED"
    obj.resume()
    obj.confirm_custody(d["delivery_id"], custody(digest))
    assert obj.status()["state"] == "READY"


def test_declared_chronology_and_idempotency_conflicts(tmp_path):
    obj, _, _, _ = fixture(tmp_path)
    step(obj, "round_1", "one", time="2026-01-02T00:00:00+00:00")
    p = obj.deliver("round_1", "two")
    did = json.loads(p)["delivery_id"]
    with pytest.raises(DeliveryError, match="^CHRONOLOGY$"):
        obj.complete(did, receipt(p, time="2026-01-01T00:00:00Z"))
    digest = obj.complete(did, receipt(p, time="2026-01-02T00:00:00Z"))
    obj.confirm_custody(did, custody(digest))
    assert obj.deliver("round_1", "one") != p
    with pytest.raises(DeliveryError, match="^REQUEST_CONFLICT$"):
        obj.deliver("round_2", "one")


def test_concurrent_delivery_serialized(tmp_path):
    obj, _, _, _ = fixture(tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda i: _try_deliver(obj, f"request-{i}"), range(2)))
    assert [x[0] for x in results] == ["ok", "ok"]
    assert results[0][1] == results[1][1]


def test_concurrent_process_delivery_and_completion(tmp_path):
    obj, _, db, kwargs = fixture(tmp_path)
    with ProcessPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_process_deliver, [(db, kwargs, "one"), (db, kwargs, "two")]))
    assert results[0] == results[1]
    payload = obj.deliver("round_1", "one")
    did = json.loads(payload)["delivery_id"]
    raw = receipt(payload)
    with ProcessPoolExecutor(max_workers=2) as pool:
        digests = list(pool.map(_process_complete, [(db, kwargs, did, raw)] * 2))
    assert len(set(digests)) == 1
    assert obj.status()["state"] == "RECEIPT_COMMITTED"


def test_independent_cursors_and_both_full_adjudication_gate(tmp_path):
    obj, _, db, kwargs = fixture(tmp_path)
    p1 = obj.deliver("round_1", "a-first")
    p2 = obj.deliver("round_2", "b-first")
    assert json.loads(p1)["target_id"] == json.loads(p2)["target_id"]
    assert "annotations" not in json.loads(p2)
    text = json.loads(p2)["target"]["text"]
    different = {
        "supported": [
            {
                "start": 0,
                "end": 4,
                "text": text[:4],
                "field": "text",
                "reason": "synthetic",
                "uncertain": False,
                "links": [],
            }
        ],
        "unresolved": [],
        "negative": [],
    }
    b_digest = obj.complete(json.loads(p2)["delivery_id"], receipt(p2, annotation=different))
    obj.confirm_custody(json.loads(p2)["delivery_id"], custody(b_digest))
    for i in range(1, len(obj.ids)):
        step(obj, "round_2", f"b-{i}")
    assert obj.status()["rounds"]["round_2"]["state"] == "COMPLETE"
    with pytest.raises(DeliveryError, match="^ROUND_NOT_READY$"):
        obj.deliver("adjudication", "c-too-early")
    a_digest = obj.complete(json.loads(p1)["delivery_id"], receipt(p1))
    obj.confirm_custody(json.loads(p1)["delivery_id"], custody(a_digest))
    for i in range(1, len(obj.ids)):
        step(obj, "round_1", f"a-{i}")
    obj = Delivery.reopen(db, **kwargs)
    assert obj.status()["round_id"] == "adjudication"
    assert json.loads(obj.deliver("adjudication", "c-ready"))["target_id"] == obj.ids[0]


def test_historical_alias_retries_and_wrong_round_after_reopen(tmp_path):
    obj, _, db, kwargs = fixture(tmp_path)
    p = obj.deliver("round_1", "first")
    assert obj.deliver("round_1", "alias") == p
    did = json.loads(p)["delivery_id"]
    raw = receipt(p)
    digest = obj.complete(did, raw)
    obj.confirm_custody(did, custody(digest))
    step(obj, "round_1", "next")
    obj = Delivery.reopen(db, **kwargs)
    assert obj.deliver("round_1", "first") == p
    assert obj.deliver("round_1", "alias") == p
    assert obj.complete(did, raw) == digest
    with pytest.raises(DeliveryError, match="^RECEIPT_CONFLICT$"):
        obj.complete(did, json.dumps(json.loads(raw), indent=2).encode())
    with pytest.raises(DeliveryError, match="^REQUEST_CONFLICT$"):
        obj.deliver("round_2", "alias")


def test_static_tracebacks_hide_nested_secrets(tmp_path, monkeypatch):
    projection, schedule, packet = _packet(count=1)
    secret = "PRIVATE_SOURCE_PATH_AND_PAYLOAD_SECRET"

    def leak(*a, **kw):
        raise RuntimeError(secret)

    monkeypatch.setattr(v2, "validate_verified_packet", leak)
    with pytest.raises(DeliveryError) as caught:
        Delivery.initialize(
            tmp_path / "secret.sqlite",
            projection,
            None,
            None,
            None,
            {},
            schedule,
            packet,
            expected_schedule_sha256=schedule["schedule_sha256"],
            expected_packet_sha256=packet["packet_sha256"],
            roster=ROSTER,
            run_id="synthetic",
        )
    assert secret not in "".join(traceback.format_exception(caught.value))


def test_external_packet_pin_detects_rehashed_local_snapshot(tmp_path):
    obj, _, db, kwargs = fixture(tmp_path)
    with sqlite3.connect(db) as con:
        snap = json.loads(con.execute("SELECT snapshot FROM meta").fetchone()[0])
        snap["packet"]["rows"][0]["target"]["text"] = "altered local packet"
        raw = json.dumps(
            snap, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode()
        con.execute("UPDATE meta SET snapshot=?,digest=?", (raw, hashlib.sha256(raw).hexdigest()))
    with pytest.raises(DeliveryError, match="^PIN_MISMATCH$"):
        Delivery.reopen(db, **kwargs)


@pytest.mark.parametrize("phase", ["initialize", "status", "deliver", "reopen", "rejected"])
def test_sqlite_handle_released_without_gc(tmp_path, phase):
    directory = tmp_path / phase
    directory.mkdir()
    obj, _, db, kwargs = fixture(directory)
    if phase == "status":
        obj.status()
    elif phase == "deliver":
        obj.deliver("round_1", "one")
    elif phase == "reopen":
        Delivery.reopen(db, **kwargs)
    elif phase == "rejected":
        obj.deliver("round_1", "one")
        with pytest.raises(DeliveryError, match="^REQUEST_CONFLICT$"):
            obj.deliver("round_2", "one")
    replacement = directory / "moved.sqlite"
    os.replace(db, replacement)
    os.unlink(replacement)


def test_reopen_read_failure_releases_sqlite_handle(tmp_path):
    db = tmp_path / "malformed.sqlite"
    db.write_bytes(b"malformed database")
    with pytest.raises(DeliveryError, match="^STORE_TAMPERED$"):
        Delivery.reopen(
            db,
            expected_schedule_sha256="0" * 64,
            expected_packet_sha256="0" * 64,
            roster=ROSTER,
            run_id="synthetic",
        )
    os.unlink(db)


def test_initialize_fault_after_ddl_rolls_back_and_same_path_retries(tmp_path, monkeypatch):
    _, schedule, packet = _packet(count=1)
    db = tmp_path / "retry.sqlite"
    kwargs = {
        "expected_schedule_sha256": schedule["schedule_sha256"],
        "expected_packet_sha256": packet["packet_sha256"],
        "roster": ROSTER,
        "run_id": "synthetic",
    }
    original = delivery_module._initial_state

    def fail_after_ddl():
        raise sqlite3.OperationalError("SYNTHETIC_SECRET_AFTER_DDL")

    monkeypatch.setattr(delivery_module, "_initial_state", fail_after_ddl)
    with pytest.raises(DeliveryError, match="^STORE_FAILURE$"):
        Delivery._synthetic(db, schedule, packet, **kwargs)
    assert not db.exists()
    monkeypatch.setattr(delivery_module, "_initial_state", original)
    assert Delivery._synthetic(db, schedule, packet, **kwargs).status()["state"] == "READY"


@pytest.mark.parametrize("content", [b"", b"FOREIGN_DATABASE_DO_NOT_TOUCH"])
def test_initialize_never_adopts_or_overwrites_existing_path(tmp_path, content):
    _, schedule, packet = _packet(count=1)
    db = tmp_path / "foreign.sqlite"
    db.write_bytes(content)
    with pytest.raises(DeliveryError, match="^STORE_FAILURE$"):
        Delivery._synthetic(
            db,
            schedule,
            packet,
            expected_schedule_sha256=schedule["schedule_sha256"],
            expected_packet_sha256=packet["packet_sha256"],
            roster=ROSTER,
            run_id="synthetic",
        )
    assert db.read_bytes() == content


def test_initialize_publish_failure_leaves_destination_free(tmp_path, monkeypatch):
    _, schedule, packet = _packet(count=1)
    db = tmp_path / "publish.sqlite"
    kwargs = {
        "expected_schedule_sha256": schedule["schedule_sha256"],
        "expected_packet_sha256": packet["packet_sha256"],
        "roster": ROSTER,
        "run_id": "synthetic",
    }
    original = delivery_module.os.link

    def fail_publish(*args):
        raise OSError("SYNTHETIC_SECRET_PUBLISH")

    monkeypatch.setattr(delivery_module.os, "link", fail_publish)
    with pytest.raises(DeliveryError, match="^STORE_FAILURE$"):
        Delivery._synthetic(db, schedule, packet, **kwargs)
    assert not db.exists()
    monkeypatch.setattr(delivery_module.os, "link", original)
    assert Delivery._synthetic(db, schedule, packet, **kwargs).status()["state"] == "READY"


def test_initialize_fault_before_ddl_leaves_destination_free(tmp_path, monkeypatch):
    _, schedule, packet = _packet(count=1)
    db = tmp_path / "before.sqlite"
    kwargs = {
        "expected_schedule_sha256": schedule["schedule_sha256"],
        "expected_packet_sha256": packet["packet_sha256"],
        "roster": ROSTER,
        "run_id": "synthetic",
    }
    original = delivery_module.tempfile.mkstemp

    def fail_staging(*args, **kwargs):
        raise OSError("SYNTHETIC_SECRET_BEFORE_DDL")

    monkeypatch.setattr(delivery_module.tempfile, "mkstemp", fail_staging)
    with pytest.raises(DeliveryError, match="^STORE_FAILURE$"):
        Delivery._synthetic(db, schedule, packet, **kwargs)
    assert not db.exists()
    monkeypatch.setattr(delivery_module.tempfile, "mkstemp", original)
    assert Delivery._synthetic(db, schedule, packet, **kwargs).status()["state"] == "READY"


def test_initialize_fault_after_meta_before_commit_rolls_back(tmp_path, monkeypatch):
    _, schedule, packet = _packet(count=1)
    db = tmp_path / "after-meta.sqlite"
    kwargs = {
        "expected_schedule_sha256": schedule["schedule_sha256"],
        "expected_packet_sha256": packet["packet_sha256"],
        "roster": ROSTER,
        "run_id": "synthetic",
    }
    original = sqlite3.connect

    class FailAfterMeta(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            result = super().execute(sql, parameters)
            if sql.startswith("INSERT INTO meta"):
                raise sqlite3.OperationalError("SYNTHETIC_SECRET_AFTER_META")
            return result

    def connect(*args, **kwargs):
        return original(*args, factory=FailAfterMeta, **kwargs)

    monkeypatch.setattr(delivery_module.sqlite3, "connect", connect)
    with pytest.raises(DeliveryError, match="^STORE_FAILURE$"):
        Delivery._synthetic(db, schedule, packet, **kwargs)
    assert not db.exists()
    monkeypatch.setattr(delivery_module.sqlite3, "connect", original)
    assert Delivery._synthetic(db, schedule, packet, **kwargs).status()["state"] == "READY"


def test_initialize_lost_ack_after_publish_keeps_reopenable_store(tmp_path, monkeypatch):
    _, schedule, packet = _packet(count=1)
    db = tmp_path / "published.sqlite"
    kwargs = {
        "expected_schedule_sha256": schedule["schedule_sha256"],
        "expected_packet_sha256": packet["packet_sha256"],
        "roster": ROSTER,
        "run_id": "synthetic",
    }
    original = delivery_module.os.link

    def publish_then_lose_ack(src, dst):
        original(src, dst)
        raise OSError("SYNTHETIC_SECRET_LOST_ACK")

    monkeypatch.setattr(delivery_module.os, "link", publish_then_lose_ack)
    with pytest.raises(DeliveryError, match="^STORE_FAILURE$"):
        Delivery._synthetic(db, schedule, packet, **kwargs)
    monkeypatch.setattr(delivery_module.os, "link", original)
    assert Delivery.reopen(db, **kwargs).status()["state"] == "READY"
    original_bytes = db.read_bytes()
    with pytest.raises(DeliveryError, match="^STORE_FAILURE$"):
        Delivery._synthetic(db, schedule, packet, **kwargs)
    assert db.read_bytes() == original_bytes


def _crash_during_initialize(conn, db, schedule, packet, kwargs):
    def exit_after_ddl():
        conn.send((os.getpid(), "after_ddl_before_meta"))
        conn.close()
        os._exit(77)

    delivery_module._initial_state = exit_after_ddl
    Delivery._synthetic(db, schedule, packet, **kwargs)


def _crash_after_commit_before_publish(conn, db, schedule, packet, kwargs):
    def exit_before_link(*args):
        conn.send((os.getpid(), "after_commit_before_publish"))
        conn.close()
        os._exit(78)

    delivery_module.os.link = exit_before_link
    Delivery._synthetic(db, schedule, packet, **kwargs)


def test_abrupt_child_exit_before_meta_does_not_publish(tmp_path):
    _, schedule, packet = _packet(count=1)
    db = tmp_path / "crash.sqlite"
    kwargs = {
        "expected_schedule_sha256": schedule["schedule_sha256"],
        "expected_packet_sha256": packet["packet_sha256"],
        "roster": ROSTER,
        "run_id": "synthetic",
    }
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=_crash_during_initialize, args=(child, db, schedule, packet, kwargs))
    proc.start()
    child.close()
    assert parent.poll(20), "child never reached the post-DDL barrier"
    pid, stage = parent.recv()
    proc.join(20)
    assert pid == proc.pid and stage == "after_ddl_before_meta"
    assert proc.exitcode == 77
    assert not db.exists()
    assert Delivery._synthetic(db, schedule, packet, **kwargs).status()["state"] == "READY"


def test_abrupt_child_exit_after_commit_before_publish_does_not_claim_path(tmp_path):
    _, schedule, packet = _packet(count=1)
    db = tmp_path / "post-commit-crash.sqlite"
    kwargs = {
        "expected_schedule_sha256": schedule["schedule_sha256"],
        "expected_packet_sha256": packet["packet_sha256"],
        "roster": ROSTER,
        "run_id": "synthetic",
    }
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe(duplex=False)
    proc = ctx.Process(
        target=_crash_after_commit_before_publish, args=(child, db, schedule, packet, kwargs)
    )
    proc.start()
    child.close()
    assert parent.poll(20), "child never reached the post-commit barrier"
    pid, stage = parent.recv()
    proc.join(20)
    assert pid == proc.pid and stage == "after_commit_before_publish"
    assert proc.exitcode == 78
    assert not db.exists()
    assert Delivery._synthetic(db, schedule, packet, **kwargs).status()["state"] == "READY"


def _process_initialize(args):
    db, schedule, packet, kwargs = args
    try:
        Delivery._synthetic(db, schedule, packet, **kwargs)
        return "ok"
    except DeliveryError as exc:
        return exc.code


def test_concurrent_initialize_publishes_exactly_one_complete_store(tmp_path):
    _, schedule, packet = _packet(count=1)
    db = tmp_path / "race.sqlite"
    kwargs = {
        "expected_schedule_sha256": schedule["schedule_sha256"],
        "expected_packet_sha256": packet["packet_sha256"],
        "roster": ROSTER,
        "run_id": "synthetic",
    }
    args = (db, schedule, packet, kwargs)
    with ProcessPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_process_initialize, [args, args]))
    assert sorted(results) == ["STORE_FAILURE", "ok"]
    assert Delivery.reopen(db, **kwargs).status()["state"] == "READY"


def test_missing_reopen_never_creates_and_safe_initialize_retry(tmp_path):
    _, schedule, packet = _packet(count=1)
    db = tmp_path / "absent.sqlite"
    kwargs = {
        "expected_schedule_sha256": schedule["schedule_sha256"],
        "expected_packet_sha256": packet["packet_sha256"],
        "roster": ROSTER,
        "run_id": "synthetic",
    }
    with pytest.raises(DeliveryError, match="^STORE_TAMPERED$"):
        Delivery.reopen(db, **kwargs)
    assert not db.exists()
    assert Delivery._synthetic(db, schedule, packet, **kwargs).status()["state"] == "READY"


@pytest.mark.parametrize(
    "operation", ["status", "deliver", "complete", "confirm", "cancel", "resume", "export"]
)
def test_stale_object_operations_never_create_missing_store(tmp_path, operation):
    obj, _, db, kwargs = fixture(tmp_path)
    payload = obj.deliver("round_1", "one") if operation in {"complete", "confirm"} else None
    os.unlink(db)

    def attempt():
        if operation == "status":
            obj.status()
        elif operation == "deliver":
            obj.deliver("round_1", "one")
        elif operation == "complete":
            obj.complete(json.loads(payload)["delivery_id"], receipt(payload))
        elif operation == "confirm":
            obj.confirm_custody(json.loads(payload)["delivery_id"], custody("0" * 64))
        elif operation == "cancel":
            obj.cancel()
        elif operation == "resume":
            obj.resume()
        else:
            obj.export_v2_receipts(
                projection=None, source=None, split_file=None, protocol_file=None, authorities={}
            )

    with pytest.raises(DeliveryError, match="^STORE_TAMPERED$"):
        attempt()
    assert not db.exists()
    assert Delivery._synthetic(db, obj.schedule, obj.packet, **kwargs).status()["state"] == "READY"


def test_sqlite_uri_escapes_legal_special_path_characters(tmp_path):
    directory = tmp_path / "space # café"
    directory.mkdir()
    obj, _, db, kwargs = fixture(directory)
    assert "%20" in delivery_module._existing_uri(db, "rw")
    assert "%23" in delivery_module._existing_uri(db, "rw")
    assert "%C3%A9" in delivery_module._existing_uri(db, "rw")
    assert Delivery.reopen(db, **kwargs).status()["state"] == "READY"
    assert obj.deliver("round_1", "one")
    question_uri = delivery_module._existing_uri(tmp_path / "question?.sqlite", "ro")
    assert "%3F" in question_uri and question_uri.endswith("?mode=ro")


def _process_deliver(args):
    db, kwargs, req = args
    return Delivery.reopen(db, **kwargs).deliver("round_1", req)


def _process_complete(args):
    db, kwargs, did, raw = args
    return Delivery.reopen(db, **kwargs).complete(did, raw)


def _try_deliver(obj, req):
    try:
        return "ok", obj.deliver("round_1", req)
    except DeliveryError as exc:
        return exc.code, None
