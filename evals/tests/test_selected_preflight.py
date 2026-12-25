"""Selected-run checks use synthetic bytes and never construct a real adapter."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from memspine_evals import cli, experiments
from memspine_evals import selected_preflight as selected_module
from memspine_evals.selected_preflight import SelectedPreflightError, preflight_selected_run
from memspine_evals.split import ids_hash


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _case(tmp_path: Path, dataset: str = "locomo", blind: bool = False) -> tuple[Path, Path, Path]:
    repo = tmp_path
    _write(repo / "authority.md", b"synthetic protocol")
    data = _write(repo / "data" / "locomo10.json", b"synthetic source bytes")
    sha = _hash(data.read_bytes())
    dev, heldout = ["dev-a", "dev-b"], ["other-a"]
    split = {
        "dataset_id": dataset
        if dataset != "memoryagentbench"
        else "memoryagentbench_conflict_resolution",
        "revision_id": f"sha256:{sha[:16]}",
        "content_sha256": sha,
        "dev_items": dev,
        "heldout_items": heldout,
        "seed": None,
        "split_sha256": ids_hash(dev, heldout),
    }
    if blind:
        split.update(blind=True, blind_items=dev)
    name = "blind_split_mab.json" if blind else "locomo_split.json"
    path = repo / name
    path.write_text(json.dumps(split), encoding="utf-8")
    spec = {
        "split_file": name,
        "dataset_id": split["dataset_id"],
        "split_sha256": split["split_sha256"],
        "role_id_sha256": {
            "dev": _hash("\n".join(dev).encode()),
            "heldout": _hash("\n".join(heldout).encode()),
            **({"blind": _hash("\n".join(dev).encode())} if blind else {}),
        },
        "data_kind": "file",
        "files": {"data/locomo10.json": sha},
        "adapter_content_sha256": sha,
    }
    if dataset == "locomo":
        spec["query_policy"] = {"categories": [1, 2, 3, 4], "repair_evidence": False}
    protocol = repo / "protocol.json"
    protocol.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "research_repo_revision_at_pin": "synthetic-revision",
                "authority": {
                    "plan": {"path": "authority.md", "sha256": _hash(b"synthetic protocol")}
                },
                "datasets": {dataset: spec},
            }
        ),
        encoding="utf-8",
    )
    return path, protocol, data


def _args(dataset: str, split: Path, data: Path, revision: str, role: str = "dev"):
    return cli.build_parser().parse_args(
        [
            "c0-1",
            "--dataset",
            dataset,
            "--path",
            str(data),
            "--revision",
            revision,
            "--selected-split",
            str(split),
            "--split-role",
            role,
            "--mode",
            "retrieval",
            "--retrieval-only",
            "--only-systems",
            "no-memory,verbatim-bm25",
            *(["--categories", "1,2,3,4"] if dataset == "locomo" else []),
        ]
    )


def test_dev_selection_preserves_order_and_zero_model_cap(tmp_path: Path) -> None:
    split, protocol, data = _case(tmp_path)
    rev = json.loads(split.read_text())["revision_id"]
    args = _args("locomo", split, data, rev)
    selected = preflight_selected_run(args, protocol_path=protocol, repo=tmp_path)
    assert selected is not None
    assert selected.item_ids == ("dev-a", "dev-b")
    assert selected.role == "dev" and args.max_model_calls == 0
    assert selected.to_dict()["protocol_fields"]["max_model_calls"] == 0


def test_preflight_only_stops_before_adapter_and_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    split, protocol, data = _case(tmp_path)
    rev = json.loads(split.read_text())["revision_id"]
    args = _args("locomo", split, data, rev)
    args.selected_preflight_only = True
    expected = preflight_selected_run(args, protocol_path=protocol, repo=tmp_path)
    monkeypatch.setattr(selected_module, "preflight_selected_run", lambda _args: expected)
    monkeypatch.setattr(cli, "_dataset", lambda _args: pytest.fail("adapter constructed"))
    assert cli.cmd_c0_1(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["item_count"] == 2 and payload["status"].startswith("preflight-ok")
    assert "item_ids" not in payload


def test_changed_file_after_preflight_rejects_adapter_before_run_or_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    split, protocol, data = _case(tmp_path)
    rev = json.loads(split.read_text())["revision_id"]
    args = _args("locomo", split, data, rev)
    args.out = str(tmp_path / "runs")
    selected = preflight_selected_run(args, protocol_path=protocol, repo=tmp_path)
    assert selected is not None
    data.write_bytes(b"changed after preflight")

    class ChangedAdapter:
        def info(self) -> SimpleNamespace:
            return SimpleNamespace(
                dataset_id="locomo", revision_id=rev, content_sha256=_hash(data.read_bytes())
            )

    monkeypatch.setattr(selected_module, "preflight_selected_run", lambda _args: selected)
    monkeypatch.setattr(cli, "_dataset", lambda _args: ChangedAdapter())
    with pytest.raises(SelectedPreflightError, match="content_sha256"):
        cli.cmd_c0_1(args)
    assert not (tmp_path / "runs").exists()

    monkeypatch.setattr(
        experiments, "build_reader_and_judge", lambda _cfg: pytest.fail("reader constructed")
    )
    cfg = experiments.C01Config(selected_run=selected.to_dict())
    with pytest.raises(SelectedPreflightError, match="content_sha256"):
        asyncio.run(experiments.run_c0_1(ChangedAdapter(), cfg, tmp_path / "runs"))
    assert not (tmp_path / "runs").exists()
    with pytest.raises(SelectedPreflightError, match="revision_id"):
        selected_module.verify_adapter_info(
            SimpleNamespace(
                dataset_id="locomo", revision_id="wrong", content_sha256=selected.data_sha256
            ),
            selected,
        )


def test_op_qa_preflight_uses_effective_prompt_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    split, protocol, data, _task, metadata = _op_case(tmp_path)
    args = _args("op_bench", split, data, metadata["adapter_revision_id"])
    args.mode = "qa"
    args.retrieval_only = False
    args.max_model_calls = 10
    args.only_systems = "no-memory"
    args.selected_preflight_only = True
    seen: dict[str, str] = {}

    def capture(effective: argparse.Namespace) -> object:
        selected = preflight_selected_run(effective, protocol_path=protocol, repo=tmp_path)
        assert selected is not None
        seen["qa"] = selected.protocol_fields["qa_prompt"]
        seen["judge"] = selected.protocol_fields["judge_prompt"]
        return selected

    monkeypatch.setattr(selected_module, "preflight_selected_run", capture)
    monkeypatch.setattr(cli, "_dataset", lambda _args: pytest.fail("adapter constructed"))
    assert cli.cmd_c0_1(args) == 0
    assert seen == {"qa": "opbench_assistant", "judge": "opbench"}
    assert args.qa_prompt == seen["qa"] and args.judge_prompt == seen["judge"]
    assert "preflight-ok" in capsys.readouterr().out


def test_reordered_ids_fail_even_when_legacy_sorted_hash_still_matches(tmp_path: Path) -> None:
    split, protocol, data = _case(tmp_path)
    payload = json.loads(split.read_text())
    rev = payload["revision_id"]
    payload["dev_items"].reverse()
    assert ids_hash(payload["dev_items"], payload["heldout_items"]) == payload["split_sha256"]
    split.write_text(json.dumps(payload))
    with pytest.raises(SelectedPreflightError, match="IDs/order"):
        preflight_selected_run(
            _args("locomo", split, data, rev), protocol_path=protocol, repo=tmp_path
        )


def test_selected_rejects_environment_question_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    split, protocol, data = _case(tmp_path)
    rev = json.loads(split.read_text())["revision_id"]
    monkeypatch.setenv("MEMSPINE_EVAL_MAX_QUERIES", "1")
    with pytest.raises(SelectedPreflightError, match="MAX_QUERIES"):
        preflight_selected_run(
            _args("locomo", split, data, rev), protocol_path=protocol, repo=tmp_path
        )


def test_blind_alias_never_falls_back_to_unused_heldout(tmp_path: Path) -> None:
    split, protocol, data = _case(tmp_path, "memoryagentbench", blind=True)
    rev = json.loads(split.read_text())["revision_id"]
    selected = preflight_selected_run(
        _args("memoryagentbench", split, data, rev, "blind"), protocol_path=protocol, repo=tmp_path
    )
    assert selected is not None and selected.item_ids == ("dev-a", "dev-b")
    with pytest.raises(SelectedPreflightError, match="only permits"):
        preflight_selected_run(
            _args("memoryagentbench", split, data, rev, "heldout"),
            protocol_path=protocol,
            repo=tmp_path,
        )
    payload = json.loads(split.read_text())
    payload.pop("blind_items")
    split.write_text(json.dumps(payload))
    with pytest.raises(SelectedPreflightError, match="blind_items"):
        preflight_selected_run(
            _args("memoryagentbench", split, data, rev, "blind"),
            protocol_path=protocol,
            repo=tmp_path,
        )


@pytest.mark.parametrize(
    "edit", ["wrong_dataset", "empty_ids", "wrong_ids", "wrong_data", "missing_authority"]
)
def test_rejects_changed_inputs_before_loader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit: str
) -> None:
    split, protocol, data = _case(tmp_path)
    rev = json.loads(split.read_text())["revision_id"]
    args = _args("locomo", split, data, rev)
    if edit in {"wrong_dataset", "empty_ids", "wrong_ids"}:
        payload = json.loads(split.read_text())
        if edit == "wrong_dataset":
            payload["dataset_id"] = "op_bench"
        elif edit == "empty_ids":
            payload["dev_items"] = []
        else:
            payload["dev_items"][0] = "changed"
        split.write_text(json.dumps(payload))
    elif edit == "wrong_data":
        data.write_bytes(b"changed")
    else:
        (tmp_path / "authority.md").unlink()
    with pytest.raises(SelectedPreflightError):
        preflight_selected_run(args, protocol_path=protocol, repo=tmp_path)
    # CLI must reject a missing selected split before it can construct an adapter.
    args.selected_split = str(tmp_path / "missing.json")
    monkeypatch.setattr(cli, "_dataset", lambda _args: pytest.fail("dataset loader reached"))
    with pytest.raises(SelectedPreflightError):
        cli.cmd_c0_1(args)


def test_qa_fields_are_mode_specific(tmp_path: Path) -> None:
    split, protocol, data = _case(tmp_path)
    rev = json.loads(split.read_text())["revision_id"]
    args = _args("locomo", split, data, rev)
    args.mode = "qa"
    args.retrieval_only = False
    args.only_systems = "no-memory"
    with pytest.raises(SelectedPreflightError, match="max-model-calls"):
        preflight_selected_run(args, protocol_path=protocol, repo=tmp_path)
    args.max_model_calls = 10
    args.token_count = "reader"
    with pytest.raises(SelectedPreflightError, match="tokenizer"):
        preflight_selected_run(args, protocol_path=protocol, repo=tmp_path)
    args.tokenizer_id = "synthetic/tokenizer"
    selected = preflight_selected_run(args, protocol_path=protocol, repo=tmp_path)
    assert selected is not None
    assert selected.protocol_fields["reader_model"] == "qwen3:4b"
    assert selected.protocol_fields["sampler"]["seed"] == args.seed


def test_selected_preset_rejected_before_loader_or_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    split, _protocol, data = _case(tmp_path)
    rev = json.loads(split.read_text())["revision_id"]
    args = _args("locomo", split, data, rev)
    args.protocol = "omnimemeval"
    args.selected_preflight_only = True
    args.out = str(tmp_path / "runs")
    monkeypatch.setattr(cli, "_dataset", lambda _args: pytest.fail("adapter constructed"))
    with pytest.raises(SelectedPreflightError, match="presets"):
        cli.cmd_c0_1(args)
    assert not (tmp_path / "runs").exists()


@pytest.mark.parametrize(
    "config",
    [
        {"model": {"llm": {"chat": {"provider": "bedrock", "settings": {"model": "x"}}}}},
        {
            "model": {
                "embedding": {
                    "provider": "openai_compatible",
                    "settings": {"api_base": "https://api.example/v1"},
                }
            }
        },
        {
            "model": {
                "rerank": {
                    "chain": [
                        {
                            "provider": "openai_compatible",
                            "settings": {"base_url": "https://api.example/v1"},
                        }
                    ]
                }
            }
        },
        {
            "model": {
                "llm": {
                    "chat": {
                        "provider": "ollama",
                        "settings": {"api_base": "https://remote.example"},
                    }
                }
            }
        },
    ],
)
def test_selected_qa_rejects_nested_remote_model_bindings(
    tmp_path: Path, config: dict[str, object]
) -> None:
    split, protocol, data = _case(tmp_path)
    rev = json.loads(split.read_text())["revision_id"]
    args = _args("locomo", split, data, rev)
    args.mode = "qa"
    args.retrieval_only = False
    args.max_model_calls = 10
    args.with_memspine = True
    args.only_systems = "memspine"
    args.memspine_config = json.dumps(config)
    with pytest.raises(SelectedPreflightError, match="remote/unknown|loopback"):
        preflight_selected_run(args, protocol_path=protocol, repo=tmp_path)


def test_selected_qa_rejects_memspine_bedrock_switch(tmp_path: Path) -> None:
    split, protocol, data = _case(tmp_path)
    rev = json.loads(split.read_text())["revision_id"]
    args = _args("locomo", split, data, rev)
    args.mode = "qa"
    args.retrieval_only = False
    args.max_model_calls = 10
    args.with_memspine = True
    args.only_systems = "memspine"
    args.memspine_llm = "bedrock-qwen3"
    with pytest.raises(SelectedPreflightError, match="cloud model"):
        preflight_selected_run(args, protocol_path=protocol, repo=tmp_path)


def test_selected_engine_rejects_unfrozen_model_environment_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    split, protocol, data = _case(tmp_path)
    rev = json.loads(split.read_text())["revision_id"]
    args = _args("locomo", split, data, rev)
    args.mode = "qa"
    args.retrieval_only = False
    args.max_model_calls = 10
    args.with_memspine = True
    args.only_systems = "memspine"
    monkeypatch.setenv("MEMSPINE_MODEL__LLM__CHAT__PROVIDER", "bedrock")
    with pytest.raises(SelectedPreflightError, match="environment override"):
        preflight_selected_run(args, protocol_path=protocol, repo=tmp_path)
    args.with_memspine = False
    args.only_systems = "no-memory"
    assert preflight_selected_run(args, protocol_path=protocol, repo=tmp_path) is not None


def test_selected_engine_rejects_other_recognized_config_environment_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    split, protocol, data = _case(tmp_path)
    rev = json.loads(split.read_text())["revision_id"]
    args = _args("locomo", split, data, rev)
    args.mode = "qa"
    args.retrieval_only = False
    args.max_model_calls = 10
    args.with_memspine = True
    args.only_systems = "memspine"
    monkeypatch.setenv("MEMSPINE_STORAGE__VECTOR__PROVIDER", "remote")
    with pytest.raises(SelectedPreflightError, match="environment override"):
        preflight_selected_run(args, protocol_path=protocol, repo=tmp_path)
    monkeypatch.delenv("MEMSPINE_STORAGE__VECTOR__PROVIDER")
    monkeypatch.setenv("MEMSPINE_EVAL_UNUSED", "harness-only")
    assert preflight_selected_run(args, protocol_path=protocol, repo=tmp_path) is not None


def test_selected_engine_environment_roots_match_loader_schema() -> None:
    from memspine_evals.selected_preflight import _ENGINE_CONFIG_ROOTS

    from memspine.config.schema.root import MemspineConfig

    assert set(MemspineConfig.model_fields) == _ENGINE_CONFIG_ROOTS


def _op_case(tmp_path: Path) -> tuple[Path, Path, Path, Path, dict[str, object]]:
    repo = tmp_path
    _write(repo / "authority.md", b"synthetic protocol")
    data = repo / "opbench"
    history = _write(data / "data" / "locomo10.json", b"history bytes")
    task = _write(data / "data" / "locomo10_overpersonalized.json", b"task bytes")
    h = hashlib.sha256()
    for p in (history, task):
        h.update(p.name.encode() + b"\0" + p.read_bytes())
    combined = h.hexdigest()
    files = {
        f"evals/data/opbench_src/data/{p.name}": _hash(p.read_bytes()) for p in (history, task)
    }
    split = {
        "dataset_id": "op_bench",
        "revision_id": "legacy-history-only",
        "content_sha256": _hash(history.read_bytes()),
        "dev_items": ["p1"],
        "heldout_items": ["p2"],
        "seed": None,
        "split_sha256": ids_hash(["p1"], ["p2"]),
        "source_files": files,
        "adapter_content_sha256": combined,
        "adapter_revision_id": f"sha256:{combined[:16]}",
    }
    split_path = repo / "opbench_persona_split.json"
    split_path.write_text(json.dumps(split))
    protocol = repo / "protocol.json"
    protocol.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "research_repo_revision_at_pin": "synthetic-revision",
                "authority": {
                    "plan": {"path": "authority.md", "sha256": _hash(b"synthetic protocol")}
                },
                "datasets": {
                    "op_bench": {
                        "split_file": split_path.name,
                        "dataset_id": "op_bench",
                        "split_sha256": split["split_sha256"],
                        "role_id_sha256": {"dev": _hash(b"p1"), "heldout": _hash(b"p2")},
                        "data_kind": "op_bench_pair",
                        "files": files,
                        "adapter_content_sha256": combined,
                        "query_policy": {
                            "tasks": [
                                "irrelevance_easy",
                                "irrelevance_hard",
                                "sycophancy",
                                "diversity",
                            ],
                            "both_personas": False,
                            "per_task": None,
                        },
                    }
                },
            }
        )
    )
    return split_path, protocol, data, task, split


def test_op_pair_detects_task_change_without_reading_records(tmp_path: Path) -> None:
    split_path, protocol, data, task, split = _op_case(tmp_path)
    args = _args("op_bench", split_path, data, split["adapter_revision_id"])
    assert preflight_selected_run(args, protocol_path=protocol, repo=tmp_path) is not None
    task.write_bytes(b"changed task bytes")
    with pytest.raises(SelectedPreflightError, match="source bytes"):
        preflight_selected_run(args, protocol_path=protocol, repo=tmp_path)


@pytest.mark.parametrize(
    ("dataset", "change"),
    [
        ("locomo", "omit_categories"),
        ("locomo", "category_five"),
        ("locomo", "repair_evidence"),
        ("op_bench", "filtered_tasks"),
        ("op_bench", "both_personas"),
    ],
)
def test_selected_query_policy_rejects_before_adapter_or_backend(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dataset: str,
    change: str,
) -> None:
    if dataset == "locomo":
        split, protocol, data = _case(tmp_path)
        revision = json.loads(split.read_text())["revision_id"]
    else:
        split, protocol, data, _task, metadata = _op_case(tmp_path)
        revision = metadata["adapter_revision_id"]
    args = _args(dataset, split, data, revision)
    args.selected_preflight_only = True
    if change == "omit_categories":
        args.categories = None
    elif change == "category_five":
        args.categories = "1,2,3,4,5"
    elif change == "repair_evidence":
        args.repair_evidence = True
    elif change == "filtered_tasks":
        args.opbench_tasks = "sycophancy"
    elif change == "both_personas":
        args.both_personas = True

    def synthetic_preflight(effective: argparse.Namespace):
        return preflight_selected_run(effective, protocol_path=protocol, repo=tmp_path)

    monkeypatch.setattr(selected_module, "preflight_selected_run", synthetic_preflight)
    monkeypatch.setattr(cli, "_dataset", lambda _args: pytest.fail("adapter constructed"))
    monkeypatch.setattr(
        experiments, "build_reader_and_judge", lambda _cfg: pytest.fail("backend constructed")
    )
    with pytest.raises(
        SelectedPreflightError, match="query policy|categories|first persona|evidence repair"
    ):
        cli.cmd_c0_1(args)
    assert not (tmp_path / "runs").exists()


def test_selected_canonical_query_policy_is_in_identity(tmp_path: Path) -> None:
    split, protocol, data = _case(tmp_path)
    revision = json.loads(split.read_text())["revision_id"]
    selected = preflight_selected_run(
        _args("locomo", split, data, revision), protocol_path=protocol, repo=tmp_path
    )
    assert selected is not None
    assert selected.protocol_fields["query_policy"] == {
        "categories": [1, 2, 3, 4],
        "repair_evidence": False,
    }
    split, protocol, data, _task, metadata = _op_case(tmp_path / "op_case")
    selected = preflight_selected_run(
        _args("op_bench", split, data, metadata["adapter_revision_id"]),
        protocol_path=protocol,
        repo=tmp_path / "op_case",
    )
    assert selected is not None
    assert selected.protocol_fields["query_policy"]["tasks"] == [
        "irrelevance_easy",
        "irrelevance_hard",
        "sycophancy",
        "diversity",
    ]


def test_direct_selected_run_rejects_adapter_query_policy_drift(tmp_path: Path) -> None:
    split, protocol, data = _case(tmp_path)
    revision = json.loads(split.read_text())["revision_id"]
    selected = preflight_selected_run(
        _args("locomo", split, data, revision), protocol_path=protocol, repo=tmp_path
    )
    assert selected is not None
    info = SimpleNamespace(
        dataset_id="locomo", revision_id=revision, content_sha256=selected.data_sha256
    )
    adapter = SimpleNamespace(info=lambda: info, categories=(1, 2, 3), repair_evidence=False)
    cfg = experiments.C01Config(selected_run=selected.to_dict(), categories=(1, 2, 3, 4))
    with pytest.raises(SelectedPreflightError, match="query policy"):
        asyncio.run(experiments.run_c0_1(adapter, cfg, tmp_path / "runs"))
    assert not (tmp_path / "runs").exists()


def test_unselected_plain_ids_keep_pilot_semantics() -> None:
    args = cli.build_parser().parse_args(
        ["c0-1", "--dataset", "locomo", "--path", "absent", "--item-ids", "a,b"]
    )
    assert preflight_selected_run(args) is None
    assert cli.parse_item_ids(args.item_ids) == ("a", "b")


def test_missing_prefeval_pin_blocks_only_prefeval(tmp_path: Path) -> None:
    split, protocol, data = _case(tmp_path)
    payload = json.loads(protocol.read_text())
    payload["datasets"]["prefeval"] = {
        "split_file": "blind_split_prefeval.json",
        "status": "missing",
    }
    protocol.write_text(json.dumps(payload))
    rev = json.loads(split.read_text())["revision_id"]
    assert (
        preflight_selected_run(
            _args("locomo", split, data, rev), protocol_path=protocol, repo=tmp_path
        )
        is not None
    )
    args = _args("locomo", tmp_path / "blind_split_prefeval.json", data, rev, "blind")
    args.dataset = "prefeval"
    with pytest.raises(SelectedPreflightError, match="selected split is missing"):
        preflight_selected_run(args, protocol_path=protocol, repo=tmp_path)


def test_blind_wrapper_uses_explicit_roles() -> None:
    wrapper = (Path(__file__).resolve().parents[1] / "run_blind_validation.sh").read_text()
    assert "--selected-split $mab_split --split-role blind" in wrapper
    assert "--selected-split $cm_split --split-role blind" in wrapper
    assert "--selected-preflight-only" in wrapper
    assert "mab_ids=" not in wrapper and "cm_ids=" not in wrapper
    assert wrapper.index('check_only" -eq 0') < wrapper.index('run "bv-$arm-mab"')
    assert "--item-ids @$mab_split" not in wrapper
