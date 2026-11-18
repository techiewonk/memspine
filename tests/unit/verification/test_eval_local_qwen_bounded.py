"""Exercise local Qwen LoCoMo selection through the real CLI, adapter and matrix."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from string import Formatter
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts/verification"))
import eval_local_qwen_profile as profile
import eval_local_qwen_runner as pilot
import eval_memory_runner as projection
import eval_runtime_binding as binding
from temporal_compat.common import digest

ARMS = (pilot.BASELINE, pilot.PROFILE_NAME)
CONVERSATIONS = ("conv-26", "conv-30", "conv-41", "conv-42")
TURN_COUNTS = (419, 19, 31, 27)
ABSTENTION_COUNTS = (47, 24, 41, 61)
ABSTENTION_SUITE_SHA256 = "0b4b1c33826d033b48919a86f906ede996f65185d0349b3019d4ca58df860869"
ABSTENTION_PROMPT_ID = "memspine/abstention"
ABSTENTION_PROMPT_SHA256 = "46328d6c438f93d56a152dce4299c39636f65192d6a97b3f261b80486a5600c5"
RAW_GOLD = "INVENTED-RAW-GOLD"
DISTRACTOR = "INVENTED-DISTRACTOR"
CANDIDATE = "Invented answer"
PILOT_IDS = tuple(f"conv-26/0-{index}" for index in range(8))
BOUNDED_IDS = {
    item: tuple(f"{item}/{index}-{position}" for position in range(start, start + 8))
    for index, (item, start) in enumerate(zip(CONVERSATIONS, (9, 1, 1, 1), strict=True))
}


def _write_json(path: Path, body: object) -> Path:
    path.write_text(json.dumps(body) + "\n", encoding="utf-8")
    return path


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _pin(path: Path) -> dict[str, str]:
    return {"path": str(path), "sha256": digest(path)}


def _question(query_id: str) -> str:
    return f"Invented question for {query_id}?"


def _synthetic_inputs(root: Path) -> dict[str, Path]:
    factual_counts = (152, 81, 152, 199)
    categories = iter([1] * 111 + [2] * 130 + [3] * 32 + [4] * 311)
    samples = []
    factual_ids = []
    abstention_ids = []
    for index, (item, turn_count, factual, adversarial) in enumerate(
        zip(CONVERSATIONS, TURN_COUNTS, factual_counts, ABSTENTION_COUNTS, strict=True)
    ):
        first_adversarial = 8 if index == 0 else 0
        positions = [
            5 if pos == first_adversarial else next(categories) for pos in range(factual + 1)
        ]
        positions.extend([5] * (adversarial - 1))
        qa = []
        for position, category in enumerate(positions):
            query_id = f"{item}/{index}-{position}"
            row = {"question": _question(query_id), "answer": "Invented gold", "category": category}
            if category == 5:
                row.update(answer=RAW_GOLD, adversarial_answer=DISTRACTOR, evidence=["D1:1"])
                abstention_ids.append(query_id)
            else:
                factual_ids.append(query_id)
            qa.append(row)
        # Deliberately reverse session keys and use unique text in every turn.
        conversation = {
            f"session_{session}": [
                {
                    "dia_id": f"D{session}:{turn}",
                    "speaker": "Tester",
                    "text": f"{item}/{session}/{turn}",
                }
                for turn in range(1, count + 1)
            ]
            for session, count in ((2, turn_count - 4), (1, 4))
        }
        samples.append({"sample_id": item, "qa": qa, "conversation": conversation})

    dev_json = _write_json(root / "invented-dev.json", samples)
    query_ids = _write_json(root / "invented-factual-ids.json", {"query_ids": factual_ids})
    abstention_path = _write_json(root / "invented-cat5-ids.json", {"query_ids": abstention_ids})
    manifest = _write_json(
        root / "projection-manifest.json",
        {
            "kind": "E2_LOCOMO_DEV_RAW_PROJECTION",
            "role": "dev",
            "dev_ids": list(CONVERSATIONS),
            "stage_head": "9853459fe267213cbf19e9799cab9a1a5720082a",
            "projection_sha256": digest(dev_json),
            "source_sha256_before_after": (
                "79fa87e90f04081343b8c8debecb80a9a6842b76a7aa537dc9fdf651ea698ff4"
            ),
            "split_file_sha256": (
                "44b53bf0d4b58ac08ff2e3046b94171fc8da1962f5630196541e3b4959f760ae"
            ),
            "selected_raw_spans": [{"sample_id": item} for item in CONVERSATIONS],
            "category_counts": {"cat1": 111, "cat2": 130, "cat3": 32, "cat4": 311, "cat5": 173},
            "query_id_file_sha256": {
                query_ids.name: digest(query_ids),
                abstention_path.name: digest(abstention_path),
            },
        },
    )
    receipt = _write_json(
        root / "projection-receipt.json",
        {
            "actual_terminal_exit": 0,
            "source_unchanged": True,
            "interpreter_unchanged": True,
            "projection_manifest_sha256": digest(manifest),
        },
    )
    context = _write_json(
        root / "context.json",
        {
            "kind": "LOCAL_QWEN_SERVED_CONTEXT_METADATA",
            "model": "qwen3.5:9b",
            "model_digest": profile.MODEL_DIGEST,
            "loaded_digest": profile.MODEL_DIGEST,
            "loaded_context_length": 16384,
            "load_only": True,
            "load_done": True,
            "paid_calls": 0,
        },
    )
    return {
        "dev_json": dev_json,
        "query_ids": query_ids,
        "abstention_query_ids": abstention_path,
        "projection_manifest": manifest,
        "projection_receipt": receipt,
        "context_metadata": context,
        "fixture": _write_json(root / "fixture.json", {}),
    }


@pytest.fixture
def harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> SimpleNamespace:
    # Other verification launchers audit that the evaluation package starts unloaded.
    previous_modules = set(sys.modules)

    def restore_imports() -> None:
        for name in set(sys.modules) - previous_modules:
            if name == "memspine_evals" or name.startswith("memspine_evals."):
                sys.modules.pop(name, None)

    request.addfinalizer(restore_imports)
    from memspine_evals import experiments, provenance, readers
    from memspine_evals.contracts import DepositResult, RetrievedContext, Turn
    from memspine_evals.systems import VerbatimSystem

    files = _synthetic_inputs(tmp_path)
    results = tmp_path / "tests/verification-results"
    results.mkdir(parents=True)
    source = tmp_path / "src/memspine"
    source.mkdir(parents=True)
    (tmp_path / "evals/memspine_evals").mkdir(parents=True)
    snapshot = tmp_path / "cache/hub/models/snapshots/invented"
    snapshot.mkdir(parents=True)
    state = SimpleNamespace(
        requests=[],
        inserted={},
        resets=[],
        stores=[],
        runtime_head="invented",
        startup_error=None,
        abort_at=None,
        timeout_at=None,
        timeout_error=None,
        before_request=None,
        answer_limit_query=None,
        context_limit_query=None,
        retrieval_error=None,
        judge_messages=[],
        judge_replies={},
        roots=[],
        execution_root=None,
        turn_counts=dict(zip(CONVERSATIONS, TURN_COUNTS, strict=True)),
        filter_calls=[],
        files=files,
        input_pin_overrides={},
        protocol_overrides={},
        reviews={},
    )
    monkeypatch.setattr(projection, "FACTUAL_QUERY_IDS_SHA256", digest(files["query_ids"]))
    monkeypatch.setattr(binding, "_qwen_identity", lambda *_: None)
    monkeypatch.setattr(pilot, "check_stage", lambda *_: source)
    monkeypatch.setattr(pilot, "check_interpreter", lambda **_: {"path": sys.executable})
    monkeypatch.setattr(
        pilot, "check_fixture", lambda *_: {"arm": pilot.PROFILE_NAME, "profile": {}}
    )
    monkeypatch.setattr(pilot, "inventory", lambda *_: {})
    monkeypatch.setattr(pilot, "subprocess", SimpleNamespace(check_output=lambda *_, **__: ""))
    monkeypatch.setattr(provenance, "git_sha", lambda _: "invented")
    monkeypatch.setattr(pilot, "check_import_origins", lambda *_: {})
    monkeypatch.setattr(pilot, "_assert_eval_origins", lambda *_: {})
    monkeypatch.setattr(pilot, "assert_offline_environment", lambda *_: None)
    monkeypatch.setattr(pilot, "config_env_pin", lambda *_: "invented-env")
    monkeypatch.setattr(pilot, "local_server_pin", lambda *_: _read_json(files["context_metadata"]))
    monkeypatch.setattr(pilot, "load_proposal", lambda _: {})
    monkeypatch.setattr(pilot, "require_reviewed_context", lambda *_, **__: None)
    monkeypatch.setattr(pilot, "reader_judge_proposal", lambda _: profile.EXPECTED["reader_judge"])
    monkeypatch.setattr(
        pilot, "build_memory_overlay", lambda _profile, store, **_: {"store": str(store)}
    )

    def preflight(
        _root: Path, _fixture: Path, _snapshot: Path, output: Path, receipt: Path, *_: Any
    ) -> dict[str, Any]:
        state.roots.append(output)
        body = {
            "config_environment_sha256": "invented-env",
            "config": {"effective_config_sha256": "invented-config"},
            "cache": {"files": {}},
        }
        _write_json(receipt, body)
        return body

    monkeypatch.setattr(pilot, "preflight", preflight)

    def load_binding(
        pins_path: Path, *, expected_pins_sha256: str, **_: Any
    ) -> binding.EvalRuntimeBinding:
        inputs = {
            name: state.input_pin_overrides[name]
            if name in state.input_pin_overrides
            else _pin(path)
            for name, path in files.items()
        }
        declared = _read_json(pins_path)
        return binding.EvalRuntimeBinding(
            pins_path=pins_path,
            pins_sha256=expected_pins_sha256,
            runtime_root=tmp_path,
            runtime_head=state.runtime_head,
            runtime_inventory={},
            runtime_inventory_sha256=pilot.inventory_digest({}),
            harness_root=tmp_path,
            harness_head="invented",
            harness_inventory={},
            harness_inventory_sha256=pilot.inventory_digest({}),
            tooling_root=tmp_path,
            tooling_head="invented",
            helpers={},
            interpreter={},
            inputs=inputs,
            cache={"snapshot": str(snapshot)},
            effective_config_sha256="invented-config",
            context_protocol={
                **binding._qwen_protocol(inputs, declared["protocol_id"]),
                **state.protocol_overrides,
            },
            review_hashes={name: pin["sha256"] for name, pin in declared["reviews"].items()},
        )

    monkeypatch.setattr(pilot, "load_runtime_binding", load_binding)

    class ObservedFilter(experiments._QueryFilter):
        def __init__(self, inner: Any, query_ids: tuple[str, ...]) -> None:
            state.filter_calls.append(tuple(query_ids))
            super().__init__(inner, query_ids)

    monkeypatch.setattr(experiments, "_QueryFilter", ObservedFilter)
    base_reset = VerbatimSystem.reset
    base_insert = VerbatimSystem.insert
    base_query = VerbatimSystem.query

    async def observe_reset(self: VerbatimSystem, item_id: str) -> None:
        key = (state.execution_root or state.roots[-1], self.system_id, item_id)
        assert key not in state.inserted
        state.resets.append(key)
        state.inserted[key] = []
        await base_reset(self, item_id)

    async def observe_insert(self: VerbatimSystem, turn: Turn) -> DepositResult:
        state.inserted[state.resets[-1]].append((turn.turn_id, turn.text))
        return await base_insert(self, turn)

    async def observe_query(
        self: VerbatimSystem, text: str, budget_tokens: int, top_k: int
    ) -> RetrievedContext:
        if state.retrieval_error is not None:
            arm, query_id, error = state.retrieval_error
            if self.system_id == arm and text == _question(query_id):
                raise error
        return await base_query(self, text, budget_tokens, top_k)

    monkeypatch.setattr(VerbatimSystem, "reset", observe_reset)
    monkeypatch.setattr(VerbatimSystem, "insert", observe_insert)
    monkeypatch.setattr(VerbatimSystem, "query", observe_query)

    class SyntheticMemory(VerbatimSystem):
        def __init__(
            self,
            *,
            system_id: str,
            scratch_root: Path,
            diagnostic_output: Path,
            snapshot_output: Path,
            config: dict[str, str],
            **_: Any,
        ) -> None:
            super().__init__(system_id=system_id)
            self.diagnostic_output = diagnostic_output
            self.snapshot_output = snapshot_output
            self.scratch_root = scratch_root
            self.store = Path(config["store"])
            assert not self.store.exists()
            state.stores.append(self.store)
            self.derivation_receipt: dict[str, Any] | None = None
            self.prestart_config_receipt = {"synthetic": True}
            self.effective_config_receipt = {"synthetic": True}
            self.final_flush_metadata = {"frontier_pending": False}

        async def reset(self, item_id: str) -> None:
            if state.startup_error is not None:
                raise state.startup_error
            await super().reset(item_id)

        async def build(self) -> DepositResult:
            output, _, item_id = state.resets[-1]
            assert self.scratch_root == output / "scratch"
            assert self.store.is_relative_to(self.scratch_root)
            assert (
                self.diagnostic_output.parent
                == self.snapshot_output.parent
                == output / "diagnostics"
            )
            self.derivation_receipt = {"item_id": item_id, "ready": True}
            _write_json(self.diagnostic_output, self.derivation_receipt)
            _write_json(self.snapshot_output, {"item_id": item_id})
            return DepositResult()

        async def query(self, text: str, budget_tokens: int, top_k: int) -> RetrievedContext:
            if state.context_limit_query is not None and text == _question(
                state.context_limit_query
            ):
                return RetrievedContext(text="invented context " * 4096, tokens=17_408)
            return await super().query(text, budget_tokens, top_k)

    monkeypatch.setattr(pilot, "checked_system_class", lambda *_, **__: SyntheticMemory)

    def respond(request: httpx.Request) -> httpx.Response:
        if state.before_request is not None:
            state.before_request()
        body = json.loads(request.content)
        prompt = body["messages"][-1]["content"]
        question = next(
            line.removeprefix("Question: ")
            for line in prompt.splitlines()
            if line.startswith("Question: ")
        )
        routed = "\nAnswer to label:" in prompt
        role = "judge" if routed or "\nReference answer:" in prompt else "reader"
        output, arm, item_id = state.resets[-1]
        assert len(state.inserted[output, arm, item_id]) == state.turn_counts[item_id]
        if arm == pilot.PROFILE_NAME:
            assert (
                _read_json(output / "diagnostics" / f"{item_id}-derivation.json")["ready"] is True
            )
        state.requests.append((arm, role, question))
        if role == "judge":
            state.judge_messages.append(body["messages"])
        assert str(request.url) == "http://127.0.0.1:11434/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer not-needed"
        assert body["model"] == "qwen3.5:9b"
        assert body["max_tokens"] == 512
        assert body["reasoning_effort"] == "none"
        if len(state.requests) == state.timeout_at:
            state.timeout_error = httpx.ReadTimeout("invented timeout", request=request)
            raise state.timeout_error
        at_answer_limit = (
            arm == pilot.PROFILE_NAME
            and state.answer_limit_query is not None
            and question == _question(state.answer_limit_query)
        )
        content = CANDIDATE
        if role == "judge":
            content = "INCORRECT" if at_answer_limit else "CORRECT"
            if routed:
                content = json.dumps({"label": "CORRECT"})
            content = state.judge_replies.get((arm, question), content)
        length_limited = role == "reader" and at_answer_limit
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": content},
                        "finish_reason": "length" if length_limited else "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 16384 if len(state.requests) == state.abort_at else 24,
                    "completion_tokens": 512 if length_limited else 2,
                },
            },
        )

    wire = httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False)

    def shared_client(_httpx: Any, timeout: float, *, trust_env: bool) -> httpx.AsyncClient:
        assert timeout == 120.0
        assert trust_env is False
        return wire

    monkeypatch.setattr(readers, "_shared_client", shared_client)

    def launch(
        name: str,
        selected: Sequence[str] = (),
        *,
        protocol_id: str = binding.BOUNDED_QWEN_PROTOCOL_ID,
        selected_path: Path | None = None,
        memory_only: bool = False,
        execute_options: dict[str, Any] | None = None,
        requested_output: Path | None = None,
        cli_options: Sequence[str] = (),
    ) -> tuple[int, Path]:
        output = requested_output or results / name
        if protocol_id != binding.HELDOUT_QWEN_PROTOCOL_ID:
            files["selected_query_ids"] = selected_path or _write_json(
                tmp_path / f"{name}-ids.json", {"query_ids": list(selected)}
            )
        pins = _write_json(
            tmp_path / f"{name}-pins.json",
            {"reviews": state.reviews, "protocol_id": protocol_id},
        )
        with monkeypatch.context() as isolated:
            for key in (
                "TEMP",
                "TMP",
                "TMPDIR",
                "XDG_CACHE_HOME",
                "HF_HUB_OFFLINE",
                "TRANSFORMERS_OFFLINE",
                "HF_HUB_CACHE",
                "HF_HOME",
                "PYTHONDONTWRITEBYTECODE",
            ):
                isolated.setenv(key, os.environ.get(key, ""))
            isolated.setattr(tempfile, "tempdir", tempfile.tempdir)
            isolated.setattr(sys, "dont_write_bytecode", sys.dont_write_bytecode)
            isolated.setattr(sys, "path", list(sys.path))
            for module in ("memspine", "memspine_evals"):
                isolated.delitem(sys.modules, module, raising=False)
            if memory_only or execute_options is not None:
                receipt = pilot.execute(
                    pins,
                    expected_pins_sha256=digest(pins),
                    expected_head="invented",
                    expected_inventory_sha256="invented",
                    expected_bridge_sha256="invented",
                    output=output,
                    memory_only=memory_only,
                    **(execute_options or {}),
                )
                return (0 if receipt["complete"] else 1), output
            return pilot.main(
                [
                    "--source-pins",
                    str(pins),
                    "--expected-pins-sha256",
                    digest(pins),
                    "--expected-head",
                    "invented",
                    "--expected-inventory-sha256",
                    "invented",
                    "--expected-bridge-sha256",
                    "invented",
                    "--output",
                    str(output),
                    *cli_options,
                ]
            ), output

    state.launch = launch
    yield state
    asyncio.run(wire.aclose())


def _check_complete(
    harness: SimpleNamespace,
    output: Path,
    item_id: str,
    selected: tuple[str, ...],
    *,
    protocol_id: str = binding.BOUNDED_QWEN_PROTOCOL_ID,
) -> None:
    receipt = _read_json(output / "receipt.json")
    count = len(selected)
    legacy = protocol_id == binding.QWEN_PROTOCOL_ID
    run_id = "locomo-dev-local-qwen-conv26-qa-20261118" if legacy else f"{protocol_id}-{item_id}"
    assert receipt["complete"] is True
    assert receipt["selected_query_ids"] == list(selected)
    if legacy:
        assert receipt["kind"] == "LOCOMO_DEV_LOCAL_QWEN_CONV26_QA"
    else:
        assert receipt["selected_item_ids"] == [item_id]
        assert receipt["run_id"] == run_id
        kind = (
            "LOCOMO_DEV_LOCAL_QWEN_BOUNDED_QA"
            if protocol_id == binding.BOUNDED_QWEN_PROTOCOL_ID
            else "LOCOMO_DEV_LOCAL_QWEN_FULL_QA"
        )
        assert receipt["kind"] == kind
    assert _read_json(output / "question-accounting.json")["selected_query_ids"] == list(selected)
    attempts = receipt["generation_attempts"]
    assert attempts["total_attempts"] == attempts["total_attempts_max"] == 4 * count
    assert attempts["reader_attempts"] == attempts["reader_attempts_max"] == 2 * count
    assert attempts["judge_attempts"] == attempts["judge_attempts_max"] == 2 * count
    turn_count = TURN_COUNTS[CONVERSATIONS.index(item_id)]
    expected_history = [
        (f"D{session}:{turn}", f"{item_id}/{session}/{turn}")
        for session, length in ((1, 4), (2, turn_count - 4))
        for turn in range(1, length + 1)
    ]
    for arm in ARMS:
        account = receipt["arms"][arm]
        answer_limit = harness.answer_limit_query if arm == pilot.PROFILE_NAME else None
        context_limit = harness.context_limit_query if arm == pilot.PROFILE_NAME else None
        truncated = int(answer_limit in selected)
        assert account["selected"] == account["attempted"] == account["finished"] == count
        assert account["scored"] == count
        assert account["completed"] == count - truncated
        assert account["truncated"] == truncated
        assert account["completed"] + account["truncated"] == account["finished"]
        assert account["unattempted"] == 0
        assert account["query_errors"] == 0
        assert account["quality"]["state"] == "available"
        assert account["quality"]["selected_denominator"] == count
        assert account["quality"]["scored_denominator"] == count
        score_mean = round((count - truncated) / count, 4)
        assert account["quality"]["score_mean"] == score_mean
        assert account["quality"]["score_mean_measured"] == score_mean
        assert [q["query_id"] for q in account["questions"]] == list(selected)
        stream = output / "runs" / f"{run_id}--{arm}" / "results.jsonl"
        rows = [json.loads(line) for line in stream.read_text(encoding="utf-8").splitlines()]
        results = [row for row in rows if row["kind"] == "result"]
        assert [f"{row['item_id']}/{row['query_id']}" for row in results] == list(selected)
        for query, row, item in zip(selected, results, account["questions"], strict=True):
            assert row["status"] == ("truncated" if query == answer_limit else "completed")
            assert row["answer_truncated"] is (query == answer_limit)
            assert row["context_truncated"] is (query == context_limit)
            assert row["error"] is None
            assert row["score"] == (0.0 if query == answer_limit else 1.0)
            assert row["completion_tokens"] == (512 if query == answer_limit else 2)
            assert item["scored"] is True
            assert item["error_present"] is False
            for field in ("status", "score", "answer_truncated", "context_truncated"):
                assert item[field] == row[field]
        summary = _read_json(stream.parent / "summary.json")["summary"]
        assert summary["n_queries"] == summary["n_scheduled"] == count
        assert summary["n_truncated"] == truncated
        assert summary["n_errors"] == summary["n_unattempted"] == 0
        limits = rows[0]["limits"]
        assert limits["max_items"] == 1
        assert limits["max_queries_per_item"] == count
        assert limits["max_model_calls"] == 2 * count
        assert limits["item_ids"] == [item_id]
        assert limits["query_ids"] == list(selected)
        assert limits["shared_generation_attempts_max"] == 4 * count
        assert limits["reader_attempts_max"] == limits["judge_attempts_max"] == 2 * count
        assert limits["max_output_tokens"] == 512
        assert rows[0]["labels"]["engine_generation_calls"] == 0
        assert rows[0]["labels"]["paid_api_calls"] == 0
        assert limits["concurrency"] == 1
        assert limits["retries"] == 0
        assert harness.inserted[output, arm, item_id] == expected_history
        for role in ("reader", "judge"):
            calls = account["roles"][role]
            assert calls["attempted"] == calls["completed"] == count
            assert calls["errors"] == calls["unattempted"] == calls["unknown_outcome"] == 0
        assert account["roles"]["reader"]["known_usage"] == count
        assert account["roles"]["judge"]["unknown_usage"] == count
    diagnostic = output / "diagnostics"
    assert _read_json(diagnostic / f"{item_id}-derivation.json")["item_id"] == item_id
    assert _read_json(diagnostic / f"{item_id}-frontier-snapshot.json")["item_id"] == item_id
    assert set(p.name for p in diagnostic.iterdir()) == {
        f"{item_id}-derivation.json",
        f"{item_id}-frontier-snapshot.json",
    }


def _expected_requests(ids: Sequence[str]) -> list[tuple[str, str, str]]:
    return [
        (arm, role, _question(query))
        for arm in ARMS
        for query in ids
        for role in ("reader", "judge")
    ]


@pytest.fixture
def full_dev(harness: SimpleNamespace, request: pytest.FixtureRequest) -> SimpleNamespace:
    factual_path = harness.files["query_ids"]
    factual_ids = _read_json(factual_path)["query_ids"]
    root = factual_path.parent

    audited_ids = {query_id for group in BOUNDED_IDS.values() for query_id in group}
    expected_counts = (136, 73, 144, 191)
    if getattr(request, "param", None) == "rebalanced":
        audited_ids.remove(BOUNDED_IDS["conv-30"][-1])
        audited_ids.add("conv-42/3-9")
        expected_counts = (136, 74, 144, 190)
    prior_ids = set(PILOT_IDS) | audited_ids
    paired_ids = tuple(query_id for query_id in factual_ids if query_id in prior_ids)
    assert len(paired_ids) == len(prior_ids) == 40

    def resolved_counts(n: int) -> dict[str, int]:
        return {"attempted": n, "completed": n, "errors": 0, "unknown_outcome": 0}

    audit = _write_json(
        root / "a32.json",
        {
            "kind": "LOCOMO_COMPLETE32_INDEPENDENT_FINAL_AUDIT",
            "complete": True,
            "paired_rows": [
                {"query_id": query_id, "baseline_score": 0.0, "memory_score": 1.0}
                for query_id in factual_ids
                if query_id in audited_ids
            ],
            "overall": {"selected_and_scored_per_arm": 32},
            "physical_generation": {
                "total": 128,
                "roles": {role: resolved_counts(64) for role in ("reader", "judge")},
            },
        },
    )
    pilot_receipt = _write_json(
        root / "p8.json",
        {
            "kind": "LOCOMO_DEV_LOCAL_QWEN_CONV26_QA",
            "complete": True,
            "selected_query_ids": list(PILOT_IDS),
            "arms": {
                arm: {
                    "selected": 8,
                    "attempted": 8,
                    "scored": 8,
                    "unattempted": 0,
                    "questions": [{"query_id": query_id, "scored": True} for query_id in PILOT_IDS],
                }
                for arm in ARMS
            },
            "generation_attempts": {
                "reader_attempts": 16,
                "judge_attempts": 16,
                "total_attempts": 32,
                "by_arm": {
                    arm: {role: resolved_counts(8) for role in ("reader", "judge")} for arm in ARMS
                },
            },
        },
    )
    groups = []
    group_paths = {}
    for item_id, count in zip(CONVERSATIONS, expected_counts, strict=True):
        selected = [
            query_id
            for query_id in factual_ids
            if query_id.startswith(f"{item_id}/") and query_id not in prior_ids
        ]
        assert len(selected) == count
        path = _write_json(root / f"{item_id}-full.json", {"query_ids": selected})
        group_paths[item_id] = path
        groups.append(
            {
                "item_id": item_id,
                "query_ids": selected,
                "selected": count,
                "reader_attempts_max": 2 * count,
                "judge_attempts_max": 2 * count,
                "generation_attempts_max": 4 * count,
                "file": _pin(path),
            }
        )
    plan = {
        "kind": "ROOT_LOCOMO_DEV_FULL_SELECTION",
        "groups": groups,
        "selected": 544,
        "reader_attempts_max": 1088,
        "judge_attempts_max": 1088,
        "generation_attempts_max": 2176,
        "excluded_paired_ids": list(paired_ids),
        "factual_id_source": _pin(factual_path),
        "factual_denominator": 584,
        "adversarial_selected": 0,
        "test_selected": 0,
        "model_requests_in_selection": 0,
        "independent32_audit": _pin(audit),
        "pilot8_receipt": _pin(pilot_receipt),
    }
    plan_path = root / "full.json"

    def update_plan() -> None:
        _write_json(plan_path, plan)
        manifest = _write_json(root / "review.json", {"full_dev_selection": _pin(plan_path)})
        harness.reviews["source_manifest"] = _pin(manifest)

    update_plan()
    harness.files["full_dev_plan"] = plan_path
    return SimpleNamespace(
        factual_ids=factual_ids,
        paired_ids=paired_ids,
        plan=plan,
        update_plan=update_plan,
        selected=tuple(groups[-1]["query_ids"]),
        selected_path=group_paths["conv-42"],
        protocol_id=binding.FULL_DEV_QWEN_PROTOCOL_ID,
    )


def test_bounded_groups_schedule_exact_ids_and_full_histories_on_both_arms(
    harness: SimpleNamespace,
) -> None:
    for item, selected in BOUNDED_IDS.items():
        before_calls = len(harness.requests)
        before_resets = len(harness.resets)
        assert not set(selected).intersection(PILOT_IDS)
        code, output = harness.launch(item, selected)
        assert code == 0
        _check_complete(harness, output, item, selected)
        assert harness.requests[before_calls:] == _expected_requests(selected)
        assert harness.resets[before_resets:] == [(output, arm, item) for arm in ARMS]
        assert selected in harness.filter_calls
    assert len({query for selected in BOUNDED_IDS.values() for query in selected}) == 32
    assert len(harness.requests) == 128
    assert len(set(harness.roots)) == 4


def test_legacy_pilot_preserves_original_rows_and_caps(harness: SimpleNamespace) -> None:
    code, output = harness.launch("legacy", PILOT_IDS, protocol_id=binding.QWEN_PROTOCOL_ID)
    assert code == 0
    _check_complete(harness, output, "conv-26", PILOT_IDS, protocol_id=binding.QWEN_PROTOCOL_ID)
    assert harness.requests == _expected_requests(PILOT_IDS)


def test_legacy_pilot_rejects_ninth_id(harness: SimpleNamespace) -> None:
    with pytest.raises(SystemExit) as error:
        harness.launch(
            "pilot-nine",
            (*PILOT_IDS, BOUNDED_IDS["conv-26"][0]),
            protocol_id=binding.QWEN_PROTOCOL_ID,
        )
    assert error.value.code == 2
    assert harness.roots == harness.requests == harness.resets == []


def test_memory_only_remains_a_bounded_continuation(harness: SimpleNamespace) -> None:
    with pytest.raises(pilot.PreflightError, match="memory-only execution requires"):
        harness.launch(
            "pilot-mo", PILOT_IDS, protocol_id=binding.QWEN_PROTOCOL_ID, memory_only=True
        )
    assert harness.roots == harness.requests == harness.resets == []

    selected = BOUNDED_IDS["conv-41"]
    code, output = harness.launch("bounded-mo", selected, memory_only=True)
    assert code == 0
    receipt = _read_json(output / "receipt.json")
    assert receipt["kind"] == "LOCOMO_DEV_LOCAL_QWEN_BOUNDED_QA"
    assert receipt["execution_arms"] == [pilot.PROFILE_NAME]
    assert set(receipt["arms"]) == {pilot.PROFILE_NAME}
    assert receipt["arms"][pilot.PROFILE_NAME]["scored"] == 8
    attempts = receipt["generation_attempts"]
    assert attempts["reader_attempts"] == attempts["reader_attempts_max"] == 8
    assert attempts["judge_attempts"] == attempts["judge_attempts_max"] == 8
    assert attempts["total_attempts"] == attempts["total_attempts_max"] == 16
    assert harness.requests == [call for call in _expected_requests(selected) if call[0] == ARMS[1]]
    assert harness.resets == [(output, pilot.PROFILE_NAME, "conv-41")]


def test_full_dev_schedules_191_factual_ids_with_scored_truncation(
    harness: SimpleNamespace, full_dev: SimpleNamespace
) -> None:
    selected = full_dev.selected
    assert len(selected) == 191
    harness.answer_limit_query = selected[92]
    code, output = harness.launch(
        "full", selected, protocol_id=full_dev.protocol_id, selected_path=full_dev.selected_path
    )
    assert code == 0
    _check_complete(harness, output, "conv-42", selected, protocol_id=full_dev.protocol_id)
    assert harness.requests == _expected_requests(selected)
    assert len(harness.requests) == 764
    assert harness.filter_calls == [selected]
    assert harness.resets == [(output, arm, "conv-42") for arm in ARMS]


@pytest.mark.parametrize("full_dev", ["rebalanced"], indirect=True)
def test_full_dev_caps_follow_a_different_proven_complement(
    harness: SimpleNamespace, full_dev: SimpleNamespace
) -> None:
    selected = full_dev.selected
    assert len(selected) == 190
    assert "conv-42/3-9" not in selected
    code, output = harness.launch(
        "rebalance",
        selected,
        protocol_id=full_dev.protocol_id,
        selected_path=full_dev.selected_path,
    )
    assert code == 0
    _check_complete(harness, output, "conv-42", selected, protocol_id=full_dev.protocol_id)
    assert harness.requests == _expected_requests(selected)
    assert len(harness.requests) == 760


@pytest.mark.parametrize(
    "invalid", ("wrong_order", "wrong_conversation", "paired_overlap", "incomplete")
)
def test_full_dev_requires_exact_ordered_factual_complement(
    full_dev: SimpleNamespace, invalid: str
) -> None:
    ids = full_dev.selected
    variants = {
        "wrong_order": (ids[1], ids[0], *ids[2:]),
        "wrong_conversation": (*ids[:-1], full_dev.plan["groups"][0]["query_ids"][-1]),
        "paired_overlap": (BOUNDED_IDS["conv-42"][0], *ids[1:]),
        "incomplete": ids[:-1],
    }
    with pytest.raises(profile.QwenProfileError):
        profile.QwenSelection.from_ids(
            full_dev.protocol_id,
            list(variants[invalid]),
            factual_ids=full_dev.factual_ids,
            full_dev_plan=full_dev.plan,
            paired_ids=full_dev.paired_ids,
        )


@pytest.mark.parametrize(
    "invalid",
    (
        "absent_plan",
        "unreviewed_plan",
        "group_cap",
        "aggregate_cap",
        "binding_cap",
        "claimed_item",
        "adversarial",
    ),
)
def test_full_dev_rejects_invalid_plan_or_binding_before_preflight(
    harness: SimpleNamespace, full_dev: SimpleNamespace, invalid: str
) -> None:
    if invalid == "absent_plan":
        harness.files.pop("full_dev_plan")
    elif invalid == "unreviewed_plan":
        harness.files["full_dev_plan"] = _write_json(
            full_dev.selected_path.with_name("unreviewed.json"), full_dev.plan
        )
    elif invalid == "group_cap":
        full_dev.plan["groups"][-1]["reader_attempts_max"] += 1
        full_dev.update_plan()
    elif invalid == "aggregate_cap":
        full_dev.plan["generation_attempts_max"] += 1
        full_dev.update_plan()
    elif invalid == "binding_cap":
        harness.protocol_overrides["judge_attempts_max"] = 383
    elif invalid == "claimed_item":
        harness.protocol_overrides["selected_item_ids"] = ["conv-41"]
    else:
        full_dev.plan["adversarial_selected"] = 1
        full_dev.update_plan()
    with pytest.raises(SystemExit) as error:
        harness.launch(
            "invalid",
            full_dev.selected,
            protocol_id=full_dev.protocol_id,
            selected_path=full_dev.selected_path,
        )
    assert error.value.code == 2
    assert harness.roots == harness.requests == harness.resets == []


def test_full_dev_rejects_a_consistent_plan_with_unproven_exclusions(
    harness: SimpleNamespace, full_dev: SimpleNamespace
) -> None:
    exclusions = set(full_dev.paired_ids)
    exclusions.remove(BOUNDED_IDS["conv-42"][-1])
    exclusions.add(full_dev.selected[0])
    full_dev.plan["excluded_paired_ids"] = [
        query_id for query_id in full_dev.factual_ids if query_id in exclusions
    ]
    selected = [
        query_id
        for query_id in full_dev.factual_ids
        if query_id.startswith("conv-42/") and query_id not in exclusions
    ]
    assert len(selected) == len(full_dev.selected)
    group = full_dev.plan["groups"][-1]
    group["query_ids"] = selected
    _write_json(full_dev.selected_path, {"query_ids": selected})
    group["file"]["sha256"] = digest(full_dev.selected_path)
    full_dev.update_plan()
    with pytest.raises(SystemExit) as error:
        harness.launch(
            "unproven",
            selected,
            protocol_id=full_dev.protocol_id,
            selected_path=full_dev.selected_path,
        )
    assert error.value.code == 2
    assert harness.roots == harness.requests == harness.resets == []


def test_full_dev_refuses_the_memory_only_continuation(
    harness: SimpleNamespace, full_dev: SimpleNamespace
) -> None:
    with pytest.raises(pilot.PreflightError, match="memory-only execution requires"):
        harness.launch(
            "full-mo",
            full_dev.selected,
            protocol_id=full_dev.protocol_id,
            selected_path=full_dev.selected_path,
            memory_only=True,
        )
    assert harness.roots == harness.requests == harness.resets == []


def test_full_dev_ledger_requires_validated_selection_and_exact_arms(
    full_dev: SimpleNamespace,
) -> None:
    ids = full_dev.selected
    count = len(ids)
    selection = profile.QwenSelection.from_ids(
        full_dev.protocol_id,
        list(ids),
        factual_ids=full_dev.factual_ids,
        full_dev_plan=full_dev.plan,
        paired_ids=full_dev.paired_ids,
    )
    with pytest.raises(ValueError):
        pilot.SharedAttemptLedger(selected_count=count)
    unvalidated = profile.QwenSelection(full_dev.protocol_id, "conv-42", ids)
    with pytest.raises(ValueError):
        pilot.SharedAttemptLedger(selected_count=count, selection=unvalidated)
    with pytest.raises(ValueError):
        pilot.SharedAttemptLedger(selected_count=count - 1, selection=selection)
    with pytest.raises(ValueError):
        pilot.SharedAttemptLedger(
            pilot._empty_arm_roles((pilot.PROFILE_NAME,)), count, selection=selection
        )

    ledger = pilot.SharedAttemptLedger(selected_count=count, selection=selection)
    for arm in ARMS:
        for role in ("reader", "judge"):
            for _ in ids:
                ledger.reserve(arm, role)
            with pytest.raises(RuntimeError, match="attempt limit"):
                ledger.reserve(arm, role)
    assert ledger.receipt()["total_attempts"] == ledger.receipt()["total_attempts_max"] == 764


def _check_stopped_arm(
    receipt: dict[str, Any], arm: str, selected: Sequence[str], completed: int
) -> None:
    stopped = receipt["arms"][arm]
    assert stopped["selected"] == stopped["quality"]["selected_denominator"] == len(selected)
    assert stopped["finished"] == stopped["scored"] == completed
    assert stopped["attempted"] == completed + 1
    assert stopped["unattempted"] == len(selected) - completed - 1
    assert stopped["query_errors"] == 1
    assert stopped["raw_runner_aborted"] is True
    assert [q["query_id"] for q in stopped["questions"] if q["scored"]] == list(
        selected[:completed]
    )
    error_row = stopped["questions"][completed]
    assert error_row["query_id"] == selected[completed]
    assert error_row["status"] == "error"
    assert error_row["raw_result_present"] is error_row["error_present"] is True


@pytest.mark.parametrize(
    "arm,role,completed",
    [
        (pilot.BASELINE, "reader", 2),
        (pilot.BASELINE, "judge", 2),
        (pilot.BASELINE, "judge", 190),
        (pilot.PROFILE_NAME, "reader", 2),
        (pilot.PROFILE_NAME, "judge", 2),
    ],
    ids=("base-reader", "base-judge", "base-last-judge", "memory-reader", "memory-judge"),
)
def test_full_dev_mid_group_timeout_charges_dispatch_and_preserves_both_arms(
    harness: SimpleNamespace, full_dev: SimpleNamespace, arm: str, role: str, completed: int
) -> None:
    selected = full_dev.selected
    count = len(selected)
    prior_calls = 2 * count if arm == pilot.PROFILE_NAME else 0
    harness.timeout_at = prior_calls + 2 * completed + (1 if role == "reader" else 2)
    code, output = harness.launch(
        "stopped", selected, protocol_id=full_dev.protocol_id, selected_path=full_dev.selected_path
    )
    assert code == 1
    assert harness.requests == _expected_requests(selected)[: harness.timeout_at]
    receipt = _read_json(output / "receipt.json")
    assert receipt["complete"] is False
    assert "run_failed:ReadTimeout" in receipt["errors"]
    attempts = receipt["generation_attempts"]
    assert attempts["total_attempts"] == harness.timeout_at
    assert attempts["total_attempts_max"] == 4 * count
    failed = attempts["by_arm"][arm][role]
    assert failed["attempted"] == completed + 1
    assert failed["completed"] == completed
    assert failed["errors"] == failed["unknown_outcome"] == 1
    assert failed["unknown_usage"] == (1 if role == "reader" else completed + 1)
    _check_stopped_arm(receipt, arm, selected, completed)
    if arm == pilot.BASELINE:
        skipped = receipt["arms"][pilot.PROFILE_NAME]
        assert skipped["selected"] == skipped["unattempted"] == count
        assert skipped["finished"] == skipped["scored"] == 0
        assert harness.resets == [(output, pilot.BASELINE, "conv-42")]
    else:
        baseline = receipt["arms"][pilot.BASELINE]
        assert baseline["selected"] == baseline["finished"] == baseline["scored"] == count
        assert harness.resets == [(output, item, "conv-42") for item in ARMS]


@pytest.mark.parametrize("arm", ARMS, ids=("baseline", "memory"))
@pytest.mark.parametrize("failure", ("retrieval", "post_grade"))
def test_full_dev_stops_after_non_provider_query_error(
    harness: SimpleNamespace,
    full_dev: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    arm: str,
    failure: str,
) -> None:
    from memspine_evals import runner

    selected = full_dev.selected
    count = len(selected)
    completed = 2
    original_error = ValueError(f"invented {failure} error")
    run_matrix = runner.run_matrix
    observed_errors = []

    async def observe_run_matrix(*args: Any, **kwargs: Any) -> Any:
        try:
            return await run_matrix(*args, **kwargs)
        except ValueError as error:
            observed_errors.append(error)
            raise

    monkeypatch.setattr(runner, "run_matrix", observe_run_matrix)
    if failure == "retrieval":
        harness.retrieval_error = (arm, selected[completed], original_error)
    else:
        make_cycle = runner.cycle_from_context
        item, local_id = selected[completed].split("/")

        def fail_after_grade(**kwargs: Any) -> Any:
            if (kwargs["item_id"], kwargs["query_id"]) == (item, local_id) and harness.resets[-1][
                1
            ] == arm:
                assert harness.requests[-1] == (
                    arm,
                    "judge",
                    _question(selected[completed]),
                )
                raise original_error
            return make_cycle(**kwargs)

        monkeypatch.setattr(runner, "cycle_from_context", fail_after_grade)

    code, output = harness.launch(
        "query-error",
        selected,
        protocol_id=full_dev.protocol_id,
        selected_path=full_dev.selected_path,
    )
    assert code == 1
    assert len(observed_errors) == 1 and observed_errors[0] is original_error
    requests_per_role = completed + int(failure == "post_grade")
    prior_calls = 2 * count if arm == pilot.PROFILE_NAME else 0
    spent = prior_calls + 2 * requests_per_role
    assert harness.requests == _expected_requests(selected)[:spent]
    receipt = _read_json(output / "receipt.json")
    assert receipt["complete"] is False
    assert "run_failed:ValueError" in receipt["errors"]
    attempts = receipt["generation_attempts"]
    assert attempts["total_attempts"] == spent
    assert attempts["total_attempts_max"] == 4 * count
    for role in ("reader", "judge"):
        requests = attempts["by_arm"][arm][role]
        assert requests["attempted"] == requests["completed"] == requests_per_role
        assert requests["errors"] == requests["unknown_outcome"] == 0
    _check_stopped_arm(receipt, arm, selected, completed)
    if arm == pilot.BASELINE:
        assert harness.resets == [(output, pilot.BASELINE, "conv-42")]
        memory = receipt["arms"][pilot.PROFILE_NAME]
        assert memory["attempted"] == memory["finished"] == memory["scored"] == 0
        assert memory["unattempted"] == count
    else:
        assert harness.resets == [(output, item, "conv-42") for item in ARMS]
        baseline = receipt["arms"][pilot.BASELINE]
        assert baseline["selected"] == baseline["finished"] == baseline["scored"] == count

    run_dir = output / "runs" / f"{receipt['run_id']}--{arm}"
    lines = (run_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()
    rows = [row for line in lines if (row := json.loads(line))["kind"] == "result"]
    assert [f"{row['item_id']}/{row['query_id']}" for row in rows] == list(selected)
    assert [row["status"] for row in rows] == [
        *(["completed"] * completed),
        "error",
        *(["unattempted"] * (count - completed - 1)),
    ]
    failure_row = rows[completed]
    assert failure_row["error"] == f"ValueError: {original_error}"
    assert failure_row["score"] == 0.0
    assert receipt["arms"][arm]["questions"][completed]["scored"] is False
    summary = _read_json(run_dir / "summary.json")
    assert summary["aborted"] is True
    assert summary["abort_reason"] == "ValueError"
    assert summary["abort_message"] == str(original_error)
    assert summary["judge_model_calls"] == summary["loop_model_calls"] == requests_per_role
    assert summary["summary"]["n_queries"] == completed
    assert summary["summary"]["n_errors"] == 1
    assert summary["summary"]["n_unattempted"] == count - completed - 1
    assert summary["summary"]["n_scheduled"] == count


def test_bounded_query_error_preserves_legacy_continuation(harness: SimpleNamespace) -> None:
    selected = BOUNDED_IDS["conv-41"]
    failed = selected[2]
    harness.retrieval_error = (pilot.PROFILE_NAME, failed, ValueError("invented retrieval error"))
    code, output = harness.launch("bounded-error", selected)
    assert code == 1
    assert harness.requests == [
        call
        for call in _expected_requests(selected)
        if call[0] != pilot.PROFILE_NAME or call[2] != _question(failed)
    ]
    receipt = _read_json(output / "receipt.json")
    assert receipt["complete"] is False
    assert receipt["generation_attempts"]["total_attempts"] == 30
    memory = receipt["arms"][pilot.PROFILE_NAME]
    assert memory["selected"] == memory["attempted"] == 8
    assert memory["finished"] == memory["scored"] == 7
    assert memory["query_errors"] == 1
    assert memory["unattempted"] == 0
    summary = _read_json(
        output / "runs" / f"{receipt['run_id']}--{pilot.PROFILE_NAME}/summary.json"
    )
    assert summary["aborted"] is False


def test_fail_fast_keeps_earlier_rows_for_a_turn_pinned_error(
    harness: SimpleNamespace, tmp_path: Path
) -> None:
    from dataclasses import replace

    from memspine_evals import runner
    from memspine_evals.contracts import EvalItem, RetrievedContext
    from memspine_evals.datasets.synthetic import SyntheticDataset
    from memspine_evals.judge import ExactMatchJudge
    from memspine_evals.provenance import RunProtocol
    from memspine_evals.readers import ScriptedReader
    from memspine_evals.results import read_run
    from memspine_evals.systems import FullContextSystem

    class PinnedSynthetic(SyntheticDataset):
        def _generate(self) -> Iterator[EvalItem]:
            for item in super()._generate():
                first, second, tail = item.queries
                yield replace(
                    item,
                    queries=(
                        replace(first, after_turn=first.gold_turn_ids[0]),
                        replace(second, after_turn=second.gold_turn_ids[0]),
                        tail,
                    ),
                )

    dataset = PinnedSynthetic(n_items=2, turns_per_item=10, facts_per_item=3)
    queries = [query for item in dataset.items() for query in item.queries]
    attempted = []
    original_error = ValueError("invented turn-pinned retrieval error")

    class FailingContext(FullContextSystem):
        async def query(self, text: str, budget_tokens: int, top_k: int) -> RetrievedContext:
            attempted.append(text)
            if text == queries[1].text:
                raise original_error
            return await super().query(text, budget_tokens, top_k)

    config = runner.RunConfig(
        run_id="pinned-error",
        protocol=RunProtocol(protocol_id="test", budget_tokens=150, top_k=3, seed=11),
        out_dir=tmp_path,
        fail_fast=True,
    )
    reader = ScriptedReader({query.text: query.gold or "" for query in queries})
    system = FailingContext()
    with pytest.raises(ValueError) as caught:
        asyncio.run(runner.run_matrix(dataset, [system], reader, ExactMatchJudge(), config))
    assert caught.value is original_error
    assert attempted == [query.text for query in queries[:2]]
    output = tmp_path / f"{config.run_id}--{system.system_id}"
    _, rows, summary = read_run(output / "results.jsonl")
    assert [row["query_id"] for row in rows] == [query.query_id for query in queries]
    assert [row["status"] for row in rows] == ["completed", "error", *(["unattempted"] * 4)]
    assert summary["n_scheduled"] == 6


def test_bounded_single_question_tail_preserves_small_denominator(harness: SimpleNamespace) -> None:
    tail = ("conv-42/3-199",)
    code, output = harness.launch("tail", tail)
    assert code == 0
    _check_complete(harness, output, "conv-42", tail)
    assert harness.requests == _expected_requests(tail)


@pytest.mark.parametrize(
    "item_id, selected, truncated_index",
    [
        ("conv-41", BOUNDED_IDS["conv-41"], 2),
        ("conv-42", ("conv-42/3-199",), 0),
    ],
    ids=["seven-plain-and-one-truncated", "truncated-tail"],
)
def test_graded_output_at_the_512_token_limit_finishes_the_run(
    harness: SimpleNamespace,
    item_id: str,
    selected: tuple[str, ...],
    truncated_index: int,
) -> None:
    harness.answer_limit_query = selected[truncated_index]
    code, output = harness.launch("truncated-answer", selected)
    assert code == 0
    _check_complete(harness, output, item_id, selected)
    assert selected in harness.filter_calls
    assert harness.requests == _expected_requests(selected)


def test_context_budget_truncation_preserves_plain_completion(harness: SimpleNamespace) -> None:
    selected = BOUNDED_IDS["conv-41"]
    harness.context_limit_query = selected[2]
    code, output = harness.launch("truncated-context", selected)
    assert code == 0
    _check_complete(harness, output, "conv-41", selected)
    assert harness.requests == _expected_requests(selected)


@pytest.fixture
def graded_tail(
    harness: SimpleNamespace,
) -> tuple[Path, pilot.QwenSelection, pilot.SharedAttemptLedger]:
    selected = ("conv-42/3-199",)
    harness.answer_limit_query = selected[0]
    code, output = harness.launch("grade-to-revalidate", selected)
    assert code == 0
    selection = pilot.QwenSelection(binding.BOUNDED_QWEN_PROTOCOL_ID, "conv-42", selected)
    ledger = pilot.SharedAttemptLedger(selected_count=1)
    for arm in ARMS:
        for role in ("reader", "judge"):
            ledger.reserve(arm, role)
            ledger.resolved(arm, role, known_usage=role == "reader")
    accounts = pilot.account_selected(output, selection=selection)
    pilot.validate_success(output, accounts, ledger, selection=selection)
    return output, selection, ledger


@pytest.mark.parametrize("mutation", ["missing", "duplicate", "foreign"])
def test_success_requires_exact_selected_result_rows(
    graded_tail: tuple[Path, pilot.QwenSelection, pilot.SharedAttemptLedger], mutation: str
) -> None:
    output, selection, ledger = graded_tail
    stream = output / "runs" / f"{selection.run_id}--{pilot.PROFILE_NAME}" / "results.jsonl"
    manifest, row, *trailer = stream.read_text(encoding="utf-8").splitlines()
    lines = [manifest]
    if mutation == "duplicate":
        lines.extend((row, row))
    elif mutation == "foreign":
        foreign = json.loads(row)
        foreign["query_id"] = "3-198"
        lines.append(json.dumps(foreign))
    stream.write_text("\n".join([*lines, *trailer]) + "\n", encoding="utf-8")

    accounts = pilot.account_selected(output, selection=selection)
    with pytest.raises(pilot.PreflightError, match="selected question accounting incomplete"):
        pilot.validate_success(output, accounts, ledger, selection=selection)


@pytest.mark.parametrize(
    "changes, absent",
    [
        ({"gold": None}, ()),
        ({}, ("score",)),
        ({"score": float("nan")}, ()),
        ({"score": False}, ()),
        ({"score": 2.0}, ()),
        ({"answer_truncated": False}, ()),
        ({}, ("answer_truncated",)),
        ({"context_truncated": 1}, ()),
        ({"error": "invented failure"}, ()),
        ({}, ("error",)),
        ({"status": "completed"}, ()),
    ],
    ids=[
        "missing-gold",
        "missing-score",
        "nan-score",
        "boolean-score",
        "outside-scale",
        "false-answer-flag",
        "missing-answer-flag",
        "invalid-context-flag",
        "error-on-truncation",
        "missing-error-field",
        "completed-with-answer-flag",
    ],
)
def test_finished_response_must_have_a_valid_grade(
    graded_tail: tuple[Path, pilot.QwenSelection, pilot.SharedAttemptLedger],
    changes: dict[str, Any],
    absent: tuple[str, ...],
) -> None:
    output, selection, ledger = graded_tail
    stream = output / "runs" / f"{selection.run_id}--{pilot.PROFILE_NAME}" / "results.jsonl"
    manifest, result, *trailer = stream.read_text(encoding="utf-8").splitlines()
    row = json.loads(result)
    assert row["status"] == "truncated"
    row.update(changes)
    for key in absent:
        row.pop(key)
    stream.write_text("\n".join([manifest, json.dumps(row), *trailer]) + "\n", encoding="utf-8")

    accounts = pilot.account_selected(output, selection=selection)
    assert accounts[pilot.PROFILE_NAME]["scored"] == 0
    question = accounts[pilot.PROFILE_NAME]["questions"][0]
    assert question["error_present"] is (row.get("error") is not None)
    assert "error" not in question
    with pytest.raises(pilot.PreflightError, match="selected question accounting incomplete"):
        pilot.validate_success(output, accounts, ledger, selection=selection)


@pytest.mark.parametrize(
    "field, replacement",
    [
        ("n_queries", 0),
        ("n_scheduled", 2),
        ("n_truncated", 0),
        ("n_unattempted", 1),
        ("n_errors", 1),
        ("score_mean", 1.0),
        ("score_mean_measured", 1.0),
    ],
)
def test_success_rejects_a_summary_that_contradicts_the_stream(
    graded_tail: tuple[Path, pilot.QwenSelection, pilot.SharedAttemptLedger],
    field: str,
    replacement: int | float,
) -> None:
    output, selection, ledger = graded_tail
    path = output / "runs" / f"{selection.run_id}--{pilot.PROFILE_NAME}" / "summary.json"
    summary = _read_json(path)
    assert summary["summary"][field] != replacement
    summary["summary"][field] = replacement
    _write_json(path, summary)

    accounts = pilot.account_selected(output, selection=selection)
    assert accounts[pilot.PROFILE_NAME]["scored"] == 1
    with pytest.raises(pilot.PreflightError):
        pilot.validate_success(output, accounts, ledger, selection=selection)


@pytest.mark.parametrize("role", ["reader", "judge"])
def test_finished_and_scored_rows_still_require_completed_role_attempts(
    graded_tail: tuple[Path, pilot.QwenSelection, pilot.SharedAttemptLedger], role: str
) -> None:
    output, selection, ledger = graded_tail
    ledger.by_arm[pilot.PROFILE_NAME][role].completed = 0
    ledger.by_arm[pilot.PROFILE_NAME][role].known_usage = 0
    ledger.by_arm[pilot.PROFILE_NAME][role].unknown_usage = 0
    ledger.failed(pilot.PROFILE_NAME, role)

    accounts = pilot.account_selected(output, selection=selection)
    assert accounts[pilot.PROFILE_NAME]["finished"] == accounts[pilot.PROFILE_NAME]["scored"] == 1
    with pytest.raises(pilot.PreflightError, match="reader or judge request accounting incomplete"):
        pilot.validate_success(output, accounts, ledger, selection=selection)


@pytest.mark.parametrize(
    "invalid",
    (
        "bare",
        "duplicate",
        "foreign_conversation",
        "foreign_qualification",
        "mixed",
        "reordered",
        "nine",
        "empty",
        "pilot_overlap",
        "not_factual",
    ),
)
def test_invalid_bounded_selection_is_rejected_before_preflight_or_generation(
    harness: SimpleNamespace, invalid: str
) -> None:
    ids = BOUNDED_IDS["conv-26"]
    variations = {
        "bare": (ids[0].split("/")[1], *ids[1:]),
        "duplicate": (ids[1], *ids[1:]),
        "foreign_conversation": ("conv-99/0-9", *ids[1:]),
        "foreign_qualification": ("conv-26/1-1", *ids[1:]),
        "mixed": (*ids[:7], BOUNDED_IDS["conv-30"][0]),
        "reordered": (ids[1], ids[0], *ids[2:]),
        "nine": (*ids, "conv-26/0-17"),
        "empty": (),
        "pilot_overlap": (PILOT_IDS[-1], *ids[1:]),
        "not_factual": ("conv-26/0-8", *ids[1:]),
    }
    with pytest.raises(SystemExit) as error:
        harness.launch(invalid, variations[invalid])
    assert error.value.code == 2
    assert harness.roots == harness.requests == harness.resets == []


def test_bound_candidate_cannot_replace_the_independently_pinned_factual_ids(
    harness: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(projection, "FACTUAL_QUERY_IDS_SHA256", "0" * 64)
    with pytest.raises(SystemExit) as error:
        harness.launch("unapproved-query-ids", BOUNDED_IDS["conv-30"])
    assert error.value.code == 2
    assert harness.roots == harness.requests == harness.resets == []


def test_adapter_missing_a_pinned_query_fails_before_generation(
    harness: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMSPINE_EVAL_MAX_QUERIES", "8")
    code, output = harness.launch("adapter-prefix", BOUNDED_IDS["conv-26"])
    assert code == 1
    assert harness.requests == harness.resets == []
    receipt = _read_json(output / "receipt.json")
    assert receipt["complete"] is False
    for arm in ARMS:
        assert receipt["arms"][arm]["selected"] == receipt["arms"][arm]["unattempted"] == 8


@pytest.mark.parametrize("count, abort_at, completed", [(8, 5, 2), (1, 1, 0)])
def test_interrupted_run_preserves_both_denominators_and_charges_the_failed_dispatch(
    harness: SimpleNamespace, count: int, abort_at: int, completed: int
) -> None:
    selected = BOUNDED_IDS["conv-41"][:count]
    harness.abort_at = abort_at
    code, output = harness.launch("interrupted", selected)
    assert code == 1
    receipt = _read_json(output / "receipt.json")
    assert receipt["complete"] is False
    assert "run_failed:ServerContextExceeded" in receipt["errors"]
    assert harness.requests == _expected_requests(selected)[:abort_at]
    attempts = receipt["generation_attempts"]
    assert attempts["total_attempts"] == abort_at
    assert attempts["total_attempts_max"] == 4 * count
    reader = attempts["by_arm"][pilot.BASELINE]["reader"]
    assert reader["attempted"] == completed + 1
    assert reader["completed"] == completed
    assert reader["errors"] == reader["unknown_outcome"] == reader["unknown_usage"] == 1
    assert attempts["judge_attempts"] == completed
    processed = receipt["arms"][pilot.BASELINE]
    assert processed["finished"] == processed["completed"] == processed["scored"] == completed
    assert processed["truncated"] == 0
    for arm in ARMS:
        account = receipt["arms"][arm]
        assert account["selected"] == account["quality"]["selected_denominator"] == count
        assert [q["query_id"] for q in account["questions"]] == list(selected)
    skipped = receipt["arms"][pilot.PROFILE_NAME]
    assert (
        skipped["completed"]
        == skipped["truncated"]
        == skipped["finished"]
        == skipped["scored"]
        == 0
    )
    assert skipped["unattempted"] == count
    assert all(not question["raw_result_present"] for question in skipped["questions"])


@pytest.fixture
def abstention(harness: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    files = harness.files
    root = files["abstention_query_ids"].parent
    all_ids = _read_json(files["abstention_query_ids"])["query_ids"]
    factual_ids = _read_json(files["query_ids"])["query_ids"]
    groups = []
    for item, count in zip(CONVERSATIONS, ABSTENTION_COUNTS, strict=True):
        selected = [query_id for query_id in all_ids if query_id.startswith(f"{item}/")]
        assert len(selected) == count
        path = _write_json(root / f"{item}-cat5.json", {"query_ids": selected})
        groups.append(
            {
                "item_id": item,
                "query_ids": selected,
                "selected": count,
                "reader_attempts_max": 2 * count,
                "judge_attempts_max": 2 * count,
                "generation_attempts_max": 4 * count,
                "file": _pin(path),
            }
        )
    plan = {
        "kind": "ROOT_LOCOMO_DEV_ABSTENTION_SELECTION",
        "groups": groups,
        "factual_id_source": _pin(files["query_ids"]),
        "abstention_id_source": _pin(files["abstention_query_ids"]),
        "projection_manifest": _pin(files["projection_manifest"]),
        "factual_denominator": 584,
        "test_selected": 0,
        "model_requests_in_selection": 0,
        "selected": 173,
        "reader_attempts_max": 346,
        "judge_attempts_max": 346,
        "generation_attempts_max": 692,
    }
    plan_path = root / "cat5.json"

    def update_plan() -> None:
        _write_json(plan_path, plan)
        manifest = _write_json(root / "review.json", {"abstention_selection": _pin(plan_path)})
        harness.reviews["source_manifest"] = _pin(manifest)

    def update_projection_ids() -> None:
        ids_path = files["abstention_query_ids"]
        manifest_path = files["projection_manifest"]
        manifest = _read_json(manifest_path)
        manifest["query_id_file_sha256"][ids_path.name] = digest(ids_path)
        _write_json(manifest_path, manifest)
        receipt_path = files["projection_receipt"]
        receipt = _read_json(receipt_path)
        receipt["projection_manifest_sha256"] = digest(manifest_path)
        _write_json(receipt_path, receipt)
        plan["abstention_id_source"] = _pin(ids_path)
        plan["projection_manifest"] = _pin(manifest_path)
        monkeypatch.setattr(binding, "ABSTENTION_QUERY_IDS_SHA256", digest(ids_path))
        monkeypatch.setattr(projection, "PROJECTION_MANIFEST_SHA256", digest(manifest_path))

    def launch(name: str, group: dict[str, Any] = groups[1], **kwargs: Any) -> tuple[int, Path]:
        kwargs.setdefault("selected_path", Path(group["file"]["path"]))
        return harness.launch(
            name,
            group["query_ids"],
            protocol_id=binding.ABSTENTION_QWEN_PROTOCOL_ID,
            **kwargs,
        )

    files["abstention_plan"] = plan_path
    update_projection_ids()
    update_plan()
    return SimpleNamespace(
        all_ids=all_ids,
        factual_ids=factual_ids,
        groups=groups,
        plan=plan,
        update_plan=update_plan,
        update_projection_ids=update_projection_ids,
        default=groups[1],
        launch=launch,
    )


def _abstention_rows(
    output: Path, run_id: str, arm: str
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from memspine_evals.results import read_run

    run_path = output / "runs" / f"{run_id}--{arm}"
    manifest, rows, raw_summary = read_run(run_path / "results.jsonl")
    assert manifest["labels"]["categories"] == [5]
    assert (
        manifest["labels"]["paid_api_calls"] == manifest["labels"]["engine_generation_calls"] == 0
    )
    assert manifest["limits"]["concurrency"] == 1
    assert manifest["limits"]["retries"] == 0
    summary = _read_json(run_path / "summary.json")
    assert raw_summary == {"kind": "summary", **summary["summary"]}
    assert summary["engine_llm_usage"] == summary["engine_prompt_usage"] == {}
    return rows, summary


def test_abstention_phase_uses_only_the_pinned_gold_free_route(
    harness: SimpleNamespace, abstention: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memspine_evals.judge import ABSTENTION_GOLD, LLMJudge
    from memspine_evals.judge_prompts import JUDGE_PROMPTS, RoutedLLMJudge

    route = JUDGE_PROMPTS[ABSTENTION_PROMPT_ID]
    assert route.sha256 == ABSTENTION_PROMPT_SHA256 and route.system is None
    assert [name for _, name, _, _ in Formatter().parse(route.require_text()) if name] == [
        "question",
        "answer",
    ]
    assert len(abstention.all_ids) == 173 and len(abstention.factual_ids) == 584
    assert set(abstention.all_ids).isdisjoint(abstention.factual_ids)
    gold_free = abstention.default["query_ids"][0]
    gold_free_arms = []
    reservations = []
    real_score_query = pilot.CappedAbstentionJudge.score_query
    real_reserve = pilot.SharedAttemptLedger.reserve

    async def score_query(self: Any, query: Any, answer: str) -> Any:
        _, arm, item = harness.resets[-1]
        assert query.gold == ABSTENTION_GOLD
        assert query.gold_turn_ids == () and query.type_label == "cat5"
        assert query.meta["category"] == 5 and query.meta["abstention"] is True
        assert query.meta["adversarial_answer"] == DISTRACTOR
        assert query.meta["distractor_evidence"] == ["D1:1"]
        assert query.meta["judge_evidence"] == f"Tester\uff1a{item}/1/1"
        if f"{item}/{query.query_id}" == gold_free:
            gold_free_arms.append(arm)
            query = replace(query, gold=None)
        return await real_score_query(self, query, answer)

    def reserve(self: Any, arm: str, role: str) -> None:
        real_reserve(self, arm, role)
        assert len(reservations) == len(harness.requests)
        reservations.append((arm, role))

    async def reject_legacy_score(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("category 5 called a factual judge")

    monkeypatch.setattr(pilot.CappedAbstentionJudge, "score_query", score_query)
    monkeypatch.setattr(pilot.SharedAttemptLedger, "reserve", reserve)
    monkeypatch.setattr(RoutedLLMJudge, "score", reject_legacy_score)
    monkeypatch.setattr(LLMJudge, "score", reject_legacy_score)

    for group in abstention.groups:
        item = group["item_id"]
        selected = group["query_ids"]
        count = len(selected)
        truncated_id = selected[count // 2]
        harness.answer_limit_query = truncated_id
        for arm in ARMS:
            harness.judge_replies[(arm, _question(selected[0]))] = '{"label":"WRONG"}'
        before_calls = len(harness.requests)
        before_judges = len(harness.judge_messages)
        code, output = abstention.launch(item, group)
        assert code == 0
        assert harness.requests[before_calls:] == _expected_requests(selected)
        for messages, (_, _, question) in zip(
            harness.judge_messages[before_judges:],
            (call for call in _expected_requests(selected) if call[1] == "judge"),
            strict=True,
        ):
            prompt = route.render(question, "UNUSED-REFERENCE", CANDIDATE, "UNUSED-EVIDENCE")
            assert messages == [{"role": "user", "content": prompt}]
            assert all(
                sentinel not in prompt
                for sentinel in (RAW_GOLD, ABSTENTION_GOLD, DISTRACTOR, f"{item}/1/1", "D1:1")
            )

        receipt = _read_json(output / "receipt.json")
        assert receipt["complete"] is True and receipt["errors"] == []
        assert receipt["kind"] == "LOCOMO_DEV_LOCAL_QWEN_ABSTENTION_QA"
        assert receipt["selected_item_ids"] == [item]
        assert receipt["selected_query_ids"] == selected
        protocol = receipt["runtime_binding"]["context_protocol"]
        assert protocol["judge_suite_sha256"] == ABSTENTION_SUITE_SHA256
        assert protocol["judge_prompt_id"] == ABSTENTION_PROMPT_ID
        assert protocol["judge_prompt_sha256"] == ABSTENTION_PROMPT_SHA256
        attempts = receipt["generation_attempts"]
        assert attempts["total_attempts"] == attempts["total_attempts_max"] == 4 * count
        for role in ("reader", "judge"):
            assert attempts[f"{role}_attempts"] == attempts[f"{role}_attempts_max"] == 2 * count

        for arm in ARMS:
            rows, summary = _abstention_rows(output, receipt["run_id"], arm)
            assert [f"{row['item_id']}/{row['query_id']}" for row in rows] == selected
            arm_account = receipt["arms"][arm]
            assert arm_account["selected"] == arm_account["scored"] == count
            assert arm_account["truncated"] == int(arm == pilot.PROFILE_NAME)
            assert arm_account["unattempted"] == arm_account["query_errors"] == 0
            for index, row in enumerate(rows):
                truncated = arm == pilot.PROFILE_NAME and selected[index] == truncated_id
                assert row["type_label"] == "cat5" and row["gold"] == ABSTENTION_GOLD
                assert row["meta"]["judge_prompt_id"] == ABSTENTION_PROMPT_ID
                assert row["meta"]["adapter_category"] == 5
                assert row["meta"]["adapter_abstention"] is True
                assert row["meta"]["adapter_gold_turn_ids"] == []
                assert row["recall"] and set(row["recall"].values()) == {None}
                assert row["status"] == ("truncated" if truncated else "completed")
                assert row["answer_truncated"] is truncated
                assert row["score"] == float(index != 0)
                assert arm_account["questions"][index]["score"] == row["score"]
            assert summary["aborted"] is False
            raw = summary["summary"]
            assert raw["n_queries"] == raw["n_scheduled"] == count
            assert raw["score_mean_measured"] == round((count - 1) / count, 4)
            assert raw["recall"] == {}
            for role in ("reader", "judge"):
                ledger = attempts["by_arm"][arm][role]
                assert ledger["attempted"] == ledger["completed"] == count
                assert ledger["errors"] == ledger["unknown_outcome"] == 0
                assert ledger["unknown_usage"] == (count if role == "judge" else 0)
            expected_history = [
                (f"D{session}:{turn}", f"{item}/{session}/{turn}")
                for session, length in ((1, 4), (2, TURN_COUNTS[CONVERSATIONS.index(item)] - 4))
                for turn in range(1, length + 1)
            ]
            assert harness.inserted[output, arm, item] == expected_history

    assert gold_free_arms == list(ARMS)
    assert len(harness.roots) == 4 and len(harness.resets) == 8
    assert len(harness.requests) == len(reservations) == 692
    assert reservations == [(arm, role) for arm, role, _ in harness.requests]


@pytest.mark.parametrize(
    "failure, arm, position",
    [
        ("reader", pilot.BASELINE, "first"),
        ("reader", pilot.PROFILE_NAME, "middle"),
        ("reader", pilot.BASELINE, "last"),
        ("judge", pilot.PROFILE_NAME, "first"),
        ("judge", pilot.BASELINE, "middle"),
        ("judge", pilot.PROFILE_NAME, "last"),
        ("retrieval", pilot.BASELINE, "first"),
        ("retrieval", pilot.PROFILE_NAME, "middle"),
        ("retrieval", pilot.BASELINE, "last"),
        ("post_grade", pilot.PROFILE_NAME, "first"),
        ("post_grade", pilot.BASELINE, "middle"),
        ("post_grade", pilot.PROFILE_NAME, "last"),
        ("malformed_judge", pilot.BASELINE, "middle"),
        ("verdict_prompt", pilot.PROFILE_NAME, "middle"),
        ("verdict_calls", pilot.BASELINE, "middle"),
    ],
)
def test_abstention_fails_fast_with_exact_attempts_and_ordered_partial_rows(
    harness: SimpleNamespace,
    abstention: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    arm: str,
    position: str,
) -> None:
    from memspine_evals import runner
    from memspine_evals.judge_prompts import RoutedLLMJudge

    selected = abstention.default["query_ids"]
    count = len(selected)
    completed = {"first": 0, "middle": count // 2, "last": count - 1}[position]
    failed_id = selected[completed]
    original_error = ValueError(f"invented {failure} error")
    matrix_errors = []
    run_matrix = runner.run_matrix

    async def observe_run_matrix(*args: Any, **kwargs: Any) -> Any:
        try:
            return await run_matrix(*args, **kwargs)
        except (ValueError, httpx.ReadTimeout) as error:
            matrix_errors.append(error)
            raise

    monkeypatch.setattr(runner, "run_matrix", observe_run_matrix)
    prior_calls = 2 * count if arm == pilot.PROFILE_NAME else 0
    judge_failures = ("judge", "malformed_judge", "verdict_prompt", "verdict_calls")
    requests_on_error = {
        "reader": 1,
        "retrieval": 0,
        "post_grade": 2,
        **dict.fromkeys(judge_failures, 2),
    }[failure]
    attempts_max = prior_calls + 2 * completed + requests_on_error
    if failure in ("reader", "judge"):
        harness.timeout_at = attempts_max
    elif failure == "retrieval":
        harness.retrieval_error = (arm, failed_id, original_error)
    elif failure == "malformed_judge":
        harness.judge_replies[(arm, _question(failed_id))] = '{"label":"UNGRADABLE"}'
    elif failure in ("verdict_prompt", "verdict_calls"):
        real_score_query = RoutedLLMJudge.score_query

        async def alter_verdict(self: Any, query: Any, answer: str) -> Any:
            verdict = await real_score_query(self, query, answer)
            if harness.resets[-1][1] != arm or query.text != _question(failed_id):
                return verdict
            if failure == "verdict_prompt":
                return replace(verdict, meta={"prompt_id": "memspine/rubric"})
            return replace(verdict, model_calls=2)

        monkeypatch.setattr(RoutedLLMJudge, "score_query", alter_verdict)
    else:
        make_cycle = runner.cycle_from_context

        def fail_after_grade(**kwargs: Any) -> Any:
            query_key = f"{kwargs['item_id']}/{kwargs['query_id']}"
            if harness.resets[-1][1] == arm and query_key == failed_id:
                assert harness.requests[-1] == (arm, "judge", _question(failed_id))
                raise original_error
            return make_cycle(**kwargs)

        monkeypatch.setattr(runner, "cycle_from_context", fail_after_grade)

    # Carry a rejected candidate and, on the memory arm, a correct truncated answer
    # into each partial measurement that has more than one completed row.
    if completed:
        harness.judge_replies[(arm, _question(selected[0]))] = '{"label":"WRONG"}'
    if completed > 1 and arm == pilot.PROFILE_NAME:
        harness.answer_limit_query = selected[1]

    code, output = abstention.launch("stop")
    assert code == 1
    assert len(matrix_errors) == 1
    error = matrix_errors[0]
    if failure in ("reader", "judge"):
        assert error is harness.timeout_error
    elif failure == "malformed_judge":
        assert type(error) is ValueError and "ungradable reply" in str(error)
    elif failure in ("verdict_prompt", "verdict_calls"):
        assert type(error) is pilot.PreflightError and "verdict route differs" in str(error)
    else:
        assert error is original_error
    assert harness.requests == _expected_requests(selected)[:attempts_max]
    receipt = _read_json(output / "receipt.json")
    assert receipt["complete"] is False
    assert f"run_failed:{type(error).__name__}" in receipt["errors"]
    attempts = receipt["generation_attempts"]
    assert attempts["total_attempts"] == attempts_max
    assert attempts["total_attempts_max"] == 4 * count
    for actual_arm in ARMS:
        for role in ("reader", "judge"):
            observed = attempts["by_arm"][actual_arm][role]
            dispatched = sum((a, r) == (actual_arm, role) for a, r, _ in harness.requests)
            failed = int(
                actual_arm == arm
                and (
                    (role == "reader" and failure == role)
                    or (role == "judge" and failure in judge_failures)
                )
            )
            assert observed["attempted"] == dispatched
            assert observed["completed"] == dispatched - failed
            assert observed["errors"] == failed
            assert observed["unknown_outcome"] == failed
            assert observed["unknown_usage"] == (dispatched if role == "judge" else failed)

    _check_stopped_arm(receipt, arm, selected, completed)
    rows, summary = _abstention_rows(output, receipt["run_id"], arm)
    assert [f"{row['item_id']}/{row['query_id']}" for row in rows] == selected
    prior_statuses = [
        "truncated" if query_id == harness.answer_limit_query else "completed"
        for query_id in selected[:completed]
    ]
    assert [row["status"] for row in rows] == [
        *prior_statuses,
        "error",
        *(["unattempted"] * (count - completed - 1)),
    ]
    for index, row in enumerate(rows[:completed]):
        assert row["score"] == float(index != 0)
        assert row["meta"]["judge_prompt_id"] == ABSTENTION_PROMPT_ID
    assert rows[completed]["score"] == 0.0
    assert rows[completed]["error"] == f"{type(error).__name__}: {error}"
    assert rows[completed]["meta"].get("judge_prompt_id") is None
    assert summary["aborted"] is True
    assert summary["abort_reason"] == type(error).__name__
    assert summary["abort_message"] == str(error)
    assert summary["summary"]["n_queries"] == completed
    assert summary["summary"]["n_scheduled"] == count
    assert summary["summary"]["n_errors"] == 1
    assert summary["summary"]["n_unattempted"] == count - completed - 1
    if arm == pilot.BASELINE:
        skipped = receipt["arms"][pilot.PROFILE_NAME]
        assert skipped["selected"] == skipped["unattempted"] == count
        assert skipped["attempted"] == skipped["scored"] == 0
        assert not (output / "runs" / f"{receipt['run_id']}--{pilot.PROFILE_NAME}").exists()
    else:
        baseline, baseline_summary = _abstention_rows(output, receipt["run_id"], pilot.BASELINE)
        assert [f"{row['item_id']}/{row['query_id']}" for row in baseline] == selected
        assert all(row["status"] == "completed" and row["score"] == 1.0 for row in baseline)
        assert baseline_summary["summary"]["n_queries"] == count


@pytest.mark.parametrize("invalid", ("missing_route", "route_hash", "suite_hash", "actual_route"))
def test_abstention_rejects_unverified_routes_before_deposit_or_generation(
    harness: SimpleNamespace,
    abstention: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    invalid: str,
) -> None:
    from memspine_evals.judge_prompts import JUDGE_PROMPTS, RoutedLLMJudge

    initialise = RoutedLLMJudge.__init__

    def alter_route(self: Any, *args: Any, **kwargs: Any) -> None:
        initialise(self, *args, **kwargs)
        if invalid == "missing_route":
            self.prompts.pop("abstention")
        else:
            prompt = self.prompts["abstention"]
            self.prompts["abstention"] = replace(prompt, text=prompt.require_text() + " invented")

    if invalid == "suite_hash":
        default = JUDGE_PROMPTS["memspine/rubric"]
        monkeypatch.setitem(
            JUDGE_PROMPTS,
            default.prompt_id,
            replace(default, text=default.require_text() + " drift"),
        )
    elif invalid == "actual_route":
        monkeypatch.setattr(
            RoutedLLMJudge, "prompt_for", lambda *_: JUDGE_PROMPTS["memspine/rubric"]
        )
    else:
        monkeypatch.setattr(RoutedLLMJudge, "__init__", alter_route)

    code, output = abstention.launch("route")
    assert code == 1
    assert harness.requests == harness.resets == []
    receipt = _read_json(output / "receipt.json")
    assert receipt["complete"] is False
    assert "run_failed:PreflightError" in receipt["errors"]
    assert receipt["generation_attempts"]["total_attempts"] == 0


@pytest.mark.parametrize(
    "invalid", ("bare", "duplicate", "out_of_order", "factual", "foreign", "mixed", "missing")
)
def test_abstention_requires_exact_ordered_conversation_ids(
    abstention: SimpleNamespace, harness: SimpleNamespace, invalid: str
) -> None:
    group = abstention.default
    ids = group["query_ids"]
    variations = {
        "bare": [ids[0].split("/")[1], *ids[1:]],
        "duplicate": [ids[1], *ids[1:]],
        "out_of_order": [ids[1], ids[0], *ids[2:]],
        "factual": ["conv-30/1-1", *ids[1:]],
        "foreign": ["conv-99/9-0", *ids[1:]],
        "mixed": [abstention.groups[0]["query_ids"][0], *ids[1:]],
        "missing": ids[:-1],
    }
    path = _write_json(Path(group["file"]["path"]), {"query_ids": variations[invalid]})
    with pytest.raises(SystemExit) as caught:
        abstention.launch("bad-ids", selected_path=path)
    assert caught.value.code == 2
    assert harness.roots == harness.resets == harness.requests == []


@pytest.mark.parametrize(
    "invalid",
    (
        "aggregate_cap",
        "group_cap",
        "protocol_cap",
        "protocol_prompt",
        "test_flag",
        "model_request_flag",
        "missing_plan",
        "unreviewed_plan",
        "independent_ids",
        "projection_ids",
        "factual_overlap",
    ),
)
def test_abstention_rejects_malformed_scope_caps_and_pins_before_preflight(
    harness: SimpleNamespace,
    abstention: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    invalid: str,
) -> None:
    plan = abstention.plan
    files = harness.files
    match invalid:
        case "aggregate_cap":
            plan["generation_attempts_max"] += 1
        case "group_cap":
            plan["groups"][0]["reader_attempts_max"] -= 1
        case "protocol_cap":
            harness.protocol_overrides["judge_attempts_max"] = 49
        case "protocol_prompt":
            harness.protocol_overrides["judge_prompt_id"] = "memspine/rubric"
        case "test_flag":
            plan["test_selected"] = False
        case "model_request_flag":
            plan["model_requests_in_selection"] = 1
        case "missing_plan":
            files.pop("abstention_plan")
        case "unreviewed_plan":
            files["abstention_plan"] = _write_json(
                files["abstention_plan"].with_name("alt.json"), plan
            )
        case "independent_ids":
            monkeypatch.setattr(binding, "ABSTENTION_QUERY_IDS_SHA256", "0" * 64)
        case "projection_ids":
            manifest_path = files["projection_manifest"]
            manifest = _read_json(manifest_path)
            manifest["query_id_file_sha256"][files["abstention_query_ids"].name] = "0" * 64
            _write_json(manifest_path, manifest)
            plan["projection_manifest"] = _pin(manifest_path)
            monkeypatch.setattr(projection, "PROJECTION_MANIFEST_SHA256", digest(manifest_path))
        case "factual_overlap":
            earlier_factual = abstention.factual_ids[0]
            group = plan["groups"][0]
            group["query_ids"][0] = earlier_factual
            _write_json(Path(group["file"]["path"]), {"query_ids": group["query_ids"]})
            group["file"] = _pin(Path(group["file"]["path"]))
            abstention.all_ids[0] = earlier_factual
            _write_json(files["abstention_query_ids"], {"query_ids": abstention.all_ids})
            abstention.update_projection_ids()
    abstention.update_plan()
    with pytest.raises(SystemExit) as caught:
        abstention.launch("bad-plan")
    assert caught.value.code == 2
    assert harness.roots == harness.resets == harness.requests == []


@pytest.mark.parametrize(
    "invalid", ("category", "label", "flag", "reference", "gold_turn_ids", "early", "other_order")
)
def test_abstention_rejects_malformed_adapter_data_before_deposit_or_generation(
    harness: SimpleNamespace,
    abstention: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    invalid: str,
) -> None:
    from memspine_evals import datasets
    from memspine_evals.contracts import EvalItem

    class AlteredAdapter(datasets.LoCoMoDataset):
        def items(self) -> Iterator[EvalItem]:
            for item in super().items():
                if invalid == "other_order" and item.item_id == CONVERSATIONS[0]:
                    first, second, *tail = item.queries
                    yield replace(item, queries=(second, first, *tail))
                elif invalid != "other_order" and item.item_id == abstention.default["item_id"]:
                    first, *tail = item.queries
                    changes = {
                        "category": {"meta": {**first.meta, "category": "5"}},
                        "label": {"type_label": "cat4"},
                        "flag": {"meta": {**first.meta, "abstention": 1}},
                        "reference": {"gold": DISTRACTOR},
                        "gold_turn_ids": {"gold_turn_ids": ("D1:1",)},
                        "early": {"after_turn": "D1:1"},
                    }
                    yield replace(item, queries=(replace(first, **changes[invalid]), *tail))
                else:
                    yield item

    monkeypatch.setattr(datasets, "LoCoMoDataset", AlteredAdapter)
    code, output = abstention.launch("adapter")
    assert code == 1
    assert harness.resets == harness.requests == []
    receipt = _read_json(output / "receipt.json")
    assert "run_failed:PreflightError" in receipt["errors"]
    assert receipt["generation_attempts"]["total_attempts"] == 0


def test_abstention_requires_both_arms(
    harness: SimpleNamespace, abstention: SimpleNamespace
) -> None:
    with pytest.raises(pilot.PreflightError, match="memory-only execution requires"):
        abstention.launch("cat5-mo", memory_only=True)
    assert harness.roots == harness.resets == harness.requests == []


HELDOUT_ITEMS = ("conv-43", "conv-44", "conv-47", "conv-48", "conv-49", "conv-50")
HELDOUT_CATEGORIES = ((1, 2, 3), (4, 1, 2, 4), (4, 3), (1, 4), (3, 2, 4), (4,))
HELDOUT_ROLE_SHA256 = "f49be933de8ff9141e75e7ef497c5a4a5be94ee3cccdb0eb6ad4690ef61d031e"
HELDOUT_POLICY = {"categories": [1, 2, 3, 4], "repair_evidence": False}


def _invented_heldout() -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    samples = []
    groups = {}
    for index, (item, categories) in enumerate(zip(HELDOUT_ITEMS, HELDOUT_CATEGORIES, strict=True)):
        qa = [{"question": "Invented category 5 question?", "answer": RAW_GOLD, "category": 5}]
        ids = []
        for position, category in enumerate(categories, start=1):
            query_id = f"{item}/{index}-{position}"
            ids.append(query_id)
            qa.append(
                {
                    "question": _question(query_id),
                    "answer": "Invented gold",
                    "evidence": ["D1:1"],
                    "category": category,
                }
            )
        groups[item] = ids
        samples.append(
            {
                "sample_id": item,
                "qa": qa,
                "conversation": {
                    f"session_{session}": [
                        {
                            "dia_id": f"D{session}:{turn}",
                            "speaker": "Tester",
                            "text": f"{item}/{session}/{turn}",
                        }
                        for turn in range(1, length + 1)
                    ]
                    for session, length in ((2, index + 1), (1, 1))
                },
            }
        )
    return samples, groups


@pytest.fixture
def heldout(harness: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from memspine_evals import seal

    root = harness.files["fixture"].parent
    plan_root = root / "tests/verification-results"
    batch = plan_root / "batch-process"
    batch.mkdir()
    selection_dir = plan_root / "selection"
    selection_dir.mkdir()
    files = {name: harness.files[name] for name in ("fixture", "context_metadata")}
    harness.files.clear()
    harness.files.update(files)
    samples, groups = _invented_heldout()
    corpus = _write_json(root / "invented-heldout.json", samples)
    corpus_pin = _pin(corpus)
    revision = f"sha256:{corpus_pin['sha256'][:16]}"
    counts = dict(Counter(f"cat{category}" for group in HELDOUT_CATEGORIES for category in group))
    harness.turn_counts = {item: index + 2 for index, item in enumerate(HELDOUT_ITEMS)}
    monkeypatch.setattr(profile, "HELDOUT_CATEGORY_COUNTS", counts)
    monkeypatch.setattr(profile, "HELDOUT_DEV_ITEM_IDS", ())
    monkeypatch.setattr(binding, "HELDOUT_CORPUS_SHA256", corpus_pin["sha256"])
    monkeypatch.setattr(binding, "HELDOUT_REVISION_ID", revision)

    split = {
        "dataset_id": "locomo",
        "revision_id": revision,
        "content_sha256": corpus_pin["sha256"],
        "dev_items": [],
        "heldout_items": list(HELDOUT_ITEMS),
        "blind": False,
        "category_balance": {"heldout": {**counts, "cat5": len(HELDOUT_ITEMS)}},
    }
    split_path = _write_json(root / "locomo_split.json", split)
    monkeypatch.setattr(binding, "HELDOUT_SPLIT_SHA256", digest(split_path))
    harness.input_pin_overrides["heldout_corpus"] = corpus_pin
    harness.files.update(
        heldout_corpus=corpus,
        split=split_path,
        verified_stack=_write_json(root / "stack.json", {}),
        historical_harness_bridge=_write_json(root / "bridge.json", {}),
    )

    tool_root = root / "tooling"
    tool_files = {}
    for name, (rel, _) in binding.HELDOUT_PREFLIGHT_FILES.items():
        path = (tool_root / rel).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"Invented tooling authority: {name}\n", encoding="utf-8")
        tool_files[name] = (rel, digest(path))
    monkeypatch.setattr(binding, "HELDOUT_PREFLIGHT_FILES", tool_files)

    def read_tool_inventory(path: Path) -> dict[str, Any]:
        assert path == tool_root
        return {
            rel: {"sha256": digest(path / rel), "bytes": (path / rel).stat().st_size}
            for rel, _ in tool_files.values()
            if not rel.startswith("../")
        }

    tool_inventory = read_tool_inventory(tool_root)
    inventory_file = _write_json(root / "tool-inventory.json", tool_inventory)
    monkeypatch.setattr(binding, "HELDOUT_PREFLIGHT_INVENTORY_COUNT", len(tool_inventory))
    monkeypatch.setattr(
        binding, "HELDOUT_PREFLIGHT_INVENTORY_SHA256", pilot.inventory_digest(tool_inventory)
    )
    tool_tree = {
        "root": str(tool_root),
        "head": binding.HELDOUT_PREFLIGHT_HEAD,
        "clean": True,
        "inventory_count": binding.HELDOUT_PREFLIGHT_INVENTORY_COUNT,
        "inventory_sha256": binding.HELDOUT_PREFLIGHT_INVENTORY_SHA256,
        "inventory_file": _pin(inventory_file),
    }
    checkout_checks = []

    def check_tool_git(path: Path, *args: str) -> str:
        assert path == tool_root
        checkout_checks.append(args)
        if args == ("rev-parse", "HEAD"):
            return tool_tree["head"]
        assert args == ("status", "--porcelain")
        return ""

    monkeypatch.setattr(binding, "_git", check_tool_git)
    monkeypatch.setattr(binding, "inventory", read_tool_inventory)
    plan = binding.heldout_plan(
        {name: _pin(path) for name, path in harness.files.items()}, tool_tree
    )
    plan_path = _write_json(selection_dir / "heldout-plan.json", plan)
    harness.files["heldout_plan"] = plan_path
    source_manifest = _write_json(
        root / "source-manifest.json", {"heldout_selection": _pin(plan_path)}
    )
    harness.reviews["source_manifest"] = _pin(source_manifest)
    receipt = {
        "dataset": "locomo",
        "role": "heldout",
        "item_count": len(HELDOUT_ITEMS),
        "item_ids_sha256": HELDOUT_ROLE_SHA256,
        "data_sha256": corpus_pin["sha256"],
        "protocol_file_sha256": binding.HELDOUT_PREFLIGHT_PROTOCOL_SHA256,
        "status": "preflight-ok; no adapter or backend constructed",
    }
    receipt_path = _write_json(batch / "selected-preflight.json", receipt)
    ledger = seal.default_ledger(batch)

    def record_exposure() -> None:
        plan_sha = digest(plan_path)
        seal.record(
            ledger,
            set_id="locomo-heldout-factual-956-categories-1-4",
            slice_hash=HELDOUT_ROLE_SHA256,
            arm=seal.ArmId(
                "heldout-memspine-vs-bm25", "invented", plan_sha, f"invented+{plan_sha}", "identity"
            ),
            ref_run="bm25-qwen35-9b",
            manifest=None,
            verdict="RESERVED_BEFORE_PAYLOAD",
        )

    record_exposure()
    run_selected_qa = pilot.run_selected_qa

    async def observe_run(
        runtime: Any, data: Path, overlay: Any, output: Path, *args: Any, **kwargs: Any
    ) -> Any:
        harness.execution_root = output
        return await run_selected_qa(runtime, data, overlay, output, *args, **kwargs)

    monkeypatch.setattr(pilot, "run_selected_qa", observe_run)
    options = {
        "selected_preflight_receipt": receipt_path,
        "expected_selected_preflight_sha256": digest(receipt_path),
        "exposure_ledger": ledger,
        "expected_exposure_ledger_sha256": digest(ledger),
    }

    def launch(name: str, *, memory_only: bool = False, cli: bool = False) -> tuple[int, Path]:
        cli_options = (
            [
                option
                for name, value in options.items()
                for option in ("--" + name.replace("_", "-"), str(value))
            ]
            if cli
            else ()
        )
        return harness.launch(
            name,
            protocol_id=binding.HELDOUT_QWEN_PROTOCOL_ID,
            memory_only=memory_only,
            execute_options=None if cli else options,
            requested_output=batch / "qa",
            cli_options=cli_options,
        )

    return SimpleNamespace(
        corpus=corpus,
        split=split,
        split_path=split_path,
        plan=plan,
        plan_path=plan_path,
        source_manifest=source_manifest,
        tool_files={name: tool_root / rel for name, (rel, _) in tool_files.items()},
        receipt=receipt,
        receipt_path=receipt_path,
        ledger=ledger,
        output=batch / "qa",
        record_exposure=record_exposure,
        options=options,
        category_counts=counts,
        groups=groups,
        ids=[query_id for ids in groups.values() for query_id in ids],
        checkout_checks=checkout_checks,
        launch=launch,
    )


def _heldout_expected_requests(heldout: SimpleNamespace) -> list[tuple[str, str, str]]:
    return [request for ids in heldout.groups.values() for request in _expected_requests(ids)]


def _heldout_run(output: Path, item: str, arm: str) -> Path:
    return output / "groups" / item / "runs" / f"{binding.HELDOUT_QWEN_PROTOCOL_ID}-{item}--{arm}"


def _json_lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_heldout_runs_the_full_ordered_role_with_both_factual_instruments(
    harness: SimpleNamespace, heldout: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.answer_limit_query = heldout.groups[HELDOUT_ITEMS[0]][0]
    harness.context_limit_query = heldout.groups[HELDOUT_ITEMS[-1]][0]
    expected_requests = _heldout_expected_requests(heldout)
    opened = []
    original_open = Path.open

    def observe_control_order(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path in (heldout.ledger, heldout.corpus, heldout.receipt_path):
            opened.append(path)
        return original_open(path, *args, **kwargs)

    def check_dispatch_is_reserved() -> None:
        assert (heldout.output / "heldout-schedule.json").is_file()
        arm, role, question = expected_requests[len(harness.requests)]
        group, active_arm, item = harness.resets[-1]
        reservation = _json_lines(group / "physical-attempts.jsonl")[-1]
        assert arm == active_arm == reservation["arm"]
        assert role == reservation["role"]
        assert reservation["event"] == "reserved"
        assert reservation["query_id"] in heldout.groups[item]
        assert _question(reservation["query_id"]) == question

    monkeypatch.setattr(Path, "open", observe_control_order)
    harness.before_request = check_dispatch_is_reserved
    code, output = heldout.launch("all", cli=True)
    receipt = _read_json(output / "receipt.json")
    assert code == 0, receipt["errors"]
    assert set(opened[: opened.index(heldout.corpus)]) == {heldout.ledger, heldout.receipt_path}
    assert harness.requests == expected_requests
    assert harness.filter_calls == []
    assert harness.resets == [
        (output / "groups" / item, arm, item) for item in HELDOUT_ITEMS for arm in ARMS
    ]
    assert harness.stores == [
        output / "groups" / item / "scratch/memspine-eval-qwen/memspine.db"
        for item in HELDOUT_ITEMS
    ]
    assert receipt["complete"] is True
    assert receipt["selected_item_ids"] == list(HELDOUT_ITEMS)
    assert receipt["selected_query_ids"] == heldout.ids
    schedule_path = output / "heldout-schedule.json"
    assert receipt["heldout_schedule_sha256"] == digest(schedule_path)
    schedule = _read_json(schedule_path)
    assert schedule["query_ids"] == heldout.ids
    assert schedule["category_counts"] == heldout.category_counts
    assert schedule["selected_preflight_sha256"] == digest(heldout.receipt_path)
    assert schedule["groups"] == [
        {
            "item_id": item,
            "query_ids": heldout.groups[item],
            "categories": [f"cat{category}" for category in categories],
            "history_turns": harness.turn_counts[item],
        }
        for item, categories in zip(HELDOUT_ITEMS, HELDOUT_CATEGORIES, strict=True)
    ]
    count = len(heldout.ids)
    attempts = receipt["generation_attempts"]
    assert attempts["total_attempts"] == attempts["total_attempts_max"] == 4 * count
    assert attempts["reader_attempts"] == attempts["reader_attempts_max"] == 2 * count
    assert attempts["judge_attempts"] == attempts["judge_attempts_max"] == 2 * count
    for arm, account in receipt["arms"].items():
        assert account["selected"] == account["scored"] == count
        assert [question["query_id"] for question in account["questions"]] == heldout.ids
        assert account["roles"]["reader"]["known_usage"] == count
        assert account["roles"]["judge"]["unknown_usage"] == count
        assert account["roles"]["judge"]["unknown_outcome"] == 0
        assert account["truncated"] == int(arm == pilot.PROFILE_NAME)
    assert heldout.checkout_checks
    for item, ids in heldout.groups.items():
        for arm in ARMS:
            run = _heldout_run(output, item, arm)
            rows = _json_lines(run / "results.jsonl")
            limits = rows[0]["limits"]
            assert limits["item_ids"] == [item]
            assert limits["query_ids"] == ids
            assert limits["max_model_calls"] == 2 * len(ids)
            assert limits["shared_generation_attempts_max"] == 4 * len(ids)
            assert limits["reader_attempts_max"] == limits["judge_attempts_max"] == 2 * len(ids)
            assert limits["request_timeout_s"] == 120
            assert limits["max_output_tokens"] == 512
            assert limits["concurrency"] == 1
            assert limits["retries"] == 0
            assert rows[0]["labels"]["dataset_role"] == "heldout"
            assert rows[0]["labels"]["engine_generation_calls"] == 0
            assert rows[0]["labels"]["paid_api_calls"] == 0
            results = [row for row in rows if row["kind"] == "result"]
            assert [f"{row['item_id']}/{row['query_id']}" for row in results] == ids
            expected_history = [
                (f"D{session}:{turn}", f"{item}/{session}/{turn}")
                for session, length in ((1, 1), (2, harness.turn_counts[item] - 1))
                for turn in range(1, length + 1)
            ]
            assert harness.inserted[output / "groups" / item, arm, item] == expected_history
            for query_id, row in zip(ids, results, strict=True):
                answer_truncated = (
                    arm == pilot.PROFILE_NAME and query_id == harness.answer_limit_query
                )
                context_truncated = (
                    arm == pilot.PROFILE_NAME and query_id == harness.context_limit_query
                )
                assert row["status"] == ("truncated" if answer_truncated else "completed")
                assert row["score"] == float(not answer_truncated)
                assert row["answer_truncated"] is answer_truncated
                assert row["context_truncated"] is context_truncated
    assert len(harness.judge_messages) == 2 * count
    for messages in harness.judge_messages:
        prompt = messages[-1]["content"]
        assert "\nReference answer: Invented gold\n" in prompt
        assert f"\nSystem answer: {CANDIDATE}\n" in prompt
        assert "\nAnswer to label:" not in prompt
        assert RAW_GOLD not in prompt


def test_heldout_creates_store_parents_for_the_canonical_overlay(
    harness: SimpleNamespace, heldout: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    canonical = profile.load_proposal(
        profile.CANONICAL_FIXTURE, expected_sha256=profile.FIXTURE_SHA256
    )
    monkeypatch.setattr(
        pilot, "check_fixture", lambda *_: {"arm": pilot.PROFILE_NAME, "profile": canonical}
    )

    def build_overlay(
        selected: profile.LocalQwenProfile, store: Path, *, scratch_root: Path
    ) -> dict[str, str]:
        overlay = profile.build_memory_overlay(selected, store, scratch_root=scratch_root)
        assert store.parent.is_dir() and not store.exists()
        assert overlay["storage"]["records"] == {
            "provider": "sqlite",
            "settings": {"path": "tempdir", "busy_timeout_s": 5.0},
        }
        # The fake engine records the verified destination without opening a store.
        return {"store": str(store)}

    monkeypatch.setattr(pilot, "build_memory_overlay", build_overlay)
    code, output = heldout.launch("canonical-overlay", cli=True)
    first = _read_json(output / "groups" / HELDOUT_ITEMS[0] / "receipt.json")
    assert code == 0, first["error"]
    assert harness.requests == _heldout_expected_requests(heldout)
    assert harness.stores == [
        output / "groups" / item / "scratch/memspine-eval-qwen/memspine.db"
        for item in HELDOUT_ITEMS
    ]


def test_heldout_refuses_a_preexisting_store_parent_before_overlay(
    harness: SimpleNamespace, heldout: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    group = heldout.output / "groups" / HELDOUT_ITEMS[0]
    scratch = group / "scratch"
    store_parent = scratch / "memspine-eval-qwen"
    mkdir = Path.mkdir

    def mkdir_with_preexisting_child(path: Path, *args: Any, **kwargs: Any) -> None:
        mkdir(path, *args, **kwargs)
        if path == scratch:
            mkdir(store_parent)
            (store_parent / "untouched.txt").write_bytes(b"synthetic")

    monkeypatch.setattr(Path, "mkdir", mkdir_with_preexisting_child)
    code, output = heldout.launch("preexisting-store-parent", cli=True)
    receipt = _read_json(output / "receipt.json")
    assert code == 1 and receipt["complete"] is False
    assert _read_json(group / "receipt.json")["error"] == "FileExistsError"
    assert receipt["generation_attempts"]["total_attempts"] == 0
    assert (store_parent / "untouched.txt").read_bytes() == b"synthetic"
    assert not harness.stores and not harness.requests


def _configure_heldout_continuation(
    harness: SimpleNamespace,
    heldout: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    anomaly: str | None = None,
) -> Path:
    from memspine_evals import seal

    recovery = heldout.plan_path.parents[1]
    original_repo = harness.files["fixture"].parent / "original"
    original = original_repo / "tests/verification-results/phase"
    original_head = "fake-heldout-probe"
    monkeypatch.setattr(pilot, "HELDOUT_ORIGINAL_CONTROL_ROOT", original)
    monkeypatch.setattr(binding, "HELDOUT_ORIGINAL_CONTROL_ROOT", original)
    monkeypatch.setattr(pilot, "HELDOUT_RECOVERY_CONTROL_ROOT", recovery)
    monkeypatch.setattr(pilot, "HELDOUT_ORIGINAL_HEAD", original_head)
    relatives = {name: row[0] for name, row in pilot.HELDOUT_ORIGINAL_FILES.items()}
    originals = {}

    def original_path(name: str) -> Path:
        path = (original / relatives[name]).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def save(name: str, value: object) -> None:
        originals[name] = _pin(_write_json(original_path(name), value))

    fixture = original_repo / "tests/fixtures/eval_pilot/local_qwen.json"
    fixture.parent.mkdir(parents=True)
    fixture.write_bytes(harness.files["fixture"].read_bytes())
    heldout.plan["instruments"]["fixture"] = _pin(fixture)
    _write_json(heldout.plan_path, heldout.plan)
    for name, copy in (("plan", heldout.plan_path), ("selected_preflight", heldout.receipt_path)):
        path = original_path(name)
        path.write_bytes(copy.read_bytes())
        originals[name] = _pin(path)

    ledger = original_path("ledger")
    plan_sha = originals["plan"]["sha256"]
    ledger_head = "invented" if anomaly == "reservation_commit" else original_head
    seal.record(
        ledger,
        set_id="locomo-heldout-factual-956-categories-1-4",
        slice_hash=HELDOUT_ROLE_SHA256,
        arm=seal.ArmId(
            "heldout-memspine-vs-bm25",
            ledger_head,
            plan_sha,
            f"{ledger_head}+{plan_sha}",
            "identity",
        ),
        ref_run="bm25-qwen35-9b",
        manifest=None,
        verdict="RESERVED_BEFORE_PAYLOAD",
    )
    originals["ledger"] = _pin(ledger)
    heldout.ledger.write_bytes(ledger.read_bytes())
    heldout.options["expected_exposure_ledger_sha256"] = digest(heldout.ledger)
    schedule = {
        "kind": "LOCOMO_HELDOUT_FACTUAL_SCHEDULE",
        "item_ids": list(HELDOUT_ITEMS),
        "query_ids": heldout.ids,
        "category_counts": heldout.category_counts,
        "groups": [
            {
                "item_id": item,
                "query_ids": heldout.groups[item],
                "categories": [f"cat{category}" for category in categories],
                "history_turns": harness.turn_counts[item],
            }
            for item, categories in zip(HELDOUT_ITEMS, HELDOUT_CATEGORIES, strict=True)
        ],
        "item_ids_sha256": HELDOUT_ROLE_SHA256,
        "data_sha256": digest(heldout.corpus),
        "selected_preflight_sha256": digest(heldout.receipt_path),
    }
    if anomaly == "schedule":
        schedule["groups"][0]["history_turns"] += 1
    originals["schedule"] = {
        "path": str(original_path("schedule")),
        "sha256": pilot._write_heldout_json(original_path("schedule"), schedule),
    }
    save("assignment", {"synthetic": True})
    save(
        "source_manifest",
        {"source_root": str(original_repo), "heldout_selection": originals["plan"]},
    )
    save(
        "commit_receipt",
        {
            "kind": "EXACT_REVIEWED_SOURCE_COMMIT",
            "head": original_head,
            "clean": True,
            "source_manifest_sha256": originals["source_manifest"]["sha256"],
        },
    )
    caps = heldout.plan["instruments"]["context_protocol"]
    save(
        "source_pins",
        {
            "runtime": {"head": original_head, "root": str(original_repo)},
            "inputs": {"heldout_plan": originals["plan"]},
            "context_protocol": caps,
        },
    )
    size = len(heldout.ids)
    zero = pilot._generation_receipt(pilot._empty_arm_roles(), size)
    first = HELDOUT_ITEMS[0]
    save(
        "failed_group_receipt",
        {
            "item_id": first,
            "query_ids": heldout.groups[first],
            "error": "FileNotFoundError",
            "complete": False,
            "execution": None,
            "integrity": {},
            "generation_attempts": pilot._generation_receipt(
                pilot._empty_arm_roles(), len(heldout.groups[first])
            ),
        },
    )
    save(
        "accounting",
        {"kind": "LOCOMO_SELECTED_QUESTION_ACCOUNTING_V1", "generation_attempts": zero},
    )
    prior = json.loads(json.dumps(zero))
    if anomaly == "nonzero":
        prior["reader_attempts"] = 1
    if anomaly == "unknown":
        prior["by_arm"][ARMS[0]]["reader"]["unknown_outcome"] = 1
    save(
        "runner_receipt",
        {
            "kind": "LOCOMO_HELDOUT_LOCAL_QWEN_FACTUAL_QA",
            "runtime_binding": {
                "runtime_head": original_head,
                "source_pins_sha256": originals["source_pins"]["sha256"],
            },
            "groups": [
                {
                    "item_id": first,
                    "status": "failed",
                    "receipt_sha256": originals["failed_group_receipt"]["sha256"],
                },
                *({"item_id": item, "status": "unattempted"} for item in HELDOUT_ITEMS[1:]),
            ],
            "errors": ["heldout_group_failed"],
            "complete": False,
            "heldout_schedule_sha256": originals["schedule"]["sha256"],
            "exposure_ledger_sha256": originals["ledger"]["sha256"],
            "selected_preflight_sha256": originals["selected_preflight"]["sha256"],
            "question_accounting_path": "question-accounting.json",
            "question_accounting_sha256": originals["accounting"]["sha256"],
            "generation_attempts": prior,
        },
    )
    save(
        "launch",
        {
            "kind": "HELDOUT_FACTUAL_SEALED_LAUNCH",
            "output": str(original / "batch-process/qa"),
            "exposure_ledger": originals["ledger"],
            "selected_preflight": originals["selected_preflight"],
            "selection": originals["plan"],
            "source_pins": originals["source_pins"],
            "reviews": {name: originals[name] for name in ("source_manifest", "commit_receipt")},
        },
    )
    save(
        "terminal",
        {
            "kind": "HELDOUT_FACTUAL_BATCH_TERMINAL",
            "accepted": False,
            "stage": "sealed_runner",
            "failure_type": "ValueError",
            "runner_returncode": 1,
            "launch": originals["launch"],
            "runner_receipt": originals["runner_receipt"],
            "exposure_ledger": originals["ledger"],
        },
    )
    monkeypatch.setattr(
        pilot,
        "HELDOUT_ORIGINAL_FILES",
        {name: (rel, originals[name]["sha256"]) for name, rel in relatives.items()},
    )
    lineage = _write_json(
        heldout.plan_path.parent / "heldout-continuation.json",
        {
            "kind": pilot.HELDOUT_CONTINUATION_KIND,
            "original_control_root": str(original),
            "recovery_control_root": str(recovery),
            "original_runtime_head": "invented" if anomaly == "parent_commit" else original_head,
            "original": originals,
            "limits": {"reader": 2 * size, "judge": 2 * size, "generation": 4 * size},
            "prior_attempts": {"reader": 0, "judge": 0, "generation": 0},
            "prior_machine_payload_access": True,
        },
    )
    if anomaly == "plan":
        heldout.plan_path.write_bytes(heldout.plan_path.read_bytes() + b"\n")
    if anomaly == "ledger":
        heldout.ledger.write_bytes(heldout.ledger.read_bytes() + b"\n")
        heldout.options["expected_exposure_ledger_sha256"] = digest(heldout.ledger)
    if anomaly == "preflight":
        heldout.receipt_path.write_bytes(heldout.receipt_path.read_bytes() + b"\n")
        heldout.options["expected_selected_preflight_sha256"] = digest(heldout.receipt_path)
    harness.files["heldout_continuation"] = lineage
    pin = _pin(lineage)
    manifest = _write_json(
        heldout.source_manifest,
        {"heldout_selection": _pin(heldout.plan_path), "heldout_continuation": pin},
    )
    harness.reviews["source_manifest"] = _pin(manifest)
    for role in ("r1", "r2"):
        review_pin = {} if anomaly == "review_pin" and role == "r2" else pin
        harness.reviews[role] = _pin(
            _write_json(recovery / f"{role}.json", {"heldout_continuation": review_pin})
        )
    if anomaly == "foreign_control":
        foreign = recovery / "elsewhere.json"
        foreign.write_bytes(lineage.read_bytes())
        lineage = foreign
    if anomaly == "claimed":
        _write_json(heldout.output.parent / "continuation-started.json", {"synthetic": True})
    if anomaly != "missing":
        heldout.options.update(
            heldout_continuation=lineage, expected_heldout_continuation_sha256=digest(lineage)
        )
    return ledger


def test_heldout_continuation_reuses_the_original_reservation_and_schedule(
    harness: SimpleNamespace, heldout: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_ledger = _configure_heldout_continuation(harness, heldout, monkeypatch)
    code, output = heldout.launch("continuation", cli=True)
    receipt = _read_json(output / "receipt.json")
    assert code == 0, receipt["errors"]
    assert harness.requests == _heldout_expected_requests(heldout)
    assert heldout.ledger.read_bytes() == original_ledger.read_bytes()
    continuation = receipt["heldout_continuation"]
    size = len(heldout.ids)
    assert continuation["original_runtime_head"] == "fake-heldout-probe"
    assert continuation["new_runtime_head"] == "invented"
    assert continuation["original_exposure_ledger_sha256"] == digest(original_ledger)
    assert continuation["original_selected_preflight_sha256"] == digest(heldout.receipt_path)
    assert continuation["original_heldout_schedule_sha256"] == digest(
        output / "heldout-schedule.json"
    )
    assert continuation["prior_machine_payload_access"] is True
    assert continuation["new_machine_payload_access"] is True
    assert continuation["prior_attempts"] == {"reader": 0, "judge": 0, "generation": 0}
    assert (
        continuation["new_attempts"]
        == continuation["combined_attempts"]
        == {
            "reader": 2 * size,
            "judge": 2 * size,
            "generation": 4 * size,
        }
    )
    assert (output.parent / "continuation-started.json").is_file()
    with pytest.raises(pilot.PreflightError, match="already exists"):
        heldout.launch("second-continuation")
    assert len(harness.requests) == 4 * size


@pytest.mark.parametrize(
    "anomaly",
    (
        "parent_commit",
        "reservation_commit",
        "nonzero",
        "unknown",
        "plan",
        "ledger",
        "preflight",
        "foreign_control",
        "claimed",
        "missing",
        "review_pin",
    ),
)
def test_heldout_continuation_rejects_invalid_lineage_before_corpus_open(
    harness: SimpleNamespace,
    heldout: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    anomaly: str,
) -> None:
    _configure_heldout_continuation(harness, heldout, monkeypatch, anomaly)
    original_open = Path.open

    def block_corpus(path: Path, *args: Any, **kwargs: Any) -> Any:
        assert path != heldout.corpus
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", block_corpus)
    with pytest.raises(ValueError, match="held-out|selected preflight"):
        heldout.launch("invalid-continuation")
    assert not heldout.output.exists()
    assert not harness.requests


def test_heldout_continuation_schedule_drift_stops_before_any_dispatch(
    harness: SimpleNamespace, heldout: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_heldout_continuation(harness, heldout, monkeypatch, "schedule")
    code, output = heldout.launch("changed-schedule", cli=True)
    receipt = _read_json(output / "receipt.json")
    assert code == 1 and receipt["complete"] is False
    assert not (output / "groups").exists()
    assert receipt["generation_attempts"]["total_attempts"] == 0
    assert receipt["heldout_continuation"]["new_machine_payload_access"] is True
    assert not harness.requests


def _configure_partial_heldout_continuation(
    harness: SimpleNamespace,
    heldout: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str | None,
) -> tuple[Path, dict[str, Any], Path]:
    _configure_heldout_continuation(harness, heldout, monkeypatch)
    partial = heldout.plan_path.parents[1]
    destination = partial / "partial-destination"
    first = HELDOUT_ITEMS[0]
    count = len(heldout.groups[first])
    size = len(heldout.ids)
    zero_pin = _pin(harness.files["heldout_continuation"])
    harness.startup_error = pilot.PreflightError(
        "actual Engine configuration differs from prestart audit"
    )
    code, output = heldout.launch("prior-partial", cli=True)
    assert code == 1
    assert len(harness.requests) == 2 * count
    harness.startup_error = None

    monkeypatch.setattr(pilot, "HELDOUT_PRIOR_BASELINE_COUNT", count)
    monkeypatch.setattr(pilot, "HELDOUT_PARTIAL_RUNTIME_HEAD", "invented")
    monkeypatch.setattr(pilot, "HELDOUT_PARTIAL_CONTROL_ROOT", destination)
    monkeypatch.setattr(pilot, "HELDOUT_PARTIAL_ZERO_LINEAGE_SHA256", zero_pin["sha256"])
    partial_rels = {name: prior[0] for name, prior in pilot.HELDOUT_PARTIAL_FILES.items()}
    baseline_rels = {name: prior[0] for name, prior in pilot.HELDOUT_PRIOR_BASELINE_FILES.items()}
    prior_group = output / "groups" / first
    results = _heldout_run(output, first, ARMS[0]) / "results.jsonl"
    summary = results.with_name("summary.json")
    physical = prior_group / "physical-attempts.jsonl"
    if mutation in ("missing_row", "duplicate_row", "failed_row", "manifest"):
        rows = _json_lines(results)
        index = next(pos for pos, row in enumerate(rows) if row["kind"] == "result")
        if mutation == "missing_row":
            rows.pop(index)
        elif mutation == "duplicate_row":
            rows.insert(index, rows[index])
        elif mutation == "failed_row":
            rows[index].update(status="error", error="invented failure")
        else:
            rows[0]["judge"]["prompt_hash"] = "invented-different-judge"
            manifest = _read_json(summary)
            manifest["manifest"]["judge"]["prompt_hash"] = "invented-different-judge"
            _write_json(summary, manifest)
        results.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    if mutation == "unknown_attempt":
        events = _json_lines(physical)
        events[1]["event"] = "unknown"
        physical.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")

    def path_of(name: str) -> Path:
        return (partial / partial_rels[name]).resolve()

    def save(name: str, data: object) -> dict[str, str]:
        path = path_of(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        return _pin(_write_json(path, data))

    group = _read_json(path_of("group_receipt"))
    group["integrity"] = pilot._heldout_group_integrity(prior_group)
    group_pin = save("group_receipt", group)
    prior_manifest = save(
        "source_manifest",
        {
            "source_root": str(partial.parents[2]),
            "heldout_selection": _pin(heldout.plan_path),
            "heldout_continuation": zero_pin,
        },
    )
    prior_commit = save(
        "commit_receipt",
        {
            "kind": "EXACT_REVIEWED_SOURCE_COMMIT",
            "head": "invented",
            "clean": True,
            "source_manifest_sha256": prior_manifest["sha256"],
        },
    )
    prior_pins = save(
        "source_pins",
        {
            "runtime": {"root": str(partial.parents[2]), "head": "invented"},
            "context_protocol": heldout.plan["instruments"]["context_protocol"],
            "inputs": {"heldout_continuation": zero_pin},
        },
    )
    launcher_claim = save(
        "launcher_claim",
        {
            "kind": "HELDOUT_CONTINUATION_LAUNCH_CLAIM",
            "heldout_continuation": zero_pin,
            "new_runtime_head": "invented",
            "original_runtime_head": "fake-heldout-probe",
            "prior_attempts": {"reader": 0, "judge": 0, "generation": 0},
        },
    )
    old_launch_rel, old_launch_sha = pilot.HELDOUT_ORIGINAL_FILES["launch"]
    launch = save(
        "launch",
        {
            "kind": "HELDOUT_FACTUAL_SEALED_CONTINUATION_LAUNCH",
            "original_launch": {
                "path": str(pilot.HELDOUT_ORIGINAL_CONTROL_ROOT / old_launch_rel),
                "sha256": old_launch_sha,
            },
            "heldout_continuation": zero_pin,
            "continuation_launch_claim": launcher_claim,
            "new_exposure_reserved": False,
            "selected_preflight_reexecuted": False,
            "output": str(output),
            "exposure_ledger": _pin(heldout.ledger),
            "selected_preflight": _pin(heldout.receipt_path),
            "selection": _pin(heldout.plan_path),
            "source_pins": prior_pins,
            "reviews": {"source_manifest": prior_manifest, "commit_receipt": prior_commit},
        },
    )
    runner = _read_json(path_of("runner_receipt"))
    runner["groups"][0]["receipt_sha256"] = group_pin["sha256"]
    runner["runtime_binding"]["source_pins_sha256"] = prior_pins["sha256"]
    prior_runner = save("runner_receipt", runner)
    save(
        "terminal",
        {
            "kind": "HELDOUT_FACTUAL_BATCH_TERMINAL",
            "accepted": False,
            "stage": "sealed_runner",
            "failure_type": "ValueError",
            "runner_returncode": 1,
            "launch": launch,
            "runner_receipt": prior_runner,
            "exposure_ledger": _pin(heldout.ledger),
        },
    )
    for name in ("root_audit", "assignment", "reproduction"):
        save(name, {"synthetic": True})
    partial_pins = {name: _pin(path_of(name)) for name in partial_rels}
    baseline_pins = {
        name: _pin((partial / relative).resolve()) for name, relative in baseline_rels.items()
    }
    monkeypatch.setattr(
        pilot,
        "HELDOUT_PARTIAL_FILES",
        {name: (path, partial_pins[name]["sha256"]) for name, path in partial_rels.items()},
    )
    monkeypatch.setattr(
        pilot,
        "HELDOUT_PRIOR_BASELINE_FILES",
        {name: (path, baseline_pins[name]["sha256"]) for name, path in baseline_rels.items()},
    )
    prior_baseline = {
        "item_id": first,
        "arm": ARMS[0],
        "questions": count,
        **baseline_pins,
        "physical_ledger": _pin(physical),
    }
    lineage = {
        "kind": pilot.HELDOUT_PARTIAL_KIND,
        "original_control_root": str(pilot.HELDOUT_ORIGINAL_CONTROL_ROOT),
        "partial_control_root": str(partial),
        "recovery_control_root": str(destination),
        "original_runtime_head": "fake-heldout-probe",
        "partial_runtime_head": "invented",
        "zero_continuation": zero_pin,
        "partial": partial_pins,
        "prior_baseline": prior_baseline,
        "prior_attempts": {"reader": count, "judge": count, "generation": 2 * count},
        "new_limits": {
            "reader": 2 * size - count,
            "judge": 2 * size - count,
            "generation": 4 * size - 2 * count,
        },
        "limits": {"reader": 2 * size, "judge": 2 * size, "generation": 4 * size},
        "prior_machine_payload_access": True,
    }
    if mutation == "over_cap":
        lineage["new_limits"]["reader"] += 1
    if mutation == "swapped":
        lineage["prior_baseline"]["results"] = baseline_pins["summary"]
    for name in ("plan", "ledger", "selected_preflight"):
        copied = destination / partial_rels[name]
        copied.parent.mkdir(parents=True, exist_ok=True)
        copied.write_bytes(path_of(name).read_bytes())
    control = _write_json(destination / "selection/heldout-partial-continuation.json", lineage)
    control_pin = _pin(control)
    plan = destination / partial_rels["plan"]
    harness.files["heldout_plan"] = plan
    del harness.files["heldout_continuation"]
    harness.files["heldout_partial_continuation"] = control
    harness.reviews["source_manifest"] = _pin(
        _write_json(
            destination / "source-manifest.json",
            {"heldout_selection": _pin(plan), "heldout_partial_continuation": control_pin},
        )
    )
    for role in ("r1", "r2"):
        harness.reviews[role] = _pin(
            _write_json(destination / f"{role}.json", {"heldout_partial_continuation": control_pin})
        )
    harness.runtime_head = "invented-recovery"
    harness.requests.clear()
    opts = {
        "heldout_partial_continuation": control,
        "expected_heldout_partial_continuation_sha256": control_pin["sha256"],
        "exposure_ledger": destination / partial_rels["ledger"],
        "expected_exposure_ledger_sha256": partial_pins["ledger"]["sha256"],
        "selected_preflight_receipt": destination / partial_rels["selected_preflight"],
        "expected_selected_preflight_sha256": partial_pins["selected_preflight"]["sha256"],
    }
    return destination / "batch-process/qa", opts, physical


def test_heldout_partial_reuses_baseline_without_replaying_its_calls(
    harness: SimpleNamespace, heldout: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    output, opts, prior_physical = _configure_partial_heldout_continuation(
        harness, heldout, monkeypatch, None
    )
    before = prior_physical.read_bytes()
    code, _ = harness.launch(
        "partial-success",
        protocol_id=binding.HELDOUT_QWEN_PROTOCOL_ID,
        requested_output=output,
        execute_options=opts,
    )
    receipt = _read_json(output / "receipt.json")
    assert code == 0, receipt["errors"]
    first = HELDOUT_ITEMS[0]
    group_ids = heldout.groups[first]
    expected = [
        request
        for request in _heldout_expected_requests(heldout)
        if not (request[0] == ARMS[0] and request[2] in {_question(qid) for qid in group_ids})
    ]
    assert harness.requests == expected
    assert not _heldout_run(output, first, ARMS[0]).exists()
    assert prior_physical.read_bytes() == before
    first_group = output / "groups" / first
    new_physical = _json_lines(first_group / "physical-attempts.jsonl")
    assert len(new_physical) == 4 * len(group_ids)
    assert {event["arm"] for event in new_physical} == {ARMS[1]}
    group_receipt = _read_json(first_group / "receipt.json")
    assert group_receipt["prior_baseline"]["physical_ledger"] == _pin(prior_physical)
    assert group_receipt["arms"][ARMS[0]]["scored"] == len(group_ids)
    assert set(group_receipt["generation_attempts"]["by_arm"]) == {ARMS[1]}
    assert receipt["generation_attempts"]["total_attempts_max"] == len(expected)
    assert receipt["generation_attempts"]["total_attempts"] == len(expected)
    assert receipt["heldout_partial_continuation"]["combined_attempts"]["generation"] == 4 * len(
        heldout.ids
    )
    assert all(arm["scored"] == len(heldout.ids) for arm in receipt["arms"].values())
    with pytest.raises(pilot.PreflightError, match="already exists"):
        harness.launch(
            "partial-replay",
            protocol_id=binding.HELDOUT_QWEN_PROTOCOL_ID,
            requested_output=output,
            execute_options=opts,
        )
    assert harness.requests == expected


@pytest.mark.parametrize(
    "mutation",
    (
        "missing_row",
        "duplicate_row",
        "failed_row",
        "manifest",
        "unknown_attempt",
        "swapped",
        "over_cap",
    ),
)
def test_heldout_partial_rejects_bad_prior_baseline_before_any_new_dispatch(
    harness: SimpleNamespace,
    heldout: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    output, opts, _ = _configure_partial_heldout_continuation(
        harness, heldout, monkeypatch, mutation
    )
    if mutation in ("swapped", "over_cap"):
        with pytest.raises(pilot.PreflightError, match="lineage"):
            harness.launch(
                "partial-invalid",
                protocol_id=binding.HELDOUT_QWEN_PROTOCOL_ID,
                requested_output=output,
                execute_options=opts,
            )
        assert not output.exists()
    else:
        code, _ = harness.launch(
            "partial-invalid",
            protocol_id=binding.HELDOUT_QWEN_PROTOCOL_ID,
            requested_output=output,
            execute_options=opts,
        )
        receipt = _read_json(output / "receipt.json")
        assert code == 1 and receipt["complete"] is False
        assert receipt["generation_attempts"]["total_attempts"] == 0
        assert not (output / "groups").exists()
    assert not harness.requests


@pytest.mark.parametrize("invalid", ("missing", "changed", "duplicate", "replay"))
def test_heldout_seal_rejection_precedes_any_corpus_open(
    harness: SimpleNamespace,
    heldout: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    invalid: str,
) -> None:
    if invalid == "missing":
        heldout.options.pop("exposure_ledger")
    elif invalid == "changed":
        heldout.options["expected_exposure_ledger_sha256"] = "0" * 64
    elif invalid == "replay":
        heldout.output.mkdir()
    else:
        heldout.record_exposure()
        heldout.options["expected_exposure_ledger_sha256"] = digest(heldout.ledger)
    original_open = Path.open

    def reject_corpus_open(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == heldout.corpus:
            pytest.fail("opened the invented corpus before validating the exposure reservation")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", reject_corpus_open)
    with pytest.raises((ValueError, pilot.PreflightError), match="exposure|already exists"):
        heldout.launch("invalid-seal")
    assert harness.roots == harness.resets == harness.requests == []


def test_heldout_frozen_production_scope_and_caps(harness: SimpleNamespace) -> None:
    protocol = binding._qwen_protocol(
        {"context_metadata": _pin(harness.files["context_metadata"])},
        binding.HELDOUT_QWEN_PROTOCOL_ID,
    )
    assert protocol["selected_item_ids"] == list(HELDOUT_ITEMS)
    assert protocol["role_sha256"] == HELDOUT_ROLE_SHA256
    assert protocol["query_policy"] == HELDOUT_POLICY
    assert protocol["category_counts"] == {"cat1": 171, "cat2": 191, "cat3": 64, "cat4": 530}
    assert protocol["arms"] == list(ARMS)
    assert protocol["reader_attempts_max"] == protocol["judge_attempts_max"] == 1912
    assert protocol["generation_attempts_max"] == 3824
    assert "selected_query_ids" not in protocol


@pytest.mark.parametrize(
    "invalid",
    (
        "wrong_role",
        "role_hash",
        "reordered",
        "overlap",
        "missing_item",
        "extra_item",
        "missing_manifest",
        "unreviewed_plan",
        "missing_plan",
        "missing_corpus",
        "changed_corpus",
        "changed_tool",
        "wrong_tool_head",
    ),
)
def test_heldout_rejects_invalid_authorities_before_preflight(
    harness: SimpleNamespace,
    heldout: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    invalid: str,
) -> None:
    match invalid:
        case "wrong_role":
            harness.protocol_overrides["dataset_role"] = "dev"
        case "role_hash":
            monkeypatch.setattr(binding, "HELDOUT_ROLE_SHA256", "0" * 64)
        case "reordered":
            heldout.split["heldout_items"].reverse()
        case "overlap":
            heldout.split["dev_items"].append(HELDOUT_ITEMS[0])
        case "missing_item":
            heldout.split["heldout_items"].pop()
        case "extra_item":
            heldout.split["heldout_items"].append("conv-999")
        case "missing_manifest":
            harness.reviews.clear()
        case "unreviewed_plan":
            harness.reviews["source_manifest"] = _pin(_write_json(heldout.source_manifest, {}))
        case "missing_plan":
            harness.files.pop("heldout_plan")
        case "missing_corpus":
            heldout.corpus.unlink()
        case "changed_corpus":
            heldout.corpus.write_text("[]\n", encoding="utf-8")
        case "changed_tool":
            heldout.tool_files["module"].write_text("Different invented module\n", encoding="utf-8")
        case "wrong_tool_head":
            heldout.plan["selected_preflight_tree"]["head"] = "0" * 40
    if invalid in {"reordered", "overlap", "missing_item", "extra_item"}:
        _write_json(heldout.split_path, heldout.split)
        monkeypatch.setattr(binding, "HELDOUT_SPLIT_SHA256", digest(heldout.split_path))
        heldout.plan["split"] = _pin(heldout.split_path)
    if invalid in {"reordered", "overlap", "missing_item", "extra_item", "wrong_tool_head"}:
        _write_json(heldout.plan_path, heldout.plan)
        _write_json(heldout.source_manifest, {"heldout_selection": _pin(heldout.plan_path)})
        harness.reviews["source_manifest"] = _pin(heldout.source_manifest)
        heldout.ledger.unlink()
        heldout.record_exposure()
        heldout.options["expected_exposure_ledger_sha256"] = digest(heldout.ledger)
    with pytest.raises((ValueError, KeyError, FileNotFoundError, pilot.PreflightError)):
        heldout.launch("bad-authority")
    assert harness.roots == harness.resets == harness.requests == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("protocol_id", binding.BOUNDED_QWEN_PROTOCOL_ID),
        ("selected_item_ids", [*HELDOUT_ITEMS[1:], CONVERSATIONS[0]]),
        ("selected_query_ids", ["invented-selector-must-not-be-accepted"]),
        ("query_policy", {"categories": [1, 2, 3, 4, 5], "repair_evidence": False}),
        ("query_policy", {"categories": [1, 2, 3, 4], "repair_evidence": True}),
        ("arms", ["substituted-arm", pilot.PROFILE_NAME]),
        ("arms", list(reversed(ARMS))),
        ("reader_judge_model", "qwen:invented"),
        ("reader_judge_digest", "0" * 64),
        ("reader_prompt_sha256", "0" * 64),
        ("judge_prompt_id", "memspine/rubric"),
        ("judge_prompt_sha256", "0" * 64),
        ("max_output_tokens", 513),
        ("request_timeout_s", 121),
        ("concurrency", 2),
        ("retries", 1),
        ("generation_attempts_max", 3825),
        ("budget_tokens", 4097),
        ("paid_api_calls", 1),
        ("engine_generation_calls", 1),
    ],
    ids=(
        "protocol",
        "dev-id",
        "manual-selector",
        "category5",
        "repair",
        "substituted-arm",
        "arm-order",
        "model",
        "digest",
        "reader-prompt",
        "judge-route",
        "judge-prompt",
        "output-cap",
        "timeout",
        "concurrency",
        "retries",
        "generation-cap",
        "evidence-cap",
        "paid",
        "engine-generation",
    ),
)
def test_heldout_rejects_protocol_drift_before_preflight(
    harness: SimpleNamespace, heldout: SimpleNamespace, field: str, value: Any
) -> None:
    harness.protocol_overrides[field] = value
    with pytest.raises((ValueError, KeyError, pilot.PreflightError)):
        heldout.launch("bad-protocol")
    assert harness.roots == harness.resets == harness.requests == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("role", "dev"),
        ("item_count", 5),
        ("item_count", 6.0),
        ("item_ids_sha256", "0" * 64),
        ("data_sha256", "0" * 64),
        ("protocol_file_sha256", "0" * 64),
        ("status", "incorrect status"),
    ],
    ids=("role", "count", "count-type", "role-hash", "corpus-hash", "protocol-hash", "status"),
)
def test_heldout_rejects_a_rehashed_but_invalid_preflight_receipt(
    harness: SimpleNamespace,
    heldout: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: Any,
) -> None:
    from memspine_evals import datasets

    def unexpected_adapter(*_: Any, **__: Any) -> None:
        pytest.fail("built the adapter before validating the selected preflight receipt")

    monkeypatch.setattr(datasets, "LoCoMoDataset", unexpected_adapter)
    path = _write_json(heldout.receipt_path, {**heldout.receipt, field: value})
    heldout.options["expected_selected_preflight_sha256"] = digest(path)
    with pytest.raises((ValueError, pilot.PreflightError), match="preflight"):
        heldout.launch("bad-receipt")
    assert harness.roots == harness.resets == harness.requests == []


@pytest.mark.parametrize("invalid", ("missing", "wrong_hash", "duplicate_key"))
def test_heldout_requires_the_exact_preflight_receipt_file(
    harness: SimpleNamespace, heldout: SimpleNamespace, invalid: str
) -> None:
    if invalid == "missing":
        heldout.options.pop("selected_preflight_receipt")
    elif invalid == "wrong_hash":
        heldout.options["expected_selected_preflight_sha256"] = "0" * 64
    else:
        body = heldout.receipt_path.read_text(encoding="utf-8")
        heldout.receipt_path.write_text('{"role":"heldout",' + body[1:], encoding="utf-8")
        heldout.options["expected_selected_preflight_sha256"] = digest(heldout.receipt_path)
    with pytest.raises((ValueError, pilot.PreflightError)):
        heldout.launch("bad-receipt-file")
    assert harness.roots == harness.resets == harness.requests == []


def test_heldout_refuses_the_memory_only_continuation(
    harness: SimpleNamespace, heldout: SimpleNamespace
) -> None:
    with pytest.raises(pilot.PreflightError, match="requires both arms"):
        heldout.launch("memory-only", memory_only=True)
    assert harness.roots == harness.resets == harness.requests == []


@pytest.mark.parametrize(
    "invalid",
    ("missing", "extra", "reordered", "dev", "category5", "missing_query", "repair", "revision"),
)
def test_heldout_validates_the_complete_adapter_role_before_any_reader(
    harness: SimpleNamespace,
    heldout: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    invalid: str,
) -> None:
    from memspine_evals import datasets
    from memspine_evals.contracts import EvalItem

    class AlteredAdapter(datasets.LoCoMoDataset):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            if invalid == "repair":
                self.repair_evidence = True
            if invalid == "revision":
                self.revision_id = "invented-different-revision"

        def items(self) -> Iterator[EvalItem]:
            *prefix, penultimate, tail = super().items()
            yield from prefix
            if invalid == "reordered":
                yield tail
                yield penultimate
                return
            yield penultimate
            if invalid == "missing":
                return
            if invalid == "dev":
                yield replace(tail, item_id=CONVERSATIONS[0])
                return
            if invalid in {"category5", "missing_query"}:
                query, *remaining = tail.queries
                if invalid == "category5":
                    query = replace(query, type_label="cat5", meta={**query.meta, "category": 5})
                    remaining.insert(0, query)
                yield replace(tail, queries=tuple(remaining))
                return
            yield tail
            if invalid == "extra":
                yield replace(tail, item_id="conv-999")

    monkeypatch.setattr(datasets, "LoCoMoDataset", AlteredAdapter)
    code, output = heldout.launch("bad-adapter")
    assert code == 1
    assert _read_json(output / "receipt.json")["complete"] is False
    assert harness.resets == harness.requests == []


@pytest.mark.parametrize("invalid", ("reader_prompt", "reader_model", "judge_prompt", "routed"))
def test_heldout_rejects_constructed_instrument_drift_before_any_reader(
    harness: SimpleNamespace,
    heldout: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    invalid: str,
) -> None:
    from memspine_evals import experiments, judge, readers

    if invalid.startswith("reader_"):
        original = readers.OpenAICompatReader

        def changed_reader(**kwargs: Any) -> Any:
            if invalid == "reader_model":
                kwargs["model"] = "qwen:invented"
            reader = original(**kwargs)
            if invalid == "reader_prompt":
                reader.prompt += " Invented drift."
            return reader

        monkeypatch.setattr(readers, "OpenAICompatReader", changed_reader)
    elif invalid == "judge_prompt":
        original_init = judge.LLMJudge.__init__

        def changed_judge(self: Any, *args: Any, **kwargs: Any) -> None:
            original_init(self, *args, **kwargs)
            self.prompt += " Invented drift."

        monkeypatch.setattr(judge.LLMJudge, "__init__", changed_judge)
    else:
        monkeypatch.setattr(
            judge,
            "LLMJudge",
            lambda chat, model, _scale: experiments.build_judge(
                experiments.C01Config(judge_prompt="rubric"), chat, model
            ),
        )

    code, output = heldout.launch("bad-instrument")
    assert code == 1
    assert _read_json(output / "receipt.json")["complete"] is False
    assert harness.resets == harness.requests == []


@pytest.mark.parametrize("failed_role", ("reader", "judge"))
def test_heldout_stops_the_full_role_after_an_unknown_attempt(
    harness: SimpleNamespace, heldout: SimpleNamespace, failed_role: str
) -> None:
    earlier, stopped, *later = HELDOUT_ITEMS
    failed_arm = pilot.PROFILE_NAME
    harness.answer_limit_query = heldout.groups[stopped][0]
    spent = 4 * len(heldout.groups[earlier]) + 2 * len(heldout.groups[stopped]) + 2
    spent += 1 if failed_role == "reader" else 2
    harness.timeout_at = spent
    code, output = heldout.launch("timeout")
    assert code == 1
    assert harness.requests == _heldout_expected_requests(heldout)[:spent]
    assert harness.requests[-1] == (failed_arm, failed_role, _question(heldout.groups[stopped][1]))
    assert [(arm, item) for _, arm, item in harness.resets] == [
        (arm, item) for item in (earlier, stopped) for arm in ARMS
    ]
    receipt = _read_json(output / "receipt.json")
    assert receipt["complete"] is False
    assert [group["status"] for group in receipt["groups"]] == [
        "complete",
        "failed",
        *(["unattempted"] * len(later)),
    ]
    attempts = receipt["generation_attempts"]
    assert attempts["total_attempts"] == spent
    assert attempts["total_attempts_max"] == 4 * len(heldout.ids)
    failed = attempts["by_arm"][failed_arm][failed_role]
    assert failed["attempted"] == failed["completed"] + 1
    assert failed["errors"] == failed["unknown_outcome"] == 1
    assert (
        sum(
            role["unknown_outcome"]
            for roles in attempts["by_arm"].values()
            for role in roles.values()
        )
        == 1
    )
    for arm in ARMS:
        account = receipt["arms"][arm]
        assert account["selected"] == len(heldout.ids)
        assert [question["query_id"] for question in account["questions"]] == heldout.ids
        run = _heldout_run(output, earlier, arm)
        rows = [row for row in _json_lines(run / "results.jsonl") if row["kind"] == "result"]
        assert [f"{row['item_id']}/{row['query_id']}" for row in rows] == heldout.groups[earlier]
        assert all(row["score"] == 1.0 and row["status"] == "completed" for row in rows)
    run = _heldout_run(output, stopped, failed_arm)
    rows = [row for row in _json_lines(run / "results.jsonl") if row["kind"] == "result"]
    assert [f"{row['item_id']}/{row['query_id']}" for row in rows] == heldout.groups[stopped]
    assert [row["status"] for row in rows] == ["truncated", "error", "unattempted", "unattempted"]
    assert rows[0]["score"] == 0.0
    assert "ReadTimeout" in rows[1]["error"]
    journal = _json_lines(output / "groups" / stopped / "physical-attempts.jsonl")
    reserved, unknown = journal[-2:]
    assert reserved == {
        "event": "reserved",
        "arm": failed_arm,
        "role": failed_role,
        "attempt": 2,
        "query_id": heldout.groups[stopped][1],
    }
    assert unknown == {**reserved, "event": "unknown", "known_usage": False}
    for item in later:
        assert all(not _heldout_run(output, item, arm).exists() for arm in ARMS)


@pytest.mark.parametrize("invalid", ("manifest", "row", "journal"))
def test_heldout_stops_before_the_next_arm_when_group_evidence_is_invalid(
    harness: SimpleNamespace,
    heldout: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    invalid: str,
) -> None:
    from memspine_evals import runner

    item = HELDOUT_ITEMS[0]
    run_matrix = runner.run_matrix

    async def corrupt_before_arm_transition(
        *args: Any, reader_judge_factory: Any, **kwargs: Any
    ) -> Any:
        arm_calls = 0

        def alter_finished_stream() -> Any:
            nonlocal arm_calls
            arm_calls += 1
            if arm_calls == 2:
                path = _heldout_run(heldout.output, item, pilot.BASELINE) / "results.jsonl"
                if invalid == "journal":
                    path = heldout.output / "groups" / item / "physical-attempts.jsonl"
                rows = _json_lines(path)
                if invalid == "manifest":
                    assert rows.pop(0)["kind"] == "manifest"
                elif invalid == "row":
                    rows[1]["type_label"] = "cat5"
                else:
                    assert rows.pop()["event"] == "resolved"
                path.write_text(
                    "".join(json.dumps(row) + "\n" for row in rows),
                    encoding="utf-8",
                )
            return reader_judge_factory()

        return await run_matrix(*args, reader_judge_factory=alter_finished_stream, **kwargs)

    monkeypatch.setattr(runner, "run_matrix", corrupt_before_arm_transition)
    code, output = heldout.launch("corrupt-evidence")
    assert code == 1
    spent = 2 * len(heldout.groups[item])
    assert harness.requests == _heldout_expected_requests(heldout)[:spent]
    assert harness.resets == [(output / "groups" / item, pilot.BASELINE, item)]
    receipt = _read_json(output / "receipt.json")
    assert receipt["generation_attempts"]["total_attempts"] == spent
    assert receipt["complete"] is False
    assert [group["status"] for group in receipt["groups"]] == ["failed", *["unattempted"] * 5]
    assert (output / "groups" / item / "receipt.json").is_file()


@pytest.mark.parametrize(
    "changed,completed_groups",
    [
        ("results", 1),
        ("receipt", 1),
        ("extra_artifact", 1),
        ("results", 2),
        ("results", len(HELDOUT_ITEMS)),
    ],
    ids=("results", "receipt", "extra-artifact", "older-group", "final-group"),
)
def test_heldout_stops_when_completed_group_evidence_changes(
    harness: SimpleNamespace,
    heldout: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    changed: str,
    completed_groups: int,
) -> None:
    measured = HELDOUT_ITEMS[:completed_groups]
    later = HELDOUT_ITEMS[completed_groups:]
    changed_item = measured[-1] if not later else measured[0]
    write_receipt = pilot._write_heldout_json
    group_dir = heldout.output / "groups"
    paths = {group_dir / item / "receipt.json": item for item in measured}
    trigger = group_dir / measured[-1] / "receipt.json"
    changed_receipt = group_dir / changed_item / "receipt.json"
    count = sum(len(heldout.groups[item]) for item in measured)
    original_pins = {}

    def change_after_pin(path: Path, body: dict[str, Any]) -> str:
        recorded = write_receipt(path, body)
        if path in paths:
            assert body["complete"] is True
            original_pins[paths[path]] = recorded
        if path != trigger:
            return recorded
        assert len(harness.requests) == 4 * count
        if changed == "extra_artifact":
            (changed_receipt.parent / "diagnostics" / "unexpected.txt").write_text(
                "Invented unexpected artifact", encoding="utf-8"
            )
            return recorded
        target = changed_receipt
        expected_hash = original_pins[changed_item]
        if changed == "results":
            target = _heldout_run(heldout.output, changed_item, pilot.BASELINE) / "results.jsonl"
            expected_hash = _read_json(changed_receipt)["integrity"][
                target.relative_to(changed_receipt.parent).as_posix()
            ]
        assert digest(target) == expected_hash
        target.write_bytes(target.read_bytes() + b"\n")
        assert digest(target) != expected_hash
        return recorded

    monkeypatch.setattr(pilot, "_write_heldout_json", change_after_pin)
    code, output = heldout.launch("prior-evidence-changed")
    receipt = _read_json(output / "receipt.json")
    assert code == 1
    assert receipt["complete"] is False
    assert "heldout_prior_group_evidence_changed" in receipt["errors"]
    assert original_pins == {
        group["item_id"]: group["receipt_sha256"] for group in receipt["groups"][:completed_groups]
    }
    assert [(group["item_id"], group["status"]) for group in receipt["groups"]] == [
        *((item, "complete") for item in measured),
        *((item, "unattempted") for item in later),
    ]
    assert harness.requests == _heldout_expected_requests(heldout)[: 4 * count]
    assert harness.resets == [(group_dir / item, arm, item) for item in measured for arm in ARMS]
    assert all(not (output / "groups" / item).exists() for item in later)
    attempts = receipt["generation_attempts"]
    assert attempts["total_attempts"] == 4 * count
    assert attempts["total_attempts_max"] == 4 * len(heldout.ids)
    for arm in ARMS:
        account = receipt["arms"][arm]
        assert account["selected"] == len(heldout.ids)
        assert account["scored"] == count
        assert account["unattempted"] == len(heldout.ids) - count
        for role in ("reader", "judge"):
            role_calls = attempts["by_arm"][arm][role]
            assert role_calls["attempted"] == role_calls["completed"] == count
            assert role_calls["errors"] == role_calls["unknown_outcome"] == 0
