"""Bounded replay commits, using the real projection adapters and fake native barriers."""

from __future__ import annotations

import asyncio
import threading
from contextlib import asynccontextmanager

import pytest

from memspine.services.lexical.projector import LexicalProjector
from memspine.services.lexical.tantivy import TantivyLexical
from memspine.services.vector.lancedb_store import LanceDBVectorStore
from memspine.services.vector.projector import VectorProjector
from memspine.store.events import EventKind, MemoryEvent
from memspine.store.projections.deferral import CommitDeferral
from memspine.store.projections.projector import Projector
from memspine.store.records import MemoryRecord
from memspine.store.replay import catch_up
from memspine.store.vector_spaces import VectorSpace, VersionedSpaceStore


class Log:
    def __init__(self, events: list[MemoryEvent]) -> None:
        self.events = events
        self.offsets: dict[str, int] = {}
        self.trace: list[tuple[str, int]] = []

    async def get_offset(self, name: str) -> int:
        return self.offsets.get(name, 0)

    async def read_events(self, after_seq: int = 0, limit: int = 1000) -> list[MemoryEvent]:
        self.trace.append(("read", after_seq))
        return [e for e in self.events if e.seq is not None and e.seq > after_seq][:limit]

    async def set_offset(self, name: str, seq: int) -> None:
        self.trace.append(("offset", seq))
        self.offsets[name] = seq


class NativeFake:
    def __init__(self) -> None:
        self.pending: dict[str, str] = {}
        self.rows: dict[str, str] = {}
        self.barriers = 0
        self.peak_pending = 0
        self.deferral = CommitDeferral()

    def defer_writes(self) -> None:
        self.deferral.hold()

    async def flush(self) -> None:
        self.deferral.release()
        self.rows.update(self.pending)
        self.pending.clear()
        self.barriers += 1

    @asynccontextmanager
    async def replay_scope(self):
        self.defer_writes()
        try:
            yield
        finally:
            await self.flush()

    async def upsert(
        self, record_id: str, namespace: str, embedder_id: str, vector: list[float]
    ) -> None:
        self.pending[record_id] = namespace
        self.peak_pending = max(self.peak_pending, len(self.pending))
        if not self.deferral.active():
            await self.flush()

    async def index(self, record: MemoryRecord) -> None:
        self.pending[record.record_id] = record.namespace
        self.peak_pending = max(self.peak_pending, len(self.pending))
        if not self.deferral.active():
            await self.flush()

    async def delete(self, record_id: str) -> None:
        self.pending.pop(record_id, None)
        self.rows.pop(record_id, None)


class Embedder:
    embedder_id = "fake"

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[1.0] for _ in texts]


def write(seq: int, record_id: str | None = None) -> MemoryEvent:
    record = MemoryRecord(
        namespace="ns/a",
        memory_type="semantic",
        content=f"text {seq}",
        **({"record_id": record_id} if record_id is not None else {}),
    )
    return MemoryEvent(
        seq=seq,
        kind=EventKind.WRITE,
        namespace="ns/a",
        payload={"record": record.model_dump(mode="json")},
    )


def forget(seq: int, record_id: str) -> MemoryEvent:
    return MemoryEvent(
        seq=seq,
        kind=EventKind.FORGET,
        namespace="ns/a",
        payload={"record_id": record_id},
    )


@pytest.mark.parametrize("kind", ["vector", "lexical"])
async def test_real_projectors_flush_bounded_pages_before_checkpoint(
    kind: str, monkeypatch
) -> None:
    import memspine.store.replay as replay

    monkeypatch.setattr(replay, "REPLAY_BATCH_SIZE", 3)
    events = [write(seq) for seq in range(1, 10)]
    log = Log(events)
    native = NativeFake()
    projector = (
        VectorProjector(native, Embedder()) if kind == "vector" else LexicalProjector(native)
    )

    assert await catch_up(log, [projector]) == {projector.name: 9}
    assert native.barriers == 3
    assert native.peak_pending <= 3
    assert len(native.rows) == 9
    assert log.trace == [
        ("read", 0),
        ("offset", 3),
        ("read", 3),
        ("offset", 6),
        ("read", 6),
        ("offset", 9),
        ("read", 9),
    ]


