"""Run the pinned LoCoMo DEV factual retrieval pilot with a derivation barrier.

The runner reuses the accepted Stage dataset, systems, scorer and EvalRunner.
It does not run during author verification; Root executes only after review.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import math
import os
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

from eval_derivation_snapshot import capture_namespace_snapshot, safe_flush_metadata
from eval_memory_preflight import (
    ARM,
    STAGE_INVENTORY_SHA256,
    MemoryProfile,
    PreflightError,
    audit_effective_config,
    check_fixture,
    check_import_origins,
    check_interpreter,
    check_stage,
    config_env_pin,
    require_derivation_complete,
    resolve_audited_config,
    sha256_file,
)
from eval_memory_preflight import (
    run as preflight,
)
from eval_runtime_binding import EvalRuntimeBinding, load_runtime_binding
from temporal_compat.common import inventory, inventory_digest

DEV_IDS = ("conv-26", "conv-30", "conv-41", "conv-42")
RUN_ID = "locomo-dev-memory-conv26-factual-20261117"
EVIDENCE = Path(__file__).resolve().parents[2] / "tests/verification-results/rm145-pin-r1-20261117"
PROJECTION_MANIFEST_SHA256 = "ccf5099921277574a3a9382595e1478cfb3067ced4269a956fe797d513b74485"
DEV_JSON_SHA256 = "a9963ed5f9b6197c9795101a9a8201a1b24b8f2a0ca1d41f2155db9a548231d0"
FACTUAL_QUERY_IDS_SHA256 = "d1beb29414b30b178b648908e7c722eb8e3e8d43de6a3d434930aa420f48025a"
PROJECTION_RECEIPT_SHA256 = "1ca2e1611cda71060eeec81dd17867c20c9ae482754e4a869dd40a2651255739"
PROJECTION_RECEIPT = (
    EVIDENCE / "eval-e2-locomo-execution-20261117-01/projection-command/receipt.json"
)


def checked_system_class[BaseT](
    base: type[BaseT],
    deposit_type: type[Any],
    context_type: type[Any],
    profile: MemoryProfile = MemoryProfile.BGE,
) -> type[BaseT]:
    """Add a public Engine completion barrier to an unchanged adapter class."""

    class Checked(base):  # type: ignore[valid-type, misc]
        def __init__(
            self,
            *args: Any,
            derivation_timeout_s: float = 120.0,
            scratch_root: Path | None = None,
            diagnostic_output: Path | None = None,
            snapshot_output: Path | None = None,
            diagnostic_pins: Mapping[str, Any] | None = None,
            **kwargs: Any,
        ) -> None:
            super().__init__(*args, **kwargs)
            if not math.isfinite(derivation_timeout_s) or derivation_timeout_s <= 0:
                raise PreflightError("positive derivation deadline required")
            if profile not in (MemoryProfile.BGE, MemoryProfile.LOCAL_QWEN_CPU_F32):
                raise PreflightError("unknown memory profile")
            self._profile = profile
            self._accepted_message_ids: list[str] = []
            self._derivation_complete = False
            self._derivation_timeout_s = derivation_timeout_s
            self.derivation_receipt: dict[str, Any] | None = None
            self._scratch_root = scratch_root
            self._diagnostic_output = diagnostic_output
            self._snapshot_output = snapshot_output
            self._diagnostic_pins = dict(diagnostic_pins or {})
            self.effective_config_receipt: dict[str, Any] | None = None
            self.prestart_config_receipt: dict[str, Any] | None = None
            self._record_ids: set[str] = set()
            self._message_records: dict[str, str] = {}
            self.final_flush_metadata: dict[str, Any] | None = None

        async def _build_engine(self) -> Any:
            if self._scratch_root is None:
                raise PreflightError("run-owned storage root is missing")
            scratch = self._scratch_root.resolve(strict=True)
            planned_path = scratch / "memspine-eval-prestart" / "memspine.db"
            env_pin = config_env_pin(os.environ)
            planned = resolve_audited_config(self.config, planned_path, os.environ, self._profile)
            self.prestart_config_receipt = audit_effective_config(
                planned, store_path=planned_path, overlay=self.config, profile=self._profile
            )
            if config_env_pin(os.environ) != env_pin:
                raise PreflightError("configuration environment drifted before Engine startup")
            engine = await super()._build_engine()
            try:
                if config_env_pin(os.environ) != env_pin:
                    raise PreflightError("configuration environment drifted during Engine startup")
                path = Path(engine.config.storage.records.settings["path"]).resolve()
                if (
                    not path.is_relative_to(scratch)
                    or path.name != "memspine.db"
                    or not path.parent.name.startswith("memspine-eval-")
                ):
                    raise PreflightError("actual Engine store escaped the run-owned scratch root")
                actual = engine.config.model_dump(mode="json")
                actual["storage"]["records"]["settings"]["path"] = str(planned_path)
                if actual != planned:
                    raise PreflightError("actual Engine configuration differs from prestart audit")
                self.effective_config_receipt = audit_effective_config(
                    engine.config.model_dump(mode="json"),
                    store_path=path,
                    overlay=self.config,
                    store_must_be_absent=False,
                    profile=self._profile,
                )
            except BaseException:
                try:
                    await engine.stop()
                except BaseException:
                    pass  # Preserve the original audit failure.
                self._engine = None
                try:
                    await super().close()  # Remove the adapter's fresh file-backed store.
                except BaseException:
                    pass
                raise
            return engine

        async def reset(self, item_id: str) -> Any:
            self._accepted_message_ids = []
            self._record_ids = set()
            self._message_records = {}
            self._derivation_complete = False
            self.derivation_receipt = None
            self.prestart_config_receipt = None
            self.effective_config_receipt = None
            self.final_flush_metadata = None
            return await super().reset(item_id)

        async def insert(self, turn: Any) -> Any:
            result = await super().insert(turn)
            turn_id = turn.turn_id
            if not isinstance(turn_id, str) or not turn_id or turn_id in self._accepted_message_ids:
                raise PreflightError("accepted turn ID missing or duplicated")
            if (
                type(result) is not deposit_type
                or type(result.n_records) is not int
                or result.n_records != 1
                or len(result.record_ids) != 1
                or not isinstance(result.record_ids[0], str)
                or not result.record_ids[0]
                or result.record_ids[0] in self._record_ids
                or getattr(self, "_origin", {}).get(result.record_ids[0]) != turn_id
                or result.meta.get("n_quarantined", 0) != 0
                or result.meta.get("cost_observable") is False
                or type(result.model_calls) is not int
                or result.model_calls != 0
            ):
                raise PreflightError("deposit did not prove one observable applied record for turn")
            self._accepted_message_ids.append(turn_id)
            self._record_ids.add(result.record_ids[0])
            self._message_records[turn_id] = result.record_ids[0]
            return result

        async def build(self) -> Any:
            deadline = (
                asyncio.get_running_loop().time() + self._derivation_timeout_s
                if self._profile is MemoryProfile.LOCAL_QWEN_CPU_F32
                else None
            )
            try:
                result = (
                    await super().build(completion_deadline=deadline)
                    if deadline is not None
                    else await super().build()
                )
            except Exception as exc:
                if self._snapshot_output is not None:
                    engine = getattr(self, "_engine", None)
                    observed = (
                        await self._take_snapshot(engine)
                        if engine is not None
                        else {"state": "unavailable", "final_flush": {"state": "unavailable"}}
                    )
                    self._write_snapshot(None, observed, type(exc).__name__, phase="adapter_build")
                raise
            if (
                type(result) is not deposit_type
                or result.meta.get("cost_observable") is False
                or type(result.model_calls) is not int
                or result.model_calls != 0
            ):
                raise PreflightError("build cost or application accounting is incomplete")
            self.final_flush_metadata = safe_flush_metadata(result.meta.get("window_extract"))
            engine = getattr(self, "_engine", None)
            if engine is None:
                raise PreflightError("accepted adapter has no Engine for derivation status")
            if len(self._record_ids) != len(self._accepted_message_ids):
                raise PreflightError("applied record identities differ from accepted turn IDs")
            before = await self._take_snapshot(engine) if self._snapshot_output else None
            if self._profile is MemoryProfile.LOCAL_QWEN_CPU_F32 and (
                "frontier_pending" in self.final_flush_metadata
            ):
                if self._snapshot_output is not None:
                    self._write_snapshot(
                        before,
                        before if before is not None else {"state": "unavailable"},
                        "PreflightError",
                        phase="final_flush_frontier",
                    )
                raise PreflightError("final window frontier remains pending")
            remaining = (
                deadline - asyncio.get_running_loop().time()
                if deadline is not None
                else self._derivation_timeout_s
            )
            if remaining <= 0:
                if self._snapshot_output is not None:
                    self._write_snapshot(
                        before,
                        before if before is not None else {"state": "unavailable"},
                        "PreflightError",
                        phase="completion_deadline",
                    )
                raise PreflightError("completion deadline expired before public wait")
            try:
                sink = self._write_derivation_diagnostic if self._diagnostic_output else None
                if deadline is None:
                    self.derivation_receipt = await require_derivation_complete(
                        engine, self._accepted_message_ids, self.namespace, remaining, sink
                    )
                else:
                    self.derivation_receipt = await require_derivation_complete(
                        engine,
                        self._accepted_message_ids,
                        self.namespace,
                        remaining,
                        sink,
                        completion_deadline=deadline,
                    )
            except Exception as exc:
                if self._snapshot_output is not None:
                    after = await self._take_snapshot(engine)
                    self._write_snapshot(before, after, type(exc).__name__)
                raise
            if self._snapshot_output is not None:
                after = await self._take_snapshot(engine)
                expired = deadline is not None and asyncio.get_running_loop().time() >= deadline
                self._write_snapshot(before, after, "TimeoutError" if expired else None)
                if (before is not None and "observation_error_class" in before) or (
                    "observation_error_class" in after
                ):
                    raise PreflightError("derivation metadata snapshot incomplete")
                if expired:
                    raise PreflightError("completion deadline expired after public status")
            if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                raise PreflightError("completion deadline expired before memory queries")
            self._derivation_complete = True
            return result

        async def _take_snapshot(self, engine: Any) -> dict[str, Any]:
            try:
                return await capture_namespace_snapshot(
                    engine,
                    self.namespace,
                    self._message_records,
                    self.final_flush_metadata,
                )
            except Exception as exc:
                return {
                    "kind": "LOCOMO_DERIVATION_NAMESPACE_SNAPSHOT_V1",
                    "non_atomic": True,
                    "observation_error_class": type(exc).__name__,
                }

        def _write_snapshot(
            self,
            before: dict[str, Any] | None,
            after: dict[str, Any],
            failure_class: str | None,
            *,
            phase: str = "public_wait",
        ) -> None:
            target = self._snapshot_output
            if target is None:
                raise PreflightError("derivation snapshot output was not configured")
            parent = target.parent.resolve(strict=True)
            if target.exists() or target.resolve().parent != parent:
                raise PreflightError("derivation snapshot output must be fresh and contained")
            payload = {
                "kind": "LOCOMO_DERIVATION_SNAPSHOT_PAIR_V1",
                "non_atomic": True,
                "before_public_wait": before,
                "after_public_wait": after,
                "public_wait_failure_class": failure_class if phase == "public_wait" else None,
                "build_failure_class": failure_class if phase != "public_wait" else None,
                "phase": phase,
            }
            with target.open("x", encoding="utf-8") as stream:
                json.dump(payload, stream, indent=2, sort_keys=True)
                stream.write("\n")

        def _write_derivation_diagnostic(self, observation: dict[str, Any]) -> None:
            target = self._diagnostic_output
            if target is None:
                raise PreflightError("derivation diagnostic output was not configured")
            parent = target.parent.resolve(strict=True)
            if target.exists() or target.resolve().parent != parent:
                raise PreflightError("derivation diagnostic output must be fresh and contained")
            payload = {
                **observation,
                "accepted_message_ids": list(self._accepted_message_ids),
                "applied_record_count": len(self._record_ids),
                "pins": self._diagnostic_pins,
                "prestart_config": self.prestart_config_receipt,
                "effective_config": self.effective_config_receipt,
                "runtime_config_environment_sha256": config_env_pin(os.environ),
            }
            with target.open("x", encoding="utf-8") as stream:
                json.dump(payload, stream, indent=2, sort_keys=True)
                stream.write("\n")

        async def query(self, text: str, budget_tokens: int, top_k: int) -> Any:
            if not self._derivation_complete:
                raise PreflightError("query refused before exact-message derivation completion")
            context = await super().query(text, budget_tokens, top_k)
            if (
                type(context) is not context_type
                or context.meta.get("cost_observable") is False
                or type(context.meta.get("model_calls", 0)) is not int
                or context.meta.get("model_calls", 0) != 0
                or bool(context.meta.get("engine_llm"))
            ):
                raise PreflightError("query cost accounting is incomplete or generative")
            return context

    Checked.__name__ = "DerivationCheckedMemspineSystem"
    return Checked


def _validate_dev_projection(
    dev_json: Path,
    manifest_path: Path,
    query_ids_path: Path,
    *,
    approved_manifest_sha256: str,
    approved_dev_sha256: str,
    approved_query_ids_sha256: str,
    approved_receipt_path: Path,
    approved_receipt_sha256: str,
    all_factual_ids: bool = False,
) -> list[str]:
    if (
        sha256_file(manifest_path)[1] != approved_manifest_sha256
        or sha256_file(dev_json)[1] != approved_dev_sha256
        or sha256_file(query_ids_path)[1] != approved_query_ids_sha256
        or sha256_file(approved_receipt_path)[1] != approved_receipt_sha256
    ):
        raise PreflightError("DEV projection differs from independently approved bytes")
    receipt = json.loads(approved_receipt_path.read_text(encoding="utf-8"))
    if (
        receipt.get("actual_terminal_exit") != 0
        or receipt.get("source_unchanged") is not True
        or receipt.get("interpreter_unchanged") is not True
        or receipt.get("projection_manifest_sha256") != approved_manifest_sha256
    ):
        raise PreflightError("approved DEV projection execution receipt is incomplete")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (
        manifest.get("kind") != "E2_LOCOMO_DEV_RAW_PROJECTION"
        or manifest.get("role") != "dev"
        or manifest.get("dev_ids") != list(DEV_IDS)
        or manifest.get("stage_head") != "9853459fe267213cbf19e9799cab9a1a5720082a"
        or manifest.get("projection_sha256") != approved_dev_sha256
        or manifest.get("source_sha256_before_after")
        != "79fa87e90f04081343b8c8debecb80a9a6842b76a7aa537dc9fdf651ea698ff4"
        or manifest.get("split_file_sha256")
        != "44b53bf0d4b58ac08ff2e3046b94171fc8da1962f5630196541e3b4959f760ae"
        or [row.get("sample_id") for row in manifest.get("selected_raw_spans", [])] != list(DEV_IDS)
        or manifest.get("category_counts")
        != {"cat1": 111, "cat2": 130, "cat3": 32, "cat4": 311, "cat5": 173}
        or manifest.get("query_id_file_sha256", {}).get(query_ids_path.name)
        != approved_query_ids_sha256
    ):
        raise PreflightError("DEV projection source, role, partition or hash differs")
    ids = json.loads(query_ids_path.read_text(encoding="utf-8"))["query_ids"]
    if (
        not isinstance(ids, list)
        or len(ids) != 584
        or any(not isinstance(value, str) for value in ids)
        or len(set(ids)) != 584
    ):
        raise PreflightError("DEV factual query IDs are incomplete or duplicate")
    if any(not x.startswith(tuple(f"{sample}/" for sample in DEV_IDS)) for x in ids):
        raise PreflightError("factual query IDs contain a foreign sample")
    selected = [value for value in ids if value.startswith("conv-26/")]
    if not selected:
        raise PreflightError("conv-26 factual query selection is empty")
    return ids if all_factual_ids else selected


def validate_dev_projection(dev_json: Path, manifest_path: Path, query_ids_path: Path) -> list[str]:
    """Accept only the independently reviewed E2 DEV projection and factual IDs."""
    return _validate_dev_projection(
        dev_json,
        manifest_path,
        query_ids_path,
        approved_manifest_sha256=PROJECTION_MANIFEST_SHA256,
        approved_dev_sha256=DEV_JSON_SHA256,
        approved_query_ids_sha256=FACTUAL_QUERY_IDS_SHA256,
        approved_receipt_path=PROJECTION_RECEIPT,
        approved_receipt_sha256=PROJECTION_RECEIPT_SHA256,
    )


def validate_arm_outputs(out: Path, expected: Sequence[str]) -> dict[str, Any]:
    """Reconcile actual result rows with disk and stream summaries, including failure denominators."""

    def zero(label: str, value: object) -> None:
        if type(value) is not int or value != 0:
            raise PreflightError(f"unexpected or malformed inference count {label}: {value!r}")

    expected_dirs = {f"{RUN_ID}--{arm}" for arm in ("verbatim-bm25", ARM)}
    if {path.name for path in out.iterdir() if path.is_dir()} != expected_dirs:
        raise PreflightError("missing or extra memory pilot arms")
    receipts: dict[str, Any] = {}
    for arm in ("verbatim-bm25", ARM):
        directory = out / f"{RUN_ID}--{arm}"
        disk = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
        stream: list[dict[str, Any]] = [
            json.loads(line)
            for line in (directory / "results.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        if [row.get("kind") for row in stream] != [
            "manifest",
            *("result" for _ in expected),
            "summary",
            "cost",
        ]:
            raise PreflightError(f"result stream incomplete for {arm}")
        manifest = stream[0]
        rows = stream[1:-2]
        stream_summary = stream[-2]
        cost = stream[-1]
        run_id = f"{RUN_ID}--{arm}"
        if manifest.get("run_id") != run_id or stream_summary.get("run_id") != run_id:
            raise PreflightError(f"run identity differs for {arm}")
        if disk.get("summary") != {k: v for k, v in stream_summary.items() if k != "kind"}:
            raise PreflightError(f"conflicting stream and disk summary accounting for {arm}")
        expected_manifest = deepcopy(manifest)
        expected_manifest.pop("kind")
        expected_manifest["identity"]["cost"] = {k: v for k, v in cost.items() if k != "kind"}
        if disk.get("manifest") != expected_manifest:
            raise PreflightError(f"conflicting stream and disk manifest/cost for {arm}")
        observed = [f"{row['item_id']}/{row['query_id']}" for row in rows]
        if len(observed) != len(set(observed)) or set(observed) != set(expected):
            raise PreflightError(f"result identities incomplete for {arm}")
        statuses = Counter(row.get("status") for row in rows)
        if statuses != {"completed": len(expected)} or any(
            row.get("error") is not None for row in rows
        ):
            raise PreflightError(f"failed, unattempted or generative result for {arm}")
        for row in rows:
            zero(f"{arm}/{row['query_id']}/model_calls", row.get("model_calls"))
            if (
                row.get("run_id") != run_id
                or row.get("system_id") != arm
                or row.get("protocol_id") != manifest["protocol"]["protocol_id"]
                or row.get("dataset_revision") != manifest["dataset"]["revision_id"]
                or row.get("seed") != 11
                or row.get("meta", {}).get("cost_observable") is False
                or bool(row.get("meta", {}).get("engine_llm"))
                or bool(row.get("meta", {}).get("engine_prompts"))
            ):
                raise PreflightError(f"row provenance or cost observability incomplete for {arm}")
        summary = disk["summary"]
        if (
            disk.get("aborted") is not False
            or summary.get("n_queries") != len(expected)
            or summary.get("n_scheduled") != len(expected)
            or any(summary.get(key) != 0 for key in ("n_errors", "n_unattempted", "n_truncated"))
            or summary.get("cost_accounting_complete") is not True
            or summary.get("stages", {}).get("complete") is not True
            or summary.get("cost_usd") != 0
        ):
            raise PreflightError(f"terminal summary incomplete for {arm}")
        for key in ("model_calls", "judge_model_calls", "loop_model_calls"):
            zero(f"{arm}/{key}", summary.get(key) if key == "model_calls" else disk.get(key))
        stages = summary["stages"]
        if set(stages) != {"R", "C", "G", "D", "K", "complete"}:
            raise PreflightError(f"missing stage accounting for {arm}")
        for name in ("R", "C", "G", "D", "K"):
            zero(f"{arm}/stage.{name}.calls", stages[name].get("calls"))
            if stages[name].get("cost_usd") != 0:
                raise PreflightError(f"stage spend differs for {arm}")
        spend = disk.get("spend", {})
        zero(f"{arm}/spend.calls", spend.get("calls"))
        zero(f"{arm}/spend.engine_calls", spend.get("engine_calls"))
        if spend.get("usd") != 0 or spend.get("services_usd") != 0:
            raise PreflightError(f"paid spend present for {arm}")
        if disk.get("engine_llm_usage") != {} or disk.get("engine_prompt_usage") != {}:
            raise PreflightError(f"engine LLM usage present for {arm}")
        rerank = disk.get("rerank", {})
        zero(f"{arm}/rerank.calls", rerank.get("calls"))
        zero(f"{arm}/rerank.failures", rerank.get("failures"))
        if rerank.get("configured") is not False or rerank.get("mode") not in (None, "off"):
            raise PreflightError(f"reranker ablation differs for {arm}")
        if "embedding_calls" not in cost or "rerank_calls" not in cost:
            raise PreflightError(f"missing local inference observations for {arm}")
        embedding_calls = cost["embedding_calls"]
        if embedding_calls is not None and (
            type(embedding_calls) is not int or embedding_calls < 0
        ):
            raise PreflightError(f"malformed local embedding count for {arm}")
        rerank_calls = cost["rerank_calls"]
        if rerank_calls is not None:
            zero(f"{arm}/cost.rerank_calls", rerank_calls)
        if (
            manifest["system"]["system_id"] != arm
            or manifest["protocol"]["budget_tokens"] != 4096
            or manifest["protocol"]["top_k"] != 10
            or manifest["protocol"]["seed"] != 11
            or manifest["protocol"]["protocol_id"] != "c0-1-retrieval-only"
            or manifest["dataset"]["content_sha256"] != DEV_JSON_SHA256
            or manifest["limits"]["max_model_calls"] != 0
            or manifest["reader"]["makes_model_calls"] is not False
            or manifest["judge"]["makes_model_calls"] is not False
            or manifest["labels"]["dataset_role"] != "dev"
        ):
            raise PreflightError(f"arm manifest differs from declared protocol: {arm}")
        receipts[arm] = {
            "n_queries": len(expected),
            "n_errors": 0,
            "generative_model_calls": 0,
            "local_embedding_calls": embedding_calls,
            "local_embedding_calls_observed": embedding_calls is not None,
            "local_rerank_calls": rerank_calls,
            "summary_sha256": sha256_file(directory / "summary.json")[1],
        }
    return receipts


def _assert_eval_origins(
    eval_source: Path, binding: EvalRuntimeBinding | None = None
) -> dict[str, str]:
    origins: dict[str, str] = {}
    for name, module in sorted(sys.modules.items()):
        if name != "memspine_evals" and not name.startswith("memspine_evals."):
            continue
        origin = getattr(module, "__file__", None)
        if origin is None:
            raise PreflightError(f"evaluation import has no origin: {name}")
        try:
            path = Path(origin).resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise PreflightError(f"evaluation import missing: {name}") from exc
        if not path.is_relative_to(eval_source):
            raise PreflightError(f"foreign evaluation import: {name}")
        if binding is not None:
            rel = path.relative_to(binding.harness_root).as_posix()
            if (
                rel not in binding.harness_inventory
                or sha256_file(path)[1] != binding.harness_inventory[rel]["sha256"]
            ):
                raise PreflightError(f"unreviewed evaluation import: {name}")
        origins[name] = str(path)
    if not origins:
        raise PreflightError("Stage evaluation package was not imported")
    return origins


async def _execute(
    stage_root: Path,
    dev_json: Path,
    selected: Sequence[str],
    overlay: Mapping[str, Any],
    out: Path,
    diagnostic_output: Path,
    diagnostic_pins: Mapping[str, Any],
) -> dict[str, Any]:
    datasets = importlib.import_module("memspine_evals.datasets")
    provenance = importlib.import_module("memspine_evals.provenance")
    runner = importlib.import_module("memspine_evals.runner")
    screen = importlib.import_module("memspine_evals.screen")
    systems = importlib.import_module("memspine_evals.systems")
    memory = importlib.import_module("memspine_evals.systems.memspine_system")
    contracts = importlib.import_module("memspine_evals.contracts")

    dataset = datasets.LoCoMoDataset(dev_json, revision_id="auto", categories=(1, 2, 3, 4))
    items = list(dataset.items())
    if [item.item_id for item in items] != list(DEV_IDS):
        raise PreflightError("Stage adapter changed DEV item order or identities")
    first_ids = [f"{items[0].item_id}/{q.query_id}" for q in items[0].queries]
    if first_ids != list(selected):
        raise PreflightError("Stage adapter changed conv-26 factual query order or identities")
    checked = checked_system_class(
        memory.MemspineSystem, contracts.DepositResult, contracts.RetrievedContext
    )
    system = checked(
        template="base",
        config=overlay,
        system_id=ARM,
        read_mode="replay",
        build_sleep=False,
        batch_turns=1,
        inspect=False,
        scratch_root=out.parent / "scratch",
        diagnostic_output=diagnostic_output,
        snapshot_output=diagnostic_output.with_name("conv-26-frontier-snapshot.json"),
        diagnostic_pins=diagnostic_pins,
    )
    protocol = provenance.RunProtocol(
        protocol_id="c0-1-retrieval-only",
        budget_tokens=4096,
        top_k=10,
        seed=11,
        notes="LoCoMo DEV conv-26 factual; local BGE; reranker ablation; completed derivation required",
    )
    config = runner.RunConfig(
        run_id=RUN_ID,
        protocol=protocol,
        out_dir=out,
        max_items=1,
        max_model_calls=0,
        expect_model_calls=False,
        retrieval_only=True,
        labels={
            "arm": ARM,
            "dataset_role": "dev",
            "categories": [1, 2, 3, 4],
            "reader": "skipped",
            "reranker_ablation": True,
        },
        extra_limits={"item_ids": ["conv-26"], "query_ids_n": len(selected)},
    )
    await runner.run_matrix(
        dataset,
        [systems.VerbatimSystem(), system],
        screen.SkippedReader(),
        screen.SkippedJudge(),
        config,
    )
    if system.derivation_receipt is None or system.effective_config_receipt is None:
        raise PreflightError("memory arm lacks effective config or derivation evidence")
    return {
        "derivation": system.derivation_receipt,
        "effective_config": system.effective_config_receipt,
    }


def failed_run_accounting(out: Path, selected: Sequence[str]) -> dict[str, Any]:
    """Count selected identities independently of a runner's aborted schedule."""
    expected = set(selected)
    accounting: dict[str, Any] = {}
    for arm in ("verbatim-bm25", ARM):
        directory = out / f"{RUN_ID}--{arm}"
        results = directory / "results.jsonl"
        summary_path = directory / "summary.json"
        observed: dict[str, str] = {}
        integrity_errors: list[str] = []
        if results.is_file():
            try:
                for line in results.read_text(encoding="utf-8").splitlines():
                    row = json.loads(line)
                    if row.get("kind") != "result":
                        continue
                    query = f"{row.get('item_id')}/{row.get('query_id')}"
                    if query not in expected or query in observed:
                        integrity_errors.append("foreign or duplicate result identity")
                    else:
                        observed[query] = row.get("status", "unknown")
            except (OSError, ValueError, TypeError):
                integrity_errors.append("result stream unreadable")
        summary: dict[str, Any] | None = None
        if summary_path.is_file():
            try:
                summary = json.loads(summary_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                integrity_errors.append("disk summary unreadable")
        attempted = sum(state != "unattempted" for state in observed.values())
        errors = sum(state == "error" for state in observed.values())
        accounting[arm] = {
            "selected": len(selected),
            "attempted": attempted,
            "completed": sum(state == "completed" for state in observed.values()),
            "query_errors": errors,
            "unattempted": len(selected) - attempted,
            "runner_scheduled": (
                summary.get("summary", {}).get("n_scheduled") if summary is not None else None
            ),
            "runner_aborted": summary.get("aborted") if summary is not None else None,
            "runner_abort_reason": (
                summary.get("abort_reason")
                if summary is not None
                and isinstance(summary.get("abort_reason"), str)
                and summary.get("abort_reason") == "PreflightError"
                else None
                if summary is None or summary.get("abort_reason") is None
                else "<other>"
            ),
            "build_error": int(
                arm == ARM
                and summary is not None
                and summary.get("aborted") is True
                and summary.get("summary", {}).get("n_scheduled") == 0
            ),
            "integrity_errors": integrity_errors,
        }
    return accounting


def execute(
    stage_root: Path,
    fixture: Path,
    snapshot: Path,
    dev_json: Path,
    manifest: Path,
    query_ids: Path,
    output: Path,
    binding: EvalRuntimeBinding | None = None,
) -> dict[str, Any]:
    if binding is not None:
        binding.check_inputs()
        declared = {
            "fixture": fixture,
            "dev_json": dev_json,
            "projection_manifest": manifest,
            "query_ids": query_ids,
        }
        if any(
            path.resolve(strict=True) != Path(binding.inputs[name]["path"]).resolve(strict=True)
            for name, path in declared.items()
        ):
            raise PreflightError("evaluation inputs differ from runtime binding")
    interpreter_before = (
        check_interpreter() if binding is None else check_interpreter(binding=binding)
    )
    approved_fixture = (
        check_fixture(fixture) if binding is None else check_fixture(fixture, binding)
    )
    source = check_stage(stage_root) if binding is None else check_stage(stage_root, binding)
    if "memspine_evals" in sys.modules:
        raise PreflightError("evaluation package imported before Stage source selection")
    eval_source = (
        binding.evaluation_source
        if binding is not None
        else (stage_root / "evals/memspine_evals").resolve(strict=True)
    )
    if binding is not None and (
        subprocess.check_output(
            ["git", "-C", str(binding.harness_root), "rev-parse", "HEAD"], text=True
        ).strip()
        != binding.harness_head
        or subprocess.check_output(
            ["git", "-C", str(binding.harness_root), "status", "--porcelain"], text=True
        ).strip()
        or inventory_digest(inventory(binding.harness_root)) != binding.harness_inventory_sha256
    ):
        raise PreflightError("evaluation harness changed before startup")
    ids = validate_dev_projection(dev_json, manifest, query_ids)
    root = output.resolve()
    if root.exists() or not root.is_relative_to(EVIDENCE.resolve(strict=True)):
        raise PreflightError("run output already exists")
    root.mkdir(parents=True)
    scratch = root / "scratch"
    scratch.mkdir()
    for key in ("TEMP", "TMP", "TMPDIR", "XDG_CACHE_HOME"):
        os.environ[key] = str(scratch)
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["HF_HUB_CACHE"] = str(snapshot.resolve(strict=True).parents[2])
    os.environ["HF_HOME"] = str(snapshot.resolve(strict=True).parents[3])
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    sys.dont_write_bytecode = True
    tempfile.tempdir = str(scratch)
    before = inventory(stage_root)
    expected_inventory = (
        binding.runtime_inventory_sha256 if binding is not None else STAGE_INVENTORY_SHA256
    )
    if inventory_digest(before) != expected_inventory:
        raise PreflightError("Stage raw source inventory differs from accepted pin")
    harness_before = inventory(binding.harness_root) if binding is not None else before
    status_before = subprocess.check_output(
        ["git", "-C", str(stage_root), "status", "--porcelain"], text=True
    )
    if status_before.strip():
        raise PreflightError("Stage worktree is not clean")
    errors: list[str] = []
    preflight_receipt: dict[str, Any] | None = None
    arms: dict[str, Any] | None = None
    execution_receipt: dict[str, Any] | None = None
    imports: dict[str, dict[str, dict[str, str]]] | None = None
    phase = "preflight"
    try:
        preflight_receipt = (
            preflight(stage_root, fixture, snapshot, root, root / "preflight.json")
            if binding is None
            else preflight(stage_root, fixture, snapshot, root, root / "preflight.json", binding)
        )
        phase = "run"
        sys.path.insert(0, str(source.parent))
        sys.path.insert(0, str(binding.harness_root / "evals" if binding else stage_root / "evals"))
        overlay = approved_fixture["overlay"]
        diagnostic_dir = root / "diagnostics"
        diagnostic_dir.mkdir()
        execution_receipt = asyncio.run(
            _execute(
                stage_root,
                dev_json,
                ids,
                overlay,
                root / "runs",
                diagnostic_dir / "conv-26-derivation.json",
                {
                    "preflight_sha256": sha256_file(root / "preflight.json")[1],
                    "config_environment_sha256": preflight_receipt["config_environment_sha256"],
                    "effective_config_sha256": preflight_receipt["config"][
                        "effective_config_sha256"
                    ],
                    "cache_file_sha256": {
                        name: value["sha256"]
                        for name, value in preflight_receipt["cache"]["files"].items()
                    },
                },
            )
        )
        runtime_imports = (
            check_import_origins(source)
            if binding is None
            else check_import_origins(source, binding)
        )
        eval_imports = (
            _assert_eval_origins(eval_source)
            if binding is None
            else _assert_eval_origins(eval_source, binding)
        )
        imports = {
            "runtime": {
                name: {"path": path, "sha256": sha256_file(Path(path))[1]}
                for name, path in runtime_imports.items()
            },
            "evaluation": {
                name: {"path": path, "sha256": sha256_file(Path(path))[1]}
                for name, path in eval_imports.items()
            },
        }
        phase = "validation"
        arms = validate_arm_outputs(root / "runs", ids)
        if validate_dev_projection(dev_json, manifest, query_ids) != ids:
            raise PreflightError("DEV projection identities changed during run")
        check_fixture(fixture) if binding is None else check_fixture(fixture, binding)
    except BaseException as exc:
        errors.append(f"{phase}_failed:{type(exc).__name__}")
    try:
        runtime_imports = (
            (
                check_import_origins(source)
                if binding is None
                else check_import_origins(source, binding)
            )
            if "memspine.config.loader" in sys.modules
            else {}
        )
        eval_imports = (
            (
                _assert_eval_origins(eval_source)
                if binding is None
                else _assert_eval_origins(eval_source, binding)
            )
            if "memspine_evals" in sys.modules
            else {}
        )
        imports = {
            "runtime": {
                name: {"path": path, "sha256": sha256_file(Path(path))[1]}
                for name, path in runtime_imports.items()
            },
            "evaluation": {
                name: {"path": path, "sha256": sha256_file(Path(path))[1]}
                for name, path in eval_imports.items()
            },
        }
    except BaseException as exc:
        errors.append(f"post_imports_failed:{type(exc).__name__}")
    try:
        after = inventory(stage_root)
        status_after = subprocess.check_output(
            ["git", "-C", str(stage_root), "status", "--porcelain"], text=True
        )
        if before != after or inventory_digest(after) != expected_inventory or status_after.strip():
            errors.append("source_changed_during_memory_pilot")
        check_stage(stage_root) if binding is None else check_stage(stage_root, binding)
    except BaseException as exc:
        errors.append(f"runtime_postcheck_failed:{type(exc).__name__}")
    try:
        if binding is not None and (
            harness_before != inventory(binding.harness_root)
            or binding.harness_inventory_sha256 != inventory_digest(inventory(binding.harness_root))
            or subprocess.check_output(
                ["git", "-C", str(binding.harness_root), "rev-parse", "HEAD"], text=True
            ).strip()
            != binding.harness_head
            or subprocess.check_output(
                ["git", "-C", str(binding.harness_root), "status", "--porcelain"], text=True
            ).strip()
        ):
            errors.append("harness_head_or_clean_changed_during_memory_pilot")
    except BaseException as exc:
        errors.append(f"harness_postcheck_failed:{type(exc).__name__}")
    try:
        if preflight_receipt is not None and (
            config_env_pin(os.environ) != preflight_receipt["config_environment_sha256"]
        ):
            errors.append("configuration_environment_changed_during_memory_pilot")
    except BaseException as exc:
        errors.append(f"configuration_postcheck_failed:{type(exc).__name__}")
    try:
        check_interpreter() if binding is None else check_interpreter(binding=binding)
    except BaseException as exc:
        errors.append(f"interpreter_postcheck_failed:{type(exc).__name__}")
    try:
        check_fixture(fixture) if binding is None else check_fixture(fixture, binding)
        if binding is not None:
            binding.check_inputs()
        if validate_dev_projection(dev_json, manifest, query_ids) != ids:
            errors.append("evaluation_inputs_changed_during_memory_pilot")
    except BaseException as exc:
        errors.append(f"input_postcheck_failed:{type(exc).__name__}")

    def safe_sha(path: Path) -> str | None:
        try:
            return sha256_file(path)[1]
        except (OSError, ValueError):
            return None

    receipt = {
        "kind": "E2_LOCOMO_DEV_MEMORY_CONV26_FACTUAL",
        "stage_head": binding.runtime_head
        if binding is not None
        else "9853459fe267213cbf19e9799cab9a1a5720082a",
        "stage_inventory_sha256": inventory_digest(before),
        "interpreter": interpreter_before,
        "runtime_binding": binding.identity() if binding is not None else None,
        "projection_manifest_sha256": safe_sha(manifest),
        "query_ids_sha256": safe_sha(query_ids),
        "preflight_sha256": safe_sha(root / "preflight.json") if preflight_receipt else None,
        "arms": arms,
        "selected_query_count": len(ids),
        "query_accounting": failed_run_accounting(root / "runs", ids),
        "build_failure": (
            errors[0]
            if errors
            and execution_receipt is None
            and (root / "runs" / f"{RUN_ID}--{ARM}" / "summary.json").is_file()
            else None
        ),
        "derivation_diagnostic_sha256": (
            safe_sha(root / "diagnostics/conv-26-derivation.json")
            if (root / "diagnostics/conv-26-derivation.json").is_file()
            else None
        ),
        "derivation_snapshot_sha256": (
            safe_sha(root / "diagnostics/conv-26-frontier-snapshot.json")
            if (root / "diagnostics/conv-26-frontier-snapshot.json").is_file()
            else None
        ),
        "derivation_snapshot_path": (
            "diagnostics/conv-26-frontier-snapshot.json"
            if (root / "diagnostics/conv-26-frontier-snapshot.json").is_file()
            else None
        ),
        "execution": execution_receipt,
        "actual_imports": imports,
        "errors": errors,
        "complete": not errors and arms is not None,
    }
    (root / "receipt.json").write_text(
        json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return receipt


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in (
        "stage-root",
        "fixture",
        "snapshot",
        "dev-json",
        "manifest",
        "query-ids",
        "output",
    ):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--source-pins", type=Path)
    parser.add_argument("--expected-pins-sha256")
    parser.add_argument("--expected-head")
    parser.add_argument("--expected-inventory-sha256")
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
        binding = (
            load_runtime_binding(
                args.source_pins,
                expected_pins_sha256=args.expected_pins_sha256,
                expected_head=args.expected_head,
                expected_inventory_sha256=args.expected_inventory_sha256,
            )
            if args.source_pins is not None
            else None
        )
        receipt = execute(
            args.stage_root,
            args.fixture,
            args.snapshot,
            args.dev_json,
            args.manifest,
            args.query_ids,
            args.output,
            binding,
        )
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.exit(2, f"memory pilot refused: prestart_failed:{type(exc).__name__}\n")
    print(
        json.dumps(
            {
                "complete": receipt["complete"],
                "errors": receipt["errors"],
                "output": str(args.output),
            }
        )
    )
    return 0 if receipt["complete"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
