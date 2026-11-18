"""Exercise the context trace on invented conversations and the real packer."""

from __future__ import annotations

import gzip
import json
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from memspine_evals.contracts import (
    DatasetInfo,
    EvalItem,
    Query,
    ReaderAnswer,
    RetrievedContext,
    SystemAdapter,
    Turn,
    sha256_text,
)
from memspine_evals.judge import ExactMatchJudge
from memspine_evals.provenance import RunProtocol
from memspine_evals.runner import EvalRunner, RunConfig
from memspine_evals.screen import SkippedJudge
from memspine_evals.systems import FullContextSystem, VerbatimSystem
from memspine_evals.systems.memspine_system import MemspineSystem
from memspine_evals.tokens import HeuristicTokenCounter
from memspine_evals.trace_full import CONTEXTS_FILE, finalize

from memspine.api.handle import Memory
from memspine.compose.pack import AssemblyPolicy

HISTORY = (
    Turn("contest", "first", "Maia", "I entered the mosaic contest with Jules.", "2026-01-08"),
    Turn("winner", "second", "Jules", "I won the mosaic contest with a blue mosaic.", "2026-01-09"),
    Turn(
        "recollection",
        "third",
        "Maia",
        "She won the mosaic contest with a green mosaic that Friday.",
        "2026-01-16",
    ),
    Turn("medium", "fourth", "Jules", "I used cobalt glass and tiles.", "2026-01-19"),
)
ANNOTATIONS = ("winner", "medium")
RUNTIME_META = {"question_date": "2026-01-20", "asker": "Maia"}
PRIVATE_META = {
    "score": "private-grade",
    "reference": "private-reference",
    "old_answer": "private-answer",
    "gold_turn_ids": ("private-evidence-id",),
    "verdict": "private-verdict",
}
QUESTIONS = (
    Query(
        "true-premise",
        "Did Jules win the mosaic contest, and which material did Jules use?",
        gold="private-gold",
        gold_turn_ids=ANNOTATIONS + PRIVATE_META["gold_turn_ids"],
        meta={**RUNTIME_META, **PRIVATE_META},
    ),
    Query(
        "false-premise",
        "Did Maia win the mosaic contest on January 8, and which material did Maia use?",
        gold="private-gold",
        meta={**RUNTIME_META, **PRIVATE_META},
    ),
)


class InventedDataset:
    def __init__(self, queries: tuple[Query, ...] = QUESTIONS) -> None:
        self.queries = queries

    def info(self) -> DatasetInfo:
        return DatasetInfo(
            "invented", "fixture-v1", "none", "in-memory", "fixture", 1, len(self.queries)
        )

    def items(self) -> Iterator[EvalItem]:
        yield EvalItem("mosaic-conversation", HISTORY, self.queries)


class RecordingReader:
    reader_id = "recording-reader"
    model = "none"
    makes_model_calls = False

    def __init__(self) -> None:
        self.inputs: list[tuple[str, str, str | None]] = []

    def describe(self) -> Mapping[str, Any]:
        return {}

    async def answer(
        self, question: str, context: str, *, question_date: str | None = None
    ) -> ReaderAnswer:
        self.inputs.append((question, context, question_date))
        return ReaderAnswer(text=context)


def invented_memspine() -> MemspineSystem:
    return MemspineSystem(
        config={
            "model": {
                "embedding": {"provider": "hash", "settings": {"dim": 64}},
                "rerank": {"chain": []},
            },
            "read": {"candidate_pool": 1},
        },
        read_mode="replay",
        as_of_question_date=True,
        inspect=False,
    )


def jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def run(
    root: Path,
    name: str,
    system: SystemAdapter,
    *,
    budget: int,
    top_k: int = 5,
    trace: bool = True,
    retrieval_only: bool = False,
    counter: HeuristicTokenCounter | None = None,
    queries: tuple[Query, ...] = QUESTIONS,
) -> RecordingReader:
    reader = RecordingReader()
    runner = EvalRunner(
        InventedDataset(queries),
        system,
        reader,
        SkippedJudge() if retrieval_only else ExactMatchJudge(),
        RunConfig(
            run_id=name,
            out_dir=root,
            protocol=RunProtocol("invented", budget, top_k, seed=11),
            trace_full=trace,
            retrieval_only=retrieval_only,
            token_count="reader",
            max_model_calls=0,
            expect_model_calls=False,
            fail_fast=True,
        ),
        counter,
    )
    summary = await runner.run()
    assert summary.model_calls == 0
    results = [row for row in jsonl(root / name / "results.jsonl") if row["kind"] == "result"]
    assert [row["status"] for row in results] == ["completed"] * len(queries)
    return reader


