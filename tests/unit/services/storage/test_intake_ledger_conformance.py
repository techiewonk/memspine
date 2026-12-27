"""RM-137: the intake ledger port's contract, run against every implementation.

``IntakeLedger`` (``services/storage/intake_port.py``) is what ingestion needs from
storage.records: the intake intents, message identities, derivation discovery and policy
activation. SQLite (in-memory and file) always runs; Postgres needs ``MEMSPINE_TEST_PG_URL``
(a scratch server; each run gets a throwaway database). MongoDB uses its current-format
collections and borrowed records connector; its owned native contract suite uses a scratch
replica-set database.
"""

from __future__ import annotations

import importlib.util
import json
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from memspine.exceptions import ConfigError
from memspine.ingest import intake_store
from memspine.ingest.discovery import activate_derivation_policy, discover_committed_derivations
from memspine.ingest.intake import IntakeBook, IntakeChange
from memspine.schemas.durable.common import OwnerScope
from memspine.schemas.durable.ingestion import RequiredDerivation
from memspine.schemas.steps.shared import Scope, Segment, SourceEnvelope
from memspine.services.storage.intake_port import (
    INTAKE_LEDGER_CAPABILITY,
    IntakeLedger,
    PinnedIntakeSettlement,
    intake_ledger_of,
)
from memspine.services.storage.intake_sql import SqlIntakeLedger
from memspine.store.events import EventLogMode
from memspine.store.pin_intake import PinnedSourceLink, PinnedSourcePrecondition

PG_URL = os.environ.get("MEMSPINE_TEST_PG_URL")
NOW = datetime(2026, 11, 1, 12, tzinfo=UTC)
NS = "tenant/user"


def test_pinned_settlement_requires_exact_unique_source_mapping() -> None:
    link = PinnedSourceLink(NS, "link", "record-1", "entity-1", "fingerprint", "", 1, "{}")
    proof = PinnedSourcePrecondition(
        NS,
        "record-1",
        "event-1",
        "entity-1",
        "fingerprint",
        None,
        EventLogMode.FULL,
        1,
        "digest",
        None,
        False,
        "retained",
        "new",
        1,
        None,
        0,
        0,
        1,
        link,
    )

    def settlement(
        real_ids: tuple[tuple[str, str], ...],
        sources: tuple[tuple[str, PinnedSourcePrecondition], ...],
    ) -> PinnedIntakeSettlement:
        return PinnedIntakeSettlement(
            intent_id="intent-1",
            scope_key="scope-1",
            source_id="source-1",
            real_ids=real_ids,
            sources=sources,
            relink_state=lambda value: value,
            receipt_json="{}",
            readiness_json="{}",
            required_derivation_json="{}",
        )

    with pytest.raises(ValueError, match="unique exact source"):
        settlement(
            (("wid-1", "record-1"),),
            (("wid-1", proof), ("wid-1", proof)),
        )
    with pytest.raises(ValueError, match="unique exact source"):
        settlement((("wid-1", "other-record"),), (("wid-1", proof),))


async def test_bare_sql_ledger_refuses_pinned_settlement() -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        bare = SqlIntakeLedger(engine)
        with pytest.raises(ConfigError, match="native records owner"):
            await bare.apply_pinned_intent(None)  # type: ignore[arg-type]
    finally:
        await engine.dispose()


