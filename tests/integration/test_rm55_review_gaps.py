"""Independent review regressions for public reads of resettable projections."""

from __future__ import annotations

import asyncio

import pytest

from memspine import Engine


@pytest.mark.asyncio
@pytest.mark.parametrize("graph_enabled", [False, True])
@pytest.mark.parametrize("verb", ["vet", "forget_requests", "verify_forget"])
async def test_projected_public_read_drains_before_reset_and_new_read_waits(
    tmp_path, monkeypatch, graph_enabled, verb
):
    eng = Engine(
        template="core",
        dotenv_path=None,
        storage={
            "records": {"provider": "sqlite", "settings": {"path": str(tmp_path / "read.sqlite")}}
        },
        model={"embedding": {"provider": "hash", "settings": {}}},
        memories={"semantic": {"enabled": True}, "associative": {"enabled": graph_enabled}},
    )
    await eng.start()
    record = await eng.write("Alice lives in Paris", entity="Alice", attribute="lives")
    storage = eng._require_started()
    method_name = "get_record" if verb == "verify_forget" else "list_records"
    original_read = getattr(storage, method_name)
    entered, release_old = asyncio.Event(), asyncio.Event()

    async def held_read(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            await release_old.wait()
        return await original_read(*args, **kwargs)

    monkeypatch.setattr(storage, method_name, held_read)
    projected = next(p for p in eng._projectors if p.name == "records")
    original_reset = projected.reset
    cleared, release_reset = asyncio.Event(), asyncio.Event()

    async def paused_reset():
        await original_reset()
        cleared.set()
        await release_reset.wait()

    monkeypatch.setattr(projected, "reset", paused_reset)

    async def read():
        if verb == "vet":
            return await eng.vet("Alice lives in London")
        if verb == "forget_requests":
            return await eng.forget_requests()
        return await eng.verify_forget(record.record_id)

    old = asyncio.create_task(read())
    rebuild = new = None
    try:
        await asyncio.wait_for(entered.wait(), 10)
        port = eng._maintenance_gate.port
        original_begin = port.begin
        fenced = asyncio.Event()

        async def signalled_begin(*args, **kwargs):
            token = await original_begin(*args, **kwargs)
            fenced.set()
            return token

        monkeypatch.setattr(port, "begin", signalled_begin)
        rebuild = asyncio.create_task(eng.rebuild())
        await asyncio.wait_for(fenced.wait(), 10)
        assert not cleared.is_set()
        release_old.set()
        old_result = await asyncio.wait_for(old, 10)
        await asyncio.wait_for(cleared.wait(), 10)
        new = asyncio.create_task(read())
        await asyncio.sleep(0)
        assert not new.done()
        release_reset.set()
        new_result = await asyncio.wait_for(new, 10)
        assert type(new_result) is type(old_result)
        await asyncio.wait_for(rebuild, 10)
    finally:
        release_old.set()
        release_reset.set()
        await asyncio.gather(
            old, *(task for task in (rebuild, new) if task), return_exceptions=True
        )
        await eng.stop()