@pytest.fixture(autouse=True)
def no_provider_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    def fail(*args: Any, **kwargs: Any) -> None:
        pytest.fail("invented context traces must make no HTTP provider requests")

    monkeypatch.setattr(httpx.AsyncClient, "send", fail)
    monkeypatch.setattr(httpx.Client, "send", fail)
    monkeypatch.delenv("MEMSPINE_FORENSICS_DIR", raising=False)
    monkeypatch.delenv("MEMSPINE_INSPECT", raising=False)


@pytest.mark.parametrize(
    ("case", "budget", "top_k"),
    [("missing", 250, 1), ("pruned", 16, 5), ("retained", 250, 5)],
)
async def test_replay_trace_follows_real_assembly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, budget: int, top_k: int
) -> None:
    actual_assembly: list[tuple[list[str], list[str], list[str]]] = []
    actual_reads: list[tuple[str, dict[str, Any]]] = []
    assemble = AssemblyPolicy.assemble
    read = Memory.read

    def capture_assembly(self, scored, *args, **kwargs):
        record_ids = [record.record_id for record, _ in scored]
        texts = [record.content for record, _ in scored]
        result = assemble(self, scored, *args, **kwargs)
        actual_assembly.append((record_ids, [record.record_id for record in result.records], texts))
        return result

    async def capture_read(self, query: str, **kwargs: Any) -> Any:
        actual_reads.append((query, kwargs))
        return await read(self, query, **kwargs)

    monkeypatch.setattr(AssemblyPolicy, "assemble", capture_assembly)
    monkeypatch.setattr(Memory, "read", capture_read)
    recorder = await run(tmp_path, "trace-on", invented_memspine(), budget=budget, top_k=top_k)
    traced = jsonl(tmp_path / "trace-on--trace" / CONTEXTS_FILE)
    trace_off = await run(
        tmp_path, "trace-off", invented_memspine(), budget=budget, top_k=top_k, trace=False
    )
    assert recorder.inputs == trace_off.inputs
    assert not (tmp_path / "trace-off--trace").exists()
    cycles = [row for row in jsonl(tmp_path / "trace-on" / "trace.jsonl") if row["kind"] == "cycle"]
    off_cycles = [
        row for row in jsonl(tmp_path / "trace-off" / "trace.jsonl") if row["kind"] == "cycle"
    ]
    forensics = jsonl(tmp_path / "trace-on--trace" / "forensics.jsonl")
    assert actual_reads == [
        (
            query.text,
            {
                "mode": "replay",
                "budget_tokens": budget,
                "top_k": top_k,
                "as_of": datetime(2026, 1, 20, 23, 59, tzinfo=UTC),
            },
        )
        for _ in ("trace-on", "trace-off")
        for query in QUESTIONS
    ]
    assert len(actual_assembly) == 2 * len(QUESTIONS)
    for query, call, row, cycle, off_cycle, engine, (before, after, texts) in zip(
        QUESTIONS,
        recorder.inputs,
        traced,
        cycles,
        off_cycles,
        forensics,
        actual_assembly[: len(QUESTIONS)],
        strict=True,
    ):
        candidate_stage = row["ranked_candidates"]
        assert candidate_stage["boundary"] == "memspine.search_ranked_before_record_gate"
        assert candidate_stage["status"] == row["packing"]["status"] == "observed"
        assert candidate_stage["passes"][-1]["turn_ids"] == [
            entry["turn"] for entry in engine["fused"]
        ]
        assert row["packing"]["boundary"] == "memspine.assembly_policy"
        assert len(row["packing"]["passes"]) == 1
        packing = row["packing"]["passes"][0]
        assert packing["input"]["record_ids"] == before
        assert packing["output"]["record_ids"] == after

        delivered = row["reader_context"]
        assert row["query_id"] == query.query_id == cycle["query_id"]
        assert call == (query.text, delivered["text"], RUNTIME_META["question_date"])
        assert delivered["status"] == "reader_input"
        assert delivered["sha256"] == sha256(call[1].encode("utf-8")).hexdigest()
        assert delivered["sha256"] == cycle["M_ctx_t"]["sha256"] == off_cycle["M_ctx_t"]["sha256"]
        assert delivered["turn_ids"] == [entry["turn_id"] for entry in cycle["E_t"]]
        assert cycle["E_t"] == off_cycle["E_t"]
        assert delivered["tokens"] == HeuristicTokenCounter().count(call[1]) <= budget
        assert delivered["budget_tokens"] == budget
        assert "private-" not in json.dumps([call, row, texts])
        assert "score" not in json.dumps(row)

    # Annotation comparison happens after the runner and reader have completed.
    true_case = traced[0]
    candidate_ids = {
        turn_id
        for ranked in true_case["ranked_candidates"]["passes"]
        for turn_id in ranked["turn_ids"]
    }
    packing = true_case["packing"]["passes"][0]
    if case == "missing":
        absent = set(ANNOTATIONS) - candidate_ids
        assert absent and absent.isdisjoint(packing["input"]["turn_ids"])
        assert absent.isdisjoint(true_case["reader_context"]["turn_ids"])
    elif case == "pruned":
        assert set(ANNOTATIONS) <= candidate_ids & set(packing["input"]["turn_ids"])
        pruned = set(ANNOTATIONS) - set(packing["output"]["turn_ids"])
        assert pruned and pruned.isdisjoint(true_case["reader_context"]["turn_ids"])
        assert any(cut["reason"] == "budget" for cut in forensics[0]["trace_full"]["cuts"])
    else:
        assert set(ANNOTATIONS) <= set(packing["output"]["turn_ids"])
        for row in traced:
            text = row["reader_context"]["text"]
            assert row["reader_context"]["turn_ids"] == [turn.turn_id for turn in HISTORY]
            assert "[2026-01-09] Jules: I won the mosaic contest" in text
            assert "[2026-01-16] Maia: She won the mosaic contest" in text