# ------------------------------------------------------------------------------- providers
@pytest.fixture
def pg_database() -> Iterator[str]:
    if not PG_URL or importlib.util.find_spec("psycopg") is None:
        pytest.skip("intake ledger on Postgres: set MEMSPINE_TEST_PG_URL (scratch server)")
    import psycopg
    from sqlalchemy.engine import make_url

    name = f"il_{uuid.uuid4().hex[:12]}"
    base = make_url(PG_URL)
    admin = base.set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    try:
        yield base.set(database=name).render_as_string(hide_password=False)
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(params=["sqlite_memory", "sqlite_file", "postgres"])
async def ledger(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[IntakeLedger]:
    kind = request.param
    if kind == "postgres":
        from sqlalchemy.ext.asyncio import create_async_engine

        url = request.getfixturevalue("pg_database")
        engine = create_async_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
        ledger = SqlIntakeLedger(engine)
        await ledger.ensure_schema()
        try:
            yield ledger
        finally:
            await engine.dispose()
        return
    from memspine.clients.sqlite import SQLiteClient, SQLiteSpec

    path = ":memory:" if kind == "sqlite_memory" else str(tmp_path / "ledger.db")
    client = SQLiteClient(SQLiteSpec(path, busy_timeout_s=5.0))
    await client.open()
    ledger = SqlIntakeLedger(client.engine)
    await ledger.ensure_schema()
    try:
        yield ledger
    finally:
        await client.close()


# --------------------------------------------------------------------------------- helpers
def _accept(source_id: str, texts: list[str]) -> IntakeChange:
    overlay = intake_store.Overlay()
    env = SourceEnvelope(
        source_id=source_id,
        kind="conversation",
        scope=Scope(tenant="tenant", user="user", session="session-1"),
        segments=[Segment(seg_index=i, role="user", content=t) for i, t in enumerate(texts)],
    )
    IntakeBook(overlay, ephemeral=True).accept(env, [], None, now=NOW)
    assert overlay.change is not None
    return overlay.change


def _manifest(change: IntakeChange, *, records: tuple[str, ...] = ()) -> RequiredDerivation:
    return RequiredDerivation(
        intent_id=change.receipt.intent_id,
        namespace=NS,
        scope=OwnerScope(tenant="tenant", owner="user"),
        source_id=change.source_id,
        source_version=change.version,
        source_write_ids=tuple(change.new_write_ids),
        source_record_ids=records,
        required_layers=("raw_store", "facts"),
        policy_revision="policy:one",
        registry_digest="registry:one",
        activated_at=NOW,
    )


def _payload(change: IntakeChange, conversation: str | None = None, mid: str = "m-1") -> str:
    fresh = []
    for wid in change.new_write_ids:
        item: dict[str, object] = {"wid": wid, "turn": {}}
        if conversation is not None:
            item["turn"] = {
                "_message_envelope": {
                    "message_id": f"{mid}-{wid[:6]}",
                    "conversation_id": conversation,
                    "session_id": "session-1",
                }
            }
        fresh.append(item)
    return json.dumps({"adapter": "messages" if conversation else "document", "fresh": fresh})


async def _commit(
    ledger: IntakeLedger,
    change: IntakeChange,
    *,
    at: datetime = NOW,
    conversation: str | None = None,
) -> None:
    await intake_store.commit(
        ledger,
        change,
        namespace=NS,
        apply_payload=_payload(change, conversation),
        created_at=at.isoformat(),
        required_derivation=_manifest(change),
    )


async def _apply(ledger: IntakeLedger, change: IntakeChange) -> dict[str, str]:
    real = {wid: f"rec-{wid[:8]}" for wid in change.new_write_ids}
    await intake_store.applied_intent(
        ledger,
        intent_id=change.receipt.intent_id,
        skey=change.scope_key,
        source_id=change.source_id,
        real_ids=real,
        receipt=change.receipt,
        readiness=change.readiness,
        required_derivation=_manifest(change, records=tuple(real.values())),
    )
    return real


# ------------------------------------------------------------------------------- the ledger
async def test_intent_lifecycle_round_trips(ledger: IntakeLedger) -> None:
    change = _accept("src-1", ["one", "two"])
    intent = change.receipt.intent_id
    await _commit(ledger, change)

    overlay = await intake_store.load_overlay(
        ledger, change.scope_key, "src-1", list(change.new_write_ids)
    )
    assert overlay.get_source(change.scope_key, "src-1") is not None
    assert all(overlay.get_write(change.scope_key, w) for w in change.new_write_ids)
    assert overlay.get_receipt(intent) is not None
    assert [r["intent_id"] for r in await intake_store.pending_intents(ledger)] == [intent]
    assert await intake_store.applied_scope_keys(ledger) == []
    assert await intake_store.record_ids(ledger, change.scope_key, change.new_write_ids) == {}

    real = await _apply(ledger, change)
    row = (await intake_store.intents_by_id(ledger, [intent, "unknown"]))[intent]
    assert row["status"] == "applied" and row["apply"] is None
    assert await intake_store.pending_intents(ledger) == []
    assert await intake_store.applied_scope_keys(ledger) == [change.scope_key]
    assert await intake_store.record_ids(ledger, change.scope_key, change.new_write_ids) == real
    relinked = await intake_store.load_overlay(ledger, change.scope_key, "src-1", [])
    state = relinked.get_source(change.scope_key, "src-1")
    assert state is not None and {s.record_id for s in state.live} == set(real.values())

    ready = change.readiness.model_copy(update={"raw_search": "ready"})
    await intake_store.set_readiness(ledger, intent, ready)
    stored = (await intake_store.intents_by_id(ledger, [intent]))[intent]
    assert json.loads(stored["readiness"])["raw_search"] == "ready"


async def test_failed_intent_keeps_only_landed_prefix_and_refuses_applied_transition(
    ledger: IntakeLedger,
) -> None:
    change = _accept("failed-source", ["landed", "not written"])
    await _commit(ledger, change, conversation="failed-conversation")
    first, second = change.new_write_ids
    real = {first: "record-first"}
    readiness = change.readiness.model_copy(
        update={
            name: "failed" if change.readiness.get(name) != "unavailable" else "unavailable"
            for name in ("raw_search", "facts", "graph", "summaries", "profile")
        }
    )
    receipt = change.receipt.model_copy(
        update={"record_ids": ["record-first"], "readiness": readiness}
    )
    manifest = _manifest(change, records=("record-first",))
    await intake_store.failed_intent(
        ledger,
        intent_id=change.receipt.intent_id,
        skey=change.scope_key,
        source_id=change.source_id,
        real_ids=real,
        receipt=receipt,
        readiness=readiness,
        required_derivation=manifest,
    )
    row = (await ledger.intents_by_id([change.receipt.intent_id]))[change.receipt.intent_id]
    assert row["status"] == "failed" and row["apply"] is None
    assert await ledger.pending_intents() == []
    assert await ledger.applied_scope_keys() == [change.scope_key]
    assert (
        await ledger.discover_committed(
            scope_key=change.scope_key,
            stage="window.discovery",
            discovered_at=NOW,
            intent_ids=[change.receipt.intent_id],
        )
        == 1
    )
    assert (
        await ledger.discover_committed(
            scope_key=change.scope_key,
            stage="window.discovery",
            discovered_at=NOW,
            intent_ids=[change.receipt.intent_id],
        )
        == 0
    )
    assert (
        await ledger.activate_policy(
            scope_key=change.scope_key,
            stage="window.discovery",
            policy_revision="policy:two",
            registry_digest="registry:two",
            activated_at=NOW,
        )
        == 1
    )
    assert (
        await ledger.activate_policy(
            scope_key=change.scope_key,
            stage="window.discovery",
            policy_revision="policy:two",
            registry_digest="registry:two",
            activated_at=NOW,
        )
        == 0
    )
    assert await ledger.record_ids(change.scope_key, [first, second]) == real
    overlay = await intake_store.load_overlay(ledger, change.scope_key, change.source_id, [])
    state = overlay.get_source(change.scope_key, change.source_id)
    assert state is not None and [s.record_id for s in state.live] == ["record-first"]
    ids = await ledger.lookup_messages(NS, [f"m-1-{first[:6]}", f"m-1-{second[:6]}"])
    assert [ids[mid]["intent_status"] for mid in ids] == ["failed", "failed"]
    assert ids[f"m-1-{first[:6]}"]["record_id"] == "record-first"
    assert ids[f"m-1-{second[:6]}"]["record_id"] is None
    await intake_store.failed_intent(
        ledger,
        intent_id=change.receipt.intent_id,
        skey=change.scope_key,
        source_id=change.source_id,
        real_ids=real,
        receipt=receipt,
        readiness=readiness,
        required_derivation=manifest,
    )
    with pytest.raises(ValueError, match="only an accepted"):
        await ledger.apply_intent(
            intent_id=change.receipt.intent_id,
            scope_key=change.scope_key,
            source_id=change.source_id,
            real_ids={},
            relink_state=lambda x: x,
            receipt=receipt,
            readiness=readiness,
            required_derivation=manifest,
        )


async def test_failed_intent_without_landed_records_queues_no_discovery(
    ledger: IntakeLedger,
) -> None:
    change = _accept("failed-empty-source", ["not written"])
    await _commit(ledger, change, conversation="failed-empty-conversation")
    readiness = change.readiness.model_copy(update={"raw_search": "failed"})
    receipt = change.receipt.model_copy(update={"readiness": readiness})
    await intake_store.failed_intent(
        ledger,
        intent_id=change.receipt.intent_id,
        skey=change.scope_key,
        source_id=change.source_id,
        real_ids={},
        receipt=receipt,
        readiness=readiness,
        required_derivation=_manifest(change),
    )
    assert await ledger.pending_intents() == []
    assert (
        await ledger.discover_committed(
            scope_key=change.scope_key,
            stage="window.discovery",
            discovered_at=NOW,
            intent_ids=[change.receipt.intent_id],
        )
        == 0
    )
    assert (
        await ledger.activate_policy(
            scope_key=change.scope_key,
            stage="window.discovery",
            policy_revision="policy:two",
            registry_digest="registry:two",
            activated_at=NOW,
        )
        == 0
    )


async def test_unmapped_message_tombstone_requires_exact_namespace_message_and_write_id(
    ledger: IntakeLedger,
) -> None:
    change = _accept("inflight-erasure", ["private turn"])
    await _commit(ledger, change, conversation="inflight-conversation")
    wid = change.new_write_ids[0]
    mid = f"m-1-{wid[:6]}"
    assert await ledger.tombstone_unmapped_messages("other", [(mid, wid)]) == 0
    assert await ledger.tombstone_unmapped_messages(NS, [("wrong-message", wid)]) == 0
    assert await ledger.tombstone_unmapped_messages(NS, [(mid, "wrong-write")]) == 0
    before = (await ledger.lookup_messages(NS, [mid]))[mid]
    assert before["record_id"] is None and not before.get("erased")
    assert await ledger.tombstone_unmapped_messages(NS, [(mid, wid)]) == 1
    erased = (await ledger.lookup_messages(NS, [mid]))[mid]
    assert erased["erased"] is True
    assert erased["record_id"] is None and erased["intent_id"] is None
    assert await ledger.tombstone_unmapped_messages(NS, [(mid, wid)]) == 0

    mapped = _accept("mapped-erasure", ["mapped turn"])
    await _commit(ledger, mapped, conversation="mapped-conversation")
    mapped_wid = mapped.new_write_ids[0]
    mapped_mid = f"m-1-{mapped_wid[:6]}"
    real = await _apply(ledger, mapped)
    assert await ledger.tombstone_unmapped_messages(NS, [(mapped_mid, mapped_wid)]) == 0
    assert (await ledger.lookup_messages(NS, [mapped_mid]))[mapped_mid]["record_id"] == real[
        mapped_wid
    ]
    assert await ledger.tombstone_records([real[mapped_wid]]) == 1
    assert (await ledger.lookup_messages(NS, [mapped_mid]))[mapped_mid]["erased"] is True


async def test_an_edited_message_moves_to_its_new_record(ledger: IntakeLedger) -> None:
    change = _accept("edited", ["old text"])
    await _commit(ledger, change, conversation="edited-conversation")
    mid = f"m-1-{change.new_write_ids[0][:6]}"
    assert not await ledger.move_message(NS, mid, "new", {})  # not applied yet
    await _apply(ledger, change)
    assert not await ledger.move_message("other", mid, "new", {})
    assert await ledger.move_message(NS, mid, "new", {"message_id": mid, "updated_at": "now"})
    row = (await ledger.lookup_messages(NS, [mid]))[mid]
    assert (row["record_id"], row["updated_at"]) == ("new", "now")
    assert await ledger.tombstone_records(["new"]) == 1
    assert not await ledger.move_message(NS, mid, "newer", {})


async def test_pending_intents_are_oldest_first(ledger: IntakeLedger) -> None:
    late, early = _accept("late", ["b"]), _accept("early", ["a"])
    await _commit(ledger, late, at=NOW + timedelta(seconds=5))
    await _commit(ledger, early, at=NOW)
    order = [r["source_id"] for r in await intake_store.pending_intents(ledger)]
    assert order == ["early", "late"]


async def test_message_identity_conflict_rolls_back_everything(ledger: IntakeLedger) -> None:
    first = _accept("src-1", ["one"])
    await intake_store.commit(
        ledger,
        first,
        namespace=NS,
        apply_payload=_payload(first, "conv-1", mid="same"),
        created_at=NOW.isoformat(),
        required_derivation=_manifest(first),
    )
    second = _accept("src-2", ["two"])
    # Same public message id (the helper derives it from the write id prefix): forge it.
    payload = json.loads(_payload(second, "conv-2", mid="same"))
    payload["fresh"][0]["turn"]["_message_envelope"]["message_id"] = json.loads(
        _payload(first, "conv-1", mid="same")
    )["fresh"][0]["turn"]["_message_envelope"]["message_id"]
    with pytest.raises(ValueError, match="identity conflict"):
        await intake_store.commit(
            ledger,
            second,
            namespace=NS,
            apply_payload=json.dumps(payload),
            created_at=NOW.isoformat(),
            required_derivation=_manifest(second),
        )
    assert list(await intake_store.intents_by_id(ledger, [second.receipt.intent_id])) == []
    assert await intake_store.load_overlay(ledger, second.scope_key, "src-2", []) is not None
    assert (await intake_store.load_overlay(ledger, second.scope_key, "src-2", [])).get_source(
        second.scope_key, "src-2"
    ) is None


async def test_conversation_is_bound_to_one_session(ledger: IntakeLedger) -> None:
    first = _accept("src-1", ["one"])
    await _commit(ledger, first, conversation="conv-1")
    second = _accept("src-2", ["two"])
    payload = json.loads(_payload(second, "conv-1", mid="other"))
    payload["fresh"][0]["turn"]["_message_envelope"]["session_id"] = "session-2"
    with pytest.raises(ValueError, match="already assigned to session_id"):
        await intake_store.commit(
            ledger,
            second,
            namespace=NS,
            apply_payload=json.dumps(payload),
            created_at=NOW.isoformat(),
            required_derivation=_manifest(second),
        )


async def test_message_lookup_tombstone_and_no_reuse(ledger: IntakeLedger) -> None:
    change = _accept("src-1", ["one"])
    await _commit(ledger, change, conversation="conv-1")
    real = await _apply(ledger, change)
    mid = json.loads(_payload(change, "conv-1"))["fresh"][0]["turn"]["_message_envelope"][
        "message_id"
    ]
    found = await ledger.lookup_messages(NS, [mid, "missing"])
    assert set(found) == {mid}
    assert found[mid]["record_id"] == next(iter(real.values()))
    assert found[mid]["intent_status"] == "applied"
    assert await ledger.lookup_messages("other/ns", [mid]) == {}
    conv = await ledger.lookup_conversations(NS, ["conv-1"])
    assert conv["conv-1"]["session_id"] == "session-1"

    assert await ledger.tombstone_records(list(real.values())) == 1
    erased = (await ledger.lookup_messages(NS, [mid]))[mid]
    assert erased["erased"] is True and erased["record_id"] is None
    again = _accept("src-again", ["again"])
    payload = json.loads(_payload(again, "conv-1"))
    payload["fresh"][0]["turn"]["_message_envelope"]["message_id"] = mid
    with pytest.raises(ValueError, match="erased and cannot be reused"):
        await intake_store.commit(
            ledger,
            again,
            namespace=NS,
            apply_payload=json.dumps(payload),
            created_at=NOW.isoformat(),
            required_derivation=_manifest(again),
        )


async def test_malformed_message_identity_commits_nothing(ledger: IntakeLedger) -> None:
    change = _accept("src-1", ["one"])
    payload = json.loads(_payload(change, "conv-1"))
    del payload["fresh"][0]["turn"]["_message_envelope"]["session_id"]
    with pytest.raises(ValueError, match="message identity requires"):
        await intake_store.commit(
            ledger,
            change,
            namespace=NS,
            apply_payload=json.dumps(payload),
            created_at=NOW.isoformat(),
            required_derivation=_manifest(change),
        )
    assert await intake_store.pending_intents(ledger) == []


# ------------------------------------------------------------------------- discovery and policy
async def test_discovery_is_idempotent_and_skips_accepted(ledger: IntakeLedger) -> None:
    applied, accepted = _accept("applied", ["a"]), _accept("accepted", ["b"])
    await _commit(ledger, applied)
    await _commit(ledger, accepted, at=NOW + timedelta(seconds=1))
    await _apply(ledger, applied)
    skey = applied.scope_key
    assert (
        await intake_store.discovery_offset(ledger, applied.receipt.intent_id, "derivation") is None
    )
    assert (
        await intake_store.discovery_offset(ledger, accepted.receipt.intent_id, "derivation")
        is None
    )
    assert await discover_committed_derivations(ledger, scope_key=skey, discovered_at=NOW) == 1
    assert await intake_store.discovery_offset(ledger, applied.receipt.intent_id, "derivation") == 0
    assert (
        await intake_store.discovery_offset(ledger, accepted.receipt.intent_id, "derivation")
        is None
    )
    assert await discover_committed_derivations(ledger, scope_key=skey, discovered_at=NOW) == 0
    await _apply(ledger, accepted)
    assert await discover_committed_derivations(ledger, scope_key=skey, discovered_at=NOW) == 1
    assert (
        await intake_store.discovery_offset(ledger, accepted.receipt.intent_id, "derivation") == 1
    )


async def test_discovery_can_be_scoped_to_one_intent(ledger: IntakeLedger) -> None:
    one, two = _accept("one", ["a"]), _accept("two", ["b"])
    for change in (one, two):
        await _commit(ledger, change)
        await _apply(ledger, change)
    skey = one.scope_key
    scoped = await discover_committed_derivations(
        ledger, scope_key=skey, discovered_at=NOW, intent_ids=(two.receipt.intent_id,)
    )
    assert scoped == 1
    # the full reconciliation scan finds the one left behind, and only it
    assert await discover_committed_derivations(ledger, scope_key=skey, discovered_at=NOW) == 1


async def test_intent_without_records_is_discovered_with_no_work(ledger: IntakeLedger) -> None:
    change = _accept("empty", ["a"])
    await _commit(ledger, change)
    await intake_store.applied_intent(
        ledger,
        intent_id=change.receipt.intent_id,
        skey=change.scope_key,
        source_id=change.source_id,
        real_ids={},
        receipt=change.receipt,
        readiness=change.readiness,
        required_derivation=_manifest(change),
    )
    skey = change.scope_key
    assert await discover_committed_derivations(ledger, scope_key=skey, discovered_at=NOW) == 0
    assert await discover_committed_derivations(ledger, scope_key=skey, discovered_at=NOW) == 0


async def test_policy_activation_requeues_unfinished_once(ledger: IntakeLedger) -> None:
    change = _accept("src", ["a"])
    await _commit(ledger, change)
    await _apply(ledger, change)
    skey = change.scope_key
    await discover_committed_derivations(ledger, scope_key=skey, discovered_at=NOW)
    kwargs = {
        "scope_key": skey,
        "stage": "derivation",
        "registry_digest": "registry:two",
        "activated_at": NOW,
        "runner_quiesced": True,
    }
    with pytest.raises(ValueError, match="quiesced"):
        await activate_derivation_policy(
            ledger, **{**kwargs, "runner_quiesced": False}, policy_revision="policy:two"
        )
    assert await activate_derivation_policy(ledger, **kwargs, policy_revision="policy:two") == 1
    assert await activate_derivation_policy(ledger, **kwargs, policy_revision="policy:two") == 0
    # Returning to an earlier revision is a new effective activation. The accepted
    # manifest's revision is historical and does not suppress this replacement.
    assert await activate_derivation_policy(ledger, **kwargs, policy_revision="policy:one") == 1


# ------------------------------------------------------------------------------------ MongoDB
def test_current_records_stores_offer_the_intake_ledger() -> None:
    from memspine.providers.registry import get_registry
    from memspine.services.storage.mongodb import MongoRecordsStore
    from memspine.services.storage.sql_base import SqlStorage

    registry = get_registry("storage_backends")
    for name in ("sqlite", "postgres"):
        assert INTAKE_LEDGER_CAPABILITY in registry.get(name).declared_capabilities
    assert INTAKE_LEDGER_CAPABILITY in registry.get("mongodb").declared_capabilities
    assert callable(getattr(SqlStorage, "intake_ledger", None))
    assert callable(getattr(MongoRecordsStore, "intake_ledger", None))
    assert intake_ledger_of(object()) is None
