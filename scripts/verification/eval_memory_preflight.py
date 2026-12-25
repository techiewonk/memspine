"""Read-only preflight for the local BGE memory retrieval arm.

This module resolves configuration and hashes cached files. It never builds an
Engine, loads weights, or runs an evaluation. The public derivation check is an
async helper for a later run-owned adapter wrapper, not invoked by this CLI.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib
import json
import math
import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from eval_runtime_binding import EvalRuntimeBinding, load_runtime_binding
from temporal_compat.common import inventory, inventory_digest

if TYPE_CHECKING:
    from eval_local_qwen_profile import LocalQwenProfile

STAGE_HEAD = "9853459fe267213cbf19e9799cab9a1a5720082a"
STAGE_INVENTORY_SHA256 = "9a76e93925befb674f7288eaa708c36f28b8ad59b3fc90bb159bcc6ca719c201"
STAGE_ROOT = Path(
    "C:/Users/hembad/.codex/worktrees/approved-runtime-integration/memspine-restructure"
)
PYTHON_EXE = Path("C:/Users/hembad/.codex/pa113-envs/candidate-aed6cbf3-refresh/Scripts/python.exe")
PYTHON_SHA256 = "340c0026b66e5a0bc487c8b6a4d7ef8c8319d139c6b5acd5639de76e53308070"
VENV_SHA256 = "8efca99fa6a8d7bc3b50bf0681c9141f5e2c9df58bc296487d9b5432c0b40609"
MODEL_ID = "BAAI/bge-small-en-v1.5"
ARM = "base-bge-small-no-rerank-no-generative"
FIXTURE_SHA256 = "d644269d3de9e552687c2601d18a717668c0614cd6c8893c55794d40c64270c0"
CAPABILITIES = ("raw_search", "facts", "graph", "summaries")


class MemoryProfile(StrEnum):
    BGE = "bge"
    LOCAL_QWEN_CPU_F32 = "local-qwen-cpu-f32"


class PreflightError(ValueError):
    """An execution gate is not satisfied."""


def sha256_file(path: Path) -> tuple[int, str]:
    """Hash a file without loading it into memory."""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def _under(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def check_fixture(
    path: Path,
    binding: EvalRuntimeBinding | None = None,
    profile: MemoryProfile = MemoryProfile.BGE,
) -> dict[str, Any]:
    if profile is MemoryProfile.LOCAL_QWEN_CPU_F32:
        from eval_local_qwen_profile import PROFILE_NAME, load_proposal

        if binding is None:
            raise PreflightError("Qwen profile requires a reviewed runtime binding")
        selected = load_proposal(path, expected_sha256=binding.inputs["fixture"]["sha256"])
        if path.resolve(strict=True) != selected.fixture_path:
            raise PreflightError("Qwen fixture path changed")
        return {"arm": PROFILE_NAME, "template": "base", "profile": selected}
    if profile is not MemoryProfile.BGE:
        raise PreflightError("unknown memory profile")
    if binding is not None and (
        path.resolve(strict=True) != Path(binding.inputs["fixture"]["path"]).resolve(strict=True)
        or sha256_file(path)[1] != binding.inputs["fixture"]["sha256"]
    ):
        raise PreflightError("fixture differs from runtime binding")
    if sha256_file(path)[1] != FIXTURE_SHA256:
        raise PreflightError("memory arm fixture differs from approved bytes")
    fixture: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    if fixture.get("arm") != ARM or fixture.get("template") != "base":
        raise PreflightError("fixture arm or template differs")
    if not isinstance(fixture.get("overlay"), dict):
        raise PreflightError("fixture overlay must be an object")
    return fixture


def config_env_pin(env: Mapping[str, str]) -> str:
    """Fingerprint precisely the environment keys Stage config loader can read."""
    selected = {key: value for key, value in env.items() if key.startswith("MEMSPINE_")}
    canonical = json.dumps(selected, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def resolve_audited_config(
    overlay: Mapping[str, Any],
    store_path: Path,
    env: Mapping[str, str],
    profile: MemoryProfile = MemoryProfile.BGE,
) -> dict[str, Any]:
    """Resolve Stage's actual template/env/override order before provider startup."""
    loader = importlib.import_module("memspine.config.loader")
    use = json.loads(json.dumps(overlay))
    if use.pop("dotenv_path", object()) is not None:
        raise PreflightError("dotenv loading is enabled")
    use["storage"]["records"]["settings"]["path"] = str(store_path)
    resolved = loader.load_config(template="base", env=dict(env), overrides=use)
    config: dict[str, Any] = resolved.config.model_dump(mode="json")
    audit_effective_config(
        config, store_path=store_path, overlay=overlay, profile=profile, environment=env
    )
    return config


