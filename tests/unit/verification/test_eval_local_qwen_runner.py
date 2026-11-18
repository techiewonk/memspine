"""Invented controls for the selected local Qwen QA launcher; no model is used."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts/verification"))
import eval_local_qwen_runner as pilot
from eval_runtime_binding import ImportAuditError
from temporal_compat.evidence import EvidenceError


def test_import_failure_keeps_structured_module_paths_without_exception_text() -> None:
    error = EvidenceError(
        "DIALOGUE-SECRET must never enter receipt",
        diagnostic={
            "reason": "hash_or_inventory_mismatch",
            "modules": [{"name": "memspine.invented", "path": "src/memspine/invented.py"}],
        },
    )
    detail = pilot._import_failure_detail(error, "post_imports")
    assert detail["phase"] == "post_imports"
    assert detail["audit"]["modules"] == [
        {"name": "memspine.invented", "path": "src/memspine/invented.py"}
    ]
    assert "DIALOGUE-SECRET" not in json.dumps(detail)


@pytest.mark.parametrize("delegated", [False, True])
def test_failed_pilot_receipt_retains_import_audit_without_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delegated: bool
) -> None:
    candidate = tmp_path / "candidate"
    source = candidate / "src/memspine"
    source.mkdir(parents=True)
    (candidate / "evals/memspine_evals").mkdir(parents=True)
    results = candidate / "tests/verification-results"
    results.mkdir(parents=True)
    fixture = candidate / "fixture.json"
    fixture.write_text("{}")
    dev = candidate / "invented-dev.json"
    dev.write_text("[]")
    pins = candidate / "pins.json"
    pins.write_text("{}")
    snapshot = tmp_path / "cache/hub/models/snapshots/rev"
    snapshot.mkdir(parents=True)

    class Binding:
        runtime_root = candidate
        harness_root = candidate
        evaluation_source = candidate / "evals/memspine_evals"
        runtime_inventory_sha256 = "invented-inventory"
        harness_inventory_sha256 = "invented-inventory"
        context_protocol = _Binding({}).context_protocol
        cache = {"snapshot": str(snapshot)}
        inputs = {"fixture": {"path": str(fixture)}}

        def check_inputs(self) -> None:
            return None

        def identity(self) -> dict[str, str]:
            return {"source": "invented"}

    binding = Binding()
    monkeypatch.delitem(sys.modules, "memspine", raising=False)
    monkeypatch.delitem(sys.modules, "memspine_evals", raising=False)
    monkeypatch.setattr(pilot, "load_runtime_binding", lambda *a, **kw: binding)
    monkeypatch.setattr(pilot, "check_stage", lambda *a, **kw: source)
    monkeypatch.setattr(pilot, "check_interpreter", lambda *a, **kw: {"path": "invented"})
    monkeypatch.setattr(pilot, "validate_selection", lambda *a, **kw: dev)
    monkeypatch.setattr(
        pilot, "check_fixture", lambda *a, **kw: {"arm": pilot.PROFILE_NAME, "profile": object()}
    )
    monkeypatch.setattr(pilot, "inventory", lambda *a, **kw: {})
    monkeypatch.setattr(pilot, "inventory_digest", lambda *a, **kw: "invented-inventory")
    monkeypatch.setattr(pilot.subprocess, "check_output", lambda *a, **kw: "")
    monkeypatch.setattr(pilot, "assert_offline_environment", lambda *a, **kw: None)
    monkeypatch.setattr(pilot, "config_env_pin", lambda *a, **kw: "invented-env")
    monkeypatch.setattr(pilot, "local_server_pin", lambda *a, **kw: {"model": "invented"})
    monkeypatch.setattr(pilot, "build_memory_overlay", lambda *a, **kw: {})

    def fake_preflight(*args: Any) -> dict[str, Any]:
        output = args[4]
        output.write_text("{}")
        return {
            "config_environment_sha256": "invented-env",
            "config": {"effective_config_sha256": "invented-config"},
            "cache": {"files": {}},
        }

    async def fake_run(*args: Any) -> dict[str, Any]:
        return {"derivation": {"ready": True}}

    def reject_imports(*args: Any) -> dict[str, str]:
        if delegated:
            raise ImportAuditError(
                "DIALOGUE-SECRET omitted",
                reason="wrong_origin",
                name="memspine_evals.z_invented_shadow",
                origin="<relative __file__>",
            )
        raise EvidenceError(
            "DIALOGUE-SECRET omitted",
            diagnostic={
                "reason": "hash_or_inventory_mismatch",
                "modules": [{"name": "memspine.invented", "path": "src/memspine/invented.py"}],
            },
        )

    monkeypatch.setattr(pilot, "preflight", fake_preflight)
    monkeypatch.setattr(pilot, "run_selected_qa", fake_run)
    monkeypatch.setattr(
        pilot, "_assert_eval_origins", lambda *a, **kw: {} if delegated else reject_imports()
    )
    monkeypatch.setattr(
        pilot, "check_import_origins", reject_imports if delegated else lambda *a, **kw: {}
    )
    if delegated:
        for index in range(70):
            monkeypatch.setitem(
                sys.modules,
                f"memspine_evals.a{index:03d}",
                SimpleNamespace(__file__=str(candidate / f"a{index:03d}.py")),
            )
        monkeypatch.setitem(
            sys.modules,
            "memspine_evals.z_invented_shadow",
            SimpleNamespace(__file__="DIALOGUE-SECRET.py"),
        )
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
        monkeypatch.setenv(key, os.environ.get(key, ""))
    old_path = list(sys.path)
    old_tempdir = tempfile.tempdir
    old_dont_write = sys.dont_write_bytecode
    try:
        receipt = pilot.execute(
            pins,
            expected_pins_sha256="invented",
            expected_head="invented",
            expected_inventory_sha256="invented",
            expected_bridge_sha256="invented",
            output=results / "trial",
        )
    finally:
        sys.path[:] = old_path
        tempfile.tempdir = old_tempdir
        sys.dont_write_bytecode = old_dont_write
    assert receipt["complete"] is False
    assert (
        f"import_validation_failed:{'ImportAuditError' if delegated else 'EvidenceError'}"
        in receipt["errors"]
    )
    assert receipt["import_failures"][0]["audit"]["modules"] == (
        [{"name": "memspine_evals.z_invented_shadow", "origin": "<relative __file__>"}]
        if delegated
        else [{"name": "memspine.invented", "path": "src/memspine/invented.py"}]
    )
    if delegated:
        assert receipt["import_failures"][0]["loaded_owned_modules_truncated"] is True
        assert len(receipt["import_failures"][0]["loaded_owned_modules"]) == 64
        assert all(
            row["name"] != "memspine_evals.z_invented_shadow"
            for row in receipt["import_failures"][0]["loaded_owned_modules"]
        )
    disk = (results / "trial/receipt.json").read_text()
    assert ("memspine_evals.z_invented_shadow" if delegated else "memspine.invented") in disk
    assert "DIALOGUE-SECRET" not in disk


class _Binding:
    def __init__(self, files: dict[str, Path]) -> None:
        self.inputs = {
            name: {"path": str(path), "sha256": name + "-pin"} for name, path in files.items()
        }
        self.context_protocol = {
            "protocol_id": "conv26-local-qwen-cpu-qa",
            "budget_tokens": 4096,
            "top_k": 10,
            "seed": 11,
            "selected_item_ids": ["conv-26"],
            "selected_query_ids": list(pilot.SELECTED),
            "qa_mode": True,
            "arms": [pilot.BASELINE, pilot.PROFILE_NAME],
            "reader_judge_model": pilot.MODEL,
            "reader_judge_digest": "invented-digest",
            "reader_judge_endpoint": pilot.ENDPOINT,
            "reasoning_effort": "none",
            "max_output_tokens": 512,
            "reader_attempts_max": 16,
            "judge_attempts_max": 16,
            "generation_attempts_max": 32,
            "loaded_context_length": 16384,
        }
        self.checked = 0

    def check_inputs(self) -> None:
        self.checked += 1


def test_attempts_share_both_arms_and_retain_unknown_outcomes() -> None:
    ledger = pilot.SharedAttemptLedger()
    for arm in (pilot.BASELINE, pilot.PROFILE_NAME):
        for _ in range(8):
            ledger.reserve(arm, "reader")
            ledger.resolved(arm, "reader", known_usage=True)
            ledger.reserve(arm, "judge")
            ledger.resolved(arm, "judge", known_usage=False)
        for role in ("reader", "judge"):
            with pytest.raises(RuntimeError, match="attempt limit"):
                ledger.reserve(arm, role)
    assert ledger.receipt()["total_attempts"] == 32
    assert ledger.receipt()["by_arm"][pilot.BASELINE]["reader"]["attempted"] == 8
    assert ledger.receipt()["by_arm"][pilot.PROFILE_NAME]["judge"]["unknown_usage"] == 8


def test_failed_reader_request_is_charged_once_without_retry() -> None:
    calls: list[str] = []

    class Reader:
        reader_id = "fake"
        model = "invented"
        prompt = "invented"
        guard = None

        async def answer(
            self, question: str, context: str, question_date: str | None = None
        ) -> Any:
            calls.append(question)
            raise TimeoutError("invented timeout")

        def describe(self) -> dict[str, str]:
            return {}

    ledger = pilot.SharedAttemptLedger(selected_count=1)
    reader = pilot.CappedReader(Reader(), ledger, pilot.BASELINE)
    with pytest.raises(TimeoutError):
        asyncio.run(reader.answer("q", "c"))
    with pytest.raises(RuntimeError, match="attempt limit"):
        asyncio.run(reader.answer("q-again", "c"))
    assert calls == ["q"]
    assert ledger.receipt()["reader_attempts"] == 1
    assert ledger.receipt()["by_arm"][pilot.BASELINE]["reader"]["unknown_outcome"] == 1
    assert ledger.receipt()["by_arm"][pilot.BASELINE]["reader"]["unknown_usage"] == 1


def test_successful_reader_usage_is_known_and_judge_failure_is_charged() -> None:
    class Reader:
        reader_id = "fake"
        model = "invented"
        prompt = "invented"
        guard = None

        async def answer(self, *args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(model_calls=1, prompt_tokens=10, completion_tokens=2)

        def describe(self) -> dict[str, str]:
            return {}

    class Judge:
        spec = SimpleNamespace(judge_id="fake")

        async def score(self, *args: Any) -> Any:
            raise TimeoutError("invented judge timeout")

    ledger = pilot.SharedAttemptLedger()
    asyncio.run(pilot.CappedReader(Reader(), ledger, pilot.PROFILE_NAME).answer("q", "c"))
    with pytest.raises(TimeoutError):
        asyncio.run(pilot.CappedJudge(Judge(), ledger, pilot.PROFILE_NAME).score("q", "a", "g"))
    counts = ledger.receipt()["by_arm"][pilot.PROFILE_NAME]
    assert counts["reader"]["known_usage"] == 1
    assert counts["reader"]["unknown_usage"] == 0
    assert counts["judge"]["errors"] == 1
    assert counts["judge"]["unknown_usage"] == 1
    assert counts["judge"]["unknown_outcome"] == 1
    assert ledger.receipt()["total_attempts"] == 2


def test_judge_skips_missing_gold_without_spend() -> None:
    class Judge:
        spec = SimpleNamespace(judge_id="fake")

        async def score(self, question: str, answer: str, gold: str | None) -> Any:
            return SimpleNamespace(model_calls=0)

    ledger = pilot.SharedAttemptLedger()
    asyncio.run(pilot.CappedJudge(Judge(), ledger, pilot.BASELINE).score("q", "a", None))
    assert ledger.receipt()["total_attempts"] == 0


def test_selection_uses_original_pinned_projection_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {
        name: tmp_path / name
        for name in (
            "dev_json",
            "projection_manifest",
            "query_ids",
            "projection_receipt",
            "selected_query_ids",
        )
    }
    for path in files.values():
        path.write_text("{}", encoding="utf-8")
    files["selected_query_ids"].write_text(
        json.dumps({"query_ids": list(pilot.SELECTED)}), encoding="utf-8"
    )
    binding = _Binding(files)
    observed: dict[str, Any] = {}

    def validate(*args: Any, **kwargs: Any) -> list[str]:
        observed.update(kwargs)
        return list(pilot.SELECTED) + [f"conv-26/1-{index}" for index in range(144)]

    monkeypatch.setattr(pilot, "_validate_dev_projection", validate)
    assert pilot.validate_selection(binding) == files["dev_json"].resolve()
    assert observed["approved_receipt_path"] == files["projection_receipt"].resolve()
    assert observed["approved_receipt_sha256"] == "projection_receipt-pin"
    assert binding.checked == 1


def test_selection_rejects_cap_or_query_drift(tmp_path: Path) -> None:
    selected = tmp_path / "selected.json"
    selected.write_text(json.dumps({"query_ids": list(pilot.SELECTED)}))
    binding = _Binding({"selected_query_ids": selected})
    binding.context_protocol["max_output_tokens"] = 4096
    with pytest.raises(pilot.PreflightError, match="protocol differs"):
        pilot.validate_selection(binding)


def test_local_server_requires_live_digest_and_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    metadata = tmp_path / "context.json"
    metadata.write_text(
        json.dumps({"loaded_digest": "invented-digest", "loaded_context_length": 16384})
    )
    binding = _Binding({"context_metadata": metadata})
    seen: list[str] = []

    class Response:
        def __init__(self, body: dict[str, Any]) -> None:
            self.body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self.body

    class Client:
        def __init__(self, **kwargs: Any) -> None:
            assert kwargs == {"timeout": 10.0, "follow_redirects": False, "trust_env": False}

        def __enter__(self) -> Client:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def get(self, url: str) -> Response:
            seen.append(url)
            context = 16384 if getattr(self, "valid_context", True) else 8192
            return Response(
                {
                    "models": [
                        {
                            "name": pilot.MODEL,
                            "digest": "invented-digest",
                            "context_length": context,
                        }
                    ]
                }
            )

    monkeypatch.setitem(__import__("sys").modules, "httpx", SimpleNamespace(Client=Client))
    assert pilot.local_server_pin(binding)["loaded_context_length"] == 16384
    assert seen == ["http://127.0.0.1:11434/api/tags", "http://127.0.0.1:11434/api/ps"]
    Client.valid_context = False
    with pytest.raises(pilot.PreflightError, match="live"):
        pilot.local_server_pin(binding)


def test_local_metadata_uses_direct_httpx_pool_under_invented_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    metadata = tmp_path / "context.json"
    metadata.write_text(
        json.dumps({"loaded_digest": "invented-digest", "loaded_context_length": 16384})
    )
    binding = _Binding({"context_metadata": metadata})
    routes: list[str] = []

    def fake_get(self: httpx.Client, url: str) -> httpx.Response:
        routes.append(type(self._transport_for_url(httpx.URL(url))._pool).__name__)
        return httpx.Response(
            200,
            json={
                "models": [
                    {"name": pilot.MODEL, "digest": "invented-digest", "context_length": 16384}
                ]
            },
            request=httpx.Request("GET", url),
        )

    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:5432")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.setattr(httpx.Client, "get", fake_get)
    with patch("httpx._utils.getproxies", return_value={"http": "http://proxy.invalid:5432"}):
        assert pilot.local_server_pin(binding)["loaded_context_length"] == 16384
    assert routes == ["ConnectionPool", "ConnectionPool"]


def test_build_abort_keeps_eight_question_denominator(tmp_path: Path) -> None:
    accounts = pilot.account_selected(tmp_path)
    for row in accounts.values():
        assert row["selected"] == 8
        assert row["attempted"] == 0
        assert row["unattempted"] == 8
        assert row["completed"] == 0
        assert row["truncated"] == row["finished"] == 0
        assert row["scored"] == 0
        assert row["quality"]["state"] == "unavailable"
        assert row["quality"]["score_mean"] is None
        assert len(row["questions"]) == 8
        assert all(
            not q["raw_result_present"] and q["error_present"] is None for q in row["questions"]
        )


def test_duplicate_result_is_not_a_success(tmp_path: Path) -> None:
    path = tmp_path / "runs" / f"{pilot.RUN_ID}--{pilot.BASELINE}"
    path.mkdir(parents=True)
    item = {"kind": "result", "item_id": "conv-26", "query_id": "0-0", "status": "completed"}
    (path / "results.jsonl").write_text(json.dumps(item) + "\n" + json.dumps(item) + "\n")
    accounts = pilot.account_selected(tmp_path)
    assert "foreign_or_duplicate_result" in accounts[pilot.BASELINE]["integrity_errors"]
    with pytest.raises(pilot.PreflightError):
        pilot.validate_success(tmp_path, accounts)


def test_no_gold_is_completed_but_not_scored(tmp_path: Path) -> None:
    path = tmp_path / "runs" / f"{pilot.RUN_ID}--{pilot.BASELINE}"
    path.mkdir(parents=True)
    rows = [
        {
            "kind": "result",
            "item_id": "conv-26",
            "query_id": f"0-{index}",
            "status": "completed",
            "answer_truncated": False,
            "context_truncated": False,
            "error": None,
            "gold": None if index == 0 else "invented gold",
            "score": 0.0 if index == 0 else 1.0,
        }
        for index in range(8)
    ]
    (path / "results.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
    )
    (path / "summary.json").write_text(
        json.dumps(
            {
                "aborted": False,
                "summary": {
                    "n_queries": 8,
                    "n_errors": 0,
                    "n_scheduled": 8,
                    "failure_score": 0.0,
                    "score_mean": 0.875,
                    "score_mean_measured": 0.875,
                },
            }
        ),
        encoding="utf-8",
    )
    row = pilot.account_selected(tmp_path)[pilot.BASELINE]
    assert row["completed"] == row["finished"] == 8
    assert row["truncated"] == 0
    assert row["scored"] == 7
    assert row["quality"]["score_mean"] == 1.0
    assert row["quality"]["score_mean_measured"] == 1.0
    assert row["questions"][0]["scored"] is False


@pytest.mark.parametrize("status", ["error", "unattempted"])
def test_unfinished_row_has_unavailable_quality(tmp_path: Path, status: str) -> None:
    path = tmp_path / "runs" / f"{pilot.RUN_ID}--{pilot.BASELINE}"
    path.mkdir(parents=True)
    row = {
        "kind": "result",
        "item_id": "conv-26",
        "query_id": "0-0",
        "status": status,
        "answer_truncated": False,
        "context_truncated": False,
        "error": "invented failure" if status == "error" else None,
        "gold": "invented gold",
        "score": 0.0,
    }
    (path / "results.jsonl").write_text(json.dumps(row) + "\n")
    (path / "summary.json").write_text(
        json.dumps(
            {
                "aborted": False,
                "summary": {
                    "n_queries": 0,
                    "n_errors": int(status == "error"),
                    "n_unattempted": int(status == "unattempted"),
                    "n_truncated": 0,
                    "n_scheduled": 1,
                    "failure_score": 0.0,
                    "score_mean": 0.0,
                },
            }
        )
    )
    result = pilot.account_selected(tmp_path)[pilot.BASELINE]
    assert result["attempted"] == result["query_errors"] == int(status == "error")
    assert result["unattempted"] == 8 - result["attempted"]
    assert result["completed"] == result["truncated"] == result["finished"] == result["scored"] == 0
    assert result["questions"][0]["error_present"] is (status == "error")
    assert result["quality"]["state"] == "unavailable"
    assert result["quality"]["score_mean"] is None
