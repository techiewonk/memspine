"""Owned Temporal Activity worker for the RM-152 native process-death gate.

The barrier wraps a completed production Mongo operation. It does not replace
the Activity, lease, effect door, or Temporal retry path.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any


def emit(**row: Any) -> None:
    expected = Path(os.environ["RM152_TEMPORAL_SOURCE_ROOT"]).resolve(strict=True)
    modules = {
        name: str(Path(module.__file__).resolve(strict=True))
        for name, module in sorted(sys.modules.items())
        if name.startswith("memspine") and getattr(module, "__file__", None)
    }
    mismatches = [name for name, path in modules.items() if not Path(path).is_relative_to(expected)]
    assert not mismatches, f"{len(mismatches)} imports outside candidate source"
    Path(os.environ["RM152_TEMPORAL_IMPORT_AUDIT"]).write_text(
        json.dumps({"modules": modules, "mismatches": mismatches}, sort_keys=True),
        encoding="utf-8",
    )
    print(json.dumps({**row, "pid": os.getpid()}, sort_keys=True, default=str), flush=True)


def barrier(name: str, **row: Any) -> None:
    emit(barrier=name, **row)
    if sys.stdin.readline() != "continue\n":
        raise RuntimeError("parent closed a live Activity barrier")


async def control_line() -> str:
    """Read parent commands without blocking Temporal's asyncio worker loop."""
    return await asyncio.to_thread(sys.stdin.readline)


async def async_barrier(name: str, **row: Any) -> None:
    emit(barrier=name, **row)
    if await control_line() != "continue\n":
        raise RuntimeError("parent closed a pre-dispatch barrier")


async def main() -> None:
    import memspine
    import memspine.runtime.container as container
    from memspine import Engine
    from memspine.runtime.outbox_mongo import MongoOutboxStore
    from memspine.runtime.outbox_port import EffectFence
    from memspine.runtime.temporal_outbox import TemporalOutboxRunner
    from memspine.services.llm.base import LLMRouter

    expected = Path(os.environ["RM152_TEMPORAL_SOURCE_ROOT"]).resolve(strict=True)
    assert Path(memspine.__file__).resolve(strict=True).is_relative_to(expected)
    mode, database = sys.argv[1:3]
    config = json.loads(Path(os.environ["RM152_TEMPORAL_CONFIG"]).read_text(encoding="utf-8"))
    assert config["storage"]["records"]["settings"]["database"] == database

    async def router(_config: Any, _hooks: Any = None, _wiring: Any = None) -> LLMRouter:
        return LLMRouter({})

    container.build_llm_router = router
    if mode != "replacement":
        real_drain = TemporalOutboxRunner.drain
        scheduled = False

        async def drain_after_parent_seals_schedule(
            self: TemporalOutboxRunner, scope: Any = None
        ) -> Any:
            nonlocal scheduled
            if (
                not scheduled
                and scope is not None
                and scope.owner == os.environ["RM152_TEMPORAL_NAMESPACE"]
            ):
                scheduled = True
                await async_barrier("scheduled", stage="window", owner=scope.owner)
            return await real_drain(self, scope)

        TemporalOutboxRunner.drain = drain_after_parent_seals_schedule
    if mode == "claim":
        original = MongoOutboxStore.claim_job
        fired = False

        def claim(self: MongoOutboxStore, *args: Any, **kwargs: Any) -> Any:
            nonlocal fired
            result = original(self, *args, **kwargs)
            if (
                result is not None
                and not fired
                and result.stage == "window"
                and result.scope.owner == os.environ["RM152_TEMPORAL_NAMESPACE"]
            ):
                fired = True
                barrier("claim", stage=result.stage, job_id=result.job_id, epoch=result.epoch)
            return result

        MongoOutboxStore.claim_job = claim
    elif mode == "effect":
        original_effect = MongoOutboxStore.finalize_effects
        fired = False

        def finalize(self: MongoOutboxStore, *args: Any, **kwargs: Any) -> Any:
            nonlocal fired
            result = original_effect(self, *args, **kwargs)
            job = self._jobs.find_one({"_id": kwargs["job_id"]}, {"stage": 1, "owner": 1})
            if (
                result is EffectFence.OK
                and not fired
                and kwargs.get("effects")
                and any(
                    effect["layer"] == "facts" and int(effect["count"]) > 0
                    for effect in kwargs["effects"]
                )
                and job is not None
                and job.get("stage") == "window"
                and job.get("owner") == os.environ["RM152_TEMPORAL_NAMESPACE"]
            ):
                fired = True
                barrier(
                    "effect",
                    stage="window",
                    job_id=kwargs["job_id"],
                    epoch=kwargs["epoch"],
                    effect_ids=[row["effect_id"] for row in kwargs["effects"]],
                )
            return result

        MongoOutboxStore.finalize_effects = finalize
    else:
        assert mode in {"control", "replacement"}

    emit(
        import_proof=str(Path(memspine.__file__).resolve(strict=True)),
        mode=mode,
        parent_pid=os.getppid(),
        executable=sys.executable,
        base_executable=sys._base_executable,
    )
    if await control_line() != "continue\n":
        return
    app = Engine(template="core", dotenv_path=None, **config)
    await app.start()
    try:
        emit(result="ready", mode=mode)
        if mode != "replacement":
            if await control_line() != "produce\n":
                raise RuntimeError("parent did not authorize owned public ingestion")
            namespace = os.environ["RM152_TEMPORAL_NAMESPACE"]
            accepted: list[str] = []
            for offset, (sender, organisation) in enumerate(
                (("Mira", "Acme"), ("Noor", "Beta"), ("Tomasz", "Delta"))
            ):
                records = await app.ingest_messages(
                    [
                        {
                            "message_id": f"turn-{offset}",
                            "role": "user",
                            "sender": {"id": sender},
                            "content": f"I work for {organisation}.",
                            "created_at": "2026-10-24T10:00:00+00:00",
                        }
                    ],
                    namespace=namespace,
                    session_id=f"session-{offset}",
                )
                assert len(records) == 1
                accepted.append(records[0].record_id)
            emit(result="accepted", ids=accepted)
            await app.flush_windows(namespace, final=True)
            emit(result="flushed")
        if await control_line() != "stop\n":
            raise RuntimeError("parent closed worker without an owned stop")
    finally:
        await app.stop()


if __name__ == "__main__":
    print(json.dumps({"hello": True, "pid": os.getpid(), "parent_pid": os.getppid()}), flush=True)
    asyncio.run(main())
