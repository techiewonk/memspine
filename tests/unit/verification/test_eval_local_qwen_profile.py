"""Pure controls for the proposed selected local Qwen LoCoMo profile."""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import eval_local_qwen_profile as qwen
import pytest
from eval_local_qwen_profile import (
    MODEL_DIGEST,
    PRIOR_VERIFIED_STACK_SHA256,
    PROFILE_NAME,
    PROFILE_VERSION_HASH,
    QUERY_INSTRUCTION,
    ROOT_VERIFIED_STACK,
    SNAPSHOT,
    SNAPSHOT_REVISION,
    VERIFIED_STACK_SHA256,
    QwenProfileError,
    assert_offline_environment,
    build_memory_overlay,
    load_proposal,
    load_verified_stack,
    prepare_cache_proposal,
    reader_judge_proposal,
    require_reviewed_context,
    validate_cache_pins,
    validate_local_llm_inventory,
)

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / "tests/fixtures/eval_pilot/local_qwen.json"
OBSERVED = ROOT_VERIFIED_STACK


def _write(path: Path, value: Any) -> Path:
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    return path


def _copy_profile() -> dict[str, Any]:
    value: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return value


def test_exact_profile_and_root_observed_stack_are_proposals() -> None:
    profile = load_proposal(
        FIXTURE, expected_sha256=hashlib.sha256(FIXTURE.read_bytes()).hexdigest()
    )
    assert profile.name == PROFILE_NAME
    assert profile.status == "proposal_only"
    assert profile.snapshot == SNAPSHOT
    stack = load_verified_stack(OBSERVED)
    assert stack.evidence_sha256 == VERIFIED_STACK_SHA256
    assert len(stack.cache_files) == 11
    assert stack.llm_digest == MODEL_DIGEST
    assert reader_judge_proposal(profile)["max_output_tokens"] == 512


@pytest.mark.parametrize(
    ("section", "field", "wrong"),
    [
        ("embedding", "logical_model_id", "BAAI/bge-small-en-v1.5"),
        ("embedding", "dimension", 384),
        ("embedding", "dtype", "bfloat16"),
        ("embedding", "device", "cuda"),
        ("embedding", "provider_constructor_dtype", None),
        ("embedding", "query_instruction", "Query: "),
        ("embedding", "snapshot_revision", "wrong"),
        ("embedding", "actual_model_path", "Qwen/Qwen3-Embedding-0.6B"),
        ("reader_judge", "endpoint", "https://api.openai.com/v1"),
        ("reader_judge", "model", "qwen3:4b"),
        ("reader_judge", "model_digest", "0" * 64),
        ("reader_judge", "reasoning_effort", "high"),
        ("reader_judge", "literal_key", "OPENAI_API_KEY"),
        ("reader_judge", "max_output_tokens", 1024),
        ("reader_judge", "retries", 1),
        ("memory", "generative_roles", ["write"]),
        ("memory", "deterministic_derivation", False),
        ("pilot", "generation_attempts_max", 33),
    ],
)
def test_profile_drift_is_rejected(tmp_path: Path, section: str, field: str, wrong: Any) -> None:
    row = _copy_profile()
    row[section][field] = wrong
    with pytest.raises(QwenProfileError, match="differs"):
        load_proposal(_write(tmp_path / "profile.json", row))


def test_unknown_hidden_role_duplicate_field_and_independent_hash_refused(tmp_path: Path) -> None:
    row = _copy_profile()
    row["memory"]["hidden_llm_role"] = "qwen3.5:9b"
    with pytest.raises(QwenProfileError):
        load_proposal(_write(tmp_path / "extra.json", row))
    with pytest.raises(QwenProfileError, match="duplicate"):
        load_proposal(_raw_duplicate(tmp_path / "duplicate.json"))
    with pytest.raises(QwenProfileError, match="independent pin"):
        load_proposal(FIXTURE, expected_sha256="0" * 64)


def _raw_duplicate(path: Path) -> Path:
    path.write_text('{"kind":"a","kind":"b"}', encoding="utf-8")
    return path


def test_fresh_scratch_store_and_no_generation_overlay(tmp_path: Path) -> None:
    profile = load_proposal(FIXTURE)
    scratch = tmp_path / "scratch"
    store_parent = scratch / "memspine-eval-qwen"
    store_parent.mkdir(parents=True)
    store = store_parent / "memspine.db"
    overlay = build_memory_overlay(profile, store, scratch_root=scratch)
    assert overlay["model"]["embedding"]["settings"]["model"] == str(SNAPSHOT)
    assert overlay["model"]["embedding"]["settings"]["dim"] == 1024
    assert overlay["model"]["embedding"]["settings"]["dtype"] == "float32"
    assert overlay["model"]["llm"] == {}
    assert overlay["model"]["rerank"]["chain"] == []
    assert overlay["write"]["window_extract"] == "facts"
    assert overlay["storage"]["records"]["settings"]["path"] == "tempdir"
    store.write_text("old vector store", encoding="utf-8")
    with pytest.raises(QwenProfileError, match="fresh"):
        build_memory_overlay(profile, store, scratch_root=scratch)
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    with pytest.raises(QwenProfileError, match="fresh"):
        build_memory_overlay(profile, foreign / "memspine.db", scratch_root=scratch)


