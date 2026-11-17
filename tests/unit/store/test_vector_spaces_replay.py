"""Replay scope propagation through versioned vector spaces (fake backends only)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest

from memspine.services.vector.projector import VectorProjector
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.projections.deferral import CommitDeferral
from memspine.store.records import MemoryRecord
from memspine.store.replay import catch_up
from memspine.store.vector_spaces import InMemorySpaceState, VectorSpace, VersionedSpaceStore


class Child:
    def __init__(self, name: str, trace: list[tuple[str, str]]) -> None:
        self.name = name
        self.trace = trace
        self.deferral = CommitDeferral()
        self.pending: dict[str, str] = {}
        self.rows: dict[str, str] = {}
        self.enters = 0
        self.exits = 0
        self.fail_exit = False
        self.exit_started: asyncio.Event | None = None
        self.exit_release: asyncio.Event | None = None
        self.on_exit = None

    def replay_scope(self):
        @asynccontextmanager
        async def scope():
            self.deferral.hold()
            self.enters += 1
            self.trace.append(("enter", self.name))
            try:
                yield
            finally:
                self.deferral.release()
                self.exits += 1
                self.trace.append(("exit", self.name))
                if self.exit_started is not None:
                    self.exit_started.set()
                if self.on_exit is not None:
                    await self.on_exit()
                if self.exit_release is not None:
                    await self.exit_release.wait()
                if self.fail_exit:
                    raise OSError(f"{self.name} exit failed")
                self.rows.update(self.pending)
                self.pending.clear()

        return scope()

    async def upsert(self, record_id, namespace, embedder_id, vector):
        self.trace.append(("upsert", self.name))
        self.pending[record_id] = namespace
        if not self.deferral.active():
            self.rows.update(self.pending)
            self.pending.clear()

    async def query(self, namespace, vector, embedder_id, top_k=8):
        self.trace.append(("query", self.name))
        self.rows.update(self.pending)
        self.pending.clear()
        return [rid for rid, ns in self.rows.items() if ns == namespace][:top_k]

    async def delete(self, record_id):
        self.trace.append(("delete", self.name))
        self.pending.pop(record_id, None)
        self.rows.pop(record_id, None)

    async def delete_all(self):
        self.trace.append(("delete_all", self.name))
        self.pending.clear()
        self.rows.clear()

    async def exists(self, record_id):
        self.trace.append(("exists", self.name))
        self.rows.update(self.pending)
        self.pending.clear()
        return record_id in self.rows


class State(InMemorySpaceState):
    def __init__(self, trace: list[tuple[str, str]]) -> None:
        super().__init__()
        self.trace = trace

    def save(self, state):
        self.trace.append(("save_active", ",".join(sorted(state["active"]))))
        super().save(state)


class Embedder:
    embedder_id = "m"

    async def embed(self, texts):
        return [[1.0] for _ in texts]


class Log:
    def __init__(self, events):
        self.events = events
        self.offset = 0
        self.trace = []

    async def get_offset(self, name):
        return self.offset

    async def read_events(self, after_seq=0, limit=1000):
        self.trace.append(("read", after_seq))
        return [e for e in self.events if e.seq > after_seq][:limit]

    async def set_offset(self, name, seq):
        self.trace.append(("offset", seq))
        self.offset = seq


def write(seq: int, record_id: str) -> MemoryEvent:
    record = MemoryRecord(namespace="n", memory_type="semantic", content="x", record_id=record_id)
    return MemoryEvent(
        seq=seq,
        namespace="n",
        kind=EventKind.WRITE,
        payload={"record": record.model_dump(mode="json")},
    )


def make() -> tuple[VersionedSpaceStore, dict[str, Child], list[tuple[str, str]]]:
    trace: list[tuple[str, str]] = []
    children: dict[str, Child] = {}

    def factory(space: VectorSpace) -> Child:
        return children.setdefault(space.id, Child(space.model_id, trace))

    return VersionedSpaceStore(factory, VectorSpace("m", 1), State(trace)), children, trace


async def test_lazy_two_spaces_old_space_reads_and_new_space_enroll_before_active_save():
    store, children, trace = make()
    old = store.current
    new = VectorSpace("n", 1)
    async with store.replay_scope():
        await store.upsert("a", "n", "m", [1.0])
        assert trace.index(("enter", "m")) < trace.index(("save_active", "n"))
        store.register_space(new)  # a child first created during this replay page
        store.set_current(new)
        await store.upsert("b", "n", "n", [1.0])
        assert await store.query("n", [1.0], "m") == ["a"]
        assert await store.exists("a")
        await store.delete("a")
        await store.delete_all()
    assert children[old.id].enters == children[old.id].exits == 1
    assert children[new.id].enters == children[new.id].exits == 1
    assert not children[old.id].rows and not children[new.id].rows


async def test_shared_factory_object_is_enrolled_once_per_wrapper_frame():
    trace: list[tuple[str, str]] = []
    shared = Child("shared", trace)
    store = VersionedSpaceStore(lambda space: shared, VectorSpace("m", 1))
    store.register_space(VectorSpace("n", 1))
    async with store.replay_scope():
        await store.upsert("a", "n", "m", [1.0])
        store.set_current(VectorSpace("n", 1))
        await store.upsert("b", "n", "n", [1.0])
        await store.delete("a")
    assert shared.enters == shared.exits == 1
    assert set(shared.rows) == {"b"}


async def test_immediate_child_stays_ordered_and_opaque_legacy_refused_before_state_change():
    class Immediate:
        def __init__(self):
            self.calls = []

        async def upsert(self, *args):
            self.calls.append("upsert")

        async def delete(self, *args):
            self.calls.append("delete")

    immediate = Immediate()
    store = VersionedSpaceStore(lambda space: immediate, VectorSpace("m", 1))
    async with store.replay_scope():
        await store.upsert("a", "n", "m", [1.0])
        await store.delete("a")
    assert immediate.calls == ["upsert", "delete"]

    class Legacy(Immediate):
        def defer_writes(self):
            pass

    legacy = Legacy()
    store = VersionedSpaceStore(lambda space: legacy, VectorSpace("m", 1))
    with pytest.raises(RuntimeError, match="legacy deferral"):
        async with store.replay_scope():
            await store.upsert("a", "n", "m", [1.0])
    assert legacy.calls == [] and store.active_space("n") is None


async def test_nested_scope_leaves_outer_native_hold_and_next_write_deferred():
    store, children, _ = make()
    async with store.replay_scope():
        await store.upsert("a", "n", "m", [1.0])
        child = children[store.current.id]
        async with store.replay_scope():
            await store.upsert("b", "n", "m", [1.0])
        assert child.deferral.active() and child.enters == 2 and child.exits == 1
        await store.upsert("c", "n", "m", [1.0])
        assert "c" in child.pending
    assert child.enters == child.exits == 2
    assert set(child.rows) == {"a", "b", "c"}


async def test_inner_first_child_does_not_retroactively_enroll_outer_frame():
    store, children, _ = make()
    async with store.replay_scope():
        async with store.replay_scope():
            await store.upsert("a", "n", "m", [1.0])
        child = children[store.current.id]
        assert child.enters == child.exits == 1
        await store.upsert("b", "n", "m", [1.0])
        assert child.enters == 2 and child.exits == 1
    assert child.enters == child.exits == 2


async def test_application_error_primary_and_all_child_exits_attempted():
    store, children, _ = make()
    second = VectorSpace("n", 1)
    store.register_space(second)
    with pytest.raises(ValueError, match="application failed") as error:
        async with store.replay_scope():
            await store.upsert("a", "n", "m", [1.0])
            store.set_current(second)
            await store.upsert("b", "n", "n", [1.0])
            children[second.id].fail_exit = True
            raise ValueError("application failed")
    assert any("n exit failed" in note for note in error.value.__notes__)
    assert children[VectorSpace("m", 1).id].exits == 1
    assert children[second.id].exits == 1
    assert not any(child.deferral.active() for child in children.values())


async def test_exit_failure_alone_propagates_after_all_children_closed():
    store, children, _ = make()
    second = VectorSpace("n", 1)
    store.register_space(second)
    with pytest.raises(OSError, match="n exit failed"):
        async with store.replay_scope():
            await store.upsert("a", "n", "m", [1.0])
            store.set_current(second)
            await store.upsert("b", "n", "n", [1.0])
            children[second.id].fail_exit = True
    assert all(child.exits == 1 for child in children.values())


async def test_inherited_frame_requires_own_scope_and_closed_frame_refuses_late_enroll():
    store, _, _ = make()
    release = asyncio.Event()

    async def inherited():
        with pytest.raises(RuntimeError, match="another task"):
            await store.upsert("a", "n", "m", [1.0])
        async with store.replay_scope():
            await store.upsert("b", "n", "m", [1.0])
        await release.wait()
        with pytest.raises(RuntimeError, match="closed"):
            await store.upsert("c", "n", "m", [1.0])

    async with store.replay_scope():
        task = asyncio.create_task(inherited())
        await asyncio.sleep(0)
    release.set()
    await task


async def test_migrated_legacy_child_can_supply_guarded_immediate_scope():
    class Guarded:
        def __init__(self):
            self.active = False
            self.writes = []

        def defer_writes(self):
            self.active = True

        def replay_scope(self):
            @asynccontextmanager
            async def scope():
                if self.active:
                    raise RuntimeError("outer hold cannot guarantee replay durability")
                yield

            return scope()

        async def upsert(self, record_id, namespace, embedder_id, vector):
            self.writes.append(record_id)

    child = Guarded()
    store = VersionedSpaceStore(lambda space: child, VectorSpace("m", 1))
    async with store.replay_scope():
        await store.upsert("a", "n", "m", [1.0])
    assert child.writes == ["a"]
    child.defer_writes()
    with pytest.raises(RuntimeError, match="outer hold"):
        async with store.replay_scope():
            await store.upsert("b", "n", "m", [1.0])
    assert child.writes == ["a"]


async def test_cancel_drains_wrapper_child_exit_without_checkpoint_or_next_page(monkeypatch):
    import memspine.store.replay as replay

    monkeypatch.setattr(replay, "REPLAY_BATCH_SIZE", 2)
    store, children, _ = make()
    log = Log([write(1, "a"), write(2, "b"), write(3, "c")])
    projector = VectorProjector(store, Embedder())
    # Create the real child before replay so its fake native exit can block.
    first_child = store._backend(store.current)
    first_child.exit_started = asyncio.Event()
    first_child.exit_release = asyncio.Event()
    task = asyncio.create_task(catch_up(log, [projector]))
    await first_child.exit_started.wait()
    task.cancel()
    task.cancel()
    assert log.offset == 0 and log.trace == [("read", 0)]
    first_child.exit_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert first_child.exits == 1 and not first_child.deferral.active()
    assert log.offset == 0 and log.trace == [("read", 0)]
    assert await catch_up(log, [projector]) == {"vectors": 3}
    assert log.offset == 3 and set(first_child.rows) == {"a", "b", "c"}


async def test_page_two_child_barrier_failure_keeps_prefix_and_retry(monkeypatch):
    import memspine.store.replay as replay

    monkeypatch.setattr(replay, "REPLAY_BATCH_SIZE", 2)

    class FailSecond(Child):
        def replay_scope(self):
            parent = super().replay_scope()

            @asynccontextmanager
            async def scope():
                async with parent:
                    yield
                if self.exits == 2:
                    raise OSError("page two barrier failed")

            return scope()

    trace: list[tuple[str, str]] = []
    child = FailSecond("m", trace)
    store = VersionedSpaceStore(lambda space: child, VectorSpace("m", 1))
    log = Log([write(1, "a"), write(2, "b"), write(3, "c")])
    projector = VectorProjector(store, Embedder())
    with pytest.raises(OSError, match="page two barrier failed"):
        await catch_up(log, [projector])
    assert log.offset == 2
    assert log.trace == [("read", 0), ("offset", 2), ("read", 2)]
    assert set(child.rows) == {"a", "b", "c"}
    assert await catch_up(log, [projector]) == {"vectors": 1}
    assert log.offset == 3 and set(child.rows) == {"a", "b", "c"}


async def test_wrapper_replay_preserves_existing_native_outer_hold():
    store, children, _ = make()
    child = store._backend(store.current)
    child.deferral.hold()
    try:
        log = Log([write(1, "a")])
        assert await catch_up(log, [VectorProjector(store, Embedder())]) == {"vectors": 1}
        assert child.deferral.active()
        await child.upsert("outside", "n", "m", [1.0])
        assert "outside" in child.pending and "outside" not in child.rows
    finally:
        child.deferral.release()
        child.rows.update(child.pending)
        child.pending.clear()
    assert set(child.rows) == {"a", "outside"}


async def test_reentrant_new_child_cannot_escape_cleanup_and_checkpoint():
    store, children, _ = make()
    old = store.current
    new = VectorSpace("new", 1)
    store.register_space(new)
    old_child = store._backend(old)

    async def side() -> None:
        store.set_current(new)
        await store.upsert("side", "n", "new", [1.0])

    old_child.on_exit = side
    log = Log([write(1, "a")])
    with pytest.raises(RuntimeError, match="closing"):
        await catch_up(log, [VectorProjector(store, Embedder())])
    assert log.offset == 0
    assert new.id not in children or children[new.id].pending == {}


@pytest.mark.parametrize("nested", [False, True])
async def test_reentrant_existing_child_and_nested_scope_cannot_bypass_cleanup(nested: bool):
    store, children, _ = make()
    child = store._backend(store.current)

    async def side() -> None:
        if nested:
            async with store.replay_scope():
                await store.upsert("side", "n", "m", [1.0])
        else:
            await store.upsert("side", "n", "m", [1.0])

    child.on_exit = side
    log = Log([write(1, "a")])
    with pytest.raises(RuntimeError, match="closing"):
        await catch_up(log, [VectorProjector(store, Embedder())])
    assert log.offset == 0 and "side" not in child.pending and "side" not in child.rows
    assert child.exits == 1


@pytest.mark.parametrize(
    "action",
    [
        "upsert",
        "query",
        "search_text",
        "exists",
        "delete",
        "delete_all",
        "register_space",
        "set_current",
        "active_space",
        "spaces",
        "current",
        "in_flight",
        "drop_space",
        "nested_scope",
    ],
)
async def test_swallowed_cleanup_reentry_still_prevents_checkpoint(action: str):
    store, children, _ = make()
    child = store._backend(store.current)
    errors: list[str] = []

    async def side() -> None:
        try:
            if action == "upsert":
                await store.upsert("side", "n", "m", [1.0])
            elif action == "query":
                await store.query("missing", [1.0], "m")  # normally an early return
            elif action == "search_text":
                await store.search_text("missing", "x", {})
            elif action == "exists":
                await store.exists("side")
            elif action == "delete":
                await store.delete("side")
            elif action == "delete_all":
                await store.delete_all()
            elif action == "register_space":
                store.register_space(VectorSpace("new", 1))
            elif action == "set_current":
                store.set_current(VectorSpace("new", 1))
            elif action == "active_space":
                store.active_space("missing")
            elif action == "spaces":
                store.spaces()
            elif action == "current":
                _ = store.current
            elif action == "in_flight":
                store.in_flight("missing")
            elif action == "drop_space":
                await store.drop_space("missing")  # normally an early return
            else:
                async with store.replay_scope():
                    pass
        except RuntimeError as exc:
            errors.append(str(exc))  # deliberately swallowed by the child

    child.on_exit = side
    log = Log([write(1, "a")])
    with pytest.raises(RuntimeError, match="closing"):
        await catch_up(log, [VectorProjector(store, Embedder())])
    assert len(errors) == 1 and "closing" in errors[0]
    assert log.offset == 0 and "side" not in child.pending and "side" not in child.rows
    assert store.current.model_id == "m"
    assert all(space.model_id != "new" for space in store.spaces())


async def test_application_error_preserved_with_cleanup_reentry_note_and_fresh_scope():
    store, children, _ = make()
    child = store._backend(store.current)

    async def side() -> None:
        await store.upsert("side", "n", "m", [1.0])

    child.on_exit = side
    with pytest.raises(ValueError, match="application failed") as error:
        async with store.replay_scope():
            await store.upsert("a", "n", "m", [1.0])
            raise ValueError("application failed")
    assert any("closing" in note for note in error.value.__notes__)
    assert "side" not in child.pending and "side" not in child.rows
    child.on_exit = None
    async with store.replay_scope():
        await store.upsert("fresh", "n", "m", [1.0])
    assert "fresh" in child.rows


async def test_reentrant_failure_still_attempts_every_entered_child_exit():
    store, children, _ = make()
    new = VectorSpace("new", 1)
    store.register_space(new)
    async with store.replay_scope():
        await store.upsert("warm", "n", "m", [1.0])
    old_child = children[VectorSpace("m", 1).id]
    old_child.on_exit = None

    async def side() -> None:
        await store.upsert("side", "n", "new", [1.0])

    # Enroll both children; reverse cleanup visits new first, then old.
    with pytest.raises(RuntimeError, match="closing"):
        async with store.replay_scope():
            await store.upsert("a", "n", "m", [1.0])
            store.set_current(new)
            await store.upsert("b", "n", "new", [1.0])
            children[new.id].on_exit = side
    assert children[new.id].exits == 1 and old_child.exits == 2
    assert "side" not in children[new.id].pending


async def test_reentry_cannot_write_child_whose_barrier_already_finished():
    store, children, _ = make()
    new = VectorSpace("new", 1)
    store.register_space(new)

    async def side() -> None:
        # Reverse cleanup exited the new child before this old child callback.
        assert children[new.id].exits == 1
        await store.upsert("side", "n", "new", [1.0])

    log = Log([write(1, "a")])
    projector = VectorProjector(store, Embedder())
    old_child = store._backend(store.current)
    old_child.on_exit = side
    # A direct page scope lets both old and new spaces participate in one page.
    with pytest.raises(RuntimeError, match="closing"):
        async with store.replay_scope():
            await projector.apply(log.events[0])
            store.set_current(new)
            await store.upsert("b", "n", "new", [1.0])
    assert "side" not in children[new.id].pending
    assert "side" not in children[new.id].rows
    assert children[new.id].exits == old_child.exits == 1