def check_interpreter(
    executable: Path | None = None, binding: EvalRuntimeBinding | None = None
) -> dict[str, str]:
    actual = Path(sys.executable if executable is None else executable).resolve(strict=True)
    pin = (
        binding.interpreter
        if binding is not None
        else {
            "path": str(PYTHON_EXE),
            "sha256": PYTHON_SHA256,
            "venv_config_sha256": VENV_SHA256,
            "version": "Python 3.13.9",
        }
    )
    expected = Path(pin["path"]).resolve(strict=True)
    if actual != expected or sha256_file(actual)[1] != pin["sha256"]:
        raise PreflightError("interpreter path or executable bytes differ from approved pin")
    venv = expected.parents[1] / "pyvenv.cfg"
    if sha256_file(venv)[1] != pin["venv_config_sha256"]:
        raise PreflightError("approved virtual environment identity differs")
    version = subprocess.check_output([str(actual), "--version"], text=True).strip()
    if version != pin["version"]:
        raise PreflightError("interpreter version differs from approved pin")
    return {
        "path": str(actual),
        "sha256": pin["sha256"],
        "venv_config_sha256": pin["venv_config_sha256"],
        "version": version,
    }


def check_stage(stage_root: Path, binding: EvalRuntimeBinding | None = None) -> Path:
    root = stage_root.resolve(strict=True)
    expected_root = binding.runtime_root if binding is not None else STAGE_ROOT.resolve(strict=True)
    expected_head = binding.runtime_head if binding is not None else STAGE_HEAD
    expected_inventory = (
        binding.runtime_inventory_sha256 if binding is not None else STAGE_INVENTORY_SHA256
    )
    if root != expected_root:
        raise PreflightError("Stage root differs from approved worktree")
    source = root / "src" / "memspine"
    if not source.is_dir():
        raise PreflightError("Stage source package is missing")
    result = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    if result.stdout.strip() != expected_head:
        raise PreflightError("Stage HEAD differs from the approved pin")
    status = subprocess.check_output(["git", "-C", str(root), "status", "--porcelain"], text=True)
    if status.strip() or inventory_digest(inventory(root)) != expected_inventory:
        raise PreflightError("Stage worktree or raw source differs from approved pin")
    return source.resolve(strict=True)


def check_import_origins(
    source: Path,
    binding: EvalRuntimeBinding | None = None,
    profile: MemoryProfile = MemoryProfile.BGE,
) -> dict[str, str]:
    """Reject an imported memspine module from any other source tree."""
    found: dict[str, str] = {}
    for name, module in sorted(sys.modules.items()):
        if name != "memspine" and not name.startswith("memspine."):
            continue
        origin = getattr(module, "__file__", None)
        if origin is None:
            raise PreflightError(f"missing import origin: {name}")
        try:
            path = Path(origin).resolve(strict=False)
        except (OSError, RuntimeError, TypeError) as exc:
            raise PreflightError(f"invalid import origin: {name}") from exc
        if not _under(path, source):
            raise PreflightError(f"foreign import origin: {name}")
        try:
            path = Path(origin).resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise PreflightError(f"missing Stage import origin: {name}") from exc
        if not path.is_file():
            raise PreflightError(f"Stage import origin is not a file: {name}")
        found[name] = str(path)
    required_modules = (
        ("memspine.config.loader",)
        if profile is MemoryProfile.LOCAL_QWEN_CPU_F32
        else ("memspine.config.loader", "memspine.clients.weights.onnx_catalogue")
    )
    for required in required_modules:
        if required not in found:
            raise PreflightError(f"required Stage import missing: {required}")
    if binding is not None:
        from temporal_compat.evidence import Imports

        binding.check_imports(Imports(binding.runtime_root))
    return found


