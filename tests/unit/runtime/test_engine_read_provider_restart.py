"""Model-free regression coverage for lazy read providers across Engine restarts."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from memspine import Engine
from memspine.config.schema.model import RerankStage
from memspine.exceptions import ConfigError, MissingServiceError
from memspine.providers.contexts import RerankerBuildContext
from memspine.providers.contracts import BuildResult, ProviderRef
from memspine.providers.lifecycle import LifecycleState
from memspine.providers.registry import ProviderDescriptor, get_registry
from memspine.providers.rerank import register_reranker
from memspine.providers.settings import StrictSettings
from memspine.read.pipeline import rerank as read_rerank


class _Settings(StrictSettings):
    model: str


class _Reranker:
    def __init__(self, generation: int) -> None:
        self.generation = generation
        self.reranker_id = f"fake:{generation}"
        self.closed = False
        self.invocations = 0
        self.closes = 0

    async def rerank(self, query: str, documents: list[str]) -> list[float]:
        if self.closed:
            raise RuntimeError("fake reranker was released")
        self.invocations += 1
        return [float(query.lower() in document.lower()) for document in documents]

    async def close(self) -> None:
        self.closes += 1
        self.closed = True


class _Builder:
    def __init__(
        self, name: str, *, unavailable_first: bool = False, fail_close: bool = False
    ) -> None:
        self.ref = ProviderRef("rerank", name)
        self.built: list[_Reranker] = []
        self.calls = 0
        self.unavailable_first = unavailable_first
        self.fail_close = fail_close

    async def build(
        self, _settings: _Settings, context: RerankerBuildContext
    ) -> BuildResult[_Reranker]:
        self.calls += 1
        if self.unavailable_first and self.calls == 1:
            raise MissingServiceError("fake missing model")
        service = _Reranker(self.calls)
        self.built.append(service)

        async def close() -> None:
            await service.close()
            if self.fail_close:
                raise RuntimeError("fake closer failed")

        ref = context.shared.resources.own(f"fake-reranker-{self.ref.name}", close)
        return BuildResult(service, self.ref, (ref,), frozenset({"rerank"}))


def _register(name: str, builder: _Builder) -> None:
    register_reranker(
        ProviderDescriptor(builder.ref, _Settings, frozenset({"rerank"}), (), builder)
    )


def _engine(path: Path, *names: str) -> Engine:
    return Engine(
        template="core",
        dotenv_path=None,
        storage={"records": {"provider": "sqlite", "settings": {"path": str(path)}}},
        model={
            "embedding": {"provider": "hash", "settings": {}},
            "rerank": {
                "chain": [{"provider": name, "settings": {"model": "fake"}} for name in names],
                "search_pool": 8 if names else 0,
            },
        },
        read={"hybrid": False},
        memories={"semantic": {"enabled": True}},
    )


@pytest.mark.asyncio
async def test_public_search_and_fallback_use_fresh_owned_services_after_restart(
    tmp_path: Path,
) -> None:
    first = _Builder("restart_first")
    fallback = _Builder("restart_fallback")
    for builder in (first, fallback):
        _register(builder.ref.name, builder)
    engine = _engine(tmp_path / "restart.db", first.ref.name, fallback.ref.name)
    try:
        await engine.start()
        await engine.write("violet garden note")
        before = await engine.search("violet garden", top_k=1)
        assert before and before[0][0].content == "violet garden note"
        assert first.built[0].invocations > 0
        stage = RerankStage(provider=fallback.ref.name, settings={"model": "fake"})
        rerank_cfg = engine._config().model.rerank
        assert await read_rerank._chain_provider(engine, stage, rerank_cfg) is fallback.built[0]
        assert await read_rerank._chain_provider(engine, stage, rerank_cfg) is fallback.built[0]
        assert first.calls == fallback.calls == 1
        assert engine.__dict__["_rerank_chain_cache"]
        await engine.stop()
        assert [item.closes for item in first.built + fallback.built] == [1, 1]
        assert engine._reranker is None
        assert not engine._reranker_build_results
        assert "_rerank_chain_cache" not in engine.__dict__
        await engine.start()
        after = await engine.search("violet garden", top_k=1)
        assert after and after[0][0].content == "violet garden note"
        assert first.built[1].invocations > 0 and not first.built[1].closed
        assert (
            await read_rerank._chain_provider(engine, stage, engine._config().model.rerank)
            is fallback.built[1]
        )
        assert first.calls == fallback.calls == 2
        await engine.stop()
        await engine.stop()
        assert [item.closes for item in first.built + fallback.built] == [1, 1, 1, 1]
    finally:
        if engine._started:
            await engine.stop()
        for builder in (first, fallback):
            get_registry("rerankers").unregister(builder.ref.name)


@pytest.mark.asyncio
async def test_unavailable_first_and_fallback_are_sticky_only_within_lifecycle(
    tmp_path: Path,
) -> None:
    first = _Builder("restart_unavailable_first", unavailable_first=True)
    fallback = _Builder("restart_unavailable_fallback", unavailable_first=True)
    for builder in (first, fallback):
        _register(builder.ref.name, builder)
    engine = _engine(tmp_path / "unavailable.db", first.ref.name, fallback.ref.name)
    stage = RerankStage(provider=fallback.ref.name, settings={"model": "fake"})
    try:
        await engine.start()
        assert await engine._rerank_provider() is None
        assert await engine._rerank_provider() is None
        assert engine._rerank_unavailable and first.calls == 1
        assert (
            await read_rerank._chain_provider(engine, stage, engine._config().model.rerank) is None
        )
        assert (
            await read_rerank._chain_provider(engine, stage, engine._config().model.rerank) is None
        )
        assert fallback.calls == 1
        await engine.stop()
        await engine.start()
        assert await engine._rerank_provider() is first.built[0]
        assert (
            await read_rerank._chain_provider(engine, stage, engine._config().model.rerank)
            is fallback.built[0]
        )
        assert first.calls == fallback.calls == 2
    finally:
        await engine.stop()
        for builder in (first, fallback):
            get_registry("rerankers").unregister(builder.ref.name)


@pytest.mark.asyncio
async def test_programming_error_from_builder_is_not_classified_as_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builder = _Builder("restart_programming_error")

    async def programming_error(_settings: _Settings, _context: RerankerBuildContext) -> Any:
        raise RuntimeError("programming error")

    monkeypatch.setattr(builder, "build", programming_error)
    _register(builder.ref.name, builder)
    engine = _engine(tmp_path / "programming.db", builder.ref.name)
    try:
        await engine.start()
        with pytest.raises(RuntimeError, match="programming error"):
            await engine._rerank_provider()
        assert not engine._rerank_unavailable
    finally:
        await engine.stop()
        get_registry("rerankers").unregister(builder.ref.name)


class _StaticFake:
    def __init__(self) -> None:
        self.closed = False
        self.calls = 0
        self.closes = 0

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if self.closed:
            raise RuntimeError("static weights were released")
        self.calls += 1
        return [[1.0, 0.0] for _ in texts]

    async def aclose(self) -> None:
        self.closes += 1
        self.closed = True


def _static_candidates() -> list[tuple[Any, float]]:
    # More than the prefilter's keep window, so fake.embed must run.
    return [(SimpleNamespace(content=f"garden note {index}"), 0.5) for index in range(30)]


def _fake_static_import(patch: pytest.MonkeyPatch) -> None:
    module = ModuleType("memspine.services.embedding.static")
    module.__dict__["StaticEmbedder"] = _StaticFake
    patch.setitem(sys.modules, module.__name__, module)


@pytest.mark.asyncio
async def test_closed_cached_static_lease_is_rebuilt_on_same_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import memspine.providers.rerank as provider_rerank

    engine = _engine(tmp_path / "static-lease.db")
    first, second = _StaticFake(), _StaticFake()
    candidates = _static_candidates()
    try:
        await engine.start()
        manager = engine._provider_resources
        assert manager is not None
        manager.own("fake-static", first.aclose)
        engine._static_embedder = first  # type: ignore[assignment]
        assert await read_rerank._static_embedding_prefilter(engine, "garden", candidates, 1)
        assert first.calls == 1 and not first.closed
        # Keep the live first service cached through actual provider teardown.
        await engine.stop()
        assert first.closed and first.closes == 1
        await engine.start()
        factory_calls = 0

        def fresh_static(_registry: Any) -> _StaticFake:
            nonlocal factory_calls
            factory_calls += 1
            return second

        with monkeypatch.context() as patch:
            _fake_static_import(patch)
            patch.setattr(provider_rerank, "static_prefilter_embedder", fresh_static)
            assert await read_rerank._static_embedding_prefilter(engine, "garden", candidates, 1)
        assert engine._static_embedder is second
        assert factory_calls == 1 and second.calls == 1 and not second.closed
        assert first.calls == 1  # the closed old service was never invoked again
        await engine.stop()
        assert first.closes == second.closes == 1
    finally:
        if engine._started:
            await engine.stop()


@pytest.mark.asyncio
async def test_static_unavailable_and_planned_chain_recompute_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import memspine.models.resolve as resolve
    import memspine.providers.rerank as provider_rerank

    engine = _engine(tmp_path / "static-unavailable.db")
    candidates = _static_candidates()
    fresh = _StaticFake()
    try:
        await engine.start()

        def missing_static(_registry: Any) -> Any:
            raise MissingServiceError("fake static extra absent")

        with monkeypatch.context() as patch:
            _fake_static_import(patch)
            patch.setattr(provider_rerank, "static_prefilter_embedder", missing_static)
            assert await read_rerank._static_embedding_prefilter(engine, "garden", candidates, 1)
        assert engine._static_unavailable and engine._static_embedder is None
        engine.__dict__["_rerank_planned_chain"] = [("old-plan", "cpu")]
        await engine.stop()
        assert not engine._static_unavailable
        assert "_rerank_planned_chain" not in engine.__dict__
        await engine.start()
        with monkeypatch.context() as patch:
            _fake_static_import(patch)
            patch.setattr(provider_rerank, "static_prefilter_embedder", lambda _registry: fresh)
            assert await read_rerank._static_embedding_prefilter(engine, "garden", candidates, 1)
        assert engine._static_embedder is fresh and fresh.calls == 1
        cfg = engine._config()
        planned_cfg = SimpleNamespace(
            model=SimpleNamespace(
                placement=SimpleNamespace(tiers=True),
                rerank=cfg.model.rerank,
                embedding=cfg.model.embedding,
            )
        )
        with monkeypatch.context() as patch:
            patch.setattr(engine, "_config", lambda: planned_cfg)
            patch.setattr(resolve, "resolve_models", lambda *args, **kwargs: object())
            patch.setattr(resolve, "rerank_chain", lambda _plan: [("onnx", "cpu")])
            planned = read_rerank._planned_chain(engine)
        assert planned is not None and planned != [("old-plan", "cpu")]
        assert engine.__dict__["_rerank_planned_chain"] is planned
    finally:
        await engine.stop()
    assert fresh.closed and fresh.closes == 1


@pytest.mark.asyncio
async def test_failed_owned_close_keeps_old_provider_and_blocks_restart(tmp_path: Path) -> None:
    builder = _Builder("restart_failed_close", fail_close=True)
    _register(builder.ref.name, builder)
    engine = _engine(tmp_path / "failed-close.db", builder.ref.name)
    try:
        await engine.start()
        service = await engine._rerank_provider()
        assert service is builder.built[0]
        manager = engine._provider_resources
        assert manager is not None
        with pytest.raises(RuntimeError, match="engine teardown incomplete"):
            await engine.stop()
        assert manager.states[f"fake-reranker-{builder.ref.name}"] is LifecycleState.FAILED
        assert engine._provider_resources is manager
        assert engine._reranker is service
        with pytest.raises(RuntimeError, match="engine teardown incomplete"):
            await engine.start()
        assert builder.calls == 1 and builder.built[0].closes == 1
    finally:
        get_registry("rerankers").unregister(builder.ref.name)


@pytest.mark.asyncio
async def test_successful_partial_start_cleanup_rebuilds_lazy_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builder = _Builder("restart_startup_failure")
    _register(builder.ref.name, builder)
    engine = _engine(tmp_path / "partial.db", builder.ref.name)
    original = Engine._build_windows
    failed = False

    def fail_once(self: Engine, config: Any) -> Any:
        nonlocal failed
        if not failed:
            failed = True
            # This is a synchronous startup seam; inject a cached, lifecycle-owned
            # fake here and let start() exercise its actual partial teardown.
            assert self._provider_resources is not None
            service = _Reranker(1)
            builder.built.append(service)
            self._provider_resources.own("startup-fake-reranker", service.close)
            self._reranker = service
            self._rerank_unavailable = True
            self.__dict__["_rerank_chain_cache"] = {"old": service}
            self.__dict__["_rerank_planned_chain"] = [("old", "cpu")]
            raise ConfigError("injected startup failure")
        return original(self, config)

    monkeypatch.setattr(Engine, "_build_windows", fail_once)
    try:
        with pytest.raises(ConfigError, match="injected startup failure"):
            await engine.start()
        assert builder.built[0].closes == 1
        assert engine._reranker is None and not engine._rerank_unavailable
        assert "_rerank_chain_cache" not in engine.__dict__
        assert "_rerank_planned_chain" not in engine.__dict__
        await engine.start()
        assert await engine._rerank_provider() is builder.built[1]
        assert builder.calls == 1
    finally:
        await engine.stop()
        get_registry("rerankers").unregister(builder.ref.name)


@pytest.mark.asyncio
async def test_start_waits_for_pending_stop_and_retryable_drain(tmp_path: Path) -> None:
    builder = _Builder("restart_pending_drain")
    _register(builder.ref.name, builder)
    engine = _engine(tmp_path / "pending.db", builder.ref.name)
    await engine.start()
    service = await engine._rerank_provider()
    entered = asyncio.Event()
    release = asyncio.Event()
    original_drain = engine._drain_reranker_build
    fail_once = False

    async def drain() -> None:
        nonlocal fail_once
        entered.set()
        await release.wait()
        if not fail_once:
            fail_once = True
            raise TimeoutError("controlled pre-dependency drain")
        await original_drain()

    engine._drain_reranker_build = drain  # type: ignore[method-assign]
    old_manager = engine._provider_resources
    stopping = asyncio.create_task(engine.stop())
    await entered.wait()
    starting = asyncio.create_task(engine.start())
    assert not starting.done()
    assert engine._provider_resources is old_manager
    release.set()
    with pytest.raises(RuntimeError, match="reranker build drain failed"):
        await stopping
    with pytest.raises(RuntimeError, match="reranker build drain failed"):
        await starting
    # The failed pre-dependency drain left the old generation running. A new
    # admission explicitly retries teardown before building fresh providers.
    assert engine._provider_resources is old_manager and engine._started
    assert engine._reranker is service and builder.built[0].closes == 0
    await engine.start()
    assert engine._provider_resources is not old_manager
    assert engine._started
    assert builder.built[0].closes == 1
    assert await engine._rerank_provider() is builder.built[1]
    await engine.stop()
    get_registry("rerankers").unregister(builder.ref.name)
