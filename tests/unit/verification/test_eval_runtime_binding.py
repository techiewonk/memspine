"""Invented clean repositories and review receipts for the runtime binding gate."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any

import eval_runtime_binding as binding_module
import pytest
from eval_runtime_binding import BGE_HELPERS, HELPERS, EvalRuntimeBinding, load_runtime_binding
from temporal_compat.common import digest, inventory, inventory_digest

TOOLING = Path(__file__).resolve().parents[3]
SOURCE = TOOLING / "scripts/verification"


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root, text=True).strip()


def _fixture(tmp_path: Path, *, split_harness: bool = False) -> tuple[Path, dict[str, Any], Path]:
    runtime = tmp_path / "runtime"
    (runtime / "src/memspine").mkdir(parents=True)
    (runtime / "evals/memspine_evals").mkdir(parents=True)
    (runtime / "src/memspine/__init__.py").write_text("# invented runtime\n", encoding="utf-8")
    eval_file = runtime / "evals/memspine_evals/__init__.py"
    eval_file.write_text("# invented harness\n", encoding="utf-8")
    subprocess.check_call(["git", "init", "-q", str(runtime)])
    subprocess.check_call(["git", "add", "."], cwd=runtime)
    subprocess.check_call(
        [
            "git",
            "-c",
            "user.name=Invented",
            "-c",
            "user.email=invented@example.test",
            "commit",
            "-qm",
            "invented",
        ],
        cwd=runtime,
    )
    head = _git(runtime, "rev-parse", "HEAD")
    rows = inventory(runtime)
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    inv = evidence / "inventory.json"
    inv.write_text(json.dumps(rows, sort_keys=True), encoding="utf-8")
    tree = {
        "root": str(runtime),
        "head": head,
        "clean": True,
        "inventory_count": len(rows),
        "inventory_sha256": inventory_digest(rows),
        "inventory_file": {"path": str(inv), "sha256": digest(inv)},
    }
    harness_tree = tree
    if split_harness:
        harness = tmp_path / "harness"
        reviewed_eval = harness / "evals/memspine_evals/__init__.py"
        reviewed_eval.parent.mkdir(parents=True)
        reviewed_eval.write_bytes(eval_file.read_bytes())
        subprocess.check_call(["git", "init", "-q", str(harness)])
        subprocess.check_call(["git", "add", "."], cwd=harness)
        subprocess.check_call(
            [
                "git",
                "-c",
                "user.name=Invented",
                "-c",
                "user.email=invented@example.test",
                "commit",
                "-qm",
                "invented harness",
            ],
            cwd=harness,
        )
        harness_rows = inventory(harness)
        harness_inv = evidence / "harness-inventory.json"
        harness_inv.write_text(json.dumps(harness_rows, sort_keys=True), encoding="utf-8")
        harness_tree = {
            "root": str(harness),
            "head": _git(harness, "rev-parse", "HEAD"),
            "clean": True,
            "inventory_count": len(harness_rows),
            "inventory_sha256": inventory_digest(harness_rows),
            "inventory_file": {"path": str(harness_inv), "sha256": digest(harness_inv)},
        }
    raw = evidence / "source.raw"
    raw.write_bytes((runtime / "src/memspine/__init__.py").read_bytes())
    changed = [{"path": "src/memspine/__init__.py", "sha256": digest(raw), "raw_copy": raw.name}]
    manifest = evidence / "source-manifest.json"
    manifest.write_text(
        json.dumps({"source_root": str(runtime), "base_head": head, "changed": changed}),
        encoding="utf-8",
    )
    reviews: dict[str, Any] = {
        "source_manifest": {"path": str(manifest), "sha256": digest(manifest)}
    }
    for role in ("r1", "r2"):
        path = evidence / f"{role}.json"
        path.write_text(
            json.dumps(
                {
                    "kind": f"INVENTED_{role.upper()}_FINAL",
                    "verdict": "APPROVED",
                    "final_manifest_sha256": digest(manifest),
                }
            ),
            encoding="utf-8",
        )
        reviews[role] = {"path": str(path), "sha256": digest(path)}
    commit = evidence / "commit.json"
    commit.write_text(
        json.dumps(
            {
                "kind": "EXACT_REVIEWED_SOURCE_COMMIT",
                "head": head,
                "source_manifest_sha256": digest(manifest),
                "clean": True,
                "owned_paths": changed,
                "reviews": [
                    {
                        "role": role.upper(),
                        "path": reviews[role]["path"],
                        "sha256": reviews[role]["sha256"],
                    }
                    for role in ("r1", "r2")
                ],
            }
        ),
        encoding="utf-8",
    )
    reviews["commit_receipt"] = {"path": str(commit), "sha256": digest(commit)}
    bridge = evidence / "bridge.json"
    bridge.write_text(
        json.dumps(
            {
                "kind": "ROOT_HISTORICAL_EVAL_HARNESS_BYTE_BRIDGE",
                "old_runtime_head": "9853459fe267213cbf19e9799cab9a1a5720082a",
                "new_runtime_base": head,
                "new_runtime_source_manifest_sha256": digest(manifest),
                "all_compared_equal": True,
                "changed_paths": [],
                "python_source_files_compared": 1,
                "rows": [
                    {
                        "path": "evals/memspine_evals/__init__.py",
                        "old_sha256": digest(eval_file),
                        "new_sha256": digest(eval_file),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    inputs: dict[str, Any] = {}
    for name in (
        "fixture",
        "dev_json",
        "projection_manifest",
        "query_ids",
        "projection_receipt",
        "split",
    ):
        path = evidence / f"{name}.json"
        path.write_text("{}", encoding="utf-8")
        inputs[name] = {"path": str(path), "sha256": digest(path)}
    inputs["historical_harness_bridge"] = {"path": str(bridge), "sha256": digest(bridge)}
    snapshot = evidence / "models--invented/snapshots/revision"
    snapshot.mkdir(parents=True)
    cached = snapshot / "model.onnx"
    cached.write_bytes(b"invented-model-input")
    python = Path(sys.executable).resolve(strict=True)
    pins = {
        "kind": "EVAL_MEMORY_RUNTIME_BINDING_V1",
        "runtime": tree,
        "harness": harness_tree,
        "tooling": {
            "root": str(TOOLING),
            "head": _git(TOOLING, "rev-parse", "HEAD"),
            "helpers": {rel: digest(TOOLING / rel) for rel in BGE_HELPERS},
        },
        "interpreter": {
            "path": str(python),
            "sha256": digest(python),
            "version": subprocess.check_output([str(python), "--version"], text=True).strip(),
            "venv_config_sha256": digest(python.parents[1] / "pyvenv.cfg"),
        },
        "inputs": inputs,
        "cache": {
            "snapshot": str(snapshot),
            "model_id": "BAAI/bge-small-en-v1.5",
            "revision": "revision",
            "files": {"model.onnx": {"sha256": digest(cached), "bytes": cached.stat().st_size}},
        },
        "effective_config_sha256": "a" * 64,
        "context_protocol": {
            "protocol_id": "c0-1-retrieval-only",
            "budget_tokens": 4096,
            "top_k": 10,
            "seed": 11,
            "max_model_calls": 0,
            "retrieval_only": True,
            "selected_item_ids": ["conv-26"],
        },
        "reviews": reviews,
    }
    path = evidence / "source-pins.json"
    path.write_text(json.dumps(pins, sort_keys=True), encoding="utf-8")
    return path, pins, runtime


def _load(path: Path, pins: dict[str, Any], runtime: Path) -> Any:
    return load_runtime_binding(
        path,
        expected_pins_sha256=digest(path),
        expected_head=pins["runtime"]["head"],
        expected_inventory_sha256=pins["runtime"]["inventory_sha256"],
    )


def test_clean_integrated_review_and_source_pin_load(tmp_path: Path) -> None:
    path, pins, runtime = _fixture(tmp_path)
    binding = _load(path, pins, runtime)
    assert binding.runtime_root == runtime.resolve()
    assert binding.identity()["source_pins_sha256"] == digest(path)


def test_loaded_split_binding_accepts_separately_pinned_harness_and_tooling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, pins, runtime = _fixture(tmp_path, split_harness=True)
    binding = _load(path, pins, runtime)
    assert binding.runtime_root != binding.harness_root != binding.tooling_root
    runtime_file = runtime / "src/memspine/__init__.py"
    harness_file = binding.harness_root / "evals/memspine_evals/__init__.py"
    helper_file = binding.tooling_root / "scripts/verification/eval_runtime_binding.py"
    modules = {
        name: type("InventedModule", (), {"__file__": str(origin)})()
        for name, origin in (
            ("memspine", runtime_file),
            ("memspine_evals", harness_file),
            ("eval_runtime_binding", helper_file),
        )
    }
    from temporal_compat.evidence import Imports

    monkeypatch.setattr(sys, "modules", modules)
    assert binding.check_imports(Imports(runtime))["actual_memspine_modules"] == 1


def test_review_receipt_drift_after_load_is_refused(tmp_path: Path) -> None:
    path, pins, runtime = _fixture(tmp_path)
    binding = _load(path, pins, runtime)
    review = Path(pins["reviews"]["r2"]["path"])
    review.write_text(review.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(ValueError, match="review evidence"):
        binding.check_inputs()


@pytest.mark.parametrize(
    "mutation",
    [
        "proposal",
        "accepted_shortcut",
        "wrong_inventory",
        "wrong_review",
        "ambiguous_review",
        "duplicate_review",
        "wrong_head",
        "dirty",
    ],
)
def test_unreviewed_or_drifted_runtime_refused(tmp_path: Path, mutation: str) -> None:
    path, pins, runtime = _fixture(tmp_path)
    if mutation == "proposal":
        pins["kind"] = "EVAL_MEMORY_RUNTIME_BINDING_PROPOSAL_V1"
    elif mutation == "accepted_shortcut":
        pins["accepted"] = True
    elif mutation == "wrong_inventory":
        pins["runtime"]["inventory_sha256"] = "0" * 64
    elif mutation == "wrong_review":
        review = Path(pins["reviews"]["r2"]["path"])
        review.write_text(review.read_text().replace("APPROVED", "CHANGES_REQUIRED"))
        pins["reviews"]["r2"]["sha256"] = digest(review)
    elif mutation == "ambiguous_review":
        review = Path(pins["reviews"]["r2"]["path"])
        review.write_text(review.read_text().replace("APPROVED", "APPROVED_WITH_CHANGES_REQUIRED"))
        pins["reviews"]["r2"]["sha256"] = digest(review)
    elif mutation == "duplicate_review":
        pins["reviews"]["r2"] = pins["reviews"]["r1"]
    elif mutation == "wrong_head":
        pins["runtime"]["head"] = "0" * 40
    else:
        (runtime / "untracked.py").write_text("# drift\n")
    path.write_text(json.dumps(pins), encoding="utf-8")
    with pytest.raises((ValueError, FileNotFoundError)):
        _load(path, pins, runtime)


def test_separate_expected_digest_and_foreign_import_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, pins, runtime = _fixture(tmp_path)
    with pytest.raises(ValueError, match="Root supplied"):
        load_runtime_binding(
            path,
            expected_pins_sha256="0" * 64,
            expected_head=pins["runtime"]["head"],
            expected_inventory_sha256=pins["runtime"]["inventory_sha256"],
        )
    binding = _load(path, pins, runtime)
    foreign = tmp_path / "qa/src/memspine/__init__.py"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("# foreign QA runtime\n", encoding="utf-8")
    fake = ModuleType("memspine")
    fake.__file__ = str(foreign)
    monkeypatch.setattr(sys, "modules", {"memspine": fake})
    from temporal_compat.evidence import EvidenceError, Imports

    with pytest.raises(EvidenceError):
        binding.check_imports(Imports(runtime))


@pytest.mark.parametrize("helper_name", ["eval_memory_runner", "eval_derivation_snapshot"])
def test_foreign_preloaded_tooling_helper_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, helper_name: str
) -> None:
    path, pins, runtime = _fixture(tmp_path)
    binding = _load(path, pins, runtime)
    runtime_module = ModuleType("memspine")
    runtime_module.__file__ = str(runtime / "src/memspine/__init__.py")
    helper = ModuleType(helper_name)
    foreign = tmp_path / "foreign" / (helper_name + ".py")
    foreign.parent.mkdir()
    foreign.write_text("# invented foreign helper\n", encoding="utf-8")
    helper.__file__ = str(foreign)
    monkeypatch.setattr(sys, "modules", {"memspine": runtime_module, helper_name: helper})
    from temporal_compat.evidence import Imports

    with pytest.raises(ValueError, match="foreign Tooling helper"):
        binding.check_imports(Imports(runtime))


@pytest.mark.parametrize("origin", ["foreign", "missing", "untracked"])
def test_harness_import_requires_exact_reviewed_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    path, pins, runtime = _fixture(tmp_path)
    binding = _load(path, pins, runtime)
    runtime_module = ModuleType("memspine")
    runtime_module.__file__ = str(runtime / "src/memspine/__init__.py")
    harness_module = ModuleType("memspine_evals")
    if origin == "foreign":
        target = tmp_path / "qa/evals/memspine_evals/__init__.py"
        target.parent.mkdir(parents=True)
        target.write_text("# foreign harness\n", encoding="utf-8")
        harness_module.__file__ = str(target)
    elif origin == "missing":
        harness_module.__file__ = None
    else:
        target = runtime / "evals/memspine_evals/untracked.py"
        target.write_text("# ignored/unreviewed harness\n", encoding="utf-8")
        harness_module.__file__ = str(target)
    monkeypatch.setattr(
        sys, "modules", {"memspine": runtime_module, "memspine_evals": harness_module}
    )
    from temporal_compat.evidence import EvidenceError, Imports

    with pytest.raises((ValueError, EvidenceError)):
        binding.check_imports(Imports(runtime))


def _split_import_binding(tmp_path: Path) -> tuple[EvalRuntimeBinding, Path, Path, Path]:
    """Use actual binding checks with separately pinned invented runtime and harness."""
    runtime = tmp_path / "runtime"
    harness = tmp_path / "harness"
    tooling = tmp_path / "tooling"
    runtime_file = runtime / "src/memspine/__init__.py"
    harness_file = harness / "evals/memspine_evals/__init__.py"
    for path, content in (
        (runtime_file, "# runtime\n"),
        (harness_file, "# reviewed harness\n"),
        (runtime / "evals/memspine_evals/__init__.py", "# dormant harness copy\n"),
        (runtime / "scripts/verification/eval_runtime_binding.py", "# dormant helper copy\n"),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    subprocess.check_call(["git", "init", "-q", str(runtime)])
    runtime_rows = inventory(runtime)
    harness_rel = "evals/memspine_evals/__init__.py"
    harness_rows = {
        harness_rel: {"sha256": digest(harness_file), "bytes": harness_file.stat().st_size}
    }
    helper_rel = "scripts/verification/eval_runtime_binding.py"
    helper_file = tooling / helper_rel
    helper_file.parent.mkdir(parents=True)
    helper_file.write_bytes((TOOLING / helper_rel).read_bytes())
    binding = EvalRuntimeBinding(
        tmp_path / "unused-pins.json",
        "",
        runtime,
        "invented",
        runtime_rows,
        inventory_digest(runtime_rows),
        harness,
        "invented",
        harness_rows,
        inventory_digest(harness_rows),
        tooling,
        "invented",
        {helper_rel: digest(helper_file)},
        {},
        {},
        {},
        "",
        {"protocol_id": "c0-1-retrieval-only"},
        {},
    )
    return binding, runtime_file, harness_file, helper_file


@pytest.mark.parametrize("split_harness", [True, False])
def test_actual_binding_accepts_pinned_split_or_same_root_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, split_harness: bool
) -> None:
    binding, runtime_file, harness_file, helper_file = _split_import_binding(tmp_path)
    if not split_harness:
        harness_file = binding.runtime_root / "evals/memspine_evals/__init__.py"
        helper_file = binding.runtime_root / "scripts/verification/eval_runtime_binding.py"
        binding = replace(
            binding,
            harness_root=binding.runtime_root,
            harness_inventory={
                "evals/memspine_evals/__init__.py": {
                    "sha256": digest(harness_file),
                    "bytes": harness_file.stat().st_size,
                }
            },
            tooling_root=binding.runtime_root,
            helpers={"scripts/verification/eval_runtime_binding.py": digest(helper_file)},
        )
    modules = {
        name: type("InventedModule", (), {"__file__": str(origin)})()
        for name, origin in (
            ("memspine", runtime_file),
            ("memspine_evals", harness_file),
            ("eval_runtime_binding", helper_file),
        )
    }
    modules["torch.ops"] = type("Pseudo", (), {"__file__": "_ops.py"})()
    from temporal_compat.evidence import Imports

    monkeypatch.setattr(sys, "modules", modules)
    assert binding.check_imports(Imports(binding.runtime_root))["actual_memspine_modules"] == 1


@pytest.mark.parametrize(
    "change",
    [
        "foreign_harness",
        "relative_harness",
        "missing_harness",
        "deleted_harness",
        "drifted_harness",
        "foreign_helper",
        "relative_helper",
        "missing_helper",
        "deleted_helper",
        "drifted_helper",
        "relative_runtime",
        "missing_runtime",
        "foreign_runtime",
    ],
)
def test_actual_split_binding_rejects_wrong_import_or_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    binding, runtime_file, harness_file, helper_file = _split_import_binding(tmp_path)
    origins: dict[str, str | None] = {
        "memspine": str(runtime_file),
        "memspine_evals": str(harness_file),
        "eval_runtime_binding": str(helper_file),
    }
    if change.startswith("foreign_"):
        name = change.removeprefix("foreign_")
        foreign = tmp_path / "third-root" / (name + ".py")
        foreign.parent.mkdir()
        foreign.write_text("# unreviewed source\n", encoding="utf-8")
        origins[
            {"runtime": "memspine", "harness": "memspine_evals", "helper": "eval_runtime_binding"}[
                name
            ]
        ] = str(foreign)
    elif change.startswith("relative_"):
        name = change.removeprefix("relative_")
        origins[
            {"runtime": "memspine", "harness": "memspine_evals", "helper": "eval_runtime_binding"}[
                name
            ]
        ] = "__init__.py"
    elif change.startswith("missing_"):
        name = change.removeprefix("missing_")
        origins[
            {"runtime": "memspine", "harness": "memspine_evals", "helper": "eval_runtime_binding"}[
                name
            ]
        ] = None
    elif change == "deleted_harness":
        harness_file.unlink()
    elif change == "drifted_harness":
        harness_file.write_text("# changed harness\n", encoding="utf-8")
    elif change == "deleted_helper":
        helper_file.unlink()
    elif change == "drifted_helper":
        helper_file.write_text("# altered helper\n", encoding="utf-8")
    modules = {
        name: type("InventedModule", (), {"__file__": origin})() for name, origin in origins.items()
    }
    from eval_runtime_binding import ImportAuditError
    from temporal_compat.evidence import EvidenceError, Imports

    monkeypatch.setattr(sys, "modules", modules)
    with pytest.raises((EvidenceError, ImportAuditError)) as caught:
        binding.check_imports(Imports(binding.runtime_root))
    if change.endswith(("harness", "helper")):
        assert isinstance(caught.value, ValueError)
        assert isinstance(caught.value, ImportAuditError)
        assert caught.value.diagnostic["modules"][0]["name"] == (
            "memspine_evals" if change.endswith("harness") else "eval_runtime_binding"
        )
        assert caught.value.diagnostic["reason"] == (
            "missing_file"
            if change.startswith("deleted_")
            else "hash_or_inventory_mismatch"
            if change.startswith("drifted_")
            else "wrong_origin"
        )
        assert "DIALOGUE-SECRET" not in json.dumps(caught.value.diagnostic)


def test_named_qwen_protocol_requires_exact_eight_ids_and_served_context(tmp_path: Path) -> None:
    selected = tmp_path / "selected.json"
    selected.write_text(
        json.dumps({"query_ids": [f"conv-26/0-{index}" for index in range(8)]}),
        encoding="utf-8",
    )
    context = tmp_path / "context.json"
    context.write_text(
        json.dumps(
            {
                "kind": "LOCAL_QWEN_SERVED_CONTEXT_METADATA",
                "model": "qwen3.5:9b",
                "model_digest": "56671c2ab9385f9cfcb404638e32cd62d88e3501d44822208363c010179a3c90",
                "loaded_digest": "56671c2ab9385f9cfcb404638e32cd62d88e3501d44822208363c010179a3c90",
                "loaded_context_length": 16384,
                "load_only": True,
                "load_done": True,
                "paid_calls": 0,
            }
        ),
        encoding="utf-8",
    )
    inputs = {
        "selected_query_ids": {"path": str(selected), "sha256": digest(selected)},
        "context_metadata": {"path": str(context), "sha256": digest(context)},
    }
    protocol = binding_module._qwen_protocol(inputs)
    assert protocol["selected_query_ids"] == [f"conv-26/0-{index}" for index in range(8)]
    assert protocol["generation_attempts_max"] == 32
    assert protocol["max_output_tokens"] == 512
    assert protocol["loaded_context_length"] == 16384
    selected.write_text(json.dumps({"query_ids": ["conv-26/0-1"]}), encoding="utf-8")
    inputs["selected_query_ids"]["sha256"] = digest(selected)
    with pytest.raises(ValueError, match="factual query IDs"):
        binding_module._qwen_protocol(inputs)
    selected.write_text(
        json.dumps({"query_ids": [f"conv-26/0-{index}" for index in range(8)]}),
        encoding="utf-8",
    )
    inputs["selected_query_ids"]["sha256"] = digest(selected)
    metadata = json.loads(context.read_text(encoding="utf-8"))
    metadata["loaded_context_length"] = 8192
    context.write_text(json.dumps(metadata), encoding="utf-8")
    inputs["context_metadata"]["sha256"] = digest(context)
    with pytest.raises(ValueError, match="served context"):
        binding_module._qwen_protocol(inputs)


def test_reviewed_delta_bridge_checks_complete_inventories_and_review_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    init = "evals/memspine_evals/__init__.py"
    system = "evals/memspine_evals/systems/memspine_system.py"
    reader = "evals/memspine_evals/readers.py"
    old = {init: "a" * 64, system: "b" * 64, reader: "c" * 64}
    new = {init: "a" * 64, system: "d" * 64, reader: "e" * 64}
    monkeypatch.setattr(binding_module, "_historical_eval_hashes", lambda _root: old)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"changed": [{"path": system}, {"path": reader}]}), encoding="utf-8"
    )
    pins = {
        role: {"path": str(tmp_path / f"{role}.json"), "sha256": role}
        for role in ("source_manifest", "r1", "r2")
    }
    pins["source_manifest"]["path"] = str(manifest)
    pins["source_manifest"]["sha256"] = digest(manifest)
    hashes = {role: pin["sha256"] for role, pin in pins.items()}
    base = {
        "kind": "ROOT_REVIEWED_EVAL_HARNESS_DELTA_BRIDGE",
        "old_runtime_head": binding_module.STAGE985_HEAD,
        "new_runtime_head": "final-head",
        "new_runtime_inventory_sha256": "f" * 64,
        "new_runtime_source_manifest_sha256": digest(manifest),
        **pins,
        "old_python": old,
        "new_python": new,
        "changed_paths": sorted((system, reader)),
    }
    bridge = tmp_path / "bridge.json"
    actual_inventory = {name: {"sha256": sha} for name, sha in new.items()}

    def check(row: dict[str, Any]) -> None:
        bridge.write_text(json.dumps(row), encoding="utf-8")
        binding_module._reviewed_delta_bridge(
            bridge, tmp_path, "final-head", "f" * 64, actual_inventory, pins, hashes
        )

    check(base)
    for field, value in (
        ("old_python", {**old, system: "0" * 64}),
        ("new_python", {**new, reader: "0" * 64}),
        ("changed_paths", [system]),
        ("r2", {**pins["r2"], "sha256": "0" * 64}),
        ("new_runtime_inventory_sha256", "0" * 64),
    ):
        altered = copy.deepcopy(base)
        altered[field] = value
        with pytest.raises(ValueError):
            check(altered)
    scorer = "evals/memspine_evals/scorers.py"
    expanded_old = {**old, scorer: "1" * 64}
    expanded_new = {**new, scorer: "2" * 64}
    monkeypatch.setattr(binding_module, "_historical_eval_hashes", lambda _root: expanded_old)
    altered = {
        **base,
        "old_python": expanded_old,
        "new_python": expanded_new,
        "changed_paths": sorted((system, reader, scorer)),
    }
    expanded_inventory = {name: {"sha256": sha} for name, sha in expanded_new.items()}
    bridge.write_text(json.dumps(altered), encoding="utf-8")
    with pytest.raises(ValueError, match="unreviewed evaluation source delta"):
        binding_module._reviewed_delta_bridge(
            bridge, tmp_path, "final-head", "f" * 64, expanded_inventory, pins, hashes
        )


def test_qwen_requires_external_bridge_sha_and_exact_profile_module_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, pins, runtime = _fixture(tmp_path)
    evidence = path.parent
    pins["context_protocol"] = {"protocol_id": binding_module.QWEN_PROTOCOL_ID}
    pins["tooling"]["helpers"] = {rel: digest(TOOLING / rel) for rel in HELPERS}
    for name in ("verified_stack", "selected_query_ids", "context_metadata"):
        artifact = evidence / f"{name}.json"
        artifact.write_text("{}", encoding="utf-8")
        pins["inputs"][name] = {"path": str(artifact), "sha256": digest(artifact)}
    path.write_text(json.dumps(pins), encoding="utf-8")
    with pytest.raises(ValueError, match="independent SHA"):
        _load(path, pins, runtime)
    with pytest.raises(ValueError, match="independent SHA"):
        load_runtime_binding(
            path,
            expected_pins_sha256=digest(path),
            expected_head=pins["runtime"]["head"],
            expected_inventory_sha256=pins["runtime"]["inventory_sha256"],
            expected_bridge_sha256="0" * 64,
        )
    foreign = ModuleType("eval_local_qwen_profile")
    foreign_file = tmp_path / "foreign_profile.py"
    foreign_file.write_text("# invented foreign helper\n", encoding="utf-8")
    foreign.__file__ = str(foreign_file)
    monkeypatch.setitem(sys.modules, "eval_local_qwen_profile", foreign)
    with pytest.raises(ValueError, match="foreign local Qwen profile"):
        load_runtime_binding(
            path,
            expected_pins_sha256=digest(path),
            expected_head=pins["runtime"]["head"],
            expected_inventory_sha256=pins["runtime"]["inventory_sha256"],
            expected_bridge_sha256=pins["inputs"]["historical_harness_bridge"]["sha256"],
        )
