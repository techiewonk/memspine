"""Core and simple-profile acceptance with the real pinned default ONNX embedder.

Requires an explicitly populated, pinned local model cache. The test refuses
network and disables reranking and generative roles; it never substitutes hash
embeddings. The simple profile is the ``base`` template (ADR-093).
"""

from __future__ import annotations

import contextvars
import socket
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import urllib3.util.connection  # noqa: F401 - probes local IPv6 on first import, so before the guard

from memspine import Engine
from memspine.clients.weights.onnx_catalogue import CATALOGUE, pinned_file
from memspine.clients.weights.onnx_files import cached_file, require_cached, sha256_file
from memspine.config.loader import load_config
from memspine.config.schema.providers import OnnxEmbeddingSettings
from memspine.services.cache.semantic import CachedEmbedding
from memspine.services.embedding.onnx import OnnxEmbedding


def _engine(template: str, path: Path) -> Engine:
    return Engine(
        template=template,
        dotenv_path=None,
        deployment={"id": f"rm49-default-{template}"},
        storage={
            "records": {
                "provider": "sqlite",
                "settings": {"path": str(path), "busy_timeout_s": 5.0},
            }
        },
        model={"rerank": {"chain": []}},
    )


@pytest.fixture
def offline_guard(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, int]]:
    """Deny network, allowing only the exact Windows asyncio self-pipe socketpair."""
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    active = {"enabled": True}
    pair_context: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
        "rm49_socketpair", default=None
    )
    counts = {"network_attempts": 0, "selfpipe_actions": 0}
    original_socketpair = socket.socketpair

    def local_socketpair(*args: Any, **kwargs: Any) -> tuple[socket.socket, socket.socket]:
        token = pair_context.set({"listener": None})
        try:
            return original_socketpair(*args, **kwargs)
        finally:
            pair_context.reset(token)

    def audit(event: str, args: tuple[Any, ...]) -> None:
        if not active["enabled"] or event not in {
            "socket.connect",
            "socket.bind",
            "socket.getaddrinfo",
        }:
            return
        pair = pair_context.get()
        if pair is not None and event in {"socket.connect", "socket.bind"}:
            sock, address = args
            loopback = isinstance(address, tuple) and address[0] in {"127.0.0.1", "::1"}
            if event == "socket.bind" and loopback and address[1] == 0:
                pair["listener"] = sock
                counts["selfpipe_actions"] += 1
                return
            listener = pair["listener"]
            if (
                event == "socket.connect"
                and loopback
                and listener is not None
                and address == listener.getsockname()
            ):
                counts["selfpipe_actions"] += 1
                return
        counts["network_attempts"] += 1
        raise AssertionError("real-default acceptance attempted external network activity")

    monkeypatch.setattr(socket, "socketpair", local_socketpair)
    sys.addaudithook(audit)
    try:
        with pytest.raises(AssertionError, match="external network"):
            socket.getaddrinfo("localhost", 1)

        def blocked_thread_connect() -> None:
            with socket.socket() as client:
                client.connect(("127.0.0.1", 1))

        with ThreadPoolExecutor(max_workers=1) as executor:
            with pytest.raises(AssertionError, match="external network"):
                executor.submit(blocked_thread_connect).result()
        assert counts["network_attempts"] == 2
        counts["network_attempts"] = 0
        yield counts
    finally:
        active["enabled"] = False


@pytest.mark.parametrize("template,profile", [("core", "core"), ("base", "simple")])
async def test_real_default_embedding_public_write_search_reopen_and_forget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    offline_guard: dict[str, int],
    record_property: Any,
    template: str,
    profile: str,
) -> None:
    model = OnnxEmbeddingSettings().model
    spec = CATALOGUE[model]
    assert model == "BAAI/bge-small-en-v1.5"
    assert spec.repo == "Qdrant/bge-small-en-v1.5-onnx-Q"
    assert spec.revision == "aa8f8b060edb00e03bfdd08813a2949946c8ba55"
    assert spec.model_file == "model_optimized.onnx"
    model_pin = pinned_file(spec, spec.model_file)
    assert model_pin is not None
    assert model_pin.sha256 == "51f1bd0addd6e859e42c2c8021a5e5461385bb676a649f4b269aa445449f2431"
    require_cached(model, spec, verify=True)  # pinned bytes, before any model load
    model_path = cached_file(spec, spec.model_file)
    assert model_path is not None
    assert sha256_file(model_path) == model_pin.sha256

    resolved = load_config(
        template=template,
        overrides={"model": {"rerank": {"chain": []}}},
    ).config
    assert resolved.profile == profile
    assert resolved.model.embedding.provider == "onnx"
    assert resolved.model.embedding.settings == {}
    assert resolved.model.rerank.chain == []
    assert resolved.model.llm == {}

    calls = {"document": 0, "query": 0}
    original_embed = OnnxEmbedding.embed
    original_query = OnnxEmbedding.embed_queries

    async def counted_embed(self: OnnxEmbedding, texts: list[str]) -> list[list[float]]:
        calls["document"] += len(texts)
        return await original_embed(self, texts)

    async def counted_query(self: OnnxEmbedding, texts: list[str]) -> list[list[float]]:
        calls["query"] += len(texts)
        return await original_query(self, texts)

    monkeypatch.setattr(OnnxEmbedding, "embed", counted_embed)
    monkeypatch.setattr(OnnxEmbedding, "embed_queries", counted_query)
    path = tmp_path / f"{template}.sqlite"
    eng = _engine(template, path)
    await eng.start()
    try:
        assert isinstance(eng._embedder, CachedEmbedding)
        assert isinstance(eng._embedder._inner, OnnxEmbedding)
        assert model in eng._embedder.embedder_id
        assert eng._config().model.rerank.chain == []
        record = await eng.write(
            "The violet observatory has a calibrated telescope 8719.",
            namespace="rm49/default",
            memory_type="semantic",
        )
        assert calls["document"] >= 1
        hits = await eng.search(
            "violet observatory calibrated telescope 8719", namespace="rm49/default"
        )
        assert record.record_id in {r.record_id for r, _ in hits}
        assert calls["query"] >= 1
        assert not await eng.search(
            "violet observatory calibrated telescope 8719", namespace="rm49/foreign"
        )
    finally:
        await eng.stop()

    reopened = _engine(template, path)
    await reopened.start()
    try:
        assert isinstance(reopened._embedder, CachedEmbedding)
        assert isinstance(reopened._embedder._inner, OnnxEmbedding)
        assert record.record_id in {
            r.record_id
            for r, _ in await reopened.search(
                "violet observatory calibrated telescope 8719", namespace="rm49/default"
            )
        }
        await reopened.forget(record.record_id, namespace="rm49/default", hard=True)
        await reopened.rebuild()
        assert record.record_id not in {
            r.record_id
            for r, _ in await reopened.search(
                "violet observatory calibrated telescope 8719", namespace="rm49/default"
            )
        }
    finally:
        await reopened.stop()
    record_property("onnx_document_embeddings", calls["document"])
    record_property("onnx_query_embeddings", calls["query"])
    record_property("onnx_model_sha256", model_pin.sha256)
    record_property("blocked_external_network_attempts", offline_guard["network_attempts"])
    record_property("allowed_stdlib_selfpipe_actions", offline_guard["selfpipe_actions"])
    assert offline_guard["network_attempts"] == 0
