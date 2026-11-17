"""Controlled public and worker admission during SQLite in-place rebuild."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from uuid import uuid4

import pytest

from memspine import Engine
from memspine.exceptions import ConfigError
from memspine.ingest import write as ingest_write
from memspine.schemas.durable.common import SourceRef
from memspine.services.storage.maintenance_admission import _CURRENT
from memspine.services.storage.provider_graph_route_sql import InplaceRebuildBusy
from memspine.services.storage.provider_maintenance_sql import MaintenanceBusy
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.records import SourceInfo


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_kind", ["read", "mutation"])
@pytest.mark.parametrize("second_engine", [False, True])
async def test_old_holder_survives_two_cancelled_drains_and_forks_under_third(
    tmp_path, monkeypatch, parent_kind, second_engine
):
    path = tmp_path / "repeated-drain.sqlite"

    def make_engine():
        return Engine(
            template="core",
            dotenv_path=None,
            storage={"records": {"provider": "sqlite", "settings": {"path": str(path)}}},
            model={"embedding": {"provider": "hash", "settings": {}}},
            memories={"semantic": {"enabled": True}, "associative": {"enabled": True}},
        )

    rebuilder = make_engine()
    await rebuilder.start()
    await rebuilder.write("Original durable record")
    caller = make_engine() if second_engine else rebuilder
    if second_engine:
        await caller.start()
    entered, spawn, parent_body_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    results = []

    async def child():
        if parent_kind == "read":
            results.append(len(await caller.list_records()))
        else:
            results.append((await caller.write("Child after repeated drains")).content)

    async def parent():
        async with caller._operation_hold(parent_kind):
            entered.set()
            await spawn.wait()
            await asyncio.wait_for(asyncio.create_task(child()), 10)
            parent_body_done.set()

    parent_task = asyncio.create_task(parent())
    rebuild = new = None
    release_reset = asyncio.Event()
    try:
        await asyncio.wait_for(entered.wait(), 10)
        port = rebuilder._maintenance_gate.port
        initial = await port.snapshot(rebuilder._provider_owner_id)
        original_begin = port.begin
        fences = asyncio.Queue()

        async def signalled_begin(*args, **kwargs):
            token = await original_begin(*args, **kwargs)
            fences.put_nowait(token)
            return token

        monkeypatch.setattr(port, "begin", signalled_begin)
        projector = next(p for p in rebuilder._projectors if p.name == "records")
        original_reset = projector.reset
        reset_done = asyncio.Event()

        async def paused_reset():
            assert parent_body_done.is_set()
            await original_reset()
            reset_done.set()
            await release_reset.wait()

        monkeypatch.setattr(projector, "reset", paused_reset)
        for index in (1, 2):
            aborted = asyncio.create_task(rebuilder.rebuild())
            await asyncio.wait_for(fences.get(), 10)
            assert not reset_done.is_set()
            aborted.cancel()
            with pytest.raises(asyncio.CancelledError):
                await aborted
            row = await port.snapshot(rebuilder._provider_owner_id)
            assert row["state"] == "open"
            assert row["epoch"] == initial["epoch"] + index
            assert await port.live_holders(rebuilder._provider_owner_id) == 1
        rebuild = asyncio.create_task(rebuilder.rebuild())
        await asyncio.wait_for(fences.get(), 10)
        row = await port.snapshot(rebuilder._provider_owner_id)
        assert row["state"] == "exclusive"
        assert row["epoch"] == initial["epoch"] + 3
        spawn.set()
        await asyncio.wait_for(parent_task, 10)
        assert results == ([1] if parent_kind == "read" else ["Child after repeated drains"])
        await asyncio.wait_for(reset_done.wait(), 10)
        new = asyncio.create_task(caller.list_records())
        await asyncio.sleep(0)
        assert not new.done()
        release_reset.set()
        assert len(await asyncio.wait_for(new, 10)) == (1 if parent_kind == "read" else 2)
        await asyncio.wait_for(rebuild, 10)
        assert await port.live_holders(rebuilder._provider_owner_id) == 0
    finally:
        spawn.set()
        release_reset.set()
        await asyncio.gather(
            parent_task, *(task for task in (rebuild, new) if task), return_exceptions=True
        )
        if second_engine:
            await caller.stop()
        await rebuilder.stop()


@pytest.mark.asyncio
async def test_mutation_fork_requires_live_exact_parent_during_exclusive(tmp_path):
    eng = Engine(
        template="core",
        dotenv_path=None,
        storage={
            "records": {"provider": "sqlite", "settings": {"path": str(tmp_path / "fork.sqlite")}}
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"semantic": {"enabled": True}, "associative": {"enabled": True}},
    )
    await eng.start()
    port = eng._maintenance_gate.port
    parent = await port.enter(
        eng._provider_owner_id,
        kind="mutation",
        holder_id=uuid4().hex,
        owner_nonce=uuid4().hex,
    )
    coordinator = await port.begin(
        eng._provider_owner_id, holder_id=uuid4().hex, owner_nonce=uuid4().hex
    )
    child = None
    try:
        child = await port.fork_mutation(parent, holder_id=uuid4().hex, owner_nonce=uuid4().hex)
        assert await port.live_holders(eng._provider_owner_id) == 3
        with pytest.raises(MaintenanceBusy):
            await port.enter(
                eng._provider_owner_id,
                kind="mutation",
                holder_id=uuid4().hex,
                owner_nonce=uuid4().hex,
            )
        for fake in (
            replace(parent, holder_id="missing-holder"),
            replace(parent, owner_nonce="foreign-owner"),
            replace(parent, epoch=coordinator.epoch),
            replace(parent, kind="read"),
            coordinator,
        ):
            with pytest.raises(ConfigError):
                await port.fork_mutation(fake, holder_id=uuid4().hex, owner_nonce=uuid4().hex)
        assert await port.live_holders(eng._provider_owner_id) == 3
    finally:
        if child is not None:
            await port.exit(child)
        await port.exit(parent)
        await port.exit(coordinator)
        await port.end(coordinator, success=False)
        await eng.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_kind", ["read", "mutation"])
@pytest.mark.parametrize("second_engine", [False, True])
@pytest.mark.parametrize("child_route", ["public", "direct_worker"])
async def test_child_mutation_during_exclusive_never_waits_on_parent(
    tmp_path, monkeypatch, parent_kind, second_engine, child_route
):
    path = tmp_path / "child-mutation.sqlite"

    def make_engine():
        return Engine(
            template="core",
            dotenv_path=None,
            storage={"records": {"provider": "sqlite", "settings": {"path": str(path)}}},
            model={"embedding": {"provider": "hash", "settings": {}}},
            memories={"semantic": {"enabled": True}, "associative": {"enabled": True}},
        )

    rebuilder = make_engine()
    await rebuilder.start()
    await rebuilder.write("Original durable record")
    caller = make_engine() if second_engine else rebuilder
    if second_engine:
        await caller.start()
    entered, spawn, parent_body_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    child_outcome = []

    def deposit(content):
        return (
            caller.write(content)
            if child_route == "public"
            else ingest_write.write(caller, content)
        )

    async def child():
        if parent_kind == "read":
            with pytest.raises(MaintenanceBusy):
                await deposit("Forbidden read upgrade")
            child_outcome.append("rejected")
        else:
            written = await deposit("Child wrote through old mutation holder")
            child_outcome.append(written.content)

    async def parent():
        async with caller._operation_hold(parent_kind):
            entered.set()
            await spawn.wait()
            await asyncio.wait_for(asyncio.create_task(child()), 10)
            parent_body_done.set()

    parent_task = asyncio.create_task(parent())
    rebuild = new = None
    release_reset = asyncio.Event()
    try:
        await asyncio.wait_for(entered.wait(), 10)
        port = rebuilder._maintenance_gate.port
        original_begin = port.begin
        exclusive = asyncio.Event()

        async def signalled_begin(*args, **kwargs):
            token = await original_begin(*args, **kwargs)
            exclusive.set()
            return token

        monkeypatch.setattr(port, "begin", signalled_begin)
        projector = next(p for p in rebuilder._projectors if p.name == "records")
        original_reset = projector.reset
        reset_done = asyncio.Event()

        async def paused_reset():
            assert parent_body_done.is_set()
            await original_reset()
            reset_done.set()
            await release_reset.wait()

        monkeypatch.setattr(projector, "reset", paused_reset)
        rebuild = asyncio.create_task(rebuilder.rebuild())
        await asyncio.wait_for(exclusive.wait(), 10)
        spawn.set()
        await asyncio.wait_for(parent_task, 10)
        assert child_outcome == (
            ["rejected"] if parent_kind == "read" else ["Child wrote through old mutation holder"]
        )
        await asyncio.wait_for(reset_done.wait(), 10)
        new = asyncio.create_task(caller.list_records())
        await asyncio.sleep(0)
        assert not new.done()
        release_reset.set()
        records = await asyncio.wait_for(new, 10)
        assert len(records) == (1 if parent_kind == "read" else 2)
        await asyncio.wait_for(rebuild, 10)
        assert await port.live_holders(rebuilder._provider_owner_id) == 0
    finally:
        spawn.set()
        release_reset.set()
        await asyncio.gather(
            parent_task, *(task for task in (rebuild, new) if task), return_exceptions=True
        )
        if second_engine:
            await caller.stop()
        await rebuilder.stop()


@pytest.mark.asyncio
async def test_child_mutation_forks_while_open_and_releases(tmp_path):
    eng = Engine(
        template="core",
        dotenv_path=None,
        storage={
            "records": {"provider": "sqlite", "settings": {"path": str(tmp_path / "open.sqlite")}}
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"semantic": {"enabled": True}, "associative": {"enabled": True}},
    )
    await eng.start()
    try:
        async with eng._operation_hold("mutation"):
            written = await asyncio.wait_for(asyncio.create_task(eng.write("Open child write")), 10)
            assert written.content == "Open child write"
        assert len(await eng.list_records()) == 1
        assert await eng._maintenance_gate.port.live_holders(eng._provider_owner_id) == 0
    finally:
        await eng.stop()


@pytest.mark.asyncio
async def test_cancel_forked_child_mutation_twice_drains_all_holders(tmp_path, monkeypatch):
    eng = Engine(
        template="core",
        dotenv_path=None,
        storage={
            "records": {"provider": "sqlite", "settings": {"path": str(tmp_path / "cancel.sqlite")}}
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"semantic": {"enabled": True}, "associative": {"enabled": True}},
    )
    await eng.start()
    await eng.write("Original durable record")
    entered, spawn, child_entered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    child_task = None

    async def child():
        async with eng._operation_hold("mutation"):
            child_entered.set()
            await asyncio.Event().wait()

    async def parent():
        nonlocal child_task
        async with eng._operation_hold("mutation"):
            entered.set()
            await spawn.wait()
            child_task = asyncio.create_task(child())
            await child_entered.wait()
            child_task.cancel()
            child_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await child_task

    parent_task = asyncio.create_task(parent())
    rebuild = None
    try:
        await asyncio.wait_for(entered.wait(), 10)
        port = eng._maintenance_gate.port
        original_begin = port.begin
        exclusive = asyncio.Event()

        async def signalled_begin(*args, **kwargs):
            token = await original_begin(*args, **kwargs)
            exclusive.set()
            return token

        monkeypatch.setattr(port, "begin", signalled_begin)
        rebuild = asyncio.create_task(eng.rebuild())
        await asyncio.wait_for(exclusive.wait(), 10)
        spawn.set()
        await asyncio.wait_for(parent_task, 10)
        await asyncio.wait_for(rebuild, 10)
        assert child_task is not None and child_task.cancelled()
        assert await port.live_holders(eng._provider_owner_id) == 0
        assert len(await eng.list_records()) == 1
    finally:
        spawn.set()
        await asyncio.gather(
            parent_task, *(task for task in (rebuild,) if task), return_exceptions=True
        )
        await eng.stop()


@pytest.mark.asyncio
async def test_graph_enter_exclusive_requires_exact_old_durable_holder(tmp_path):
    eng = Engine(
        template="core",
        dotenv_path=None,
        storage={
            "records": {"provider": "sqlite", "settings": {"path": str(tmp_path / "exact.sqlite")}}
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"semantic": {"enabled": True}, "associative": {"enabled": True}},
    )
    await eng.start()
    route = eng._graph_route
    graph_port = eng._graph_gate.port
    maintenance_port = eng._maintenance_gate.port

    async def enter(kind):
        return await graph_port.enter(
            route.deployment_id,
            route.generation_id,
            route.epoch,
            kind=kind,
            holder_id=uuid4().hex,
            owner_nonce=uuid4().hex,
        )

    try:
        async with eng._maintenance_gate.hold("read") as old:
            coordinator = await maintenance_port.begin(
                eng._provider_owner_id, holder_id=uuid4().hex, owner_nonce=uuid4().hex
            )
            try:
                valid = await enter("read")
                await graph_port.exit(valid)
                for fake in (
                    None,
                    replace(old, holder_id="missing-holder"),
                    replace(old, owner_nonce="foreign-owner"),
                    replace(old, epoch=coordinator.epoch),
                ):
                    reset = _CURRENT.set(fake)
                    try:
                        with pytest.raises(InplaceRebuildBusy):
                            await enter("read")
                    finally:
                        _CURRENT.reset(reset)
                with pytest.raises(InplaceRebuildBusy):
                    await enter("mutation")
            finally:
                await maintenance_port.exit(coordinator)
                await maintenance_port.end(coordinator, success=False)
    finally:
        await eng.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("old_kind", ["read", "mutation"])
@pytest.mark.parametrize("second_engine", [False, True])
async def test_admitted_operation_crosses_graph_enter_during_exclusive_drain(
    tmp_path, monkeypatch, old_kind, second_engine
):
    path = tmp_path / "graph-enter.sqlite"

    def make_engine():
        return Engine(
            template="core",
            dotenv_path=None,
            storage={"records": {"provider": "sqlite", "settings": {"path": str(path)}}},
            model={"embedding": {"provider": "hash", "settings": {}}},
            memories={"semantic": {"enabled": True}, "associative": {"enabled": True}},
        )

    rebuilder = make_engine()
    await rebuilder.start()
    await rebuilder.write("The first durable record")
    caller = make_engine() if second_engine else rebuilder
    if second_engine:
        await caller.start()
    graph_port = caller._graph_gate.port
    original_enter = graph_port.enter
    enter_started, release_enter = asyncio.Event(), asyncio.Event()

    async def held_enter(*args, **kwargs):
        if kwargs.get("kind") == old_kind and not enter_started.is_set():
            enter_started.set()
            await release_enter.wait()
        return await original_enter(*args, **kwargs)

    monkeypatch.setattr(graph_port, "enter", held_enter)
    maintenance_port = rebuilder._maintenance_gate.port
    original_begin = maintenance_port.begin
    exclusive = asyncio.Event()

    async def signalled_begin(*args, **kwargs):
        token = await original_begin(*args, **kwargs)
        exclusive.set()
        return token

    monkeypatch.setattr(maintenance_port, "begin", signalled_begin)
    old_body_done = asyncio.Event()
    if old_kind == "read":
        original_body = caller._require_started().list_records

        async def completed_read(*args, **kwargs):
            result = await original_body(*args, **kwargs)
            old_body_done.set()
            return result

        monkeypatch.setattr(caller._require_started(), "list_records", completed_read)
    else:
        original_body = caller._write_locked_ex

        async def completed_write(*args, **kwargs):
            result = await original_body(*args, **kwargs)
            old_body_done.set()
            return result

        monkeypatch.setattr(caller, "_write_locked_ex", completed_write)
    projector = next(p for p in rebuilder._projectors if p.name == "records")
    original_reset = projector.reset
    reset_done, release_reset = asyncio.Event(), asyncio.Event()

    async def paused_reset():
        assert old_body_done.is_set(), (
            "reset began before the admitted operation assembled its result"
        )
        await original_reset()
        reset_done.set()
        await release_reset.wait()

    monkeypatch.setattr(projector, "reset", paused_reset)
    old = asyncio.create_task(
        caller.list_records() if old_kind == "read" else caller.write("The second durable record")
    )
    rebuild = new = None
    try:
        await asyncio.wait_for(enter_started.wait(), 10)
        assert await maintenance_port.live_holders(rebuilder._provider_owner_id) == 1
        rebuild = asyncio.create_task(rebuilder.rebuild())
        await asyncio.wait_for(exclusive.wait(), 10)
        assert not reset_done.is_set()
        release_enter.set()
        old_result = await asyncio.wait_for(old, 10)
        if old_kind == "read":
            assert len(old_result) == 1
        else:
            assert old_result.content == "The second durable record"
        await asyncio.wait_for(reset_done.wait(), 10)
        new = asyncio.create_task(caller.list_records())
        await asyncio.sleep(0)
        assert not new.done()
        release_reset.set()
        records = await asyncio.wait_for(new, 10)
        assert len(records) == (1 if old_kind == "read" else 2)
        await asyncio.wait_for(rebuild, 10)
    finally:
        release_enter.set()
        release_reset.set()
        await asyncio.gather(
            old, *(task for task in (rebuild, new) if task), return_exceptions=True
        )
        if second_engine:
            await caller.stop()
        await rebuilder.stop()


@pytest.mark.asyncio
async def test_sqlite_rebuild_drains_old_read_and_waits_new_read(tmp_path, monkeypatch):
    eng = Engine(
        template="core",
        dotenv_path=None,
        storage={
            "records": {"provider": "sqlite", "settings": {"path": str(tmp_path / "open.sqlite")}}
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={
            "semantic": {"enabled": True},
            "shared": {"enabled": True},
            "associative": {"enabled": True, "policies": {"entity_nodes": True}},
        },
    )
    await eng.start()
    try:
        await eng.write(
            "Bram owns the owner notes.",
            namespace="owner",
            entity="Bram",
            tags=["entity_ref:new"],
            source=SourceInfo(role="user", channel="profile"),
        )
        await eng.write(
            "Bram is local.",
            namespace="reader",
            entity="Bram",
            tags=["entity_ref:new"],
            source=SourceInfo(role="user", channel="profile"),
        )
        assert eng._associative is not None and eng._graph is not None
        owner = (await (await eng._associative.entity_lookup("owner")).get("bram"))[0]
        local = (await (await eng._associative.entity_lookup("reader")).get("bram"))[0]
        grant = await eng.grant("reader", namespace="owner", memory_types=["semantic"])
        evidence = await eng.write(
            "同一人物です。",
            namespace="reader",
            source=SourceInfo(role="user", channel="identity_evidence"),
        )
        ref = lambda record: SourceRef(id=record.record_id, version=record.version)
        assertion = await eng.assert_shared_identity(
            local,
            owner,
            grantee_namespace="reader",
            grant=ref(grant),
            source_evidence=[ref(evidence)],
        )
        await eng.merge_shared_entities(
            local, owner, grantee_namespace="reader", grant=ref(grant), evidence=[ref(assertion)]
        )
        assert len(await eng.shared_identity_bindings("reader")) == 1
        graph = eng._graph
        original_edges = graph.edge_list
        read_entered = asyncio.Event()
        release_read = asyncio.Event()

        async def held_edges(namespace=None):
            if namespace == "reader" and not read_entered.is_set():
                read_entered.set()
                await release_read.wait()
            return await original_edges(namespace)

        monkeypatch.setattr(graph, "edge_list", held_edges)
        projector = next(p for p in eng._projectors if p.name == "graph")
        original_reset = projector.reset
        reset_done = asyncio.Event()
        release_reset = asyncio.Event()

        async def held_reset():
            await original_reset()
            reset_done.set()
            await release_reset.wait()

        monkeypatch.setattr(projector, "reset", held_reset)
        reader = asyncio.create_task(eng.shared_identity_bindings("reader"))
        await asyncio.wait_for(read_entered.wait(), 5)
        port = eng._maintenance_gate.port
        original_begin = port.begin
        fenced = asyncio.Event()

        async def signalled_begin(*args, **kwargs):
            token = await original_begin(*args, **kwargs)
            fenced.set()
            return token

        monkeypatch.setattr(port, "begin", signalled_begin)
        rebuild = asyncio.create_task(eng.rebuild())
        try:
            await asyncio.wait_for(fenced.wait(), 10)
            assert not reset_done.is_set()
            release_read.set()
            observed = await asyncio.wait_for(reader, 10)
            assert len(observed) == 1
            await asyncio.wait_for(reset_done.wait(), 10)
            new_reader = asyncio.create_task(eng.shared_identity_bindings("reader"))
            await asyncio.sleep(0)
            assert not new_reader.done()
            release_reset.set()
            assert len(await asyncio.wait_for(new_reader, 10)) == 1
        finally:
            release_read.set()
            release_reset.set()
            await rebuild
        assert len(observed) == 1, "OPEN: read saw graph cleared despite generation pin"
    finally:
        await eng.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("graph_enabled", [False, True])
async def test_old_search_with_access_feedback_finishes_during_drain(
    tmp_path, monkeypatch, graph_enabled
):
    eng = Engine(
        template="core",
        dotenv_path=None,
        storage={
            "records": {
                "provider": "sqlite",
                "settings": {"path": str(tmp_path / "feedback.sqlite")},
            }
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={
            "semantic": {"enabled": True},
            "associative": {"enabled": graph_enabled},
        },
        read={"record_access": True},
    )
    await eng.start()
    await eng.write("The amber lighthouse has a green door")
    entered, release = asyncio.Event(), asyncio.Event()
    original_append = eng._append_and_project

    async def paused_feedback(event):
        if event.kind is EventKind.RETRIEVE:
            entered.set()
            await release.wait()
        return await original_append(event)

    monkeypatch.setattr(eng, "_append_and_project", paused_feedback)
    reader = asyncio.create_task(eng.search("amber lighthouse"))
    rebuild = None
    try:
        await asyncio.wait_for(entered.wait(), 10)
        maintenance = eng._maintenance_gate
        original_begin = maintenance.port.begin
        fenced = asyncio.Event()

        async def signalled_begin(*args, **kwargs):
            token = await original_begin(*args, **kwargs)
            fenced.set()
            return token

        monkeypatch.setattr(maintenance.port, "begin", signalled_begin)
        rebuild = asyncio.create_task(eng.rebuild())
        await asyncio.wait_for(fenced.wait(), 10)
        release.set()
        hits = await asyncio.wait_for(reader, 10)
        assert hits
        await asyncio.wait_for(rebuild, 10)
        assert await maintenance.port.live_holders(eng._provider_owner_id) == 0
    finally:
        release.set()
        if rebuild is not None:
            await asyncio.gather(rebuild, return_exceptions=True)
        await asyncio.gather(reader, return_exceptions=True)
        await eng.stop()


@pytest.mark.asyncio
async def test_two_engines_wait_and_startup_fails_closed(tmp_path, monkeypatch):
    path = tmp_path / "two-engines.sqlite"

    def make_engine():
        return Engine(
            template="core",
            dotenv_path=None,
            storage={"records": {"provider": "sqlite", "settings": {"path": str(path)}}},
            model={"embedding": {"provider": "hash", "settings": {}}},
            memories={"semantic": {"enabled": True}, "associative": {"enabled": True}},
        )

    first, second = make_engine(), make_engine()
    await first.start()
    await first.write("prior record")
    await second.start()
    projector = next(p for p in first._projectors if p.name == "graph")
    original = projector.reset
    cleared = asyncio.Event()
    release = asyncio.Event()

    async def paused_reset():
        await original()
        child = asyncio.create_task(first.list_records())
        with pytest.raises(Exception, match="child task cannot inherit maintenance coordinator"):
            await child

        async def raw_graph_child():
            async with first._graph_gate.hold("mutation"):
                return True

        graph_child = asyncio.create_task(raw_graph_child())
        with pytest.raises(Exception, match="child task cannot inherit maintenance coordinator"):
            await asyncio.wait_for(graph_child, 10)
        cleared.set()
        await release.wait()

    monkeypatch.setattr(projector, "reset", paused_reset)
    rebuild = asyncio.create_task(first.rebuild())
    reader = writer = worker_writer = direct_worker = None
    try:
        await asyncio.wait_for(cleared.wait(), 10)
        third = make_engine()
        with pytest.raises(Exception, match="recovery is required"):
            await third.start()
        with pytest.raises(Exception, match="already owns admission"):
            await second.rebuild()
        reader = asyncio.create_task(second.list_records())
        writer = asyncio.create_task(second.write("new record", namespace="new-namespace"))
        worker_writer = asyncio.create_task(
            ingest_write.write(second, "worker record", namespace="worker-namespace")
        )
        direct_worker = asyncio.create_task(
            second._append_and_project(
                MemoryEvent(
                    kind=EventKind.MARKER, namespace="default", payload={"marker": "worker"}
                )
            )
        )
        cancelled_reader = asyncio.create_task(second.list_records("cancelled"))
        await asyncio.sleep(0)
        assert not reader.done() and not writer.done()
        assert not worker_writer.done()
        assert not direct_worker.done()
        cancelled_reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled_reader
        assert "new-namespace" not in second._write_locks
        worker_lock = second._write_locks.get("worker-namespace")
        assert worker_lock is None or not worker_lock.locked()
        release.set()
        assert len(await asyncio.wait_for(reader, 10)) == 1
        await asyncio.wait_for(writer, 10)
        await asyncio.wait_for(worker_writer, 10)
        await asyncio.wait_for(direct_worker, 10)
        await asyncio.wait_for(rebuild, 10)
        assert (
            await first._graph_routes.live_holders(
                first._provider_owner_id, first._graph_route.generation_id
            )
            == 0
        )
        assert await first._maintenance_gate.port.live_holders(first._provider_owner_id) == 0
        assert len(await second.list_records("new-namespace")) == 1
        assert len(await second.list_records("worker-namespace")) == 1
    finally:
        release.set()
        if reader is not None and not reader.done():
            reader.cancel()
        if writer is not None and not writer.done():
            writer.cancel()
        if worker_writer is not None and not worker_writer.done():
            worker_writer.cancel()
        if direct_worker is not None and not direct_worker.done():
            direct_worker.cancel()
        await asyncio.gather(
            rebuild,
            *(t for t in (reader, writer, worker_writer, direct_worker) if t is not None),
            return_exceptions=True,
        )
        await second.stop()
        await first.stop()


@pytest.mark.asyncio
async def test_cancel_before_reset_reopens_unchanged_projection(tmp_path, monkeypatch):
    path = tmp_path / "cancel-before.sqlite"
    eng = Engine(
        template="core",
        dotenv_path=None,
        storage={"records": {"provider": "sqlite", "settings": {"path": str(path)}}},
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"semantic": {"enabled": True}, "associative": {"enabled": True}},
    )
    await eng.start()
    try:
        await eng.write("held reader record")
        assert eng._graph_gate is not None
        port = eng._maintenance_gate.port
        entered, release = asyncio.Event(), asyncio.Event()

        async def old_reader():
            async with eng._graph_gate.hold("read"):
                entered.set()
                await release.wait()

        reader = asyncio.create_task(old_reader())
        await entered.wait()
        fenced = asyncio.Event()
        original_begin = port.begin

        async def signalled_begin(*args, **kwargs):
            token = await original_begin(*args, **kwargs)
            fenced.set()
            return token

        monkeypatch.setattr(port, "begin", signalled_begin)
        rebuild = asyncio.create_task(eng.rebuild())
        try:
            await asyncio.wait_for(fenced.wait(), 10)
            rebuild.cancel()
            with pytest.raises(asyncio.CancelledError):
                await rebuild
            assert await port.state(eng._provider_owner_id) == "open"
            assert len(await eng.list_records()) == 1
        finally:
            release.set()
            await reader
    finally:
        await eng.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("second_engine", [False, True])
async def test_child_read_fork_after_fence_drains_before_reset(
    tmp_path, monkeypatch, second_engine
):
    path = tmp_path / "child.sqlite"

    def make_engine():
        return Engine(
            template="core",
            dotenv_path=None,
            storage={"records": {"provider": "sqlite", "settings": {"path": str(path)}}},
            model={"embedding": {"provider": "hash", "settings": {}}},
            memories={"semantic": {"enabled": True}, "associative": {"enabled": True}},
        )

    eng = make_engine()
    await eng.start()
    caller = eng
    try:
        await eng.write("child pin record")
        if second_engine:
            caller = make_engine()
            await caller.start()
        gate = eng._graph_gate
        assert gate is not None
        parent_entered, fork_child = asyncio.Event(), asyncio.Event()
        child_entered, release_child = asyncio.Event(), asyncio.Event()
        child_task = None

        async def child():
            async with caller._operation_hold("read"):
                child_entered.set()
                await release_child.wait()

        async def parent():
            nonlocal child_task
            async with caller._operation_hold("read"):
                parent_entered.set()
                await fork_child.wait()
                child_task = asyncio.create_task(child())
                await child_entered.wait()

        parent_task = asyncio.create_task(parent())
        await parent_entered.wait()
        maintenance_port = eng._maintenance_gate.port
        original_begin = maintenance_port.begin
        fenced = asyncio.Event()

        async def signalled_begin(*args, **kwargs):
            token = await original_begin(*args, **kwargs)
            fenced.set()
            return token

        monkeypatch.setattr(maintenance_port, "begin", signalled_begin)
        records = next(p for p in eng._projectors if p.name == "records")
        original_reset = records.reset
        reset_started = asyncio.Event()

        async def signalled_reset():
            reset_started.set()
            await original_reset()

        monkeypatch.setattr(records, "reset", signalled_reset)
        rebuild = asyncio.create_task(eng.rebuild())
        try:
            await asyncio.wait_for(fenced.wait(), 10)
            fork_child.set()
            await asyncio.wait_for(parent_task, 10)
            await asyncio.wait_for(child_entered.wait(), 10)
            assert not reset_started.is_set()
            release_child.set()
            assert child_task is not None
            await asyncio.wait_for(child_task, 10)
            await asyncio.wait_for(rebuild, 10)
            assert reset_started.is_set()
        finally:
            fork_child.set()
            release_child.set()
            await asyncio.gather(
                parent_task, rebuild, *(t for t in (child_task,) if t), return_exceptions=True
            )
    finally:
        if second_engine:
            await caller.stop()
        await eng.stop()


@pytest.mark.asyncio
async def test_cancelled_namespace_waiter_releases_durable_holder(tmp_path, monkeypatch):
    path = tmp_path / "lock-wait.sqlite"
    eng = Engine(
        template="core",
        dotenv_path=None,
        storage={"records": {"provider": "sqlite", "settings": {"path": str(path)}}},
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"semantic": {"enabled": True}, "associative": {"enabled": True}},
    )
    await eng.start()
    try:
        assert eng._graph_gate is not None
        gate = eng._graph_gate
        lock = eng._namespace_lock("same")
        entered, release = asyncio.Event(), asyncio.Event()

        async def first():
            async with lock:
                entered.set()
                await release.wait()

        first_task = asyncio.create_task(first())
        await entered.wait()
        admitted = asyncio.Event()
        original_enter = gate.port.enter

        async def signalled_enter(*args, **kwargs):
            token = await original_enter(*args, **kwargs)
            admitted.set()
            return token

        monkeypatch.setattr(gate.port, "enter", signalled_enter)

        async def second():
            async with lock:
                raise AssertionError("cancelled waiter took namespace lock")

        second_task = asyncio.create_task(second())
        try:
            await asyncio.wait_for(admitted.wait(), 10)
            assert lock.locked()
            second_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await second_task
            assert (
                await gate.port.live_holders(gate.route.deployment_id, gate.route.generation_id)
                == 1
            )
            assert await eng._maintenance_gate.port.live_holders(eng._provider_owner_id) == 1
        finally:
            release.set()
            await first_task
        assert await gate.port.live_holders(gate.route.deployment_id, gate.route.generation_id) == 0
        assert await eng._maintenance_gate.port.live_holders(eng._provider_owner_id) == 0
    finally:
        await eng.stop()