def test_existing_st_connector_receives_explicit_float32_without_changing_auto(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fake constructor proves the named override reaches the existing weight API."""
    from memspine.clients.weights import sentence_transformers as weights

    calls: list[dict[str, Any]] = []

    class FakeModel:
        max_seq_length = 8192

    def fake_constructor(model: str, **kwargs: Any) -> FakeModel:
        calls.append({"model": model, **kwargs})
        return FakeModel()

    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        SimpleNamespace(SentenceTransformer=fake_constructor),
    )
    weights._load(
        weights.SentenceTransformerSpec(
            "invented-local-model", device="cpu", dtype="float32", trust_remote_code=False
        )
    )
    weights._load(weights.SentenceTransformerSpec("invented-local-model"))
    assert calls[0] == {
        "model": "invented-local-model",
        "device": "cpu",
        "trust_remote_code": False,
        "model_kwargs": {"torch_dtype": "float32"},
    }
    assert "model_kwargs" not in calls[1]


def test_profile_identity_matches_actual_float32_constructor_inputs() -> None:
    from memspine.models.embedding_profiles import EmbeddingProfile

    selected = EmbeddingProfile(
        name=PROFILE_NAME,
        provider="st",
        model_id="Qwen/Qwen3-Embedding-0.6B",
        dim=1024,
        dtype="float32",
        query_instruction=QUERY_INSTRUCTION,
        normalisation="l2",
        device="cpu",
    )
    assert selected.version_hash == PROFILE_VERSION_HASH
    assert selected.version_hash == _copy_profile()["embedding"]["profile_version_hash"]


@pytest.mark.parametrize("field", ["snapshot", "fixture_sha256", "fixture_path", "name", "status"])
def test_forged_profile_cannot_emit_embedding_or_chat_config(tmp_path: Path, field: str) -> None:
    profile = load_proposal(FIXTURE)
    scratch = tmp_path / "scratch"
    store_parent = scratch / "memspine-eval-qwen"
    store_parent.mkdir(parents=True)
    foreign = tmp_path / "models--Qwen--Qwen3-Embedding-0.6B/snapshots" / SNAPSHOT_REVISION
    foreign.mkdir(parents=True)
    changed: Any = {
        "snapshot": foreign,
        "fixture_sha256": "0" * 64,
        "fixture_path": _write(tmp_path / "copy.json", _copy_profile()),
        "name": "foreign-role",
        "status": "approved",
    }[field]
    forged = replace(profile, **{field: changed})
    with pytest.raises(QwenProfileError, match="identity differs"):
        build_memory_overlay(forged, store_parent / "memspine.db", scratch_root=scratch)
    with pytest.raises(QwenProfileError, match="identity differs"):
        reader_judge_proposal(forged)


@pytest.mark.parametrize("target", ["fixture", "verified_stack"])
def test_postload_evidence_mutation_refused_before_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    scratch = tmp_path / "scratch"
    store_parent = scratch / "memspine-eval-qwen"
    store_parent.mkdir(parents=True)
    if target == "fixture":
        copy = tmp_path / "canonical-fixture.json"
        copy.write_bytes(FIXTURE.read_bytes())
        monkeypatch.setattr(qwen, "CANONICAL_FIXTURE", copy)
        profile = load_proposal(copy)
    else:
        copy = tmp_path / "root-verified-stack.json"
        copy.write_bytes(OBSERVED.read_bytes())
        monkeypatch.setattr(qwen, "ROOT_VERIFIED_STACK", copy)
        profile = load_proposal(FIXTURE)
    build_memory_overlay(profile, store_parent / "memspine.db", scratch_root=scratch)
    copy.write_bytes(copy.read_bytes() + b" ")
    with pytest.raises(QwenProfileError, match="pin|changed"):
        build_memory_overlay(profile, store_parent / "memspine.db", scratch_root=scratch)


def test_offline_env_and_local_digest_fail_closed() -> None:
    assert_offline_environment({"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"})
    for env in (
        {},
        {"HF_HUB_OFFLINE": "0", "TRANSFORMERS_OFFLINE": "1"},
        {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "MEMSPINE_EVAL_THINK": "on"},
        {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "MEMSPINE_MODEL_LLM": "remote"},
    ):
        with pytest.raises(QwenProfileError):
            assert_offline_environment(env)
    validate_local_llm_inventory("qwen3.5:9b", MODEL_DIGEST, "http://127.0.0.1:11434/v1")
    for row in (
        ("qwen3:4b", MODEL_DIGEST, "http://127.0.0.1:11434/v1"),
        ("qwen3.5:9b", "0" * 64, "http://127.0.0.1:11434/v1"),
        ("qwen3.5:9b", MODEL_DIGEST, "https://api.openai.com/v1"),
    ):
        with pytest.raises(QwenProfileError, match="changed"):
            validate_local_llm_inventory(*row)


def _tiny_cache(tmp_path: Path) -> Path:
    snapshot = tmp_path / "hub/models--Qwen--Qwen3-Embedding-0.6B/snapshots" / SNAPSHOT_REVISION
    snapshot.mkdir(parents=True)
    for name in ("config.json", "modules.json", "model.safetensors"):
        (snapshot / name).write_bytes(name.encode())
    return snapshot


def test_cache_manifest_requires_all_files_hashes_and_selected_revision(tmp_path: Path) -> None:
    snapshot = _tiny_cache(tmp_path)
    proposal = prepare_cache_proposal(snapshot)
    assert proposal["status"] == "proposal_only"
    assert set(proposal["files"]) == {"config.json", "modules.json", "model.safetensors"}
    validate_cache_pins(snapshot, proposal["files"], expected_snapshot=snapshot)
    (snapshot / "model.safetensors").write_bytes(b"changed")
    with pytest.raises(QwenProfileError, match="differs"):
        validate_cache_pins(snapshot, proposal["files"], expected_snapshot=snapshot)
    (snapshot / "modules.json").unlink()
    with pytest.raises(QwenProfileError, match="incomplete"):
        prepare_cache_proposal(snapshot)
    other = tmp_path / "hub/models--Qwen--Qwen3-Embedding-0.6B/snapshots/wrong"
    other.mkdir()
    with pytest.raises(QwenProfileError, match="revision"):
        prepare_cache_proposal(other)


@pytest.mark.parametrize("wrong", ["runtime", "interpreter"])
def test_wrong_source_or_interpreter_refused_before_project_import(
    tmp_path: Path, wrong: str
) -> None:
    profile = load_proposal(FIXTURE)
    source = tmp_path / "runtime"
    source.mkdir()
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    interpreter = Path(sys.executable).resolve(strict=True)
    bogus_interpreter = tmp_path / "wrong-python.exe"
    bogus_interpreter.write_bytes(b"invented")
    binding = SimpleNamespace(
        inputs={"fixture": {"sha256": profile.fixture_sha256}},
        cache={"snapshot": str(profile.snapshot)},
        runtime_root=source,
        interpreter={"path": str(interpreter)},
        check_inputs=lambda: None,
    )
    with pytest.raises(QwenProfileError, match="source root|interpreter"):
        require_reviewed_context(
            profile,
            binding=cast(Any, binding),
            actual_runtime_root=foreign if wrong == "runtime" else source,
            actual_interpreter=bogus_interpreter if wrong == "interpreter" else interpreter,
        )


def test_root_evidence_hash_and_observed_model_drift_refused(tmp_path: Path) -> None:
    observed = json.loads(OBSERVED.read_text(encoding="utf-8"))
    observed["llm"]["digest"] = "0" * 64
    mutated = _write(tmp_path / "observed.json", observed)
    with pytest.raises(QwenProfileError, match="changed"):
        load_verified_stack(mutated)
    with pytest.raises(QwenProfileError, match="local LLM differs"):
        load_verified_stack(
            mutated, expected_sha256=hashlib.sha256(mutated.read_bytes()).hexdigest()
        )


@pytest.mark.parametrize(
    ("section", "field", "wrong"),
    [
        ("embedding", "provider_constructor_dtype", None),
        ("embedding", "constructor_model_kwargs", {}),
        ("embedding", "floating_parameter_count", 0),
        ("embedding", "floating_parameter_dtypes", {"bfloat16": 310}),
        ("embedding", "floating_parameter_devices", {"cuda": 310}),
        ("embedding", "output_dtype", "bfloat16"),
        ("embedding", "output_finite", False),
        ("embedding_result", "sha256", "0" * 64),
        ("prior_verified_stack", "sha256", "0" * 64),
    ],
)
def test_amended_proof_refuses_stale_constructor_or_bfloat16_loaded_parameters(
    tmp_path: Path, section: str, field: str, wrong: Any
) -> None:
    value = json.loads(OBSERVED.read_text(encoding="utf-8"))
    value[section][field] = wrong
    mutated = _write(tmp_path / "amendment.json", value)
    with pytest.raises(QwenProfileError):
        load_verified_stack(
            mutated, expected_sha256=hashlib.sha256(mutated.read_bytes()).hexdigest()
        )


def test_old_output_only_proof_and_stale_fixture_are_refused(tmp_path: Path) -> None:
    value = _copy_profile()
    value["root_verified_stack_sha256"] = PRIOR_VERIFIED_STACK_SHA256
    with pytest.raises(QwenProfileError, match="differs"):
        load_proposal(_write(tmp_path / "stale-fixture.json", value))
    with pytest.raises(QwenProfileError, match="changed"):
        load_verified_stack(qwen.PRIOR_VERIFIED_STACK)