async def test_versioned_wrapper_uses_child_native_barrier_per_page(monkeypatch) -> None:
    import memspine.store.replay as replay

    monkeypatch.setattr(replay, "REPLAY_BATCH_SIZE", 2)
    native = NativeFake()
    wrapper = VersionedSpaceStore(lambda space: native, VectorSpace("fake", 1))
    log = Log([write(seq) for seq in range(1, 8)])
    assert await catch_up(log, [VectorProjector(wrapper, Embedder())]) == {"vectors": 7}
    assert native.barriers == 4
    assert native.peak_pending <= 2
    assert len(native.rows) == 7
    assert log.trace == [
        ("read", 0),
        ("offset", 2),
        ("read", 2),
        ("offset", 4),
        ("read", 4),
        ("offset", 6),
        ("read", 6),
        ("offset", 7),
        ("read", 7),
    ]


@pytest.mark.parametrize("kind", ["vector", "lexical"])
async def test_mixed_same_id_order_across_pages(kind: str, monkeypatch) -> None:
    import memspine.store.replay as replay

    monkeypatch.setattr(replay, "REPLAY_BATCH_SIZE", 2)
    native = NativeFake()
    projector = (
        VectorProjector(native, Embedder()) if kind == "vector" else LexicalProjector(native)
    )
    log = Log(
        [
            write(1, "a"),
            write(2, "a"),
            forget(3, "a"),
            write(4, "a"),
            write(5, "b"),
            forget(6, "b"),
        ]
    )
    assert await catch_up(log, [projector]) == {projector.name: 6}
    assert set(native.rows) == {"a"}
    assert native.barriers == 3
    assert log.offsets[projector.name] == 6


async def test_empty_replay_does_no_native_work() -> None:
    native = NativeFake()
    log = Log([])
    projector = VectorProjector(native, Embedder())
    assert await catch_up(log, [projector]) == {"vectors": 0}
    assert native.barriers == 0 and log.trace == [("read", 0)]


async def test_outer_native_hold_survives_replay_and_next_writer() -> None:
    native = NativeFake()
    projector = VectorProjector(native, Embedder())
    native.defer_writes()
    try:
        assert await catch_up(Log([write(1, "a")]), [projector]) == {"vectors": 1}
        assert native.deferral.active()
        await native.upsert("outside", "ns/a", "fake", [1.0])
        assert "outside" in native.pending and "outside" not in native.rows
    finally:
        await native.flush()
    assert not native.deferral.active() and "outside" in native.rows


async def test_outer_hold_survives_failed_page_and_next_writer() -> None:
    class FailOnce(NativeFake):
        fail = True

        async def upsert(self, *args) -> None:
            if self.fail:
                self.fail = False
                raise ValueError("apply failure")
            await super().upsert(*args)

    native = FailOnce()
    native.defer_writes()
    try:
        with pytest.raises(ValueError, match="apply failure"):
            await catch_up(Log([write(1, "a")]), [VectorProjector(native, Embedder())])
        assert native.deferral.active()
        await native.upsert("outside", "ns/a", "fake", [1.0])
        assert "outside" in native.pending and "outside" not in native.rows
    finally:
        await native.flush()
    assert "outside" in native.rows


async def test_read_during_replay_sees_earlier_write() -> None:
    class ReadingEmbedder(Embedder):
        def __init__(self, native: NativeFake) -> None:
            self.native = native
            self.calls = 0

        async def embed(self, texts: list[str]) -> list[list[float]]:
            self.calls += 1
            if self.calls == 2:
                # Native reads flush pending rows without closing this task's hold.
                self.native.rows.update(self.native.pending)
                self.native.pending.clear()
                assert "a" in self.native.rows
                assert self.native.deferral.active()
            return await super().embed(texts)

    native = NativeFake()
    log = Log([write(1, "a"), write(2, "b")])
    assert await catch_up(log, [VectorProjector(native, ReadingEmbedder(native))]) == {"vectors": 2}
    assert set(native.rows) == {"a", "b"}


async def test_cancel_drains_page_without_ack_or_outer_hold_loss() -> None:
    class Blocking(NativeFake):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def upsert(self, *args) -> None:
            self.started.set()
            await self.release.wait()
            await super().upsert(*args)

    native = Blocking()
    log = Log([write(1, "a")])
    native.defer_writes()
    task = asyncio.create_task(catch_up(log, [VectorProjector(native, Embedder())]))
    await native.started.wait()
    task.cancel()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done() and log.offsets == {}
    native.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert log.offsets == {} and native.rows.keys() == {"a"}
    assert native.deferral.active()
    await native.upsert("outside", "ns/a", "fake", [1.0])
    assert "outside" in native.pending
    await native.flush()
    assert await catch_up(log, [VectorProjector(native, Embedder())]) == {"vectors": 1}
    assert set(native.rows) == {"a", "outside"}


