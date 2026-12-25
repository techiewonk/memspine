"""Eager adapters must parse the exact byte snapshot named by their digest."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from memspine_evals.datasets import locomo as locomo_module
from memspine_evals.datasets import memoryagentbench as mab_module
from memspine_evals.datasets.locomo import LoCoMoDataset
from memspine_evals.datasets.memoryagentbench import MemoryAgentBenchDataset
from memspine_evals.datasets.op_bench import OPBenchDataset


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _locomo(answer: str) -> bytes:
    return json.dumps(
        [
            {
                "sample_id": "synthetic-conversation",
                "conversation": {
                    "speaker_a": "Ada",
                    "speaker_b": "Bo",
                    "session_1": [
                        {"speaker": "Ada", "dia_id": "D1:1", "text": f"My answer is {answer}."}
                    ],
                },
                "qa": [
                    {
                        "question": "What is the answer?",
                        "answer": answer,
                        "category": 1,
                        "evidence": ["D1:1"],
                    }
                ],
            }
        ]
    ).encode("utf-8")


def test_locomo_hash_names_parsed_snapshot_during_old_hash_parse_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "locomo10.json"
    old, changed = _locomo("OLD"), _locomo("NEW")
    path.write_bytes(old)

    def old_hash_then_swap(source: Path) -> str:
        digest = _sha(source.read_bytes())
        source.write_bytes(changed)
        return digest

    # Old code called file_sha256, then re-read text. New code never calls it.
    monkeypatch.setattr(locomo_module, "file_sha256", old_hash_then_swap)
    dataset = LoCoMoDataset(path, revision_id="auto")
    assert dataset.info().content_sha256 == _sha(old)
    assert dataset.info().revision_id == f"sha256:{_sha(old)[:16]}"
    assert next(dataset.items()).queries[0].gold == "OLD"


def _parquet(raw_answer: str) -> bytes:
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    import io

    buffer = io.BytesIO()
    table = pa.Table.from_pylist(
        [
            {
                "context": "1. Ada lives in Oslo.",
                "questions": ["Where does Ada live?"],
                "answers": [[raw_answer]],
                "metadata": {"qa_pair_ids": ["factconsolidation_sh_6k_no1"]},
            }
        ]
    )
    pq.write_table(table, buffer)
    return buffer.getvalue()


def test_mab_hash_names_parsed_parquet_snapshot_during_old_hash_parse_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "Conflict_Resolution.parquet"
    old, changed = _parquet("OLD"), _parquet("NEW")
    path.write_bytes(old)

    def old_hash_then_swap(source: Path) -> str:
        digest = _sha(source.read_bytes())
        source.write_bytes(changed)
        return digest

    # The historical adapter used this alias, then pq.read_table(path).
    monkeypatch.setattr(mab_module, "file_sha256", old_hash_then_swap, raising=False)
    dataset = MemoryAgentBenchDataset(path, revision_id="auto", map_gold=False)
    assert dataset.info().content_sha256 == _sha(old)
    assert next(dataset.items()).queries[0].gold == "OLD"


def test_opbench_two_file_digest_names_both_parsed_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    data.mkdir()
    history = data / "locomo10.json"
    task = data / "locomo10_overpersonalized.json"
    history_bytes = _locomo("OLD")
    old_task = json.dumps(
        [{"Ada": {"tasks": {"irrelevance_easy": [{"question": "OLD question"}]}}}]
    ).encode("utf-8")
    changed_task = old_task.replace(b"OLD question", b"NEW question")
    history.write_bytes(history_bytes)
    task.write_bytes(old_task)
    original_read_bytes = Path.read_bytes
    swapped = False

    def read_then_swap(source: Path) -> bytes:
        nonlocal swapped
        raw = original_read_bytes(source)
        if source == task and not swapped:
            swapped = True
            task.write_bytes(changed_task)
        return raw

    monkeypatch.setattr(Path, "read_bytes", read_then_swap)
    dataset = OPBenchDataset(tmp_path, revision_id="auto")
    expected = hashlib.sha256(
        b"locomo10.json\0" + history_bytes + b"locomo10_overpersonalized.json\0" + old_task
    ).hexdigest()
    assert swapped
    assert dataset.info().content_sha256 == expected
    assert dataset.info().revision_id == f"sha256:{expected[:16]}"
    assert next(dataset.items()).queries[0].text == "OLD question"
