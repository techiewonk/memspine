"""Child process for the RM-152 real-process crash gate.

The parent owns this process. Every barrier follows a completed Mongo call, and
the child waits on stdin until the parent kills it or explicitly resumes it.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from memspine import Engine
    from memspine.schemas.durable.common import OwnerScope


def emit(**values: Any) -> None:
    expected = Path(os.environ["RM152_CRASH_SOURCE_ROOT"]).resolve(strict=True)
    modules = {
        name: str(Path(module.__file__).resolve(strict=True))
        for name, module in sorted(sys.modules.items())
        if name.startswith("memspine") and getattr(module, "__file__", None)
    }
    mismatches = [name for name, path in modules.items() if not Path(path).is_relative_to(expected)]
    assert not mismatches, f"child imported {len(mismatches)} modules outside expected source"
    Path(os.environ["RM152_CRASH_IMPORT_AUDIT"]).write_text(
        json.dumps({"modules": modules, "mismatches": mismatches}, sort_keys=True),
        encoding="utf-8",
    )
    print(json.dumps(values, sort_keys=True, default=str), flush=True)


def barrier(name: str, **values: Any) -> None:
    emit(barrier=name, pid=os.getpid(), **values)
    if sys.stdin.readline() != "continue\n":
        raise RuntimeError("parent closed barrier without killing or continuing")


def scope() -> OwnerScope:
    from memspine.schemas.durable.common import OwnerScope

    return OwnerScope(tenant="rm152", owner="crash", owner_kind="user")


def source() -> dict[str, Any]:
    return {
        "record_id": "source-a",
        "source_id": "source-a",
        "source_version": 1,
        "content_hash": "hash-source-a",
    }


def effect(sources: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "effect_id": "effect-a",
        "layer": "facts",
        "identity": {"sources": sources},
        "count": 1,
        "artifact": {"records": ["fact-a"]},
    }


def engine(database: str) -> Engine:
    from memspine import Engine

    return Engine(
        template="core",
        dotenv_path=None,
        deployment={
            "id": "rm152-crash-" + database,
            "data_dir": os.environ["RM152_CRASH_DATA_DIR"],
        },
        storage={
            "records": {
                "provider": "mongodb",
                "settings": {"url": os.environ["MEMSPINE_TEST_MONGO_URL"], "database": database},
            }
        },
        model={
            "embedding": {"provider": "hash", "settings": {}},
            "llm": {
                "window_extract": {
                    "provider": "openai_compatible",
                    "timeout_s": 60.0,
                    "settings": {"api_base": "http://test.invalid/v1", "model": "stub/window"},
                }
            },
        },
        memories={"episodic": {"enabled": True}, "semantic": {"enabled": True}},
        write={
            "window_extract": "facts",
            "window_async": False,
            "window_idle_s": 0.0,
            "window_max_turns": 64,
        },
        workers={"outbox": True, "transport": "inline"},
    )


def stub_router() -> Any:
    from memspine.services.llm.base import LLMRouter

    path = Path(__file__).resolve().parents[1] / "unit" / "wiring" / "test_w2_01_intake.py"
    spec = importlib.util.spec_from_file_location("rm152_crash_stub", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    async def router(_config: Any, _hooks: object = None, _wiring: object = None) -> LLMRouter:
        return LLMRouter({"window_extract": module._StubWindowLLM()})

    return router


TURNS = [
    {"message_id": "turn-0", "role": "user", "content": "First durable message"},
    {"message_id": "turn-1", "role": "assistant", "content": "Second durable message"},
]


async def intake(mode: str, database: str) -> None:
    import memspine.runtime.container as container
    from memspine.ingest.gateway import gateway_of

    container.build_llm_router = stub_router()
    app = engine(database)
    await app.start()
    try:
        gateway = gateway_of(app)
        if mode == "intake_accept":
            gateway.fault = lambda name: barrier("intake_accept") if name == "post_commit" else None
        elif mode == "intake_prefix":
            original = app._append_and_project
            seen = 0

            async def first_record(event: Any) -> None:
                nonlocal seen
                await original(event)
                if event.kind.value == "memory.write":
                    seen += 1
                    if seen == 1:
                        barrier("intake_prefix", record_id=event.payload["record"]["record_id"])

            app._append_and_project = first_record
        rows = await app.ingest_messages(TURNS, namespace="rm152/crash", session_id="s1")
        receipt = gateway.last_receipt
        emit(
            result="intake",
            ids=[row.record_id for row in rows],
            intent_id=None if receipt is None else receipt.intent_id,
        )
    finally:
        await app.stop()


async def outbox(mode: str, database: str) -> None:
    from memspine.clients.mongodb import MongoConnector, MongoSpec
    from memspine.runtime.jobs import Job, JobBook
    from memspine.runtime.outbox_mongo import MongoOutboxStore
    from memspine.services.storage.mongodb import MongoRecordsStore

    connector = MongoConnector(MongoSpec(os.environ["MEMSPINE_TEST_MONGO_URL"], database=database))
    await connector.open()
    records = MongoRecordsStore(connector)
    await records.start()
    book = MongoOutboxStore(connector.sync_database())
    s = scope()
    now = datetime.now(UTC)
    clock = lambda: datetime.now(UTC)
    jobs = JobBook(book, clock)
    try:
        if mode in ("outbox_claim", "outbox_authorize", "outbox_effect_complete"):
            for i in range(3 if mode == "outbox_claim" else 1):
                assert (
                    book.put_item(
                        s,
                        "window",
                        {
                            "kind": "window",
                            "record_ids": ["source-a"],
                            "window_key": f"w-{i}",
                            "reason": "flush",
                            "session": None,
                            "conversation_id": None,
                        },
                        now,
                    )
                    == i
                )
            job = Job(
                "crash-job",
                book.next_seq(),
                s,
                "window",
                2 if mode == "outbox_claim" else 0,
                "queued",
                now,
            )
            book.put_job(job)
            claim = jobs.claim(
                "first-worker",
                timedelta(seconds=2 if mode == "outbox_claim" else 60),
                scope=s,
                stage="window",
            )
            assert claim is not None
            if mode == "outbox_claim":
                barrier("outbox_claim", job_id=job.job_id, epoch=claim.lease.epoch)
            else:
                assert book.mark_sources(s, "window", [source()], now) == []
                snapshots = book.source_snapshots(s, "window", ["source-a"])
                from memspine.runtime.outbox_port import EffectFence

                value = book.authorize_effects(
                    job_id=job.job_id,
                    epoch=claim.lease.epoch,
                    scope=s,
                    stage="window",
                    offset=0,
                    effects=[effect(snapshots)],
                    sources=snapshots,
                    at=now,
                )
                assert value is EffectFence.AUTHORIZED
                if mode == "outbox_authorize":
                    barrier("outbox_authorize", job_id=job.job_id, epoch=claim.lease.epoch)
                value = book.finalize_effects(
                    job_id=job.job_id,
                    epoch=claim.lease.epoch,
                    effects=[effect(snapshots)],
                    failure=None,
                    at=datetime.now(UTC),
                )
                assert value is EffectFence.OK
                barrier("outbox_effect_complete", job_id=job.job_id, epoch=claim.lease.epoch)
        elif mode == "outbox_control":
            assert (
                book.put_item(
                    s,
                    "window",
                    {
                        "kind": "window",
                        "record_ids": [],
                        "window_key": "control",
                        "reason": "flush",
                        "session": None,
                        "conversation_id": None,
                    },
                    now,
                )
                == 0
            )
            handle = jobs.enqueue(s, "window", 0)
            claim = jobs.claim("control-worker", timedelta(minutes=1), scope=s, stage="window")
            assert claim is not None and claim.job.job_id == handle.job_id
            assert jobs.commit(handle.job_id, claim.lease.epoch).ok
            p = jobs.progress(s, "window")
            emit(
                result="outbox_control",
                job_id=handle.job_id,
                state=jobs.get(handle.job_id).state,
                watermark=p.watermark,
                target=p.target_offset,
                jobs=len(book.jobs()),
            )
        elif mode == "outbox_rollback":

            def pending(session: Any) -> None:
                book._c("outbox_effect").insert_one(
                    {"effect_id": "uncommitted-effect", "state": "authorized"},
                    session=session,
                )
                barrier("outbox_rollback")

            book._transaction(pending)
        elif mode == "outbox_rollback_recover":
            count = book._c("outbox_effect").count_documents({})
            emit(result="outbox_rollback_recover", effects=count)
            assert count == 0
        elif mode == "outbox_recover_claim":
            stale = int(os.environ["RM152_CRASH_STALE_EPOCH"])
            await asyncio.sleep(2.2)
            claim = jobs.claim("recovery-worker", timedelta(minutes=1), scope=s, stage="window")
            assert claim is not None and claim.lease.epoch > stale
            old = jobs.checkpoint("crash-job", stale, 0)
            assert not old.ok and old.reason == "stale epoch"
            assert jobs.checkpoint(
                "crash-job", claim.lease.epoch, 1, {1: ("raised", "transient")}
            ).ok
            assert jobs.commit("crash-job", claim.lease.epoch).ok
            p = jobs.progress(s, "window")
            emit(
                result="claim_recovery",
                epoch=claim.lease.epoch,
                watermark=p.watermark,
                target=p.target_offset,
                holes=[h.model_dump(mode="json") for h in p.holes],
                jobs=len(book.jobs()),
            )
        elif mode == "outbox_recover_erased":
            from memspine.runtime.outbox_port import EffectFence

            snapshots = [dict(source(), namespace=s.owner, erasure_generation=0)]
            refused = book.mark_sources(s, "window", [source()], now)
            result = book.finalize_effects(
                job_id="crash-job", epoch=1, effects=[effect(snapshots)], failure=None, at=now
            )
            emit(
                result="erased_recovery",
                refused=refused,
                finalize=result.value,
                effects=len(book.effect_status(s)),
                erased=book.erased_sources(s, "window", ["source-a"]),
            )
            assert refused == ["source-a"] and result is EffectFence.STALE_SOURCE
        elif mode == "outbox_recover_effect":
            from memspine.runtime.outbox_port import EffectFence

            snapshots = book.source_snapshots(s, "window", ["source-a"])
            result = book.authorize_effects(
                job_id="crash-job",
                epoch=1,
                scope=s,
                stage="window",
                offset=0,
                effects=[effect(snapshots)],
                sources=snapshots,
                at=now,
            )
            assert result is EffectFence.COMPLETE
            assert jobs.commit("crash-job", 1).ok
            p = jobs.progress(s, "window")
            emit(
                result="effect_recovery",
                replay=result.value,
                state=jobs.get("crash-job").state,
                watermark=p.watermark,
                target=p.target_offset,
                effects=len(book.effect_status(s)),
            )
        else:
            raise ValueError(mode)
    finally:
        await records.stop()
        await connector.close()


async def main() -> None:
    mode, database = sys.argv[1:3]
    if mode == "bad_startup":
        emit(
            import_proof=str(Path(__file__)),
            pid=os.getpid(),
            parent_pid=os.getppid(),
            executable=sys.executable,
            base_executable=sys._base_executable,
            mode=mode,
        )
        sys.stdin.readline()
        return
    if mode == "bad_barrier":
        emit(
            import_proof=str(
                Path(__file__).resolve(strict=True).parents[2] / "src" / "memspine" / "__init__.py"
            ),
            pid=os.getpid(),
            parent_pid=os.getppid(),
            executable=sys.executable,
            base_executable=sys._base_executable,
            mode=mode,
        )
        if sys.stdin.readline() != "continue\n":
            return
        sys.stdin.readline()
        return
    expected = Path(os.environ["RM152_CRASH_SOURCE_ROOT"]).resolve(strict=True)
    import memspine

    actual = Path(memspine.__file__).resolve(strict=True)
    if not actual.is_relative_to(expected):
        raise RuntimeError("child imported a different source root")
    emit(
        import_proof=str(actual),
        pid=os.getpid(),
        parent_pid=os.getppid(),
        executable=sys.executable,
        base_executable=sys._base_executable,
        mode=mode,
    )
    if sys.stdin.readline() != "continue\n":
        return
    if mode.startswith("intake"):
        await intake(mode, database)
    else:
        await outbox(mode, database)


if __name__ == "__main__":
    if sys.argv[1] == "bad_nohello":
        sys.stdin.readline()
        raise SystemExit(0)
    if sys.argv[1] == "bad_spoof_hello":
        print(
            json.dumps(
                {
                    "hello": True,
                    "pid": int(os.environ["RM152_CRASH_SPOOF_PID"]),
                    "parent_pid": os.getppid(),
                    "executable": sys.executable,
                }
            ),
            flush=True,
        )
        sys.stdin.readline()
        raise SystemExit(0)
    print(
        json.dumps(
            {
                "hello": True,
                "pid": os.getpid(),
                "parent_pid": os.getppid(),
                "executable": sys.executable,
            }
        ),
        flush=True,
    )
    asyncio.run(main())