async def test_cancel_during_lance_add_drains_ids_and_pending_before_retry() -> None:
    """Exercise the real _write_pending bookkeeping with a blocking native-shaped table."""

    class Client:
        epoch = 0

        def write_epoch(self, name: str) -> int:
            return self.epoch

        def note_write(self, name: str) -> int:
            self.epoch += 1
            return self.epoch

    class Table:
        def __init__(self) -> None:
            self.entered = threading.Event()
            self.release = threading.Event()
            self.rows: dict[str, dict] = {}
            self.adds = 0
            self.merges = 0

        def add(self, rows: list[dict]) -> None:
            self.entered.set()
            assert self.release.wait(5)
            self.adds += 1
            self.rows.update((row["record_id"], row) for row in rows)

        def merge_insert(self, field: str):
            return self

        def when_matched_update_all(self):
            return self

        def when_not_matched_insert_all(self):
            return self

        def execute(self, rows: list[dict]) -> None:
            self.merges += 1
            self.rows.update((row["record_id"], row) for row in rows)

    client = Client()
    table = Table()
    store = LanceDBVectorStore(client, Embedder(), exclusive=True)
    store._table = table
    store._name = "fake"
    log = Log([write(1, "a")])
    projector = VectorProjector(store, Embedder())
    task = asyncio.create_task(catch_up(log, [projector]))
    assert await asyncio.to_thread(table.entered.wait, 5)
    task.cancel()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done() and log.offsets == {}
    table.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store._ids == {"a"}
    assert store.held_rows == 0
    assert table.adds == 1 and len(table.rows) == 1
    assert await catch_up(log, [projector]) == {"vectors": 1}
    assert table.adds == 1 and table.merges == 1 and len(table.rows) == 1


async def test_cancel_during_tantivy_commit_drains_before_retry() -> None:
    """Use Tantivy's real replay flush method with a fake blocking connector."""

    class Conn:
        def __init__(self) -> None:
            self.lock = threading.Lock()
            self.uncommitted = False
            self.entered = threading.Event()
            self.release = threading.Event()
            self.rows: set[str] = set()
            self.pending: set[str] = set()
            self.commits = 0

        def commit(self) -> None:
            self.entered.set()
            assert self.release.wait(5)
            self.rows.update(self.pending)
            self.pending.clear()
            self.uncommitted = False
            self.commits += 1

    conn = Conn()
    store = TantivyLexical.__new__(TantivyLexical)
    store._conn = conn
    store._deferral = CommitDeferral()

    async def fake_index(record: MemoryRecord) -> None:
        conn.pending.add(record.record_id)
        conn.uncommitted = True

    store.index = fake_index
    log = Log([write(1, "a")])
    projector = LexicalProjector(store)
    task = asyncio.create_task(catch_up(log, [projector]))
    assert await asyncio.to_thread(conn.entered.wait, 5)
    task.cancel()
    task.cancel()
    assert not task.done() and log.offsets == {}
    conn.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert conn.rows == {"a"} and not conn.pending and conn.commits == 1
    assert log.offsets == {}
    assert await catch_up(log, [projector]) == {"lexical": 1}
    assert conn.rows == {"a"} and conn.commits == 2


@pytest.mark.parametrize("kind", ["vector", "lexical"])
async def test_legacy_deferral_without_replay_scope_refuses_before_apply(kind: str) -> None:
    class Legacy:
        def defer_writes(self) -> None: ...
        def defer_commits(self) -> None: ...

    legacy = Legacy()
    projector = (
        VectorProjector(legacy, Embedder()) if kind == "vector" else LexicalProjector(legacy)
    )
    log = Log([write(1)])
    with pytest.raises(RuntimeError, match="legacy deferral"):
        await catch_up(log, [projector])
    assert log.offsets == {}


async def test_apply_failure_keeps_previous_page_checkpoint_and_replays_suffix(monkeypatch) -> None:
    import memspine.store.replay as replay

    monkeypatch.setattr(replay, "REPLAY_BATCH_SIZE", 2)

    class FailOnce(NativeFake):
        fail = True

        async def upsert(
            self, record_id: str, namespace: str, embedder_id: str, vector: list[float]
        ) -> None:
            if record_id == "c" and self.fail:
                self.fail = False
                raise ValueError("apply failure")
            await super().upsert(record_id, namespace, embedder_id, vector)

    native = FailOnce()
    log = Log([write(1, "a"), write(2, "b"), write(3, "c"), write(4, "d")])
    projector = VectorProjector(native, Embedder())
    with pytest.raises(ValueError, match="apply failure"):
        await catch_up(log, [projector])
    assert log.offsets == {"vectors": 2}
    assert set(native.rows) == {"a", "b"}
    assert not native.deferral.active()
    assert await catch_up(log, [projector]) == {"vectors": 2}
    assert set(native.rows) == {"a", "b", "c", "d"}


