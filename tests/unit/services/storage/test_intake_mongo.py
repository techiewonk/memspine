"""RM-152 Mongo intake ledger: offline shape checks and gated owned-server contract."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import uuid
from collections.abc import AsyncIterator
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from memspine.clients.mongodb.driver import OperationFailure
from memspine.config.constants import DISCOVERY_NO_WORK_OFFSET
from memspine.schemas.durable.common import OwnerScope
from memspine.schemas.durable.ingestion import RequiredDerivation
from memspine.services.storage.entity_index_tables import EntityIndexRow
from memspine.services.storage.intake_mongo import MongoIntakeLedger, _id, _outbox_key
from memspine.services.storage.intake_port import IntakeLedger
from memspine.services.storage.mongodb import MongoEntityIndexStore, MongoRecordsStore
from memspine.services.storage.records_port import OutboxItem
from memspine.store.events import EventKind, MemoryEvent

MONGO_URL = os.environ.get("MEMSPINE_TEST_MONGO_URL")
NATIVE = bool(MONGO_URL and os.environ.get("MEMSPINE_TEST_MONGO_OWNED") == "1")


async def test_pinned_mongo_ledger_dispatches_to_owning_store() -> None:
    committed = object()
    owner = SimpleNamespace(_apply_pinned_intake=AsyncMock(return_value=committed))
    ledger = MongoIntakeLedger(cast(Any, owner))
    request = object()
    assert await ledger.apply_pinned_intent(request) is committed  # type: ignore[arg-type]
    owner._apply_pinned_intake.assert_awaited_once_with(request)


async def test_mongo_entity_adapter_uses_owned_mutation_handlers() -> None:
    put, delete, clear = AsyncMock(), AsyncMock(), AsyncMock()
    adapter = MongoEntityIndexStore(
        cast(Any, None),
        owned_put=put,
        owned_delete=delete,
        owned_clear=clear,
    )
    await adapter.put(())
    await adapter.delete("a", "link", key="record-1")
    await adapter.clear()
    put.assert_awaited_once_with(())
    delete.assert_awaited_once_with("a", "link", key="record-1", entity_id=None, ref=None)
    clear.assert_awaited_once_with()


async def test_bare_mongo_entity_adapter_keeps_direct_fixture_contract() -> None:
    collection = SimpleNamespace(replace_one=AsyncMock(), delete_many=AsyncMock())
    adapter = MongoEntityIndexStore(cast(Any, collection))
    row = EntityIndexRow("bare", "name", "mel", "entity-1", "", "Mel", {}, 1)
    await adapter.put((row,))
    await adapter.delete("bare", "name", key="mel")
    await adapter.clear()
    collection.replace_one.assert_awaited_once()
    assert collection.delete_many.await_count == 2


def test_mongo_production_entity_adapter_is_bound_to_owner_handlers() -> None:
    owner = object.__new__(MongoRecordsStore)
    collection = SimpleNamespace()
    owner._c = lambda _name: cast(Any, collection)  # type: ignore[method-assign]
    adapter = owner.entity_index_store()
    assert adapter._owned_put is not None and adapter._owned_put.__self__ is owner
    assert adapter._owned_delete is not None and adapter._owned_delete.__self__ is owner
    assert adapter._owned_clear is not None and adapter._owned_clear.__self__ is owner


def _launcher() -> Any:
    selected = os.environ.get("MEMSPINE_TEST_OWNED_STACK_ROOT")
    root = Path(selected) if selected else Path(__file__).resolve().parents[4]
    if not root.is_absolute() or not root.is_dir():
        raise RuntimeError("owned stack root is not an existing absolute directory")
    root = root.resolve(strict=True)
    path = root / "scripts" / "local_services.py"
    if not path.is_file():
        raise RuntimeError("owned stack root has no local services launcher")
    spec = importlib.util.spec_from_file_location("local_services", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if Path(module.ROOT).resolve(strict=True) != root:
        raise RuntimeError("owned stack launcher root differs from selected root")
    return module


def _verify_owned(expected: tuple[str, str, int] | None = None) -> tuple[str, str, int]:
    launcher = _launcher()
    state = launcher.load_state()
    if state is None:
        pytest.skip("owned RM-136 MongoDB stack is absent")
    project, owner = str(state["project"]), str(state["owner"])
    port = launcher.ports_for(state)["MONGO"]
    identity = project, owner, port
    if expected is not None and identity != expected:
        raise RuntimeError("owned MongoDB target changed during test")
    ids = launcher.run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--filter",
            "label=com.docker.compose.service=mongo",
            "--format",
            "{{.ID}}",
        ]
    ).stdout.split()
    if len(ids) != 1:
        raise RuntimeError("owned MongoDB container is missing or ambiguous")
    inspected = (
        launcher.run(
            [
                "docker",
                "inspect",
                "--format",
                '{{index .Config.Labels "com.docker.compose.project"}}|'
                '{{index .Config.Labels "com.docker.compose.service"}}|'
                '{{index .Config.Labels "memspine.rm136.owner"}}|'
                "{{.State.Status}}|{{json .NetworkSettings.Ports}}",
                ids[0],
            ]
        )
        .stdout.strip()
        .split("|", 4)
    )
    if len(inspected) != 5 or inspected[:4] != [project, "mongo", owner, "running"]:
        raise RuntimeError("owned MongoDB container identity/status mismatch")
    if json.loads(inspected[4]).get("27017/tcp") != [
        {"HostIp": "127.0.0.1", "HostPort": str(port)}
    ]:
        raise RuntimeError("owned MongoDB port is not the expected loopback target")
    if f"mongodb://127.0.0.1:{port}/?directConnection=true&replicaSet=rs0" != MONGO_URL:
        raise RuntimeError("MongoDB test URL differs from the owned stack")
    return identity


@pytest.fixture
async def native_ledger() -> AsyncIterator[MongoIntakeLedger]:
    if not NATIVE:
        pytest.skip("RM-152 native tests require explicit owned MongoDB env")
    from pymongo import AsyncMongoClient

    from memspine.clients.mongodb import MongoConnector, MongoSpec
    from memspine.services.storage.mongodb import MongoRecordsStore

    owned = _verify_owned()
    name = f"rm152_intake_{uuid.uuid4().hex[:12]}"
    assert MONGO_URL is not None
    connector = MongoConnector(MongoSpec(MONGO_URL, database=name))
    await connector.open()
    store = MongoRecordsStore(connector)
    await store.start()
    try:
        ledger = MongoIntakeLedger(store)
        await ledger.ensure_schema()
        yield ledger
    finally:
        await store.stop()
        await connector.close()
        _verify_owned(owned)
        admin: AsyncMongoClient[dict[str, object]] = AsyncMongoClient(MONGO_URL)
        await admin.drop_database(name)
        await admin.close()


def test_full_port_shape_and_unambiguous_keys() -> None:
    class Borrowed:
        pass

    ledger = MongoIntakeLedger(Borrowed())  # type: ignore[arg-type]
    assert isinstance(ledger, IntakeLedger)
    assert _id(scope_key="a|b", source_id="c") != _id(scope_key="a", source_id="b|c")
    assert _outbox_key(OwnerScope(tenant="t", owner="o"), "derivation") == {
        "outbox": True,
        "tenant": "t",
        "owner": "o",
        "owner_kind": "user",
        "stage": "derivation",
    }


async def test_discovery_reserves_the_shared_writer_key_before_item_access() -> None:
    class Borrowed:
        def __init__(self) -> None:
            self.collections: dict[str, Any] = {
                "counters": type("Counters", (), {"update_one": AsyncMock()})()
            }

        def _c(self, name: str) -> Any:
            return self.collections[name]

    store = Borrowed()
    ledger = MongoIntakeLedger(store)  # type: ignore[arg-type]
    scope = OwnerScope(tenant="tenant", owner="owner")
    await ledger._reserve_outbox_fence(object(), scope, "window")  # type: ignore[arg-type]
    call = store.collections["counters"].update_one.await_args
    assert call.args[0]["_id"] == {
        "outbox_fence": True,
        "tenant": "tenant",
        "owner": "owner",
        "owner_kind": "user",
        "stage": "window",
    }
    assert call.kwargs["session"] is not None


@pytest.mark.parametrize("transition", ["accept", "apply", "fail"])
async def test_canonical_transition_reserves_graph_then_records(
    transition: str,
) -> None:
    class StopAfterGuards(Exception):
        pass

    class JsonValue:
        def model_dump_json(self) -> str:
            return "{}"

    class Borrowed:
        def __init__(self) -> None:
            self.order: list[str] = []
            self.intent = type("Intent", (), {"find_one": AsyncMock(return_value=None)})()

        def _c(self, name: str) -> Any:
            assert name == "intake_intent"
            return self.intent

        async def _transaction(self, body: Any) -> Any:
            return await body(object())

        async def _graph_source_guard(self, session: Any) -> None:
            self.order.append("graph")

        async def _records_guard(self, session: Any) -> None:
            self.order.append("records")
            raise StopAfterGuards

    store = Borrowed()
    ledger = MongoIntakeLedger(store)  # type: ignore[arg-type]
    value: Any = JsonValue()
    with pytest.raises(StopAfterGuards):
        if transition == "accept":
            await ledger.record_intent(
                scope_key="scope",
                source_id="source",
                merge_state=lambda _: "state",
                new_writes=(),
                intent_id="intent",
                namespace="namespace",
                receipt=value,
                readiness=value,
                required_derivation=value,
                apply_payload="{}",
                created_at="2026-11-16T00:00:00+00:00",
                messages=(),
            )
        else:
            method = ledger.apply_intent if transition == "apply" else ledger.fail_intent
            await method(
                intent_id="intent",
                scope_key="scope",
                source_id="source",
                real_ids={},
                relink_state=lambda state: state,
                receipt=value,
                readiness=value,
                required_derivation=value,
            )
    assert store.order == ["graph", "records"]


@pytest.mark.parametrize("has_records", [False, True])
@pytest.mark.parametrize("active_policy", [False, True])
async def test_synthetic_discovery_is_atomic_and_reconciles_no_work(
    has_records: bool,
    active_policy: bool,
) -> None:
    now = datetime(2026, 11, 16, tzinfo=UTC)
    manifest = RequiredDerivation(
        intent_id="intent-1",
        namespace="ns/a",
        scope=OwnerScope(tenant="tenant", owner="owner"),
        source_id="source-1",
        source_version=1,
        source_write_ids=("write-1",),
        source_record_ids=("record-1",) if has_records else (),
        required_layers=("raw_store", "facts"),
        policy_revision="policy:one",
        registry_digest="registry:one",
        activated_at=now,
    )

    class Cursor:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self.rows = rows

        def __aiter__(self) -> Any:
            async def rows() -> AsyncIterator[dict[str, Any]]:
                for row in self.rows:
                    yield row

            return rows()

    class Collection:
        def __init__(self, store: FakeStore, name: str) -> None:
            self.store, self.name = store, name

        async def find_one_and_update(self, query: Any, update: Any, **_: Any) -> Any:
            key = tuple(query["_id"].items())
            prior = deepcopy(self.store.rows[self.name].get(key))
            self.store.rows[self.name][key] = {
                **query["_id"],
                **(prior or {}),
                "guard_revision": (prior or {}).get("guard_revision", 0) + 1,
            }
            return prior

        def find(self, query: Any, **_: Any) -> Cursor:
            return Cursor(
                [
                    row
                    for row in self.store.rows[self.name].values()
                    if row.get("scope_key") == query.get("scope_key")
                    and row.get("status") in query["status"]["$in"]
                ]
            )

        async def find_one(self, query: Any, *_: Any, **__: Any) -> Any:
            return self.store.rows[self.name].get(tuple(query["_id"].items()))

        async def insert_one(self, row: dict[str, Any], **_: Any) -> None:
            identity = row["_id"] if "_id" in row else {"offset": row["offset"]}
            key = tuple(identity.items())
            self.store.rows[self.name][key] = deepcopy(row)

        async def update_one(self, query: Any, update: Any, **_: Any) -> None:
            key = tuple(query["_id"].items())
            old = self.store.rows[self.name].get(key, {})
            self.store.rows[self.name][key] = {
                **old,
                "revision": old.get("revision", 0) + update["$inc"]["revision"],
            }

    class FakeStore:
        def __init__(self) -> None:
            self.rows: dict[str, dict[Any, dict[str, Any]]] = {
                name: {}
                for name in (
                    "intake_derivation_policy",
                    "intake_intent",
                    "intake_derivation_discovery",
                    "outbox",
                    "counters",
                )
            }
            self.rows["intake_intent"]["intent-1"] = {
                "intent_id": "intent-1",
                "scope_key": "scope-1",
                "status": "applied",
                "required_derivation": manifest.model_dump_json(),
                "created_at": now.isoformat(),
            }

        def _c(self, name: str) -> Collection:
            return Collection(self, name)

        async def _next(self, key: Any, session: Any) -> int:
            self.rows["counters"]["offset"] = {
                "value": self.rows["counters"].get("offset", {}).get("value", 0) + 1
            }
            return int(self.rows["counters"]["offset"]["value"])

        async def _transaction(self, body: Any) -> Any:
            before = deepcopy(self.rows)
            try:
                return await body(object())
            except BaseException:
                self.rows = before
                raise

    store = FakeStore()
    if active_policy:
        store.rows["intake_derivation_policy"][
            tuple(_id(scope_key="scope-1", stage="derivation").items())
        ] = {
            "scope_key": "scope-1",
            "stage": "derivation",
            "policy_revision": "policy:two",
            "registry_digest": "registry:two",
            "activated_at": now.isoformat(),
        }
    ledger = MongoIntakeLedger(store)  # type: ignore[arg-type]
    assert await ledger.discovery_offset("intent-1", "derivation") is None
    if has_records:
        with pytest.raises(RuntimeError, match="after insert"):
            await ledger.discover_committed(
                scope_key="scope-1",
                stage="derivation",
                discovered_at=now,
                fault=lambda _: (_ for _ in ()).throw(RuntimeError("after insert")),
            )
        assert store.rows["outbox"] == {}
        assert store.rows["intake_derivation_discovery"] == {}
    assert await ledger.discover_committed(
        scope_key="scope-1", stage="derivation", discovered_at=now
    ) == int(has_records)
    assert (
        await ledger.discover_committed(scope_key="scope-1", stage="derivation", discovered_at=now)
        == 0
    )
    discovered = next(iter(store.rows["intake_derivation_discovery"].values()))
    assert discovered["item_offset"] == (0 if has_records else DISCOVERY_NO_WORK_OFFSET)
    assert await ledger.discovery_offset("intent-1", "derivation") == discovered["item_offset"]
    assert len(store.rows["outbox"]) == int(has_records)
    if has_records:
        queued = json.loads(next(iter(store.rows["outbox"].values()))["payload"])
        assert queued["manifest"]["policy_revision"] == (
            "policy:two" if active_policy else "policy:one"
        )
    discovered["item_offset"] = True
    with pytest.raises(ValueError, match="invalid persisted"):
        await ledger.discovery_offset("intent-1", "derivation")


# Reuse the existing cross-provider semantic cases in fresh, individually owned databases.
# The native suite is prepared here; execution requires the explicit root release gate.
_CONFORMANCE_CASES = (
    "test_intent_lifecycle_round_trips",
    "test_failed_intent_keeps_only_landed_prefix_and_refuses_applied_transition",
    "test_failed_intent_without_landed_records_queues_no_discovery",
    "test_unmapped_message_tombstone_requires_exact_namespace_message_and_write_id",
    "test_pending_intents_are_oldest_first",
    "test_message_identity_conflict_rolls_back_everything",
    "test_conversation_is_bound_to_one_session",
    "test_message_lookup_tombstone_and_no_reuse",
    "test_malformed_message_identity_commits_nothing",
    "test_discovery_is_idempotent_and_skips_accepted",
    "test_discovery_can_be_scoped_to_one_intent",
    "test_intent_without_records_is_discovered_with_no_work",
    "test_policy_activation_requeues_unfinished_once",
)


@pytest.mark.parametrize("case", _CONFORMANCE_CASES)
async def test_owned_conformance(native_ledger: MongoIntakeLedger, case: str) -> None:
    path = Path(__file__).with_name("test_intake_ledger_conformance.py")
    spec = importlib.util.spec_from_file_location("rm152_intake_conformance", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    await getattr(module, case)(native_ledger)


@pytest.mark.skipif(not NATIVE, reason="RM-152 native tests require explicit owned MongoDB env")
async def test_owned_two_client_source_accept_serializes(native_ledger: MongoIntakeLedger) -> None:
    from memspine.clients.mongodb import MongoConnector, MongoSpec
    from memspine.services.storage.mongodb import MongoRecordsStore

    assert MONGO_URL is not None
    connector = MongoConnector(MongoSpec(MONGO_URL, database=native_ledger._store._db.name))
    await connector.open()
    second_store = MongoRecordsStore(connector)
    await second_store.start()
    second = MongoIntakeLedger(second_store)
    path = Path(__file__).with_name("test_intake_ledger_conformance.py")
    spec = importlib.util.spec_from_file_location("rm152_intake_conformance_race", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    one, two = module._accept("same-source", ["one"]), module._accept("same-source", ["two"])

    async def accept(ledger: MongoIntakeLedger, change: Any, marker: str) -> None:
        await ledger.record_intent(
            scope_key=change.scope_key,
            source_id="same-source",
            merge_state=lambda previous: (previous or "") + marker,
            new_writes=(),
            intent_id=change.receipt.intent_id,
            namespace=module.NS,
            receipt=change.receipt,
            readiness=change.readiness,
            required_derivation=module._manifest(change),
            apply_payload="{}",
            created_at=module.NOW.isoformat(),
            messages=(),
        )

    try:
        await asyncio.gather(accept(native_ledger, one, "x"), accept(second, two, "y"))
        state = await native_ledger._store._c("intake_source").find_one(
            {"_id": _id(scope_key=one.scope_key, source_id="same-source")}
        )
        assert state is not None and state["state"] in {"xy", "yx"}
        assert (
            len(await native_ledger.intents_by_id([one.receipt.intent_id, two.receipt.intent_id]))
            == 2
        )
    finally:
        await second_store.stop()
        await connector.close()


@pytest.mark.skipif(not NATIVE, reason="RM-152 native tests require explicit owned MongoDB env")
async def test_owned_accept_reconciles_committed_lost_response(
    native_ledger: MongoIntakeLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = Path(__file__).with_name("test_intake_ledger_conformance.py")
    spec = importlib.util.spec_from_file_location("rm152_intake_conformance_commit", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    change = module._accept("lost-response", ["one"])
    original = native_ledger._store._transaction

    async def commit_then_lose(body: Any) -> Any:
        await original(body)
        raise OperationFailure("commit response lost")

    with monkeypatch.context() as patch:
        patch.setattr(native_ledger._store, "_transaction", commit_then_lose)
        await module._commit(native_ledger, change)
    assert list(await native_ledger.intents_by_id([change.receipt.intent_id])) == [
        change.receipt.intent_id
    ]


@pytest.mark.skipif(not NATIVE, reason="RM-152 native tests require explicit owned MongoDB env")
async def test_owned_discovery_fault_rolls_back_item_and_pointer(
    native_ledger: MongoIntakeLedger,
) -> None:
    path = Path(__file__).with_name("test_intake_ledger_conformance.py")
    spec = importlib.util.spec_from_file_location("rm152_intake_conformance_fault", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    change = module._accept("discovery-fault", ["one"])
    await module._commit(native_ledger, change)
    await module._apply(native_ledger, change)

    def fail_after_insert(point: str) -> None:
        assert point == "after_outbox_insert"
        raise RuntimeError("injected post-insert fault")

    with pytest.raises(RuntimeError, match="post-insert fault"):
        await native_ledger.discover_committed(
            scope_key=change.scope_key,
            stage="derivation",
            discovered_at=module.NOW,
            fault=fail_after_insert,
            intent_ids=(change.receipt.intent_id,),
        )
    assert await native_ledger._store._c("outbox").count_documents({}) == 0
    assert await native_ledger._store._c("intake_derivation_discovery").count_documents({}) == 0
    assert (
        await native_ledger.discover_committed(
            scope_key=change.scope_key,
            stage="derivation",
            discovered_at=module.NOW,
            intent_ids=(change.receipt.intent_id,),
        )
        == 1
    )
    items = await native_ledger._store.outbox_items(
        OwnerScope(tenant="tenant", owner="user"), "derivation"
    )
    assert len(items) == 1 and items[0][0] == 0
    assert items[0][1]["kind"] == "required_derivation"


@pytest.mark.skipif(not NATIVE, reason="RM-152 native tests require explicit owned MongoDB env")
async def test_owned_accept_retry_cannot_resurrect_erased_message(
    native_ledger: MongoIntakeLedger,
) -> None:
    path = Path(__file__).with_name("test_intake_ledger_conformance.py")
    spec = importlib.util.spec_from_file_location("rm152_intake_conformance_erasure", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    change = module._accept("erase-race", ["private"])
    await module._commit(native_ledger, change, conversation="erase-conversation")
    write_id = change.new_write_ids[0]
    message_id = f"m-1-{write_id[:6]}"
    retried, erased = await asyncio.gather(
        module._commit(native_ledger, change, conversation="erase-conversation"),
        native_ledger.tombstone_unmapped_messages(module.NS, [(message_id, write_id)]),
    )
    assert retried is None and erased == 1
    found = await native_ledger.lookup_messages(module.NS, [message_id])
    assert found[message_id]["erased"] is True
    assert found[message_id]["record_id"] is None


@pytest.mark.skipif(not NATIVE, reason="RM-152 native tests require explicit owned MongoDB env")
async def test_owned_discovery_append_policy_race_has_current_contiguous_items(
    native_ledger: MongoIntakeLedger,
) -> None:
    path = Path(__file__).with_name("test_intake_ledger_conformance.py")
    spec = importlib.util.spec_from_file_location("rm152_intake_conformance_policy_race", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    change = module._accept("policy-race", ["one"])
    await module._commit(native_ledger, change)
    await module._apply(native_ledger, change)
    scope = OwnerScope(tenant="tenant", owner="user")
    await asyncio.gather(
        native_ledger.discover_committed(
            scope_key=change.scope_key,
            stage="derivation",
            discovered_at=module.NOW,
        ),
        native_ledger._store.append_with_outbox(
            MemoryEvent(
                kind=EventKind.MARKER,
                namespace=module.NS,
                payload={"marker": "parallel-outbox-item"},
            ),
            [OutboxItem(scope, "derivation", {"kind": "parallel"})],
        ),
        native_ledger.activate_policy(
            scope_key=change.scope_key,
            stage="derivation",
            policy_revision="policy:two",
            registry_digest="registry:two",
            activated_at=module.NOW,
        ),
    )
    items = await native_ledger._store.outbox_items(scope, "derivation")
    assert [offset for offset, _ in items] == list(range(len(items)))
    pointer = await native_ledger._store._c("intake_derivation_discovery").find_one(
        {"_id": _id(intent_id=change.receipt.intent_id, stage="derivation")}
    )
    assert pointer is not None
    current = next(payload for offset, payload in items if offset == pointer["item_offset"])
    assert current["manifest"]["policy_revision"] == "policy:two"
    assert current["manifest"]["registry_digest"] == "registry:two"
