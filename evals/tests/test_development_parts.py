"""REL-08: of BEAM and HaluMem only the frozen development part is ever loaded."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from memspine_evals import cli
from memspine_evals.datasets.halumem import HaluMemDataset, line_user
from memspine_evals.split import Split, split_ids

FIXTURES = Path(__file__).resolve().parent / "fixtures"
ANALYSIS = Path(__file__).resolve().parents[1] / "analysis"


@pytest.mark.parametrize(("name", "dev", "rest"), [("beam_100k", 6, 14), ("halumem_medium", 4, 16)])
def test_the_frozen_parts_are_what_the_ids_alone_give(name: str, dev: int, rest: int) -> None:
    split = Split.load(ANALYSIS / f"{name}_split.json")
    split.verify_ids()
    assert (len(split.dev_items), len(split.heldout_items)) == (dev, rest)
    again = split_ids(
        [*split.dev_items, *split.heldout_items],
        dataset_id=name,
        content_sha256=split.content_sha256,
        n_dev=dev,
        seed=split.seed,
    )
    assert again.dev_items == split.dev_items


def _users(tmp_path: Path) -> tuple[Path, list[str]]:
    first = json.loads((FIXTURES / "HaluMem-Medium.jsonl").read_text("utf-8").splitlines()[0])
    path = tmp_path / "HaluMem-Medium.jsonl"
    # The line of a user who was not asked for is not even valid JSON after its id.
    path.write_text(json.dumps({**first, "uuid": "a"}) + '\n{"uuid": "b", broken\n', "utf-8")
    return path, ["a", "b"]


def test_the_line_of_another_user_is_never_parsed(tmp_path: Path) -> None:
    path, _ = _users(tmp_path)
    ds = HaluMemDataset(path, revision_id="auto", only=["a"])
    assert [item.item_id for item in ds.items()] == ["a"]
    assert ds.info().subset.endswith("users=a")
    with pytest.raises(json.JSONDecodeError):
        HaluMemDataset(path, revision_id="auto")
    with pytest.raises(ValueError, match="starts? with its uuid"):
        line_user('{"persona_info": {}, "uuid": "a"}')


def test_a_missing_user_is_an_error(tmp_path: Path) -> None:
    path, _ = _users(tmp_path)
    with pytest.raises(ValueError, match="users not in"):
        HaluMemDataset(path, revision_id="auto", only=["a", "zzz"])


def test_beam_reads_only_the_named_conversations(tmp_path: Path) -> None:
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    from memspine_evals.datasets.beam import BEAMDataset

    row: dict[str, Any] = json.loads((FIXTURES / "beam" / "rows.json").read_text("utf-8"))[0]
    path = tmp_path / "100K-00000-of-00001.parquet"
    pq.write_table(pa.Table.from_pylist([row, {**row, "conversation_id": "c2"}]), path)
    ds = BEAMDataset(path, revision_id="auto", only=["c2"])
    assert [item.item_id for item in ds.items()] == ["c2"]
    assert ds.info().subset.endswith("conversations=c2")
    with pytest.raises(ValueError, match="conversations not in"):
        BEAMDataset(path, revision_id="auto", only=["c2", "c9"])


@pytest.mark.parametrize("dataset", sorted(cli.DEV_ONLY))
def test_the_command_line_refuses_any_other_file(dataset: str, tmp_path: Path) -> None:
    path = tmp_path / "other"
    path.write_text("x", encoding="utf-8")
    with pytest.raises(SystemExit, match="is not the file"):
        cli.development_part(dataset, str(path), "auto")
