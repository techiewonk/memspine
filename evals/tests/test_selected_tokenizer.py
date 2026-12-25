"""Selected reader-tokenizer loading is exact, offline, and before run side effects."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from memspine_evals import cli, experiments, selected_preflight, tokens
from memspine_evals.contracts import DatasetInfo, EvalItem
from memspine_evals.selected_preflight import SelectedPreflightError, SelectedRun


def _selected() -> SelectedRun:
    return SelectedRun(
        dataset="locomo",
        adapter_dataset_id="locomo",
        role="dev",
        item_ids=("synthetic-a",),
        item_ids_sha256="id-hash",
        split_sha256="split-hash",
        split_file_sha256="split-file-hash",
        protocol_file_sha256="protocol-file-hash",
        data_sha256="data-hash",
        source_files={"synthetic": "data-hash"},
        authority_sha256={},
        research_repo_revision_at_pin="synthetic",
        revision_id="synthetic",
        cost_policy="synthetic",
        protocol_fields={
            "mode": "qa",
            "token_count": "reader",
            "tokenizer_id": "acme/tiny",
            "query_policy": {"categories": [1, 2, 3, 4], "repair_evidence": False},
        },
    )


def _cached_path(root: Path, repo: str = "acme/tiny") -> Path:
    path = root / ("models--" + repo.replace("/", "--")) / "snapshots" / "abc123" / "tokenizer.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'{"synthetic":"tokenizer-v1"}')
    return path


def _fake_dependencies(monkeypatch: pytest.MonkeyPatch, path: Path) -> list[str]:
    parsed: list[str] = []
    hub = ModuleType("huggingface_hub")

    def offline_download(repo: str, filename: str, *, local_files_only: bool) -> str:
        assert (repo, filename, local_files_only) == ("acme/tiny", "tokenizer.json", True)
        return str(path)

    hub.hf_hub_download = offline_download  # type: ignore[attr-defined]
    library = ModuleType("tokenizers")

    class FakeTokenizer:
        @classmethod
        def from_str(cls, data: str) -> FakeTokenizer:
            parsed.append(data)
            json.loads(data)
            return cls()

        def encode(self, _text: str, *, add_special_tokens: bool) -> SimpleNamespace:
            assert add_special_tokens is False
            return SimpleNamespace(ids=[1, 2, 3])

    library.Tokenizer = FakeTokenizer  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    monkeypatch.setitem(sys.modules, "tokenizers", library)
    return parsed


def test_exact_cached_bytes_identity_and_single_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _cached_path(tmp_path)
    parsed = _fake_dependencies(monkeypatch, path)
    monkeypatch.setitem(
        tokens._HF_COUNTERS, "acme/tiny", None
    )  # a stale unselected fallback cache cannot govern this path
    counter = tokens.load_exact_reader_tokenizer_counter("acme/tiny")
    expected = path.read_bytes()
    assert parsed == [expected.decode("utf-8")]
    assert counter.describe() == {
        "counter_id": "hf-acme/tiny",
        "tokenizer": "acme/tiny",
        "file": str(path),
        "content_sha256": hashlib.sha256(expected).hexdigest(),
        "snapshot_revision": "abc123",
    }
    path.write_bytes(b"changed after load")
    assert counter.count("still loaded from captured bytes") == 3
    loaded, pin = selected_preflight.bind_selected_reader_tokenizer(
        _selected(), token_count="reader", tokenizer_id="acme/tiny", loaded=counter
    )
    assert loaded is counter
    assert pin["protocol_fields"]["loaded_tokenizer"] == counter.describe()
    config = experiments.C01Config(
        mode="qa",
        selected_run=pin,
        token_count="reader",
        tokenizer_id="acme/tiny",
        loaded_token_counter=counter,
    )
    assert experiments.build_token_counter(config) is counter
    assert len(parsed) == 1


@pytest.mark.parametrize("failure", ["wrong_repo", "missing_file", "corrupt_bytes"])
def test_selected_loader_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    path = _cached_path(tmp_path, "other/tiny" if failure == "wrong_repo" else "acme/tiny")
    _fake_dependencies(monkeypatch, path)
    if failure == "missing_file":
        path.unlink()
    elif failure == "corrupt_bytes":
        path.write_bytes(b"not json")
    with pytest.raises(RuntimeError, match="unavailable or unverified offline"):
        tokens.load_exact_reader_tokenizer_counter("acme/tiny")


def test_selected_loader_missing_dependency_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "tokenizers", None)
    with pytest.raises(RuntimeError, match="dependencies are unavailable"):
        tokens.load_exact_reader_tokenizer_counter("acme/tiny")


def _args() -> argparse.Namespace:
    return cli.build_parser().parse_args(
        [
            "c0-1",
            "--dataset",
            "locomo",
            "--path",
            "absent",
            "--revision",
            "synthetic",
            "--selected-split",
            "synthetic.json",
            "--split-role",
            "dev",
            "--mode",
            "qa",
            "--only-systems",
            "no-memory",
            "--max-model-calls",
            "1",
            "--token-count",
            "reader",
            "--tokenizer-id",
            "acme/tiny",
            "--categories",
            "1,2,3,4",
        ]
    )


def test_metadata_only_preflight_does_not_load_tokenizer_or_adapter(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    args = _args()
    args.selected_preflight_only = True
    monkeypatch.setattr(selected_preflight, "preflight_selected_run", lambda _args: _selected())
    monkeypatch.setattr(
        selected_preflight,
        "load_exact_reader_tokenizer_counter",
        lambda _id: pytest.fail("tokenizer loaded during metadata-only preflight"),
    )
    monkeypatch.setattr(cli, "_dataset", lambda _args: pytest.fail("adapter constructed"))
    assert cli.cmd_c0_1(args) == 0
    assert "preflight-ok" in capsys.readouterr().out


def test_cli_unavailable_tokenizer_stops_before_adapter_or_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = _args()
    args.out = str(tmp_path / "runs")
    monkeypatch.setattr(selected_preflight, "preflight_selected_run", lambda _args: _selected())
    monkeypatch.setattr(
        selected_preflight,
        "load_exact_reader_tokenizer_counter",
        lambda _id: (_ for _ in ()).throw(RuntimeError("offline tokenizer absent")),
    )
    monkeypatch.setattr(cli, "_dataset", lambda _args: pytest.fail("adapter constructed"))
    monkeypatch.setattr(
        experiments, "build_reader_and_judge", lambda _cfg: pytest.fail("backend constructed")
    )
    with pytest.raises(SelectedPreflightError, match="offline tokenizer absent"):
        cli.cmd_c0_1(args)
    assert not (tmp_path / "runs").exists()


def test_cli_success_reuses_loaded_exact_counter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _cached_path(tmp_path)
    parsed = _fake_dependencies(monkeypatch, path)
    args = _args()
    args.out = str(tmp_path / "runs")
    monkeypatch.setattr(selected_preflight, "preflight_selected_run", lambda _args: _selected())

    class SpyDataset:
        categories = (1, 2, 3, 4)
        repair_evidence = False

        def info(self) -> SimpleNamespace:
            assert len(parsed) == 1  # tokenizer is ready before adapter construction
            return SimpleNamespace(
                dataset_id="locomo",
                revision_id="synthetic",
                content_sha256="data-hash",
                n_items=1,
                n_queries=1,
            )

    monkeypatch.setattr(cli, "_dataset", lambda _args: SpyDataset())

    class ReachedRun(Exception):
        pass

    async def inspect_run(
        _dataset: object, config: experiments.C01Config, _out: Path, **_kw: object
    ) -> None:
        counter = config.loaded_token_counter
        assert counter is not None
        assert counter.describe()["tokenizer"] == "acme/tiny"
        assert config.selected_run is not None
        assert config.selected_run["protocol_fields"]["loaded_tokenizer"] == counter.describe()
        assert experiments.build_token_counter(config) is counter
        assert len(parsed) == 1
        raise ReachedRun

    monkeypatch.setattr(cli, "run_c0_1", inspect_run)
    with pytest.raises(ReachedRun):
        cli.cmd_c0_1(args)
    assert not (tmp_path / "runs").exists()


def test_direct_run_unavailable_tokenizer_stops_before_dataset_or_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class SpyDataset:
        def info(self) -> DatasetInfo:
            pytest.fail("dataset consumed")

        def items(self) -> Iterator[EvalItem]:
            pytest.fail("dataset consumed")

    monkeypatch.setattr(
        selected_preflight,
        "load_exact_reader_tokenizer_counter",
        lambda _id: (_ for _ in ()).throw(RuntimeError("offline tokenizer absent")),
    )
    monkeypatch.setattr(
        experiments, "build_reader_and_judge", lambda _cfg: pytest.fail("backend constructed")
    )
    cfg = experiments.C01Config(
        mode="qa",
        selected_run=_selected().to_dict(),
        token_count="reader",
        tokenizer_id="acme/tiny",
    )
    with pytest.raises(SelectedPreflightError, match="offline tokenizer absent"):
        asyncio.run(experiments.run_c0_1(SpyDataset(), cfg, tmp_path / "runs"))
    assert not (tmp_path / "runs").exists()


def test_loaded_tokenizer_identity_mismatch_rejected_before_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _cached_path(tmp_path)
    _fake_dependencies(monkeypatch, path)
    counter = tokens.load_exact_reader_tokenizer_counter("acme/tiny")
    pin = _selected().to_dict()
    pin["protocol_fields"]["loaded_tokenizer"] = {**counter.describe(), "content_sha256": "0" * 64}
    with pytest.raises(SelectedPreflightError, match="differs from run pin"):
        selected_preflight.bind_selected_reader_tokenizer(
            pin, token_count="reader", tokenizer_id="acme/tiny", loaded=counter
        )
    counterfeit = tokens.HFTokenCounter(
        counter._tok,
        "acme/tiny",
        str(path),
        content_sha256=counter.content_sha256,
        snapshot_revision="abc123",
    )
    with pytest.raises(SelectedPreflightError, match="unverified"):
        selected_preflight.bind_selected_reader_tokenizer(
            _selected(), token_count="reader", tokenizer_id="acme/tiny", loaded=counterfeit
        )
