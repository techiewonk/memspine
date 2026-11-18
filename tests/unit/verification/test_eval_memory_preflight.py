"""Adversarial, invented-only controls for the local memory preflight."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

TOOLS = Path(__file__).resolve().parents[3] / "scripts/verification"
sys.path.insert(0, str(TOOLS))
import eval_local_qwen_profile as qwen_profile
import eval_memory_preflight as memory_preflight
from eval_local_qwen_profile import (
    CANONICAL_FIXTURE,
    ROOT_VERIFIED_STACK,
    QwenProfileError,
    build_memory_overlay,
    load_proposal,
)
from eval_memory_preflight import (
    CAPABILITIES,
    MemoryProfile,
    PreflightError,
    audit_cache,
    audit_effective_config,
    check_fixture,
    check_import_origins,
    check_interpreter,
    require_derivation_complete,
    resolve_audited_config,
)

STAGE_SRC = Path(__file__).resolve().parents[3] / "src"
FIXTURE = Path(__file__).resolve().parents[2] / "fixtures/eval_pilot/memory_no_generation.json"


def _resolved(store: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    sys.path.insert(0, str(STAGE_SRC))
    from memspine.config.loader import load_config

    overlay: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))["overlay"]
    use = json.loads(json.dumps(overlay))
    del use["dotenv_path"]
    use["storage"]["records"]["settings"]["path"] = str(store)
    return load_config(template="base", env={}, overrides=use).config.model_dump(
        mode="json"
    ), overlay


def test_effective_config_accepts_declared_ablation_and_preserves_derivation(
    tmp_path: Path,
) -> None:
    store = tmp_path / "scratch/memspine.db"
    config, overlay = _resolved(store)
    result = audit_effective_config(config, store_path=store, overlay=overlay)
    assert result["generative_roles"] == []
    assert result["reranker_ablation"] is True
    assert config["write"]["online_extractor"] is True
    assert config["workers"]["outbox"] is True


def test_qwen_fixture_branch_requires_exact_named_binding() -> None:
    with pytest.raises(PreflightError, match="reviewed runtime binding"):
        check_fixture(CANONICAL_FIXTURE, profile=MemoryProfile.LOCAL_QWEN_CPU_F32)
    binding = SimpleNamespace(
        inputs={
            "fixture": {
                "path": str(CANONICAL_FIXTURE),
                "sha256": hashlib.sha256(CANONICAL_FIXTURE.read_bytes()).hexdigest(),
            }
        }
    )
    chosen = check_fixture(CANONICAL_FIXTURE, binding, MemoryProfile.LOCAL_QWEN_CPU_F32)
    assert chosen["arm"] == "LOCAL_QWEN_CPU_F32_QWEN35_9B"
    with pytest.raises(QwenProfileError, match="independent pin"):
        check_fixture(FIXTURE, binding, MemoryProfile.LOCAL_QWEN_CPU_F32)
    with pytest.raises(PreflightError, match="approved bytes"):
        check_fixture(CANONICAL_FIXTURE, binding, MemoryProfile.BGE)


def test_qwen_preflight_reaches_complete_receipt_with_pinned_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the full named branch while replacing only source and cache I/O."""
    profile = load_proposal(CANONICAL_FIXTURE)
    source = tmp_path / "stage/src/memspine"
    source.mkdir(parents=True)
    run_root = tmp_path / "run"
    run_root.mkdir()
    cache_files = {"invented.bin": {"bytes": 1, "sha256": "a" * 64}}
    binding = SimpleNamespace(
        check_inputs=lambda: None,
        runtime_head="pinned-head",
        runtime_inventory_sha256="b" * 64,
        effective_config_sha256="c" * 64,
        cache={
            "snapshot": str(profile.snapshot),
            "model_id": "LOCAL_QWEN_CPU_F32_QWEN35_9B",
            "revision": profile.snapshot.name,
            "files": cache_files,
        },
        inputs={
            "fixture": {"path": str(CANONICAL_FIXTURE), "sha256": profile.fixture_sha256},
            "verified_stack": {"path": str(ROOT_VERIFIED_STACK)},
        },
        identity=lambda: {"kind": "invented-binding"},
    )
    for name in list(sys.modules):
        if name == "memspine" or name.startswith("memspine."):
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(
        memory_preflight, "check_interpreter", lambda **kwargs: {"python": "invented"}
    )
    monkeypatch.setattr(memory_preflight, "check_stage", lambda *args: source)
    monkeypatch.setattr(memory_preflight.importlib, "import_module", lambda name: ModuleType(name))
    monkeypatch.setattr(memory_preflight, "check_import_origins", lambda *args: {})
    monkeypatch.setattr(memory_preflight, "resolve_audited_config", lambda *args: {})
    monkeypatch.setattr(
        memory_preflight,
        "audit_effective_config",
        lambda *args, **kwargs: {"effective_config_sha256": "c" * 64},
    )
    monkeypatch.setattr(
        qwen_profile,
        "validate_cache_pins",
        lambda *args, **kwargs: {"snapshot": str(profile.snapshot), "files": cache_files},
    )
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    output = run_root / "receipt.json"
    result = memory_preflight.run(
        tmp_path / "stage",
        CANONICAL_FIXTURE,
        profile.snapshot,
        run_root,
        output,
        binding,  # type: ignore[arg-type]
        MemoryProfile.LOCAL_QWEN_CPU_F32,
    )
    assert result["cache"]["model"] == "LOCAL_QWEN_CPU_F32_QWEN35_9B"
    assert result["cache"]["revision"] == profile.snapshot.name
    assert result["storage"]["adapter_sentinel"] == "tempdir"
    assert json.loads(output.read_text(encoding="utf-8")) == result