def _at(config: Mapping[str, Any], path: str) -> Any:
    node: Any = config
    for segment in path.split("."):
        if not isinstance(node, Mapping) or segment not in node:
            raise PreflightError(f"effective config missing {path}")
        node = node[segment]
    return node


def audit_effective_config(
    config: Mapping[str, Any],
    *,
    store_path: Path,
    overlay: Mapping[str, Any],
    store_must_be_absent: bool = True,
    profile: MemoryProfile = MemoryProfile.BGE,
    environment: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Check all effective routes that could invoke a generative provider."""
    if overlay.get("dotenv_path", object()) is not None:
        raise PreflightError("dotenv loading is enabled")
    expected: dict[str, Any] = {
        "data_profile": "off",
        "model.embedding.provider": "onnx",
        "model.embedding.settings.model": MODEL_ID,
        "model.embedding.settings.download": False,
        "model.embedding.preset": None,
        "model.llm": {},
        "model.rerank.chain": [],
        "model.extraction.semantic": None,
        "model.extraction.prepass": None,
        "model.extraction.topic": None,
        "model.extraction.sensitivity": None,
        "model.decider.route": None,
        "model.decider.read": None,
        "model.decider.change": None,
        "model.vision": None,
        "model.placement.tiers": False,
        "model.placement.catalogue": [],
        "model.placement.catalogue_rerankers": "none",
        "model.placement.detect_gpus": False,
        "model.placement.gpus": [],
        "model.placement.role_tier": {},
        "model.placement.pins": {},
        "model.placement.required_roles": [],
        "model.placement.thinking": {},
        "model.placement.allow_hosted": False,
        "read.default_mode": "replay",
        "read.record_access": False,
        "read.planner": "rules",
        "read.inference_mode": "off",
        "read.compose_replay": False,
        "read.compose_rewrites": False,
        "read.relevance_filter": False,
        "read.agentic": False,
        "read.external_provider": "none",
        "read.external_evidence": "off",
        "read.query_encoder": "none",
        "write.window_extract": "facts",
        "write.online_extractor": True,
        "write.asset_describer": "off",
        "offline.sleep": False,
        "workers.outbox": True,
        "storage.records.provider": "sqlite",
        "storage.records.settings.path": str(store_path),
    }
    arm = ARM
    if profile is MemoryProfile.LOCAL_QWEN_CPU_F32:
        from eval_local_qwen_profile import (
            EXPECTED,
            PROFILE_NAME,
            SNAPSHOT,
            assert_offline_environment,
        )

        arm = PROFILE_NAME

        expected.pop("model.embedding.settings.download")
        expected.update(
            {
                "model.embedding.provider": "st",
                "model.embedding.settings.model": str(SNAPSHOT),
                "model.embedding.settings.dim": 1024,
                "model.embedding.settings.device": "cpu",
                "model.embedding.settings.dtype": "float32",
                "model.embedding.settings.query_instruction": EXPECTED["embedding"][
                    "query_instruction"
                ],
                "model.embedding.settings.trust_remote_code": False,
            }
        )
        settings = _at(config, "model.embedding.settings")
        if not isinstance(settings, Mapping) or set(settings) != {
            "model",
            "dim",
            "device",
            "dtype",
            "query_instruction",
            "trust_remote_code",
        }:
            raise PreflightError("unsafe effective config fields: model.embedding.settings")
        assert_offline_environment(os.environ if environment is None else environment)
    elif profile is not MemoryProfile.BGE:
        raise PreflightError("unknown memory profile")
    mismatched = [key for key, value in expected.items() if _at(config, key) != value]
    if mismatched:
        raise PreflightError("unsafe effective config fields: " + ", ".join(mismatched))
    if store_must_be_absent and store_path.exists():
        raise PreflightError("run-owned store already exists")
    canonical = json.dumps(config, sort_keys=True, separators=(",", ":"))
    return {
        "arm": arm,
        "effective_config_sha256": hashlib.sha256(canonical.encode()).hexdigest(),
        "checked_fields": expected,
        "generative_roles": [],
        "reranker_ablation": True,
        "deterministic_derivation_preserved": True,
    }


def audit_cache(snapshot: Path, spec: Any, pins: Sequence[Any]) -> dict[str, Any]:
    """Check the actual cached revision and every pinned loader input."""
    if spec.repo != "Qdrant/bge-small-en-v1.5-onnx-Q" or spec.dim != 384:
        raise PreflightError("BGE catalogue identity changed")
    if snapshot.name != spec.revision or snapshot.parent.name != "snapshots":
        raise PreflightError("cache snapshot revision mismatch")
    repo_dir = snapshot.parent.parent
    if repo_dir.name != "models--Qdrant--bge-small-en-v1.5-onnx-Q":
        raise PreflightError("cache repository mismatch")
    if not spec.certified:
        raise PreflightError("BGE catalogue entry is not certified")
    files: dict[str, dict[str, Any]] = {}
    for pin in pins:
        path = snapshot / pin.filename
        if not path.is_file():
            raise PreflightError(f"missing cached model file: {pin.filename}")
        resolved = path.resolve(strict=True)
        # Hugging Face may link a revision snapshot through repo blobs into the
        # shared hub blob store. The content pin, not the link target, is the
        # authority; keep the target inside this hub cache before hashing it.
        if not _under(resolved, repo_dir.parent.resolve(strict=True)):
            raise PreflightError(f"cached file escapes its hub cache: {pin.filename}")
        size, digest = sha256_file(path)
        if size != pin.size or digest != pin.sha256:
            raise PreflightError(f"cached model file differs from pin: {pin.filename}")
        files[pin.filename] = {"size": size, "sha256": digest}
    required = {
        spec.model_file,
        spec.tokenizer_file,
        "tokenizer_config.json",
        "special_tokens_map.json",
    }
    if not required.issubset(files):
        raise PreflightError("catalogue lacks a required loader input pin")
    return {
        "model": MODEL_ID,
        "repo": spec.repo,
        "revision": spec.revision,
        "dim": spec.dim,
        "files": files,
    }


class DerivationEngine(Protocol):
    async def wait_for_derivation(
        self,
        message_ids: Sequence[str],
        namespace: str,
        *,
        capabilities: Sequence[str],
        timeout_s: float,
    ) -> Mapping[str, Any]: ...

    async def ingestion_status(
        self, message_ids: Sequence[str], namespace: str
    ) -> Mapping[str, Any]: ...


def _safe_public_wait(result: Any) -> dict[str, Any]:
    """Project public readiness into bounded metadata, never arbitrary payload text."""
    row: dict[str, Any] = {"observation_errors": []}
    try:
        requested = result.requested
        row["requested"] = (
            [cap if cap in CAPABILITIES else "<invalid>" for cap in requested[:16]]
            if isinstance(requested, (list, tuple))
            else "<invalid>"
        )
        row["requested_count"] = len(requested) if isinstance(requested, (list, tuple)) else None
    except Exception as exc:
        row["observation_errors"].append(type(exc).__name__)
    try:
        row["timed_out"] = result.timed_out if type(result.timed_out) is bool else None
    except Exception as exc:
        row["observation_errors"].append(type(exc).__name__)
    try:
        row["waited_ms"] = (
            result.waited_ms
            if type(result.waited_ms) is int and 0 <= result.waited_ms <= 86_400_000
            else None
        )
    except Exception as exc:
        row["observation_errors"].append(type(exc).__name__)
    readiness: dict[str, str] = {}
    for cap in CAPABILITIES:
        try:
            value = result.readiness.get(cap)
            readiness[cap] = (
                value if value in {"ready", "pending", "failed", "unavailable"} else "<invalid>"
            )
        except Exception as exc:
            readiness[cap] = "<invalid>"
            row["observation_errors"].append(type(exc).__name__)
    row["readiness"] = readiness
    row["missing"] = [cap for cap, state in readiness.items() if state == "pending"]
    return row


def _safe_public_status(status: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"observation_errors": []}
    try:
        intent_id = status.intent_id
        row["intent_id"] = (
            intent_id
            if isinstance(intent_id, str)
            and len(intent_id) == 39
            and intent_id.startswith("intent-")
            and all(ch in "0123456789abcdef" for ch in intent_id[7:])
            else "<invalid>"
        )
    except Exception as exc:
        row["observation_errors"].append(type(exc).__name__)
    try:
        layers = status.layers
        row["layers"] = {
            layer: state
            if state in {"pending", "leased", "done", "failed", "underived", "skipped"}
            else "<invalid>"
            for layer, state in layers.items()
            if layer in {"L0", "L1", "L2", "L3", "L4", "L5"}
        }
        row["unknown_layer_count"] = len(layers) - len(row["layers"])
    except Exception as exc:
        row["observation_errors"].append(type(exc).__name__)
    try:
        row["failure_class"] = (
            status.failure_class
            if status.failure_class in {None, "derivation_failed", "write"}
            else "<other>"
        )
    except Exception as exc:
        row["observation_errors"].append(type(exc).__name__)
    try:
        row["covers_seq"] = status.covers_seq if type(status.covers_seq) is int else None
    except Exception as exc:
        row["observation_errors"].append(type(exc).__name__)
    try:
        row["counts"] = {
            layer: count
            for layer, count in status.counts.items()
            if layer in {"L0", "L1", "L2", "L3", "L4", "L5"} and type(count) is int and count >= 0
        }
    except Exception as exc:
        row["observation_errors"].append(type(exc).__name__)
    try:
        row["failure_entry_counts"] = {
            layer: min(len(entries), 1000)
            for layer, entries in status.failures.items()
            if layer in {"L0", "L1", "L2", "L3", "L4", "L5"} and isinstance(entries, (list, tuple))
        }
    except Exception as exc:
        row["observation_errors"].append(type(exc).__name__)
    return row


async def require_derivation_complete(
    engine: DerivationEngine,
    message_ids: Sequence[str],
    namespace: str,
    timeout_s: float,
    diagnostic_sink: Callable[[dict[str, Any]], None] | None = None,
    *,
    completion_deadline: float | None = None,
) -> dict[str, Any]:
    """Use Engine public APIs to settle exact accepted turn IDs before any query.

    `underived` and `unavailable` are explicitly counted as settled outcomes;
    failures, pending work, malformed status, missing IDs and timeouts stop the run.
    """
    ids = list(message_ids)
    if not ids or len(ids) != len(set(ids)) or any(not mid for mid in ids):
        raise PreflightError("missing or duplicate message IDs")
    if not namespace or timeout_s <= 0:
        raise PreflightError("namespace and positive derivation deadline are required")
    if completion_deadline is not None and (
        not math.isfinite(completion_deadline)
        or completion_deadline <= asyncio.get_running_loop().time()
    ):
        raise PreflightError("public completion deadline has expired")
    diagnostic: dict[str, Any] = {
        "kind": "PUBLIC_DERIVATION_OBSERVATION",
        "requested_message_ids": ids,
        "requested_capabilities": list(CAPABILITIES),
        "namespace": namespace,
        "timeout_s": timeout_s,
        "wait": {},
        "status": {},
    }
    waited: Mapping[str, Any] = {}
    statuses: Mapping[str, Any] = {}
    try:
        if completion_deadline is None:
            waited = await engine.wait_for_derivation(
                ids, namespace, capabilities=CAPABILITIES, timeout_s=timeout_s
            )
        else:
            async with asyncio.timeout_at(completion_deadline):
                waited = await engine.wait_for_derivation(
                    ids, namespace, capabilities=CAPABILITIES, timeout_s=timeout_s
                )
    except Exception as exc:
        diagnostic["wait_exception_type"] = type(exc).__name__
    if completion_deadline is not None and asyncio.get_running_loop().time() >= completion_deadline:
        diagnostic["wait_exception_type"] = "TimeoutError"
    if not isinstance(waited, Mapping):
        diagnostic["wait_response_type"] = type(waited).__name__
        waited = {}
    for mid in ids:
        if mid in waited:
            diagnostic["wait"][mid] = _safe_public_wait(waited[mid])
    if diagnostic.get("wait_exception_type") == "TimeoutError":
        diagnostic["status_exception_type"] = "TimeoutError"
    else:
        try:
            if completion_deadline is None:
                statuses = await engine.ingestion_status(ids, namespace)
            else:
                async with asyncio.timeout_at(completion_deadline):
                    statuses = await engine.ingestion_status(ids, namespace)
        except Exception as exc:
            diagnostic["status_exception_type"] = type(exc).__name__
        if (
            completion_deadline is not None
            and asyncio.get_running_loop().time() >= completion_deadline
        ):
            diagnostic["status_exception_type"] = "TimeoutError"
    if not isinstance(statuses, Mapping):
        diagnostic["status_response_type"] = type(statuses).__name__
        statuses = {}
    for mid in ids:
        if mid in statuses:
            diagnostic["status"][mid] = _safe_public_status(statuses[mid])
    diagnostic["missing_wait_ids"] = sorted(set(ids) - set(waited))
    diagnostic["missing_status_ids"] = sorted(set(ids) - set(statuses))
    diagnostic["readiness_counts"] = {
        state: sum(
            value == state
            for row in diagnostic["wait"].values()
            for value in row.get("readiness", {}).values()
        )
        for state in ("ready", "pending", "failed", "unavailable", "<invalid>")
    }
    diagnostic["layer_counts"] = {
        state: sum(
            value == state
            for row in diagnostic["status"].values()
            for value in row.get("layers", {}).values()
        )
        for state in ("done", "pending", "failed", "underived", "skipped", "<invalid>")
    }
    if diagnostic_sink is not None:
        diagnostic_sink(diagnostic)
    if "wait_exception_type" in diagnostic:
        raise PreflightError("public derivation wait raised")
    if "status_exception_type" in diagnostic:
        raise PreflightError("public derivation status raised")
    if any(row.get("observation_errors") for row in diagnostic["wait"].values()) or any(
        row.get("observation_errors") for row in diagnostic["status"].values()
    ):
        raise PreflightError("public derivation response malformed")
    if set(waited) != set(ids) or set(statuses) != set(ids):
        raise PreflightError("derivation response lacks exact accepted message IDs")
    unavailable: dict[str, list[str]] = {}
    underived: dict[str, list[str]] = {}
    for mid in ids:
        result = waited[mid]
        status = statuses[mid]
        if result.timed_out or tuple(result.requested) != CAPABILITIES:
            raise PreflightError(f"derivation wait incomplete for {mid}")
        states = {cap: result.readiness.get(cap) for cap in CAPABILITIES}
        if states["raw_search"] != "ready" or any(
            state not in {"ready", "unavailable"} for state in states.values()
        ):
            raise PreflightError(f"derivation readiness invalid for {mid}")
        layers = dict(status.layers)
        if (
            not isinstance(status.intent_id, str)
            or not status.intent_id
            or layers.get("L0") != "done"
            or any(key not in {"L0", "L1", "L2", "L3", "L4", "L5"} for key in layers)
            or any(value not in {"done", "underived", "skipped"} for value in layers.values())
            or status.failure_class
            or bool(status.failures)
        ):
            raise PreflightError(f"derivation status incomplete for {mid}")
        unavailable[mid] = [
            cap for cap, state in states.items() if cap != "raw_search" and state == "unavailable"
        ]
        underived[mid] = [layer for layer, state in layers.items() if state == "underived"]
    return {
        "message_ids": ids,
        "capabilities": list(CAPABILITIES),
        "unavailable": unavailable,
        "underived_layers": underived,
    }


def run(
    stage_root: Path,
    fixture_path: Path,
    snapshot: Path,
    run_root: Path,
    output: Path,
    binding: EvalRuntimeBinding | None = None,
    profile: MemoryProfile = MemoryProfile.BGE,
) -> dict[str, Any]:
    if binding is not None:
        binding.check_inputs()
    interpreter = check_interpreter() if binding is None else check_interpreter(binding=binding)
    source = check_stage(stage_root) if binding is None else check_stage(stage_root, binding)
    root = run_root.resolve(strict=True)
    target = output.resolve()
    if not _under(target, root) or target.exists():
        raise PreflightError("output must be a fresh file beneath the run root")
    fixture = check_fixture(fixture_path, binding, profile)
    store_path = (
        root / "scratch" / "memspine-eval-qwen" / "memspine.db"
        if profile is MemoryProfile.LOCAL_QWEN_CPU_F32
        else root / "scratch" / "memspine-eval" / "memspine.db"
    )
    if store_path.exists():
        raise PreflightError("run-owned store already exists")
    if profile is MemoryProfile.LOCAL_QWEN_CPU_F32:
        from eval_local_qwen_profile import (
            PROFILE_NAME,
            ROOT_VERIFIED_STACK,
            assert_offline_environment,
            build_memory_overlay,
            load_verified_stack,
            validate_cache_pins,
        )

        selected: LocalQwenProfile = fixture["profile"]
        store_path.parent.mkdir(parents=True, exist_ok=True)
        overlay = build_memory_overlay(selected, store_path, scratch_root=root / "scratch")
        if _at(overlay, "storage.records.settings.path") != "tempdir":
            raise PreflightError("adapter must create fresh run-owned storage")
        assert_offline_environment(os.environ)
    else:
        overlay = fixture["overlay"]
        if not isinstance(overlay, dict):
            raise PreflightError("fixture overlay must be an object")
        if _at(overlay, "storage.records.settings.path") != "tempdir":
            raise PreflightError("adapter must create fresh run-owned storage")
    if any(name == "memspine" or name.startswith("memspine.") for name in sys.modules):
        raise PreflightError("memspine imported before Stage source selection")
    sys.path.insert(0, str(source.parent))
    importlib.import_module("memspine.config.loader")
    catalogue = (
        importlib.import_module("memspine.clients.weights.onnx_catalogue")
        if profile is MemoryProfile.BGE
        else None
    )
    origins = check_import_origins(source, binding, profile)
    config = resolve_audited_config(overlay, store_path, os.environ, profile)
    config_audit = audit_effective_config(
        config, store_path=store_path, overlay=overlay, profile=profile
    )
    if profile is MemoryProfile.LOCAL_QWEN_CPU_F32:
        if binding is None:
            raise PreflightError("Qwen profile requires a reviewed runtime binding")
        evidence_path = Path(binding.inputs["verified_stack"]["path"]).resolve(strict=True)
        if evidence_path != ROOT_VERIFIED_STACK.resolve(strict=True):
            raise PreflightError("Root verified stack evidence path differs")
        observed = load_verified_stack(evidence_path)
        cache_audit = validate_cache_pins(
            snapshot, observed.cache_files, expected_snapshot=observed.snapshot
        )
        cache_audit.update({"model": PROFILE_NAME, "revision": snapshot.name, "dim": 1024})
    else:
        if catalogue is None:
            raise PreflightError("BGE model catalogue is unavailable")
        cache_audit = audit_cache(
            snapshot, catalogue.CATALOGUE[MODEL_ID], catalogue.CATALOGUE_FILES[MODEL_ID]
        )
    if binding is not None and (
        config_audit["effective_config_sha256"] != binding.effective_config_sha256
        or snapshot.resolve(strict=True) != Path(binding.cache["snapshot"]).resolve(strict=True)
        or cache_audit["model"] != binding.cache["model_id"]
        or cache_audit["revision"] != binding.cache["revision"]
        or (
            cache_audit["files"]
            if profile is MemoryProfile.LOCAL_QWEN_CPU_F32
            else {
                name: {"sha256": item["sha256"], "bytes": item["size"]}
                for name, item in cache_audit["files"].items()
            }
        )
        != binding.cache["files"]
    ):
        raise PreflightError("resolved configuration or cache differs from runtime binding")
    receipt = {
        "interpreter": interpreter,
        "stage_head": binding.runtime_head if binding is not None else STAGE_HEAD,
        "stage_inventory_sha256": (
            binding.runtime_inventory_sha256 if binding is not None else STAGE_INVENTORY_SHA256
        ),
        "runtime_binding": binding.identity() if binding is not None else None,
        "stage_source": str(source),
        "fixture_sha256": sha256_file(fixture_path)[1],
        "profile": profile.value,
        "config_environment_sha256": config_env_pin(os.environ),
        "source_imports": origins,
        "config": config_audit,
        "cache": cache_audit,
        "storage": {
            "adapter_sentinel": "tempdir",
            "required_temp_root": str(root / "scratch"),
            "store_absent": True,
        },
        "derivation": {
            "adapter_waits": False,
            "ready_for_memory_run": False,
            "required_public_api": ["Engine.wait_for_derivation", "Engine.ingestion_status"],
            "message_id_source": "Turn.turn_id",
            "reason": "accepted adapter build does not await derivation; run-owned completion wrapper required",
        },
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(receipt, stream, indent=2, sort_keys=True)
        stream.write("\n")
    return receipt


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage-root", required=True, type=Path)
    parser.add_argument("--fixture", required=True, type=Path)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--run-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--source-pins", type=Path)
    parser.add_argument("--expected-pins-sha256")
    parser.add_argument("--expected-head")
    parser.add_argument("--expected-inventory-sha256")
    parser.add_argument("--expected-bridge-sha256")
    parser.add_argument(
        "--profile", choices=[profile.value for profile in MemoryProfile], default="bge"
    )
    args = parser.parse_args()
    try:
        declarations = (
            args.source_pins,
            args.expected_pins_sha256,
            args.expected_head,
            args.expected_inventory_sha256,
        )
        if any(declarations) and not all(declarations):
            raise PreflightError("all independent runtime pin declarations are required")
        if (
            args.profile == MemoryProfile.LOCAL_QWEN_CPU_F32.value
            and not args.expected_bridge_sha256
        ):
            raise PreflightError("independent reviewed evaluation bridge pin is required")
        binding = (
            load_runtime_binding(
                args.source_pins,
                expected_pins_sha256=args.expected_pins_sha256,
                expected_head=args.expected_head,
                expected_inventory_sha256=args.expected_inventory_sha256,
                expected_bridge_sha256=args.expected_bridge_sha256,
            )
            if args.source_pins is not None
            else None
        )
        receipt = run(
            args.stage_root,
            args.fixture,
            args.snapshot,
            args.run_root,
            args.output,
            binding,
            MemoryProfile(args.profile),
        )
    except (OSError, KeyError, TypeError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(2, f"memory preflight refused: prestart_failed:{type(exc).__name__}\n")
    print(
        json.dumps(
            {
                "arm": receipt["config"]["arm"],
                "config_and_cache_verified": True,
                "derivation_ready": receipt["derivation"]["ready_for_memory_run"],
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