async def test_flush_failure_never_acknowledges_page() -> None:
    class FailFlush(NativeFake):
        fail = True

        async def flush(self) -> None:
            self.deferral.release()
            if self.fail:
                self.fail = False
                raise OSError("barrier failed")
            self.rows.update(self.pending)
            self.pending.clear()
            self.barriers += 1

    native = FailFlush()
    log = Log([write(1, "a")])
    projector = VectorProjector(native, Embedder())
    with pytest.raises(OSError, match="barrier failed"):
        await catch_up(log, [projector])
    assert log.offsets == {} and not native.deferral.active()
    assert await catch_up(log, [projector]) == {"vectors": 1}
    assert set(native.rows) == {"a"}


async def test_apply_error_stays_primary_when_cleanup_also_fails() -> None:
    class FailBoth(NativeFake):
        async def upsert(self, *args) -> None:
            raise ValueError("apply failure")

        async def flush(self) -> None:
            self.deferral.release()
            raise OSError("cleanup failure")

    native = FailBoth()
    log = Log([write(1, "a")])
    with pytest.raises(ValueError, match="apply failure") as error:
        await catch_up(log, [VectorProjector(native, Embedder())])
    assert any("cleanup failure" in note for note in error.value.__notes__)
    assert log.offsets == {} and not native.deferral.active()


async def test_offset_failure_replays_durable_page_idempotently() -> None:
    class FailOffset(Log):
        fail = True

        async def set_offset(self, name: str, seq: int) -> None:
            if self.fail:
                self.fail = False
                raise OSError("offset failed")
            await super().set_offset(name, seq)

    native = NativeFake()
    log = FailOffset([write(1, "a")])
    projector = VectorProjector(native, Embedder())
    with pytest.raises(OSError, match="offset failed"):
        await catch_up(log, [projector])
    assert log.offsets == {} and set(native.rows) == {"a"}
    assert await catch_up(log, [projector]) == {"vectors": 1}
    assert set(native.rows) == {"a"}


async def test_default_custom_provider_remains_immediate_and_records_owns_cursor() -> None:
    class Immediate(Projector):
        name = "custom"

        def __init__(self) -> None:
            self.seen: list[int] = []

        async def apply(self, event: MemoryEvent) -> None:
            assert event.seq is not None
            self.seen.append(event.seq)

        async def reset(self) -> None:
            self.seen.clear()

    log = Log([write(1), write(2)])
    custom = Immediate()
    assert await catch_up(log, [custom]) == {"custom": 2}
    assert custom.seen == [1, 2] and log.offsets == {"custom": 2}
    records = Immediate()
    records.name = "records"
    assert await catch_up(log, [records]) == {"records": 2}
    assert records.seen == [1, 2] and "records" not in log.offsets


@pytest.mark.parametrize("kind", ["vector", "lexical"])
async def test_custom_immediate_store_has_ordered_per_event_writes(kind: str) -> None:
    class ImmediateStore:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def upsert(
            self, record_id: str, namespace: str, embedder_id: str, vector: list[float]
        ) -> None:
            self.calls.append("write:" + record_id)

        async def index(self, record: MemoryRecord) -> None:
            self.calls.append("write:" + record.record_id)

        async def delete(self, record_id: str) -> None:
            self.calls.append("forget:" + record_id)

    store = ImmediateStore()
    projector = VectorProjector(store, Embedder()) if kind == "vector" else LexicalProjector(store)
    log = Log([write(1, "a"), forget(2, "a"), write(3, "a")])
    assert await catch_up(log, [projector]) == {projector.name: 3}
    assert store.calls == ["write:a", "forget:a", "write:a"]


async def test_explicit_scope_factory_acquires_and_releases_in_owned_task() -> None:
    class EagerScopeStore(NativeFake):
        def replay_scope(self):
            self.deferral.hold()  # intentionally eager at factory call

            @asynccontextmanager
            async def scope():
                try:
                    yield
                finally:
                    await self.flush()

            return scope()

    native = EagerScopeStore()
    projector = VectorProjector(native, Embedder())
    assert await catch_up(Log([write(1, "a")]), [projector]) == {"vectors": 1}
    assert not native.deferral.active()
    await native.upsert("outside", "ns/a", "fake", [1.0])
    assert "outside" in native.rows and not native.pending