def test_fresh_bge_import_gate_retains_seven_helper_closure() -> None:
    root = Path(__file__).resolve().parents[3]
    script = """
import json, sys
from pathlib import Path
import eval_memory_preflight as pre
from eval_runtime_binding import BGE_HELPERS, EvalRuntimeBinding
from temporal_compat.common import digest, inventory, inventory_digest
repo = Path.cwd().resolve()
qwen_imported = 'eval_local_qwen_profile' in sys.modules
import memspine.config.loader
import memspine.clients.weights.onnx_catalogue
actual = inventory(repo)
sha = inventory_digest(actual)
helpers = {rel: digest(repo / rel) for rel in BGE_HELPERS}
binding = EvalRuntimeBinding(
    repo, '', repo, 'invented-head', actual, sha,
    repo, 'invented-head', actual, sha, repo, 'invented-head', helpers,
    {}, {}, {}, '', {'protocol_id': 'c0-1-retrieval-only'}, {},
)
origins = pre.check_import_origins(repo / 'src/memspine', binding, pre.MemoryProfile.BGE)
print(json.dumps({'qwen_imported': qwen_imported, 'helper_count': len(helpers),
                  'loader': 'memspine.config.loader' in origins}))
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        (str(root / "src"), str(root / "evals"), str(root / "scripts/verification"))
    )
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.check_output([sys.executable, "-c", script], cwd=root, env=env, text=True)
    assert json.loads(result) == {
        "qwen_imported": False,
        "helper_count": 7,
        "loader": True,
    }


@pytest.mark.parametrize("blocked", ["lookup", "status"])
def test_public_deadline_cancels_blocked_lookup_or_status(blocked: str) -> None:
    calls: list[str] = []
    observations: list[dict[str, Any]] = []

    class SlowEngine:
        async def wait_for_derivation(
            self, ids: list[str], namespace: str, *, capabilities: tuple[str, ...], timeout_s: float
        ) -> dict[str, Any]:
            calls.append("wait")
            if blocked == "lookup":
                await asyncio.sleep(0.1)
            return {
                ids[0]: SimpleNamespace(
                    timed_out=False,
                    requested=capabilities,
                    waited_ms=0,
                    readiness={cap: "ready" for cap in capabilities},
                )
            }

        async def ingestion_status(self, ids: list[str], namespace: str) -> dict[str, Any]:
            calls.append("status")
            if blocked == "status":
                await asyncio.sleep(0.1)
            return {
                ids[0]: SimpleNamespace(
                    intent_id="invented-intent",
                    failure_class=None,
                    layers={"L0": "done"},
                    counts={"L0": 1},
                    failures={},
                    covers_seq=1,
                )
            }

    async def exercise() -> None:
        deadline = asyncio.get_running_loop().time() + 0.01
        with pytest.raises(PreflightError, match="wait raised|status raised"):
            await require_derivation_complete(
                SlowEngine(),
                ["invented-turn"],
                "invented",
                0.01,
                observations.append,
                completion_deadline=deadline,
            )

    asyncio.run(exercise())
    assert len(observations) == 1
    assert calls == (["wait"] if blocked == "lookup" else ["wait", "status"])
    assert "TimeoutError" in json.dumps(observations[0])


@pytest.mark.parametrize(
    ("field", "wrong"),
    [
        ("model.embedding.provider", "onnx"),
        ("model.embedding.settings.model", "BAAI/bge-small-en-v1.5"),
        ("model.embedding.settings.dim", 384),
        ("model.embedding.settings.device", "cuda"),
        ("model.embedding.settings.dtype", "bfloat16"),
        ("model.embedding.settings.dtype", None),
        ("model.embedding.settings.trust_remote_code", True),
        ("model.embedding.settings.query_prompt_name", "other"),
        ("model.embedding.settings.document_prompt_name", "other"),
        ("model.llm", {"reader": {"provider": "remote"}}),
        ("write.online_extractor", False),
    ],
)
def test_named_qwen_effective_config_refuses_model_and_hidden_role_drift(
    tmp_path: Path, field: str, wrong: Any
) -> None:
    store = tmp_path / "scratch/memspine-eval-qwen/memspine.db"
    store.parent.mkdir(parents=True)
    overlay = build_memory_overlay(
        load_proposal(CANONICAL_FIXTURE), store, scratch_root=tmp_path / "scratch"
    )
    config, _ = _resolved(store)
    config["model"]["embedding"]["provider"] = "st"
    config["model"]["embedding"]["settings"] = dict(overlay["model"]["embedding"]["settings"])
    audit_effective_config(
        config,
        store_path=store,
        overlay=overlay,
        profile=MemoryProfile.LOCAL_QWEN_CPU_F32,
        environment={"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"},
    )
    node: dict[str, Any] = config
    parts = field.split(".")
    for part in parts[:-1]:
        node = node[part]
    node[parts[-1]] = wrong
    with pytest.raises(PreflightError, match="unsafe effective config"):
        audit_effective_config(
            config,
            store_path=store,
            overlay=overlay,
            profile=MemoryProfile.LOCAL_QWEN_CPU_F32,
            environment={"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"},
        )


def test_qwen_overlay_resolves_explicit_float32_in_actual_config_loader(tmp_path: Path) -> None:
    store = tmp_path / "scratch/memspine-eval-qwen/memspine.db"
    store.parent.mkdir(parents=True)
    overlay = build_memory_overlay(
        load_proposal(CANONICAL_FIXTURE), store, scratch_root=tmp_path / "scratch"
    )
    config = resolve_audited_config(
        overlay,
        store,
        {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"},
        MemoryProfile.LOCAL_QWEN_CPU_F32,
    )
    assert config["model"]["embedding"]["provider"] == "st"
    assert config["model"]["embedding"]["settings"]["dtype"] == "float32"
    audit_effective_config(
        config,
        store_path=store,
        overlay=overlay,
        profile=MemoryProfile.LOCAL_QWEN_CPU_F32,
        environment={"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"},
    )


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("model.llm.judge", {"provider": "openai_compat", "settings": {"model": "hidden"}}),
        ("model.placement.tiers", True),
        ("model.placement.required_roles", ["judge"]),
        ("model.rerank.chain", [{"provider": "onnx"}]),
        ("model.extraction.semantic", {"provider": "gliner2"}),
        ("read.compose_replay", True),
        ("read.inference_mode", "on"),
        ("write.online_extractor", False),
        ("workers.outbox", False),
    ],
)
def test_merged_hidden_routes_or_disabled_derivation_refused(
    tmp_path: Path, path: str, value: Any
) -> None:
    store = tmp_path / "scratch/memspine.db"
    config, overlay = _resolved(store)
    node: dict[str, Any] = config
    parts = path.split(".")
    for part in parts[:-1]:
        node = node[part]
    node[parts[-1]] = value
    with pytest.raises(PreflightError, match="unsafe effective config"):
        audit_effective_config(config, store_path=store, overlay=overlay)


@pytest.mark.parametrize("exists", [False, True])
def test_wrong_import_origin_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exists: bool
) -> None:
    _resolved(tmp_path / "scratch/memspine.db")
    fake = ModuleType("memspine.foreign")
    path = tmp_path / "foreign.py"
    if exists:
        path.write_text("# invented foreign module\n", encoding="utf-8")
    fake.__file__ = str(path)
    monkeypatch.setitem(sys.modules, "memspine.foreign", fake)
    with pytest.raises(PreflightError, match="foreign import origin"):
        check_import_origins(STAGE_SRC.resolve())


def test_missing_expected_source_origin_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _resolved(tmp_path / "scratch/memspine.db")
    active_origin = sys.modules["memspine"].__file__
    assert isinstance(active_origin, str)
    active_source = Path(active_origin).resolve().parent
    fake = ModuleType("memspine.missing")
    fake.__file__ = str(active_source / "missing-invented-module.py")
    monkeypatch.setitem(sys.modules, "memspine.missing", fake)
    with pytest.raises(PreflightError, match="missing Stage import origin"):
        check_import_origins(active_source)


def test_wrong_interpreter_refused(tmp_path: Path) -> None:
    fake = tmp_path / "python.exe"
    fake.write_bytes(b"invented interpreter")
    with pytest.raises(PreflightError, match="interpreter"):
        check_interpreter(fake)


def test_fixture_byte_mutation_refused_before_resolution(tmp_path: Path) -> None:
    original = json.loads(FIXTURE.read_text(encoding="utf-8"))
    mutated = tmp_path / "altered-memory.json"
    original["overlay"]["storage"]["records"]["settings"]["busy_timeout_s"] = 99.0
    mutated.write_text(json.dumps(original), encoding="utf-8")
    with pytest.raises(PreflightError, match="fixture differs"):
        check_fixture(mutated)


def test_actual_environment_layer_exposes_hidden_llm_role(tmp_path: Path) -> None:
    store = tmp_path / "scratch/memspine.db"
    _, overlay = _resolved(store)
    from memspine.exceptions import ConfigError

    env = {
        "MEMSPINE_MODEL__LLM__JUDGE": '{"provider":"openai_compat","timeout_s":1,"settings":{"model":"hidden"}}'
    }
    with pytest.raises((PreflightError, ConfigError)):
        resolve_audited_config(overlay, store, env)


def test_cache_pins_missing_mutated_and_link_escape(tmp_path: Path) -> None:
    revision = "aa8f8b060edb00e03bfdd08813a2949946c8ba55"
    snapshot = tmp_path / "models--Qdrant--bge-small-en-v1.5-onnx-Q/snapshots" / revision
    snapshot.mkdir(parents=True)
    names = [
        "model_optimized.onnx",
        "tokenizer.json",
        "tokenizer_config.json",
        "special_tokens_map.json",
    ]
    pins = []
    for name in names:
        payload = f"invented:{name}".encode()
        (snapshot / name).write_bytes(payload)
        pins.append(
            SimpleNamespace(
                filename=name, size=len(payload), sha256=hashlib.sha256(payload).hexdigest()
            )
        )
    spec = SimpleNamespace(
        repo="Qdrant/bge-small-en-v1.5-onnx-Q",
        revision=revision,
        dim=384,
        certified=True,
        model_file=names[0],
        tokenizer_file=names[1],
    )
    assert set(audit_cache(snapshot, spec, pins)["files"]) == set(names)
    (snapshot / names[1]).write_bytes(b"corrupt")
    with pytest.raises(PreflightError, match="differs from pin"):
        audit_cache(snapshot, spec, pins)
    (snapshot / names[1]).unlink()
    with pytest.raises(PreflightError, match="missing cached"):
        audit_cache(snapshot, spec, pins)


class _Engine:
    def __init__(
        self, states: dict[str, str], *, failed: bool = False, missing: bool = False
    ) -> None:
        self.states = states
        self.failed = failed
        self.missing = missing
        self.calls: list[str] = []

    async def wait_for_derivation(
        self, message_ids: Any, namespace: str, *, capabilities: Any, timeout_s: float
    ) -> dict[str, Any]:
        self.calls.append("wait")
        return {
            mid: SimpleNamespace(
                timed_out=False,
                waited_ms=0,
                requested=list(capabilities),
                readiness=SimpleNamespace(
                    get=lambda cap, state=self.states[mid]: (
                        "ready" if cap == "raw_search" else state
                    )
                ),
            )
            for mid in message_ids
            if not (self.missing and mid == message_ids[-1])
        }

    async def ingestion_status(self, message_ids: Any, namespace: str) -> dict[str, Any]:
        self.calls.append("status")
        return {
            mid: SimpleNamespace(
                intent_id="invented-intent",
                failure_class="write" if self.failed else None,
                layers={"L0": "done", "L1": "underived"},
                failures={},
                counts={},
                covers_seq=None,
            )
            for mid in message_ids
        }


def test_public_derivation_barrier_accepts_settled_underived_and_refuses_gaps() -> None:
    ids = ["invented-turn-1", "invented-turn-2"]
    engine = _Engine({mid: "unavailable" for mid in ids})
    result = asyncio.run(require_derivation_complete(engine, ids, "test", 10.0))
    assert engine.calls == ["wait", "status"]
    assert result["unavailable"] == {mid: list(CAPABILITIES[1:]) for mid in ids}
    assert result["underived_layers"] == {mid: ["L1"] for mid in ids}
    for bad in (
        _Engine({mid: "pending" for mid in ids}),
        _Engine({mid: "failed" for mid in ids}),
        _Engine({mid: "ready" for mid in ids}, failed=True),
        _Engine({mid: "ready" for mid in ids}, missing=True),
    ):
        with pytest.raises(PreflightError):
            asyncio.run(require_derivation_complete(bad, ids, "test", 10.0))
    with pytest.raises(PreflightError, match="duplicate"):
        asyncio.run(require_derivation_complete(engine, [ids[0], ids[0]], "test", 10.0))


def test_malformed_readiness_and_empty_status_refused() -> None:
    ids = ["invented-turn"]
    engine = _Engine({ids[0]: "mystery"})
    with pytest.raises(PreflightError, match="readiness invalid"):
        asyncio.run(require_derivation_complete(engine, ids, "test", 10.0))
    engine.states[ids[0]] = "ready"

    async def empty_status(message_ids: Any, namespace: str) -> dict[str, Any]:
        return {
            ids[0]: SimpleNamespace(
                intent_id="", failure_class=None, layers={}, failures={}, counts={}, covers_seq=None
            )
        }

    engine.ingestion_status = empty_status  # type: ignore[method-assign]
    with pytest.raises(PreflightError, match="status incomplete"):
        asyncio.run(require_derivation_complete(engine, ids, "test", 10.0))


def test_derivation_diagnostic_precedes_timeout_and_status_refusal() -> None:
    ids = ["invented-turn"]
    engine = _Engine({ids[0]: "pending"})
    observations: list[dict[str, Any]] = []

    async def timed_wait(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            ids[0]: SimpleNamespace(
                timed_out=True,
                waited_ms=50,
                requested=list(CAPABILITIES),
                readiness=SimpleNamespace(get=lambda cap: "pending"),
                missing=list(CAPABILITIES),
            )
        }

    engine.wait_for_derivation = timed_wait  # type: ignore[method-assign]
    with pytest.raises(PreflightError, match="wait incomplete"):
        asyncio.run(require_derivation_complete(engine, ids, "test", 0.05, observations.append))
    assert observations[0]["wait"][ids[0]]["timed_out"] is True
    assert observations[0]["wait"][ids[0]]["waited_ms"] == 50
    assert observations[0]["status"][ids[0]]["layers"]["L0"] == "done"

    engine = _Engine({ids[0]: "ready"}, failed=True)
    observations.clear()
    with pytest.raises(PreflightError, match="status incomplete"):
        asyncio.run(require_derivation_complete(engine, ids, "test", 1.0, observations.append))
    assert observations[0]["status"][ids[0]]["failure_class"] == "write"


def test_derivation_diagnostic_captures_public_exception_and_sink_failure() -> None:
    ids = ["invented-turn"]
    engine = _Engine({ids[0]: "ready"})
    observations: list[dict[str, Any]] = []

    async def broken_status(*args: Any) -> dict[str, Any]:
        raise RuntimeError("private dialogue must not appear")

    engine.ingestion_status = broken_status  # type: ignore[method-assign]
    with pytest.raises(PreflightError, match="status raised"):
        asyncio.run(require_derivation_complete(engine, ids, "test", 1.0, observations.append))
    assert observations[0]["status_exception_type"] == "RuntimeError"
    assert "private dialogue" not in json.dumps(observations)

    def broken_sink(_: dict[str, Any]) -> None:
        raise OSError("diagnostic write failed")

    with pytest.raises(OSError, match="diagnostic write failed"):
        asyncio.run(
            require_derivation_complete(_Engine({ids[0]: "ready"}), ids, "test", 1.0, broken_sink)
        )


def test_malformed_public_result_still_collects_all_ids_and_redacts_payload() -> None:
    ids = ["invented-1", "invented-2"]
    engine = _Engine({mid: "ready" for mid in ids})
    observations: list[dict[str, Any]] = []
    secret = "DIALOGUE-AND-KEY-SENTINEL"
    real_wait = engine.wait_for_derivation

    async def malformed_wait(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = await real_wait(*args, **kwargs)
        result[ids[0]].readiness = None
        result[ids[0]].requested = [secret]
        return result

    engine.wait_for_derivation = malformed_wait  # type: ignore[method-assign]
    with pytest.raises(PreflightError, match="response malformed"):
        asyncio.run(require_derivation_complete(engine, ids, "test", 1.0, observations.append))
    assert engine.calls == ["wait", "status"]
    assert list(observations[0]["wait"]) == ids
    assert list(observations[0]["status"]) == ids
    assert observations[0]["wait"][ids[0]]["readiness"]["facts"] == "<invalid>"
    assert secret not in json.dumps(observations)


def test_malformed_status_failure_values_are_bounded_and_redacted() -> None:
    ids = ["invented-1"]
    engine = _Engine({ids[0]: "ready"})
    secret = "DIALOGUE-AND-KEY-SENTINEL"
    observations: list[dict[str, Any]] = []

    async def malformed_status(*args: Any) -> dict[str, Any]:
        return {
            ids[0]: SimpleNamespace(
                intent_id="intent-invented",
                layers={"L0": "done", "L1": "failed"},
                failure_class=secret,
                failures={"L1": [{"error_type": secret, "message": secret}]},
                counts={"L1": 1},
                covers_seq=None,
            )
        }

    engine.ingestion_status = malformed_status  # type: ignore[method-assign]
    with pytest.raises(PreflightError, match="status incomplete"):
        asyncio.run(require_derivation_complete(engine, ids, "test", 1.0, observations.append))
    assert observations[0]["status"][ids[0]]["failure_entry_counts"] == {"L1": 1}
    assert observations[0]["status"][ids[0]]["failure_class"] == "<other>"
    assert secret not in json.dumps(observations)


def test_wait_exception_does_not_skip_status_diagnostic() -> None:
    ids = ["invented-1"]
    engine = _Engine({ids[0]: "ready"})
    observations: list[dict[str, Any]] = []

    async def broken_wait(*args: Any, **kwargs: Any) -> dict[str, Any]:
        engine.calls.append("wait")
        raise RuntimeError("DIALOGUE-AND-KEY-SENTINEL")

    engine.wait_for_derivation = broken_wait  # type: ignore[method-assign]
    with pytest.raises(PreflightError, match="wait raised"):
        asyncio.run(require_derivation_complete(engine, ids, "test", 1.0, observations.append))
    assert engine.calls == ["wait", "status"]
    assert observations[0]["wait_exception_type"] == "RuntimeError"
    assert ids[0] in observations[0]["status"]
    assert "DIALOGUE-AND-KEY-SENTINEL" not in json.dumps(observations)


def test_preflight_cli_refusal_redacts_exception_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def failed_run(*args: Any) -> dict[str, Any]:
        raise ValueError("DIALOGUE-AND-KEY-SENTINEL")

    monkeypatch.setattr(memory_preflight, "run", failed_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "eval_memory_preflight.py",
            "--stage-root",
            "invented-stage",
            "--fixture",
            "invented-fixture",
            "--snapshot",
            "invented-snapshot",
            "--run-root",
            "invented-root",
            "--output",
            "invented-output",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        memory_preflight.main()
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "prestart_failed:ValueError" in err
    assert "DIALOGUE-AND-KEY-SENTINEL" not in err