@pytest.mark.parametrize("trace", [False, True])
async def test_custom_adapter_keeps_locale_metadata(tmp_path: Path, trace: bool) -> None:
    class LocaleAdapter(FullContextSystem):
        def set_query_meta(self, meta: Mapping[str, Any]) -> None:
            self.received = dict(meta)

        async def query(self, text: str, budget_tokens: int, top_k: int) -> RetrievedContext:
            language = "French" if self.received.get("locale") == "fr" else "English"
            return RetrievedContext(text=language, tokens=1)

    metadata = {"locale": "fr", "question_date": "2026-01-20"}
    query = Query("language", "Which language is selected?", gold="French", meta=metadata)
    system = LocaleAdapter()
    reader = await run(tmp_path, "locale", system, budget=64, trace=trace, queries=(query,))
    assert system.received == metadata
    assert reader.inputs == [(query.text, "French", metadata["question_date"])]
    (row,) = (r for r in jsonl(tmp_path / "locale" / "results.jsonl") if r["kind"] == "result")
    assert row["score"] == 1.0
    context_trace = tmp_path / "locale--trace" / CONTEXTS_FILE
    assert context_trace.exists() is trace
    if trace:
        assert jsonl(context_trace)[0]["reader_context"]["text"] == "French"


async def test_baseline_rank_order_and_retrieval_only_trace(tmp_path: Path) -> None:
    reader = await run(tmp_path, "lexical", VerbatimSystem(), budget=250, retrieval_only=True)
    rows = jsonl(tmp_path / "lexical--trace" / CONTEXTS_FILE)
    for row in rows:
        candidates = row["ranked_candidates"]
        assert candidates["boundary"] == "retriever.search_output"
        assert row["packing"]["boundary"] == "baseline.pack"
        ranking = candidates["passes"][0]["turn_ids"]
        assert len(ranking) > 1 and sorted(ranking) != ranking
        assert row["packing"]["passes"][0]["input"]["turn_ids"] == ranking
        delivered = row["reader_context"]
        assert delivered["status"] == "retrieval_only"
        assert delivered["turn_ids"] == ranking
        assert delivered["sha256"] == sha256_text(delivered["text"])
    assert not reader.inputs
    assert not (tmp_path / "lexical--trace" / "reads.jsonl").exists()


def test_context_trace_keeps_earlier_arms_after_gzip(tmp_path: Path) -> None:
    path = tmp_path / CONTEXTS_FILE
    path.write_text('{"system_id": "memory"}\n', encoding="utf-8")
    assert finalize(tmp_path, threshold=1) == [CONTEXTS_FILE]
    path.write_text('{"system_id": "bm25"}\n', encoding="utf-8")
    assert finalize(tmp_path, threshold=100) == [CONTEXTS_FILE]
    assert not path.exists()
    with gzip.open(path.with_suffix(".jsonl.gz"), "rt", encoding="utf-8") as stream:
        assert [json.loads(line)["system_id"] for line in stream] == ["memory", "bm25"]


async def test_already_packed_backend_exposes_final_reader_budget_only(tmp_path: Path) -> None:
    reader = await run(
        tmp_path,
        "opaque",
        FullContextSystem(),
        budget=23,
        counter=HeuristicTokenCounter(chars_per_token=1),
    )
    for row, (_, text, _) in zip(
        jsonl(tmp_path / "opaque--trace" / CONTEXTS_FILE), reader.inputs, strict=True
    ):
        for key in ("ranked_candidates", "packing"):
            assert row[key] == {"status": "unavailable", "boundary": None, "passes": None}
        delivered = row["reader_context"]
        assert delivered["text"] == text
        assert delivered["tokens"] == len(text) == delivered["budget_tokens"]
        assert delivered["truncated"]
