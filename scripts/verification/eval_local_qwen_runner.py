"""Reviewed local Qwen LoCoMo QA launcher.

Engine and evaluation imports occur after exact source, input, cache, and
interpreter binding. The two arms share a pre-dispatch generation limit.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import hashlib
import importlib
import inspect
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, datetime
from pathlib import Path
from string import Formatter
from typing import Any

from eval_local_qwen_profile import (
    ABSTENTION_PROMPT_ID,
    ABSTENTION_PROMPT_SHA256,
    ABSTENTION_SUITE_SHA256,
    FACTUAL_JUDGE_PROMPT_SHA256,
    FACTUAL_READER_PROMPT_SHA256,
    HELDOUT_CATEGORIES,
    HELDOUT_ITEM_IDS,
    MAX_QWEN_QUESTIONS,
    PILOT_QUERY_IDS,
    PILOT_RUN_ID,
    PROFILE_NAME,
    QwenProfileError,
    QwenSelection,
    assert_offline_environment,
    build_memory_overlay,
    load_proposal,
    reader_judge_proposal,
    require_reviewed_context,
    validate_heldout_dataset,
)
from eval_memory_preflight import (
    MemoryProfile,
    PreflightError,
    check_fixture,
    check_import_origins,
    check_interpreter,
    check_stage,
    config_env_pin,
    sha256_file,
)
from eval_memory_preflight import run as preflight
from eval_memory_runner import (
    DEV_IDS,
    _assert_eval_origins,
    _validate_dev_projection,
    checked_system_class,
)
from eval_runtime_binding import (
    ABSTENTION_QWEN_PROTOCOL_ID,
    BOUNDED_QWEN_PROTOCOL_ID,
    FULL_DEV_QWEN_PROTOCOL_ID,
    HELDOUT_ORIGINAL_CONTROL_ROOT,
    HELDOUT_PARTIAL_CONTROL_ROOT,
    HELDOUT_PREFLIGHT_PROTOCOL_SHA256,
    HELDOUT_QWEN_PROTOCOL_ID,
    HELDOUT_RECOVERY_CONTROL_ROOT,
    HELDOUT_ROLE_SHA256,
    HELPER_MODULES,
    QWEN_PROTOCOL_ID,
    EvalRuntimeBinding,
    ImportAuditError,
    _file_pin,
    _qwen_protocol,
    _require_heldout_plan,
    check_heldout_preflight_receipt,
    load_qwen_selection,
    load_runtime_binding,
)
from temporal_compat.common import inventory, inventory_digest
from temporal_compat.evidence import EvidenceError

RUN_ID = PILOT_RUN_ID
BASELINE = "verbatim-bm25"
QA_ARMS = (BASELINE, PROFILE_NAME)
SELECTED = PILOT_QUERY_IDS
PILOT_SELECTION = QwenSelection(QWEN_PROTOCOL_ID, "conv-26", SELECTED)
PROFILE = MemoryProfile.LOCAL_QWEN_CPU_F32
MODEL = "qwen3.5:9b"
ENDPOINT = "http://127.0.0.1:11434/v1"
ABSTENTION_SUITE_ID = "suite:rubric"
HELDOUT_CONTINUATION_KIND = "LOCOMO_HELDOUT_FILESYSTEM_CONTINUATION_V1"
HELDOUT_ORIGINAL_HEAD = "068b7a713987266bfb86807ec1b30a8199137ee7"
HELDOUT_ORIGINAL_FILES = {
    "terminal": (
        "batch-process/batch-terminal.json",
        "51542458bb1f963ebdd05af2498991ac604235b0379962fe0154989df6a4dd61",
    ),
    "launch": (
        "batch-process/launch-receipt.json",
        "fd622dedfec7ddbc8df32db60105abfae4734b285423abceb6729ef82c53c505",
    ),
    "runner_receipt": (
        "batch-process/qa/receipt.json",
        "63b40fdbf4927eb8a5e4b8b6559a32bb4a7047c7fe0e9a4705a8fa8a2981c0e6",
    ),
    "accounting": (
        "batch-process/qa/question-accounting.json",
        "e3f2323206b98ea95c958cc73c79fd8dddf1910d3920024ee4d9c4799c023b88",
    ),
    "schedule": (
        "batch-process/qa/heldout-schedule.json",
        "f358cd41c173824d1492a90e42bda1568d772debf39e0d29c797b9cda325ddd7",
    ),
    "plan": (
        "selection/heldout-plan.json",
        "00b56fc3e9133632f735f0a0eaea59264081d3fb04089111e08204a42ad048a4",
    ),
    "ledger": (
        "batch-process/_logs/blind_exposure.jsonl",
        "2763a562e84948ce7006a643dcf9ec120df4952f81c7e04b5f1a423549be5ae4",
    ),
    "selected_preflight": (
        "batch-process/selected-preflight.json",
        "d51c40ee9b8280fd1df4935b1cfe67892ec5c431bdcc126c5680c9ac93a88ee3",
    ),
    "source_manifest": (
        "review-freeze-03/freeze-manifest.json",
        "d0c94e2efacbcc16ab18c08fe08bc4cfec8b3663681f803bea53d3ab88deebf8",
    ),
    "commit_receipt": (
        "commit-receipt.json",
        "8381e12e2ff00d6e599374072bb0db49a26b738b42cd4f21ea6887ff99fbe496",
    ),
    "source_pins": (
        "batch-pins/source-pins.json",
        "9362280670df31f3c31ce7850e804454ba32eb2ffac42d8e31793ea836e2e807",
    ),
    "failed_group_receipt": (
        "batch-process/qa/groups/conv-43/receipt.json",
        "58f3ce905e2ef8bb2193fde2539783f3223d9b20d6b7cca098645bc00c94fea2",
    ),
    "assignment": (
        "../astra-locomo-heldout-filesystem-recovery-20261118-01/assignment.md",
        "5ccc6990b3c18fbce580c2ef204b6a5a4e5c57d8de542d730b6bdcb0742aad83",
    ),
}
HELDOUT_PARTIAL_KIND = "LOCOMO_HELDOUT_PARTIAL_CONTINUATION_V1"
HELDOUT_PARTIAL_RUNTIME_HEAD = "e529d5ed1c2213afa0cd5ceaba0d96959e53356c"
HELDOUT_PARTIAL_ZERO_LINEAGE_SHA256 = (
    "9da5e6937939d144551fe3a2dc2bcd99a1fc4852de66e733896ecd9c4a234669"
)
HELDOUT_PRIOR_BASELINE_COUNT = 178
HELDOUT_PRIOR_GROUP = "batch-process/qa/groups/conv-43"
HELDOUT_PRIOR_RUN = "runs/locomo-heldout-local-qwen-factual-qa-conv-43"
HELDOUT_PARTIAL_FILES = {
    "terminal": (
        "batch-process/batch-terminal.json",
        "e6b2bd7a144992973f5cc9b9a27fe1c29fc519ad1682f10fc67da1c559c82d48",
    ),
    "launch": (
        "batch-process/launch-receipt.json",
        "70fffeb84435f450dd3e09eebdbb09f736cdf30b9306ff2e9939acd8a9449b2b",
    ),
    "launcher_claim": (
        "continuation-launch-claim.json",
        "003244d6056313e1bbd65a4cc49574362cf1566d549f1b9e92e2cabe28e659d8",
    ),
    "runner_claim": (
        "batch-process/continuation-started.json",
        "3062f4a5ddfddf0cb0457b32be5ffac6bbf078859715dc47c8c3dae24486b984",
    ),
    "runner_receipt": (
        "batch-process/qa/receipt.json",
        "91efa5d9057c82dc1cc3ac4380fcd40d7a97a7544c7d5c849305111cdaf0c1ad",
    ),
    "accounting": (
        "batch-process/qa/question-accounting.json",
        "e4f6f2a7873063459724e4fb9939be5b7d4fb18339a0f835fdd210a3e64bfede",
    ),
    "source_manifest": (
        "review-freeze-01/freeze-manifest.json",
        "308ceeb465b06e0e34a75efc5db93769272bb5526600387c8a72fcfbfa39dd60",
    ),
    "commit_receipt": (
        "commit-receipt.json",
        "cf5d538760816ee172a2dcf6ec6b7b375f9a16f3151c1c81485f475609ad7e9e",
    ),
    "source_pins": (
        "batch-pins/source-pins.json",
        "382408e729f29eb708634a2fdb7d3fc10143891b6fa48b97b4507dd0223e0c76",
    ),
    "group_receipt": (
        f"{HELDOUT_PRIOR_GROUP}/receipt.json",
        "2187adc489246024fe1bc717f513f5495e47cf68f603f63bb1ef07a1b110c17e",
    ),
    "physical_ledger": (
        f"{HELDOUT_PRIOR_GROUP}/physical-attempts.jsonl",
        "a2a4856bebdbf54e935a5021ad8f839edda5b39eabc2162aef77092723870961",
    ),
    "assignment": (
        "../astra-locomo-heldout-partial-recovery-20261118-01/assignment.md",
        "14035c6032d88b2d733f9670b938c344ac94c818113f266c8dd4088d4c902ca1",
    ),
    "root_audit": (
        "../heldout-config-failure-20261118-01/root-audit/partial-call-audit.json",
        "26c0f06edfb727e9c146b0d6500bf0a5d34e89eb8feb784b4d7dc3951a89f6cd",
    ),
    "reproduction": (
        "../heldout-config-failure-20261118-01/real-checked-startup-02.json",
        "09623b8ad27b2ad6859dccfe94e017ee7a9df21687768fd168ff6ab7541c3ff6",
    ),
    **{
        name: HELDOUT_ORIGINAL_FILES[name]
        for name in ("ledger", "selected_preflight", "plan", "schedule")
    },
}
HELDOUT_PRIOR_BASELINE_FILES = {
    "results": (
        f"{HELDOUT_PRIOR_GROUP}/{HELDOUT_PRIOR_RUN}--{BASELINE}/results.jsonl",
        "780510e94814cf30319951d8b8e70482da69bb09445090a282dd09d44cf27906",
    ),
    "summary": (
        f"{HELDOUT_PRIOR_GROUP}/{HELDOUT_PRIOR_RUN}--{BASELINE}/summary.json",
        "33016d2b3fe78b7b62d8d7bf2c25caa36449c1dbd0c49b61dfd6f1206b3afc62",
    ),
    "trace": (
        f"{HELDOUT_PRIOR_GROUP}/{HELDOUT_PRIOR_RUN}--{BASELINE}--trace/reads.jsonl",
        "fad733792ef7c2e7126121e90661a433000bb30c4607f1881a74c1ed3dfbe333",
    ),
}
ABSTENTION_PROTOCOL_PINS = {
    "judge_suite_sha256": ABSTENTION_SUITE_SHA256,
    "judge_prompt_id": ABSTENTION_PROMPT_ID,
    "judge_prompt_sha256": ABSTENTION_PROMPT_SHA256,
}


@dataclass(slots=True)
class RoleCounts:
    attempted: int = 0
    completed: int = 0
    errors: int = 0
    known_usage: int = 0
    unknown_usage: int = 0
    unknown_outcome: int = 0

    def receipt(self, selected_count: int) -> dict[str, int]:
        return {
            "selected": selected_count,
            "attempted": self.attempted,
            "completed": self.completed,
            "errors": self.errors,
            "unattempted": selected_count - self.attempted,
            "known_usage": self.known_usage,
            "unknown_usage": self.unknown_usage,
            "unknown_outcome": self.unknown_outcome,
        }


def _empty_arm_roles(arms: Sequence[str] = QA_ARMS) -> dict[str, dict[str, RoleCounts]]:
    return {arm: {role: RoleCounts() for role in ("reader", "judge")} for arm in arms}


@dataclass(frozen=True, slots=True)
class PriorHeldoutBaseline:
    root: Path
    selection: QwenSelection
    group_receipt: Mapping[str, str]
    integrity: Mapping[str, str]
    reference: Mapping[str, Any]
    counts: Mapping[str, RoleCounts]
    accounting: Mapping[str, Any]
    manifest: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class SharedAttemptLedger:
    """Count each generation before transport, including failed and timed-out calls."""

    by_arm: dict[str, dict[str, RoleCounts]] = field(default_factory=_empty_arm_roles)
    selected_count: int = MAX_QWEN_QUESTIONS
    selection: QwenSelection | None = None
    attempt_stream: Path | None = None
    prior_baseline: PriorHeldoutBaseline | None = None

    def __post_init__(self) -> None:
        if type(self.selected_count) is not int or self.selected_count < 1:
            raise ValueError("selected question count exceeds local generation limits")
        expected_arms = QA_ARMS
        if self.prior_baseline is not None:
            prior = self.prior_baseline
            if (
                self.selection != prior.selection
                or not prior.selection.is_heldout
                or prior.selection.item_id != HELDOUT_ITEM_IDS[0]
                or self.attempt_stream == Path(prior.reference["physical_ledger"]["path"])
            ):
                raise ValueError("prior baseline belongs to a different held-out selection")
            expected_arms = (PROFILE_NAME,)
        if self.selection is not None and self.selection.requires_paired_ledger:
            selection = self.selection
            validated = (
                bool(selection.abstention_query_ids)
                if selection.is_abstention
                else bool(selection.heldout_query_ids) and self.attempt_stream is not None
                if selection.is_heldout
                else selection.full_dev_validated
            )
            if (
                not validated
                or self.selected_count != len(selection.query_ids)
                or tuple(self.by_arm) != expected_arms
                or any(
                    set(roles) != {"reader", "judge"}
                    or any(count != RoleCounts() for count in roles.values())
                    for roles in self.by_arm.values()
                )
            ):
                label = (
                    "held-out factual"
                    if selection.is_heldout
                    else "DEV abstention"
                    if selection.is_abstention
                    else "full DEV"
                )
                raise ValueError(
                    f"{label} generation ledger requires the validated paired selection"
                )
        elif self.selected_count > MAX_QWEN_QUESTIONS:
            raise ValueError("selected question count exceeds local generation limits")
        if tuple(self.by_arm) not in (QA_ARMS, (PROFILE_NAME,)):
            raise ValueError("unsupported QA execution arms")

    def reserve(self, arm: str, role: str) -> None:
        if arm not in self.by_arm or role not in ("reader", "judge"):
            raise ValueError("unknown arm or generation role")
        count = self.by_arm[arm][role]
        role_total = sum(self.by_arm[name][role].attempted for name in self.by_arm)
        total = sum(row.attempted for roles in self.by_arm.values() for row in roles.values())
        role_limit = len(self.by_arm) * self.selected_count
        if (
            count.attempted >= self.selected_count
            or role_total >= role_limit
            or total >= 2 * role_limit
        ):
            raise RuntimeError("shared local generation attempt limit reached")
        if self.attempt_stream is not None and any(
            row.attempted != row.completed + row.errors or row.unknown_outcome
            for roles in self.by_arm.values()
            for row in roles.values()
        ):
            raise PreflightError("held-out generation requires the prior request to resolve")
        self._record("reserved", arm, role, count.attempted + 1)
        count.attempted += 1

    def resolved(self, arm: str, role: str, *, known_usage: bool) -> None:
        count = self.by_arm[arm][role]
        self._record("resolved", arm, role, count.attempted, known_usage=known_usage)
        count.completed += 1
        if known_usage:
            count.known_usage += 1
        else:
            count.unknown_usage += 1

    def failed(self, arm: str, role: str) -> None:
        count = self.by_arm[arm][role]
        self._record("unknown", arm, role, count.attempted, known_usage=False)
        count.errors += 1
        count.unknown_usage += 1
        count.unknown_outcome += 1

    def _record(
        self, event: str, arm: str, role: str, number: int, *, known_usage: bool | None = None
    ) -> None:
        if self.attempt_stream is None:
            return
        row = {
            "event": event,
            "arm": arm,
            "role": role,
            "attempt": number,
            "query_id": self.selection.query_ids[number - 1],
        }
        if known_usage is not None:
            row["known_usage"] = known_usage
        with self.attempt_stream.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def receipt(self) -> dict[str, Any]:
        return _generation_receipt(self.by_arm, self.selected_count)


def _generation_receipt(
    by_arm: Mapping[str, Mapping[str, RoleCounts]],
    selected_count: int,
    *,
    per_arm_selected: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    reader = sum(roles["reader"].attempted for roles in by_arm.values())
    judge = sum(roles["judge"].attempted for roles in by_arm.values())
    limits = dict.fromkeys(by_arm, selected_count) if per_arm_selected is None else per_arm_selected
    if set(limits) != set(by_arm):
        raise ValueError("attempt limits and execution arms differ")
    role_limit = sum(limits.values())
    return {
        "reader_attempts": reader,
        "judge_attempts": judge,
        "total_attempts": reader + judge,
        "reader_attempts_max": role_limit,
        "judge_attempts_max": role_limit,
        "total_attempts_max": 2 * role_limit,
        "by_arm": {
            arm: {role: count.receipt(limits[arm]) for role, count in roles.items()}
            for arm, roles in by_arm.items()
        },
    }


class CappedReader:
    makes_model_calls = True

    def __init__(
        self,
        inner: Any,
        ledger: SharedAttemptLedger,
        arm: str,
        *,
        adapter_meta: Mapping[str, Any] | None = None,
    ) -> None:
        self.inner = inner
        self.ledger = ledger
        self.arm = arm
        self.reader_id = inner.reader_id
        self.model = inner.model
        self.prompt = inner.prompt
        self.guard = inner.guard
        self._adapter_meta = adapter_meta

    def describe(self) -> Mapping[str, Any]:
        return dict(self.inner.describe())

    async def answer(self, question: str, context: str, question_date: str | None = None) -> Any:
        self.ledger.reserve(self.arm, "reader")
        try:
            result = await self.inner.answer(question, context, question_date=question_date)
            if result.model_calls != 1:
                raise PreflightError("reader request accounting differs")
            if self._adapter_meta is not None:
                result = replace(result, extra_meta={**result.extra_meta, **self._adapter_meta})
        except BaseException:
            self.ledger.failed(self.arm, "reader")
            raise
        self.ledger.resolved(
            self.arm,
            "reader",
            known_usage=result.prompt_tokens > 0 and result.completion_tokens > 0,
        )
        return result


class CappedJudge:
    def __init__(self, inner: Any, ledger: SharedAttemptLedger, arm: str) -> None:
        self._inner = inner
        self.ledger = ledger
        self.arm = arm
        self.spec = inner.spec
        self.handles_abstention = getattr(inner, "handles_abstention", False)

    async def score(self, question: str, answer: str, gold: str | None) -> Any:
        if gold is None:
            return await self._inner.score(question, answer, gold)
        self.ledger.reserve(self.arm, "judge")
        try:
            verdict = await self._inner.score(question, answer, gold)
            if verdict.model_calls != 1:
                raise PreflightError("judge request accounting differs")
        except BaseException:
            self.ledger.failed(self.arm, "judge")
            raise
        # The current judge interface returns a verdict without provider usage.
        self.ledger.resolved(self.arm, "judge", known_usage=False)
        return verdict


def _require_abstention_prompt(grader: Any, query: Any) -> None:
    if (
        query.type_label != "cat5"
        or type(query.meta.get("category")) is not int
        or query.meta["category"] != 5
        or query.meta.get("abstention") is not True
        or query.gold_turn_ids != ()
    ):
        raise PreflightError("DEV abstention adapter category, route flag or evidence differs")
    prompt = grader.prompt_for(query)
    if (
        prompt.prompt_id != ABSTENTION_PROMPT_ID
        or prompt.sha256 != ABSTENTION_PROMPT_SHA256
        or prompt.system is not None
        or prompt.fields != "named"
        or prompt.parse != "label"
    ):
        raise PreflightError("DEV abstention judge prompt route differs")
    fields = [
        (name, spec, conversion)
        for _, name, spec, conversion in Formatter().parse(prompt.require_text())
        if name is not None
    ]
    if sorted(fields) != [("answer", "", None), ("question", "", None)]:
        raise PreflightError("DEV abstention prompt fields differ")


def _require_abstention_route(grader: Any, queries: Sequence[Any]) -> dict[str, Any]:
    from memspine_evals.contracts import sha256_mapping
    from memspine_evals.judge import ABSTENTION_GOLD, JudgeScale
    from memspine_evals.judge_prompts import RoutedLLMJudge

    if (
        not queries
        or not isinstance(grader, RoutedLLMJudge)
        or not callable(getattr(grader, "score_query", None))
        or grader.handles_abstention is not True
        or grader.spec.scale is not JudgeScale.BINARY
        or grader.spec.makes_model_calls is not True
        or grader.spec.model != MODEL
        or grader.spec.prompt_id != ABSTENTION_SUITE_ID
        or grader.spec.prompt_hash != ABSTENTION_SUITE_SHA256
        or sha256_mapping({route: prompt.sha256 for route, prompt in grader.prompts.items()})
        != ABSTENTION_SUITE_SHA256
    ):
        raise PreflightError("DEV abstention judge suite or live routes differ")
    for query in queries:
        if query.gold != ABSTENTION_GOLD:
            raise PreflightError("DEV abstention adapter refusal reference differs")
        _require_abstention_prompt(grader, query)
    # The selected queries all share the validated adapter metadata.
    first = queries[0]
    return {
        "adapter_category": first.meta["category"],
        "adapter_abstention": first.meta["abstention"],
        "adapter_gold_turn_ids": list(first.gold_turn_ids),
    }


class CappedAbstentionJudge:
    """Use the validated query route and reserve one slot before calling the judge."""

    def __init__(self, inner: Any, ledger: SharedAttemptLedger, arm: str) -> None:
        self._inner = inner
        self.ledger = ledger
        self.arm = arm
        self.spec = inner.spec
        self.handles_abstention = inner.handles_abstention

    async def score(self, question: str, answer: str, gold: str | None) -> Any:
        raise PreflightError("DEV abstention judging requires the query-aware route")

    async def score_query(self, query: Any, answer: str) -> Any:
        _require_abstention_prompt(self._inner, query)
        self.ledger.reserve(self.arm, "judge")
        try:
            verdict = await self._inner.score_query(query, answer)
            if (
                type(verdict.model_calls) is not int
                or verdict.model_calls != 1
                or verdict.meta.get("prompt_id") != ABSTENTION_PROMPT_ID
            ):
                raise PreflightError(
                    "DEV abstention judge request accounting or verdict route differs"
                )
        except BaseException:
            self.ledger.failed(self.arm, "judge")
            raise
        self.ledger.resolved(self.arm, "judge", known_usage=False)
        return verdict


def _input(binding: EvalRuntimeBinding, name: str) -> Path:
    return Path(binding.inputs[name]["path"]).resolve(strict=True)


def _bound_selection(binding: EvalRuntimeBinding) -> QwenSelection:
    protocol = binding.context_protocol
    protocol_id = protocol.get("protocol_id")
    selected_ids = protocol.get("selected_query_ids")
    try:
        if protocol_id in (FULL_DEV_QWEN_PROTOCOL_ID, ABSTENTION_QWEN_PROTOCOL_ID):
            selection = load_qwen_selection(binding.inputs, protocol_id)
            if selected_ids != list(selection.query_ids):
                label = "DEV abstention" if selection.is_abstention else "full DEV"
                raise PreflightError(f"{label} protocol query IDs differ from the pinned selection")
        else:
            selection = QwenSelection.from_ids(protocol_id, selected_ids)
    except QwenProfileError as exc:
        raise PreflightError(str(exc)) from exc
    if protocol.get("selected_item_ids") != [selection.item_id]:
        raise PreflightError("selected local Qwen conversation differs")
    return selection


def validate_selection(binding: EvalRuntimeBinding) -> Path:
    binding.check_inputs()
    if binding.context_protocol.get("protocol_id") == HELDOUT_QWEN_PROTOCOL_ID:
        if binding.context_protocol != _qwen_protocol(binding.inputs, HELDOUT_QWEN_PROTOCOL_ID):
            raise PreflightError("held-out factual Qwen protocol differs")
        return _file_pin(binding.inputs["heldout_corpus"], "held-out corpus")[0]
    selection = _bound_selection(binding)
    selected_count = len(selection.query_ids)
    expected = {
        "budget_tokens": 4096,
        "top_k": 10,
        "seed": 11,
        "qa_mode": True,
        "arms": [BASELINE, PROFILE_NAME],
        "reader_judge_model": MODEL,
        "reader_judge_endpoint": ENDPOINT,
        "reasoning_effort": "none",
        "max_output_tokens": 512,
        "reader_attempts_max": 2 * selected_count,
        "judge_attempts_max": 2 * selected_count,
        "generation_attempts_max": 4 * selected_count,
        "loaded_context_length": 16384,
    }
    if selection.is_abstention:
        expected.update(ABSTENTION_PROTOCOL_PINS)
    if any(binding.context_protocol.get(key) != value for key, value in expected.items()):
        raise PreflightError("selected local Qwen QA protocol differs")
    selected_path = _input(binding, "selected_query_ids")
    if json.loads(selected_path.read_text(encoding="utf-8")) != {
        "query_ids": list(selection.query_ids)
    }:
        raise PreflightError("selected query ID file differs")
    dev_json = _input(binding, "dev_json")
    factual_ids = _validate_dev_projection(
        dev_json,
        _input(binding, "projection_manifest"),
        _input(binding, "query_ids"),
        approved_manifest_sha256=binding.inputs["projection_manifest"]["sha256"],
        approved_dev_sha256=binding.inputs["dev_json"]["sha256"],
        approved_query_ids_sha256=binding.inputs["query_ids"]["sha256"],
        approved_receipt_path=_input(binding, "projection_receipt"),
        approved_receipt_sha256=binding.inputs["projection_receipt"]["sha256"],
        all_factual_ids=not selection.is_pilot,
    )
    if selection.is_pilot:
        if len(factual_ids) != 152 or tuple(factual_ids[:selected_count]) != selection.query_ids:
            raise PreflightError("DEV factual question order or denominator differs")
    elif not selection.is_abstention:
        selection.require_factual_order(factual_ids)
    return dev_json


def local_server_pin(binding: EvalRuntimeBinding) -> dict[str, Any]:
    """Read local tags only; no generation, model loading, or remote endpoint."""
    import httpx

    with httpx.Client(timeout=10.0, follow_redirects=False, trust_env=False) as client:
        response = client.get("http://127.0.0.1:11434/api/tags")
        response.raise_for_status()
        models = response.json().get("models", [])
        running_response = client.get("http://127.0.0.1:11434/api/ps")
        running_response.raise_for_status()
        running = running_response.json().get("models", [])
    matches = [row for row in models if row.get("name") == MODEL]
    digest = binding.context_protocol["reader_judge_digest"]
    if len(matches) != 1 or matches[0].get("digest") != digest:
        raise PreflightError("served local Qwen digest differs")
    loaded = [row for row in running if row.get("name") == MODEL]
    if (
        len(loaded) != 1
        or loaded[0].get("digest") != digest
        or type(loaded[0].get("context_length")) is not int
        or loaded[0]["context_length"] != 16384
    ):
        raise PreflightError("live local Qwen served context differs")
    metadata = json.loads(_input(binding, "context_metadata").read_text())
    if metadata.get("loaded_digest") != digest or metadata.get("loaded_context_length") != 16384:
        raise PreflightError("pinned served context differs")
    return {"model": MODEL, "digest": digest, "loaded_context_length": loaded[0]["context_length"]}


def _require_heldout_instruments(
    reader: Any, chat: Any, grader: Any, readers: Any, judge: Any, guard: Any
) -> None:
    sampler = {"presence_penalty": 0.0, "frequency_penalty": 0.0, "top_p": 1.0, "seed": 0}
    if (
        type(grader) is not judge.LLMJudge
        or grader.spec.model != MODEL
        or grader.spec.scale is not judge.JudgeScale.BINARY
        or grader.spec.prompt_id != "inline"
        or grader.spec.prompt_hash != FACTUAL_JUDGE_PROMPT_SHA256
        or hashlib.sha256(grader.prompt.encode()).hexdigest() != FACTUAL_JUDGE_PROMPT_SHA256
        or grader._chat is not chat
        or grader.spec.makes_model_calls is not True
        or chat.params
        != {
            "endpoint": "openai-compat",
            "base_url": ENDPOINT,
            "temperature": 0.0,
            "max_tokens": 512,
            "sampler": sampler,
            "trust_env": False,
        }
        or inspect.getclosurevars(chat).nonlocals.get("timeout") != 120.0
        or chat.guard is not guard
        or reader.guard is not guard
        or guard.describe() != {"server_ctx": 16384, "strict_ctx": True}
        or reader.describe()
        != {
            "reader_id": f"openai-compat:{MODEL}",
            "model": MODEL,
            "base_url": ENDPOINT,
            "temperature": 0.0,
            "max_tokens": 512,
            "sampler": sampler,
            "trust_env": False,
            "prompt_sha256": FACTUAL_READER_PROMPT_SHA256,
        }
        or readers.thinking_off(MODEL, reader=True) != {"reasoning_effort": "none"}
        or readers.thinking_off(MODEL) != {"reasoning_effort": "none"}
    ):
        raise PreflightError("held-out DEV factual reader or inline judge instruments differ")


async def run_selected_qa(
    binding: EvalRuntimeBinding,
    dev_json: Path,
    overlay: Mapping[str, Any],
    root: Path,
    diagnostic_pins: Mapping[str, Any],
    ledger: SharedAttemptLedger,
    *,
    heldout_dataset: Any = None,
    selection: QwenSelection | None = None,
    heldout_provenance: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Use the existing dataset, runner, prompts, scorer, and system adapters."""
    if binding.context_protocol.get("protocol_id") == HELDOUT_QWEN_PROTOCOL_ID:
        if (
            selection is None
            or not selection.is_heldout
            or not selection.heldout_query_ids
            or heldout_dataset is None
            or heldout_provenance is None
        ):
            raise PreflightError("whole held-out role must be validated before group dispatch")
    else:
        selection = _bound_selection(binding)
    selected_count = len(selection.query_ids)
    if selected_count != ledger.selected_count:
        raise PreflightError("generation ledger does not match the selected question count")
    execution_arms = tuple(ledger.by_arm)
    if selection.is_pilot and execution_arms != QA_ARMS:
        raise PreflightError("pilot QA requires both arms")
    prior_baseline = ledger.prior_baseline
    expected_arms = QA_ARMS if prior_baseline is None else (PROFILE_NAME,)
    if selection.requires_paired_ledger and (
        ledger.selection != selection or execution_arms != expected_arms
    ):
        label = (
            "held-out factual"
            if selection.is_heldout
            else "DEV abstention"
            if selection.is_abstention
            else "full DEV"
        )
        raise PreflightError(f"{label} QA requires the validated paired generation ledger")
    datasets = importlib.import_module("memspine_evals.datasets")
    experiments = importlib.import_module("memspine_evals.experiments")
    provenance = importlib.import_module("memspine_evals.provenance")
    runner = importlib.import_module("memspine_evals.runner")
    readers = importlib.import_module("memspine_evals.readers")
    judge = importlib.import_module("memspine_evals.judge")
    systems = importlib.import_module("memspine_evals.systems")
    memory = importlib.import_module("memspine_evals.systems.memspine_system")
    contracts = importlib.import_module("memspine_evals.contracts")
    if selection.is_heldout:
        _assert_eval_origins(binding.evaluation_source, binding)

    categories = (5,) if selection.is_abstention else HELDOUT_CATEGORIES
    if selection.is_heldout:
        dataset = heldout_dataset
        items = list(dataset.items())
        filtered = experiments._ItemFilter(dataset, (selection.item_id,))
    else:
        dataset = datasets.LoCoMoDataset(dev_json, revision_id="auto", categories=categories)
        items = list(dataset.items())
        if [item.item_id for item in items] != list(DEV_IDS):
            raise PreflightError("DEV adapter item order differs")
        if len(items[0].history) != 419:
            raise PreflightError("conv-26 history length differs")
        if (
            selection.is_abstention
            and tuple(
                f"{item.item_id}/{query.query_id}" for item in items for query in item.queries
            )
            != selection.abstention_query_ids
        ):
            raise PreflightError("DEV abstention adapter IDs or order differ from the projection")
        filtered = experiments._QueryFilter(dataset, selection.query_ids)
    original = next((item for item in items if item.item_id == selection.item_id), None)
    selected_items = list(filtered.items())
    if (
        original is None
        or len(selected_items) != 1
        or selected_items[0].item_id != selection.item_id
    ):
        raise PreflightError(
            "selected held-out adapter conversation differs"
            if selection.is_heldout
            else "selected DEV adapter conversation differs"
        )
    item = selected_items[0]
    if tuple(f"{item.item_id}/{query.query_id}" for query in item.queries) != selection.query_ids:
        raise PreflightError(
            "selected held-out adapter query IDs or order differ"
            if selection.is_heldout
            else "selected DEV adapter query IDs or order differ"
        )
    if not original.history or item.history != original.history:
        raise PreflightError(
            "selected held-out adapter full history differs"
            if selection.is_heldout
            else "selected DEV adapter full history differs"
        )
    if selection.is_heldout and (
        len(item.history) != selection.heldout_history_turns
        or item.queries != original.queries
        or tuple(query.type_label for query in item.queries) != selection.heldout_categories
    ):
        raise PreflightError("held-out execution group differs from the whole-role schedule")
    if selection.requires_paired_ledger and any(
        query.after_turn is not None for query in item.queries
    ):
        label = (
            "held-out factual"
            if selection.is_heldout
            else "DEV abstention"
            if selection.is_abstention
            else "full DEV"
        )
        raise PreflightError(f"{label} selected queries must follow the complete history")
    if (
        selection.is_pilot
        and tuple(
            f"{original.item_id}/{query.query_id}" for query in original.queries[:selected_count]
        )
        != selection.query_ids
    ):
        raise PreflightError("first eight adapter query IDs differ")

    profile = load_proposal(_input(binding, "fixture"))
    require_reviewed_context(
        profile,
        binding=binding,
        actual_runtime_root=binding.runtime_root,
        actual_interpreter=Path(sys.executable),
    )
    proposal = reader_judge_proposal(profile)
    if any(
        proposal.get(key) != value
        for key, value in {
            "model": MODEL,
            "endpoint": ENDPOINT,
            "reasoning_effort": "none",
            "max_output_tokens": 512,
        }.items()
    ):
        raise PreflightError("selected reader and judge proposal differs")
    if os.environ.get("MEMSPINE_EVAL_THINK") == "on":
        raise PreflightError("thinking override exceeds selected output cap")
    sampler = readers.SamplerConfig(presence_penalty=0.0, frequency_penalty=0.0, top_p=1.0, seed=0)
    guard = readers.CtxGuard(server_ctx=16384, strict=True)
    reader = readers.OpenAICompatReader(
        model=MODEL,
        base_url=ENDPOINT,
        api_key="not-needed",
        temperature=0.0,
        max_tokens=512,
        timeout=120.0,
        sampler=sampler,
        guard=guard,
        trust_env=False,
    )
    if reader.max_tokens != 512 or reader.timeout != 120.0:
        raise PreflightError("reader output or timeout cap changed")
    chat = readers.openai_compat_chat(
        model=MODEL,
        base_url=ENDPOINT,
        api_key="not-needed",
        temperature=0.0,
        timeout=120.0,
        sampler=sampler,
        guard=guard,
        max_tokens=512,
        trust_env=False,
    )
    if chat.params.get("max_tokens") != 512:
        raise PreflightError("judge output cap changed")
    if reader.trust_env is not False or chat.params.get("trust_env") is not False:
        raise PreflightError("local Qwen proxy routing policy changed")
    adapter_meta = None
    if selection.is_abstention:
        grader = experiments.build_judge(experiments.C01Config(judge_prompt="rubric"), chat, MODEL)
        adapter_meta = _require_abstention_route(grader, item.queries)
    else:
        grader = judge.LLMJudge(chat, MODEL, judge.JudgeScale.BINARY)
    if selection.is_heldout:
        _require_heldout_instruments(reader, chat, grader, readers, judge, guard)
    checked = checked_system_class(
        memory.MemspineSystem,
        contracts.DepositResult,
        contracts.RetrievedContext,
        profile=PROFILE,
    )
    diagnostics = root / "diagnostics"
    diagnostics.mkdir()
    system = checked(
        template="base",
        config=overlay,
        system_id=PROFILE_NAME,
        read_mode="replay",
        build_sleep=False,
        batch_turns=1,
        inspect=False,
        scratch_root=root / "scratch",
        diagnostic_output=diagnostics / f"{selection.item_id}-derivation.json",
        snapshot_output=diagnostics / f"{selection.item_id}-frontier-snapshot.json",
        diagnostic_pins=diagnostic_pins,
    )
    scope = "remaining factual questions" if selection.is_full_dev else "bounded factual questions"
    if selection.is_abstention:
        scope = "category 5 abstention questions"
    notes = f"LoCoMo DEV {selection.item_id} {scope}; all {len(item.history)} history turns"
    if selection.is_pilot:
        notes = "LoCoMo DEV first eight factual questions; all 419 history turns"
    elif selection.is_heldout:
        notes = f"LoCoMo {selection.item_id} held-out factual questions; all {len(item.history)} history turns"
    protocol = provenance.RunProtocol(
        protocol_id=selection.protocol_id,
        budget_tokens=4096,
        top_k=10,
        seed=11,
        notes=notes,
    )
    config = runner.RunConfig(
        run_id=selection.run_id,
        protocol=protocol,
        out_dir=root / "runs",
        max_items=1,
        max_queries_per_item=selected_count,
        max_model_calls=2 * selected_count,
        expect_model_calls=True,
        fail_fast=selection.requires_paired_ledger,
        trace_full=selection.is_heldout,
        retrieval_only=False,
        token_count="reader",
        labels={
            "dataset_role": "heldout" if selection.is_heldout else "dev",
            "categories": list(categories),
            **(dict(heldout_provenance) if selection.is_heldout else {}),
            "memory_embedding": "Qwen3-Embedding-0.6B CPU float32 1024d",
            "engine_generation_calls": 0,
            "reader_judge": "local qwen3.5:9b",
            "paid_api_calls": 0,
        },
        extra_limits={
            "item_ids": [selection.item_id],
            "query_ids": list(selection.query_ids),
            "shared_generation_attempts_max": 2 * len(execution_arms) * selected_count,
            "reader_attempts_max": len(execution_arms) * selected_count,
            "judge_attempts_max": len(execution_arms) * selected_count,
            "max_output_tokens": 512,
            "request_timeout_s": 120,
            "concurrency": 1,
            "retries": 0,
            **({"execution_arms": list(execution_arms)} if execution_arms != QA_ARMS else {}),
        },
    )
    arms = iter(execution_arms)

    def capped_pair(arm: str) -> tuple[CappedReader, CappedJudge | CappedAbstentionJudge]:
        judge_type = CappedAbstentionJudge if selection.is_abstention else CappedJudge
        return CappedReader(reader, ledger, arm, adapter_meta=adapter_meta), judge_type(
            grader, ledger, arm
        )

    current_arm = None

    def arm_pair() -> tuple[CappedReader, CappedJudge | CappedAbstentionJudge]:
        nonlocal current_arm
        arm = next(arms)
        pair = capped_pair(arm)
        if selection.requires_paired_ledger and arm == PROFILE_NAME:
            if prior_baseline is None:
                if selection.is_heldout:
                    _preserve_heldout_trace(root, selection, BASELINE)
                accounting = account_selected(root, selection=selection, execution_arms=(BASELINE,))
                _validate_accounted_arm(root, BASELINE, accounting[BASELINE], ledger, selection)
            else:
                _require_prior_baseline_unchanged(prior_baseline)
                candidate = runner.EvalRunner(filtered, system, *pair, config).build_manifest()
                _require_compatible_heldout_manifests(prior_baseline.manifest, candidate.to_dict())
        if selection.is_abstention:
            _require_abstention_route(grader, item.queries)
        current_arm = arm
        return pair

    matrix_arms = [systems.VerbatimSystem(), system] if BASELINE in execution_arms else [system]
    if selection.is_heldout and tuple(arm.system_id for arm in matrix_arms) != expected_arms:
        raise PreflightError("held-out matched arms differ")
    try:
        await runner.run_matrix(
            filtered,
            matrix_arms,
            *capped_pair(execution_arms[0]),
            config,
            reader_judge_factory=arm_pair,
        )
    finally:
        if selection.is_heldout and current_arm is not None:
            _preserve_heldout_trace(root, selection, current_arm)
    if system.derivation_receipt is None or system.effective_config_receipt is None:
        raise PreflightError("memory derivation or effective configuration receipt absent")
    return {
        "derivation": system.derivation_receipt,
        "effective_config": system.effective_config_receipt,
        "final_flush": system.final_flush_metadata,
        **({"prestart_config": system.prestart_config_receipt} if selection.is_heldout else {}),
    }


def _preserve_heldout_trace(root: Path, selection: QwenSelection, arm: str) -> None:
    raw = root / "runs" / f"{selection.run_id}--trace"
    if raw.is_dir():
        # The harness uses one trace name per matrix and may gzip it on arm exit.
        _rename_when_free(raw, raw.with_name(f"{selection.run_id}--{arm}--trace"))


def _rename_when_free(source: Path, target: Path, *, attempts: int = 20) -> None:
    """Rename; Windows refuses while another program (a virus scanner, an indexer) reads a file
    of the folder, so a refusal is retried for about two seconds before it counts as a failure."""
    for attempt in range(attempts):
        try:
            source.rename(target)
            return
        except PermissionError:
            if attempt + 1 == attempts:
                raise
            time.sleep(0.1)


def _valid_heldout_manifest(
    manifest: Any, summary_manifest: Any, selection: QwenSelection, arm: str
) -> bool:
    if not isinstance(manifest, dict) or not isinstance(summary_manifest, dict):
        return False
    summary_identity = summary_manifest.get("identity", {})
    if not isinstance(summary_identity, dict):
        return False
    stream_identity = manifest.get("identity", {})
    if not isinstance(stream_identity, dict):
        return False
    same = {
        **summary_manifest,
        "identity": {key: value for key, value in summary_identity.items() if key != "cost"},
    }
    first = {
        **manifest,
        "identity": {key: value for key, value in stream_identity.items() if key != "cost"},
    }
    labels = manifest.get("labels", {})
    reader = manifest.get("reader", {})
    judge = manifest.get("judge", {})
    system = manifest.get("system", {})
    limits = manifest.get("limits", {})
    protocol = manifest.get("protocol", {})
    size = len(selection.query_ids)
    return (
        first == same
        and manifest.get("run_id") == f"{selection.run_id}--{arm}"
        and system.get("system_id") == arm
        and manifest.get("dataset", {}).get("dataset_id") == "locomo"
        and labels.get("dataset_role") == "heldout"
        and labels.get("categories") == list(HELDOUT_CATEGORIES)
        and labels.get("repair_evidence") is False
        and labels.get("heldout_role_item_ids") == list(HELDOUT_ITEM_IDS)
        and labels.get("heldout_role_sha256") == HELDOUT_ROLE_SHA256
        and labels.get("heldout_protocol_file_sha256") == HELDOUT_PREFLIGHT_PROTOCOL_SHA256
        and reader.get("model") == judge.get("model") == MODEL
        and reader.get("params", {}).get("prompt_sha256") == FACTUAL_READER_PROMPT_SHA256
        and judge.get("prompt_id") == "inline"
        and judge.get("prompt_hash") == FACTUAL_JUDGE_PROMPT_SHA256
        and limits.get("item_ids") == [selection.item_id]
        and limits.get("query_ids") == list(selection.query_ids)
        and limits.get("max_items") == 1
        and limits.get("max_queries_per_item") == size
        and limits.get("max_model_calls") == 2 * size
        and limits.get("fail_fast") is True
        and protocol.get("protocol_id") == HELDOUT_QWEN_PROTOCOL_ID
        and protocol.get("budget_tokens") == 4096
        and protocol.get("top_k") == 10
        and protocol.get("seed") == 11
        and manifest.get("token_counter")
        == {"counter_id": "heuristic-chars4", "chars_per_token": 4.0}
    )


def _validate_heldout_trace(root: Path, selection: QwenSelection, arm: str) -> None:
    """Reconcile the exact captured replies and sole judge call with each scored row."""
    from memspine_evals.judge import DEFAULT_BINARY_PROMPT, parse_binary_verdict

    run_id = f"{selection.run_id}--{arm}"
    trace_root = root / "runs" / f"{run_id}--trace"
    traces = list(trace_root.glob("reads.jsonl*"))
    if len(traces) != 1 or traces[0].name not in ("reads.jsonl", "reads.jsonl.gz"):
        raise PreflightError("held-out exact reply trace missing or ambiguous")
    open_trace = gzip.open if traces[0].suffix == ".gz" else open
    results_path = root / "runs" / run_id / "results.jsonl"
    with (
        open_trace(traces[0], "rt", encoding="utf-8") as stream,
        results_path.open(encoding="utf-8") as result_stream,
    ):
        next(result_stream)  # validated manifest
        for key, line in zip(selection.query_ids, stream, strict=True):
            row = json.loads(next(result_stream))
            trace = json.loads(line)
            (reader,) = trace["reader_calls"]
            (judge,) = trace["judge_calls"]
            verdict = trace["verdict"]
            raw = verdict["raw"]
            judge_prompt = DEFAULT_BINARY_PROMPT.format(
                question=row["question"], answer=row["answer"], gold=row["gold"]
            )
            if (
                f"{trace['item_id']}/{trace['query_id']}" != key
                or trace["run_id"] != run_id
                or any(
                    trace[field] != row[field]
                    for field in ("question", "gold", "answer", "type_label")
                )
                or reader["kind"] != "reader"
                or reader["model"] != MODEL
                or reader["reply"] != row["answer"]
                or (reader["finish"] == "length") is not row["answer_truncated"]
                or judge["kind"] != "llm"
                or judge["model"] != MODEL
                or judge["system"] is not None
                or judge["prompt"] != judge_prompt
                or judge["reply"] != raw
                or row["meta"]["judge_raw"] != raw[:200]
                or verdict["score"] != row["score"]
                or verdict["scale"] != row["scale"]
                or parse_binary_verdict(raw) != row["score"]
            ):
                raise PreflightError("held-out exact reply trace and score differ")


def _heldout_attempt_counts(
    path: Path, selection: QwenSelection, arm: str, allowed_arms: Sequence[str]
) -> dict[str, RoleCounts]:
    by_arm = {name: [] for name in allowed_arms}
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            by_arm[row["arm"]].append(row)
    expected = [
        {
            "event": event,
            "arm": arm,
            "role": role,
            "attempt": index,
            "query_id": key,
        }
        for index, key in enumerate(selection.query_ids, 1)
        for role in ("reader", "judge")
        for event in ("reserved", "resolved")
    ]
    counts = {role: RoleCounts() for role in ("reader", "judge")}
    for row, want in zip(by_arm[arm], expected, strict=True):
        role_counts = counts[want["role"]]
        if want["event"] == "resolved":
            usage = row.pop("known_usage", None)
            if type(usage) is not bool or (want["role"] == "judge" and usage):
                raise PreflightError("held-out physical attempt lacks a terminal usage state")
            role_counts.completed += 1
            role_counts.known_usage += int(usage)
            role_counts.unknown_usage += int(not usage)
        else:
            role_counts.attempted += 1
        if row != want:
            raise PreflightError("held-out physical attempt order or resolution differs")
    return counts


def _valid_heldout_result(
    row: Mapping[str, Any], selection: QwenSelection, arm: str, category: str
) -> bool:
    from memspine_evals.judge import JudgeScale

    meta = row.get("meta")
    score = row.get("score")
    return (
        row.get("type_label") == category
        and row.get("scale") == JudgeScale.BINARY.value
        and row.get("run_id") == f"{selection.run_id}--{arm}"
        and row.get("system_id") == arm
        and row.get("protocol_id") == selection.protocol_id
        and type(row.get("model_calls")) is int
        and row["model_calls"] == 2
        and isinstance(row.get("question"), str)
        and isinstance(row.get("answer"), str)
        and type(row.get("context_tokens")) is int
        and 0 <= row["context_tokens"] <= 4096
        and isinstance(meta, dict)
        and "judge_prompt_id" not in meta
        and isinstance(meta.get("judge_raw"), str)
        and bool(meta["judge_raw"].strip())
        and type(score) in (int, float)
        and score in (0, 1)
    )


def _valid_abstention_result(row: Mapping[str, Any], selection: QwenSelection, arm: str) -> bool:
    from memspine_evals.judge import ABSTENTION_GOLD, JudgeScale

    meta = row.get("meta")
    recall = row.get("recall")
    score = row.get("score")
    return (
        row.get("type_label") == "cat5"
        and row.get("gold") == ABSTENTION_GOLD
        and row.get("scale") == JudgeScale.BINARY.value
        and row.get("run_id") == f"{selection.run_id}--{arm}"
        and row.get("system_id") == arm
        and row.get("protocol_id") == selection.protocol_id
        and type(row.get("model_calls")) is int
        and row["model_calls"] == 2
        and isinstance(meta, dict)
        and meta.get("judge_prompt_id") == ABSTENTION_PROMPT_ID
        and type(meta.get("adapter_category")) is int
        and meta["adapter_category"] == 5
        and meta.get("adapter_abstention") is True
        and meta.get("adapter_gold_turn_ids") == []
        and isinstance(recall, dict)
        and bool(recall)
        and all(value is None for value in recall.values())
        and type(score) in (int, float)
        and score in (0, 1)
    )


def account_selected(
    root: Path,
    *,
    selection: QwenSelection = PILOT_SELECTION,
    execution_arms: Sequence[str] = QA_ARMS,
) -> dict[str, Any]:
    """Derive the executed arms' denominators from durable result streams."""
    selected_count = len(selection.query_ids)
    accounting: dict[str, Any] = {}
    for arm in execution_arms:
        directory = root / "runs" / f"{selection.run_id}--{arm}"
        rows: dict[str, dict[str, Any]] = {}
        errors: list[str] = []
        stream_summary = None
        stream_manifest = None
        stream_kinds = []
        strict_stream = selection.is_abstention or selection.is_heldout
        label = "heldout" if selection.is_heldout else "abstention"
        expected_categories = dict(zip(selection.query_ids, selection.heldout_categories))
        stream = directory / "results.jsonl"
        if stream.is_file():
            try:
                for line in stream.read_text(encoding="utf-8").splitlines():
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        errors.append("malformed_result_stream")
                        continue
                    if strict_stream:
                        kind = row.get("kind")
                        stream_kinds.append(kind)
                        if kind == "manifest":
                            stream_manifest = {
                                key: value for key, value in row.items() if key != "kind"
                            }
                        if kind == "summary":
                            stream_summary = {
                                key: value for key, value in row.items() if key != "kind"
                            }
                    if row.get("kind") != "result":
                        continue
                    key = f"{row.get('item_id')}/{row.get('query_id')}"
                    if key not in selection.query_ids or key in rows:
                        errors.append("foreign_or_duplicate_result")
                    elif row.get("status") not in (
                        "completed",
                        "truncated",
                        "error",
                        "unattempted",
                    ):
                        errors.append("unknown_result_status")
                    else:
                        rows[key] = row
            except (OSError, ValueError, TypeError):
                errors.append("unreadable_result_stream")
            if strict_stream and (
                tuple(rows) != selection.query_ids
                or stream_kinds != ["manifest", *(["result"] * selected_count), "summary", "cost"]
            ):
                errors.append(f"{label}_result_stream_order_or_inventory_differs")
        questions: list[dict[str, Any]] = []
        for key in selection.query_ids:
            row = rows.get(key)
            status = row["status"] if row is not None else "unattempted"
            gold = row.get("gold") if row is not None else None
            has_gold = isinstance(gold, str) and bool(gold.strip())
            score = row.get("score") if row is not None else None
            answer_truncated = row.get("answer_truncated") if row is not None else None
            context_truncated = row.get("context_truncated") if row is not None else None
            error = row.get("error") if row is not None else None
            gradeable = status in ("completed", "truncated") and has_gold
            # The QA harness marks answer truncation in status and tracks context separately.
            if (
                row is not None
                and status in ("completed", "truncated")
                and (
                    answer_truncated is not (status == "truncated")
                    or type(context_truncated) is not bool
                    or "error" not in row
                    or error is not None
                )
            ):
                errors.append("inconsistent_finished_result")
                gradeable = False
            valid_score = (
                isinstance(score, (int, float)) and type(score) is not bool and 0 <= score <= 1
            )
            if gradeable and not valid_score:
                errors.append("invalid_defined_score")
                gradeable = False
            if (
                selection.is_abstention
                and status in ("completed", "truncated")
                and (row is None or not _valid_abstention_result(row, selection, arm))
            ):
                errors.append("abstention_result_route_or_shape_differs")
                gradeable = False
            if (
                selection.is_heldout
                and gradeable
                and not _valid_heldout_result(row, selection, arm, expected_categories[key])
            ):
                errors.append("heldout_result_route_or_shape_differs")
                gradeable = False
            questions.append(
                {
                    "query_id": key,
                    "status": status,
                    "raw_result_present": row is not None,
                    "source": (
                        "harness_result"
                        if row is not None
                        else "pilot_selected_denominator"
                        if selection.is_pilot
                        else "full_dev_selected_denominator"
                        if selection.is_full_dev
                        else "abstention_selected_denominator"
                        if selection.is_abstention
                        else "heldout_selected_denominator"
                        if selection.is_heldout
                        else "bounded_selected_denominator"
                    ),
                    "gold_present": has_gold if row is not None else None,
                    "answer_truncated": answer_truncated,
                    "context_truncated": context_truncated,
                    "error_present": error is not None if row is not None else None,
                    "score": score if valid_score else None,
                    "scored": gradeable,
                }
            )
        attempted = sum(item["status"] != "unattempted" for item in questions)
        completed = sum(item["status"] == "completed" for item in questions)
        truncated = sum(item["status"] == "truncated" for item in questions)
        finished = completed + truncated
        scored = sum(item["scored"] for item in questions)
        query_errors = sum(item["status"] == "error" for item in questions)
        eligible_errors = sum(
            item["status"] == "error" and item["gold_present"] is True for item in questions
        )
        summary_path = directory / "summary.json"
        summary: dict[str, Any] | None = None
        if summary_path.is_file():
            try:
                payload = json.loads(summary_path.read_text(encoding="utf-8"))
                if isinstance(payload, dict):
                    summary = payload
                else:
                    errors.append("malformed_summary")
            except (OSError, ValueError, TypeError):
                errors.append("unreadable_summary")
        raw = summary.get("summary", {}) if isinstance(summary, dict) else {}
        if not isinstance(raw, dict):
            errors.append("malformed_summary")
            raw = {}
        if summary is not None and (
            raw.get("n_queries") != finished
            or raw.get("n_errors") != query_errors
            or raw.get("n_scheduled") != len(rows)
        ):
            errors.append("summary_result_count_mismatch")
        if strict_stream and summary is not None and raw != stream_summary:
            errors.append(f"{label}_raw_summary_differs")
        if selection.is_heldout and summary is not None:
            summary_manifest = summary.get("manifest")
            if not _valid_heldout_manifest(stream_manifest, summary_manifest, selection, arm):
                errors.append("heldout_raw_manifest_differs")
        measured_total = sum(float(item["score"]) for item in questions if item["scored"])
        failure_score = raw.get("failure_score", 0.0)
        if type(failure_score) not in (int, float) or not math.isfinite(failure_score):
            errors.append("summary_failure_score_missing")
            failure_score = 0.0
        elif failure_score != 0:
            errors.append("summary_failure_score_changed")
        score_mean = (
            round(
                (measured_total + eligible_errors * failure_score) / (scored + eligible_errors), 4
            )
            if scored and summary is not None and not errors
            else None
        )
        measured_mean = (
            round(measured_total / scored, 4)
            if scored and summary is not None and not errors
            else None
        )
        accounting[arm] = {
            "selected": selected_count,
            "attempted": attempted,
            "completed": completed,
            "truncated": truncated,
            "finished": finished,
            "scored": scored,
            "query_errors": query_errors,
            "eligible_errors": eligible_errors,
            "unattempted": selected_count - attempted,
            "questions": questions,
            "quality": {
                "state": (
                    "available"
                    if scored == selected_count
                    and summary is not None
                    and not errors
                    and query_errors == 0
                    else "partial"
                    if scored and summary is not None and not errors
                    else "unavailable"
                ),
                "score_mean": score_mean if scored and not errors else None,
                "score_mean_measured": measured_mean if scored and not errors else None,
                "scored_denominator": scored,
                "selected_denominator": selected_count,
            },
            "raw_runner_scheduled": raw.get("n_scheduled"),
            "raw_runner_aborted": summary.get("aborted") if summary is not None else None,
            "integrity_errors": errors,
            "summary_present": summary is not None,
        }
    return accounting


def validate_success(
    root: Path,
    accounting: Mapping[str, Any],
    ledger: SharedAttemptLedger | None = None,
    *,
    selection: QwenSelection = PILOT_SELECTION,
) -> None:
    """Keep stream and summary incompleteness visible; never infer a score."""
    selected_count = len(selection.query_ids)
    if ledger is None or ledger.selected_count != selected_count:
        raise PreflightError("reader or judge request accounting incomplete")
    comparability = [ledger.prior_baseline.manifest] if ledger.prior_baseline is not None else []
    for arm in ledger.by_arm:
        _validate_accounted_arm(root, arm, accounting[arm], ledger, selection)
        if selection.is_heldout:
            summary = json.loads(
                (root / "runs" / f"{selection.run_id}--{arm}" / "summary.json").read_text(
                    encoding="utf-8"
                )
            )
            comparability.append(summary["manifest"])
    if selection.is_heldout:
        if len(comparability) != 2:
            raise PreflightError("held-out arm manifests are incomplete")
        _require_compatible_heldout_manifests(*comparability)


def _require_compatible_heldout_manifests(
    baseline: Mapping[str, Any], memory: Mapping[str, Any]
) -> None:
    from memspine_evals.manifest import comparability_key

    key = baseline.get("comparability_key")
    if (
        key != memory.get("comparability_key")
        or key != comparability_key(baseline)
        or key != comparability_key(memory)
        or any(
            json.dumps(baseline[field], sort_keys=True, default=str)
            != json.dumps(memory[field], sort_keys=True, default=str)
            for field in ("reader", "judge", "protocol", "token_counter")
        )
    ):
        raise PreflightError("held-out arm manifests are incompatible")


def _validate_accounted_arm(
    root: Path,
    arm: str,
    item: Mapping[str, Any],
    ledger: SharedAttemptLedger,
    selection: QwenSelection,
) -> None:
    selected_count = len(selection.query_ids)
    questions = item["questions"]
    if (
        item["selected"] != selected_count
        or item["attempted"] != selected_count
        or item["finished"] != selected_count
        or item["finished"] != item["completed"] + item["truncated"]
        or item["completed"] != sum(q["status"] == "completed" for q in questions)
        or item["truncated"] != sum(q["status"] == "truncated" for q in questions)
        or item["query_errors"] != 0
        or item["unattempted"] != 0
        or item["scored"] != selected_count
        or tuple(q["query_id"] for q in questions) != selection.query_ids
        or not all(q["raw_result_present"] and q["scored"] for q in questions)
        or item["quality"]["state"] != "available"
        or item["integrity_errors"]
        or not item["summary_present"]
    ):
        raise PreflightError("selected question accounting incomplete")
    for role in ("reader", "judge"):
        counts = ledger.by_arm[arm][role]
        if (
            counts.attempted != selected_count
            or counts.completed != selected_count
            or counts.errors != 0
            or counts.unknown_outcome != 0
            or counts.known_usage + counts.unknown_usage != selected_count
        ):
            raise PreflightError("reader or judge request accounting incomplete")
    summary = json.loads(
        (root / "runs" / f"{selection.run_id}--{arm}" / "summary.json").read_text(encoding="utf-8")
    )
    raw = summary.get("summary", {})
    expected_counts = {
        "n_queries": item["finished"],
        "n_errors": 0,
        "n_scheduled": selected_count,
        "n_truncated": item["truncated"],
        "n_unattempted": 0,
    }
    if (selection.is_abstention or selection.is_heldout) and (
        type(raw.get("model_calls")) is not int
        or raw["model_calls"] != 2 * selected_count
        or type(summary.get("judge_model_calls")) is not int
        or summary["judge_model_calls"] != selected_count
        or type(summary.get("loop_model_calls")) is not int
        or summary["loop_model_calls"] != selected_count
    ):
        raise PreflightError("paired QA raw model call accounting differs")
    if selection.is_heldout:
        observed_counts = _heldout_attempt_counts(
            ledger.attempt_stream, selection, arm, tuple(ledger.by_arm)
        )
        if observed_counts != ledger.by_arm[arm]:
            raise PreflightError("held-out raw and measured attempt accounting differ")
        _validate_heldout_trace(root, selection, arm)
        ingest = summary.get("ingest_timing", {}).get("per_item", {})
        if (
            set(ingest) != {selection.item_id}
            or ingest[selection.item_id].get("turns") != selection.heldout_history_turns
        ):
            raise PreflightError("held-out raw summary lacks complete history")
    if (
        summary.get("aborted") is not False
        or any(
            type(raw.get(key)) is not int or raw[key] != value
            for key, value in expected_counts.items()
        )
        or raw.get("failure_score") != 0
        or any(
            type(raw.get(key)) not in (int, float) or raw[key] != item["quality"][key]
            for key in ("score_mean", "score_mean_measured")
        )
        or summary.get("engine_llm_usage") != {}
        or summary.get("engine_prompt_usage") != {}
    ):
        raise PreflightError("QA summary or zero Engine generation proof incomplete")


def _import_failure_detail(exc: BaseException, phase: str) -> dict[str, Any]:
    """Retain only structured audit metadata, never exception payload text."""
    detail: dict[str, Any] = {"phase": phase, "error_class": type(exc).__name__}
    if isinstance(exc, (EvidenceError, ImportAuditError)) and exc.diagnostic is not None:
        detail["audit"] = exc.diagnostic
    observed: list[dict[str, str | None]] = []
    for name, module in sorted(sys.modules.items()):
        if not (
            name == "memspine"
            or name.startswith("memspine.")
            or name == "memspine_evals"
            or name.startswith("memspine_evals.")
            or name in HELPER_MODULES
        ):
            continue
        origin = getattr(module, "__file__", None)
        safe_origin = (
            "<absolute __file__>"
            if isinstance(origin, str) and Path(origin).is_absolute()
            else "<relative __file__>"
            if isinstance(origin, str)
            else "<no __file__>"
        )
        observed.append({"name": name, "origin": safe_origin})
    detail["loaded_owned_modules"] = observed[:64]
    detail["loaded_owned_modules_truncated"] = len(observed) > 64
    return detail


def _check_heldout_continuation(
    binding: EvalRuntimeBinding,
    output: Path,
    continuation_path: Path,
    continuation_sha: str,
    preflight_sha: str | None,
    ledger_sha: str | None,
    *,
    partial_recovery: bool = False,
) -> dict[str, Any]:
    from eval_local_qwen_profile import _unique_object

    original = HELDOUT_ORIGINAL_CONTROL_ROOT
    recovery = HELDOUT_RECOVERY_CONTROL_ROOT
    destination = HELDOUT_PARTIAL_CONTROL_ROOT if partial_recovery else recovery
    expected_lineage = recovery / "selection/heldout-continuation.json"
    lineage_pin = {"path": str(continuation_path), "sha256": continuation_sha}
    if (
        original == destination
        or output.resolve() != destination / "batch-process/qa"
        or continuation_path != expected_lineage
        or (not partial_recovery and lineage_pin != binding.inputs.get("heldout_continuation"))
        or not destination.is_relative_to(binding.runtime_root / "tests/verification-results")
        or binding.harness_root != binding.runtime_root
        or binding.tooling_root != binding.runtime_root
        or binding.runtime_head == HELDOUT_ORIGINAL_HEAD
    ):
        raise PreflightError("held-out continuation checkout or destination differs")
    path, _ = _file_pin(lineage_pin, "held-out continuation")
    if path != expected_lineage:
        raise PreflightError("held-out continuation control path differs")
    originals = {
        name: {"path": str((original / relative).resolve(strict=True)), "sha256": sha}
        for name, (relative, sha) in HELDOUT_ORIGINAL_FILES.items()
    }
    caps = binding.context_protocol
    limits = {
        "reader": caps["reader_attempts_max"],
        "judge": caps["judge_attempts_max"],
        "generation": caps["generation_attempts_max"],
    }
    zero = dict.fromkeys(limits, 0)
    lineage = json.loads(path.read_bytes(), object_pairs_hook=_unique_object)
    if lineage != {
        "kind": HELDOUT_CONTINUATION_KIND,
        "original_control_root": str(original),
        "recovery_control_root": str(recovery),
        "original_runtime_head": HELDOUT_ORIGINAL_HEAD,
        "original": originals,
        "limits": limits,
        "prior_attempts": zero,
        "prior_machine_payload_access": True,
    } or any(type(lineage["prior_attempts"][role]) is not int for role in zero):
        raise PreflightError("held-out continuation lineage or original authority differs")
    sources = {name: _file_pin(pin, f"original {name}")[0] for name, pin in originals.items()}
    if (
        preflight_sha != originals["selected_preflight"]["sha256"]
        or ledger_sha != originals["ledger"]["sha256"]
        or binding.inputs["heldout_plan"]
        != {
            "path": str(destination / "selection/heldout-plan.json"),
            "sha256": originals["plan"]["sha256"],
        }
    ):
        raise PreflightError("held-out continuation plan, preflight or reservation differs")
    for name in ("plan", "ledger", "selected_preflight"):
        relative, sha = HELDOUT_ORIGINAL_FILES[name]
        copied, _ = _file_pin(
            {"path": str(destination / relative), "sha256": sha}, f"copied {name}"
        )
        if copied != destination / relative:
            raise PreflightError("held-out continuation copy path differs")

    def read(name: str) -> dict[str, Any]:
        return json.loads(sources[name].read_bytes(), object_pairs_hook=_unique_object)

    terminal = read("terminal")
    launch = read("launch")
    prior = read("runner_receipt")
    accounting = read("accounting")
    failed_group = read("failed_group_receipt")
    source_manifest = read("source_manifest")
    commit = read("commit_receipt")
    original_binding = read("source_pins")
    expected_groups = [
        {
            "item_id": HELDOUT_ITEM_IDS[0],
            "status": "failed",
            "receipt_sha256": originals["failed_group_receipt"]["sha256"],
        },
        *({"item_id": item, "status": "unattempted"} for item in HELDOUT_ITEM_IDS[1:]),
    ]
    if (
        terminal.get("kind") != "HELDOUT_FACTUAL_BATCH_TERMINAL"
        or terminal.get("accepted") is not False
        or terminal.get("stage") != "sealed_runner"
        or terminal.get("failure_type") != "ValueError"
        or terminal.get("runner_returncode") != 1
        or terminal.get("launch") != originals["launch"]
        or terminal.get("runner_receipt") != originals["runner_receipt"]
        or terminal.get("exposure_ledger") != originals["ledger"]
        or launch.get("kind") != "HELDOUT_FACTUAL_SEALED_LAUNCH"
        or Path(launch.get("output", "")) != original / "batch-process/qa"
        or launch.get("exposure_ledger") != originals["ledger"]
        or launch.get("selected_preflight") != originals["selected_preflight"]
        or launch.get("selection") != originals["plan"]
        or launch.get("source_pins") != originals["source_pins"]
        or launch.get("reviews", {}).get("source_manifest") != originals["source_manifest"]
        or launch.get("reviews", {}).get("commit_receipt") != originals["commit_receipt"]
        or Path(source_manifest.get("source_root", "")) != original.parents[2]
        or source_manifest.get("heldout_selection") != originals["plan"]
        or commit.get("kind") != "EXACT_REVIEWED_SOURCE_COMMIT"
        or commit.get("head") != HELDOUT_ORIGINAL_HEAD
        or commit.get("clean") is not True
        or commit.get("source_manifest_sha256") != originals["source_manifest"]["sha256"]
        or original_binding.get("runtime", {}).get("head") != HELDOUT_ORIGINAL_HEAD
        or Path(original_binding.get("runtime", {}).get("root", "")) != original.parents[2]
        or original_binding.get("inputs", {}).get("heldout_plan") != originals["plan"]
        or original_binding.get("context_protocol") != caps
        or prior.get("kind") != "LOCOMO_HELDOUT_LOCAL_QWEN_FACTUAL_QA"
        or prior.get("runtime_binding", {}).get("runtime_head") != HELDOUT_ORIGINAL_HEAD
        or prior.get("runtime_binding", {}).get("source_pins_sha256")
        != originals["source_pins"]["sha256"]
        or prior.get("complete") is not False
        or prior.get("errors") != ["heldout_group_failed"]
        or prior.get("groups") != expected_groups
        or prior.get("heldout_schedule_sha256") != originals["schedule"]["sha256"]
        or prior.get("exposure_ledger_sha256") != ledger_sha
        or prior.get("selected_preflight_sha256") != preflight_sha
        or prior.get("question_accounting_sha256") != originals["accounting"]["sha256"]
        or prior.get("question_accounting_path") != "question-accounting.json"
        or accounting.get("kind") != "LOCOMO_SELECTED_QUESTION_ACCOUNTING_V1"
        or failed_group.get("item_id") != HELDOUT_ITEM_IDS[0]
        or failed_group.get("error") != "FileNotFoundError"
        or failed_group.get("complete") is not False
        or failed_group.get("execution") is not None
        or failed_group.get("integrity") != {}
        or any((original / "batch-process/qa/groups").glob("*/physical-attempts.jsonl"))
    ):
        raise PreflightError(
            "held-out continuation original terminal, launch or setup failure differs"
        )
    first_ids = failed_group.get("query_ids")
    if not isinstance(first_ids, list) or not 1 <= len(first_ids) <= limits["reader"] // 2:
        raise PreflightError("held-out continuation failed-group denominator differs")
    expected = _generation_receipt(_empty_arm_roles(), limits["reader"] // 2)
    first_expected = _generation_receipt(_empty_arm_roles(), len(first_ids))
    for record, reference in (
        (prior, expected),
        (accounting, expected),
        (failed_group, first_expected),
    ):
        if json.dumps(record.get("generation_attempts"), sort_keys=True) != json.dumps(
            reference, sort_keys=True
        ):
            raise PreflightError("held-out continuation requires reconciled zero prior attempts")

    return {
        "lineage_sha256": continuation_sha,
        "original_runtime_head": HELDOUT_ORIGINAL_HEAD,
        "new_runtime_head": binding.runtime_head,
        "original_exposure_ledger_sha256": ledger_sha,
        "original_selected_preflight_sha256": preflight_sha,
        "original_heldout_schedule_sha256": originals["schedule"]["sha256"],
        "prior_machine_payload_access": True,
        "new_machine_payload_access": False,
        "prior_attempts": zero,
    }


def _prior_role_counts(count: int) -> dict[str, RoleCounts]:
    return {
        "reader": RoleCounts(attempted=count, completed=count, known_usage=count),
        "judge": RoleCounts(attempted=count, completed=count, unknown_usage=count),
    }


def _check_partial_heldout_continuation(
    binding: EvalRuntimeBinding,
    output: Path,
    control_path: Path,
    control_sha: str,
    preflight_sha: str | None,
    ledger_sha: str | None,
) -> dict[str, Any]:
    from eval_local_qwen_profile import _unique_object

    destination = HELDOUT_PARTIAL_CONTROL_ROOT
    partial = HELDOUT_RECOVERY_CONTROL_ROOT
    expected_control = destination / "selection/heldout-partial-continuation.json"
    control_pin = {"path": str(control_path), "sha256": control_sha}
    if (
        partial == destination
        or output.resolve() != destination / "batch-process/qa"
        or control_path != expected_control
        or control_pin != binding.inputs.get("heldout_partial_continuation")
        or "heldout_continuation" in binding.inputs
        or binding.runtime_head in (HELDOUT_ORIGINAL_HEAD, HELDOUT_PARTIAL_RUNTIME_HEAD)
    ):
        raise PreflightError("held-out partial continuation checkout or destination differs")
    path, _ = _file_pin(control_pin, "held-out partial continuation")
    if path != expected_control:
        raise PreflightError("held-out partial continuation control path differs")
    original = {
        name: {"path": str((partial / relative).resolve(strict=True)), "sha256": sha}
        for name, (relative, sha) in HELDOUT_PARTIAL_FILES.items()
    }
    count = HELDOUT_PRIOR_BASELINE_COUNT
    zero_path = partial / "selection/heldout-continuation.json"
    zero_pin = {"path": str(zero_path), "sha256": HELDOUT_PARTIAL_ZERO_LINEAGE_SHA256}
    baseline_ref = {
        "item_id": HELDOUT_ITEM_IDS[0],
        "arm": BASELINE,
        "questions": count,
        **{
            name: {"path": str((partial / relative).resolve(strict=True)), "sha256": sha}
            for name, (relative, sha) in HELDOUT_PRIOR_BASELINE_FILES.items()
        },
        "physical_ledger": original["physical_ledger"],
    }
    caps = binding.context_protocol
    limits = {
        "reader": caps["reader_attempts_max"],
        "judge": caps["judge_attempts_max"],
        "generation": caps["generation_attempts_max"],
    }
    spent = {"reader": count, "judge": count, "generation": 2 * count}
    remaining = {role: value - spent[role] for role, value in limits.items()}
    control = json.loads(path.read_bytes(), object_pairs_hook=_unique_object)
    expected_control = {
        "kind": HELDOUT_PARTIAL_KIND,
        "original_control_root": str(HELDOUT_ORIGINAL_CONTROL_ROOT),
        "partial_control_root": str(partial),
        "recovery_control_root": str(destination),
        "original_runtime_head": HELDOUT_ORIGINAL_HEAD,
        "partial_runtime_head": HELDOUT_PARTIAL_RUNTIME_HEAD,
        "zero_continuation": zero_pin,
        "partial": original,
        "prior_baseline": baseline_ref,
        "prior_attempts": spent,
        "new_limits": remaining,
        "limits": limits,
        "prior_machine_payload_access": True,
    }
    if json.dumps(control, sort_keys=True) != json.dumps(expected_control, sort_keys=True):
        raise PreflightError("held-out partial continuation lineage differs")
    zero = _check_heldout_continuation(
        binding,
        output,
        zero_path,
        zero_pin["sha256"],
        preflight_sha,
        ledger_sha,
        partial_recovery=True,
    )
    paths = {name: _file_pin(pin, f"partial run {name}")[0] for name, pin in original.items()}
    for name in HELDOUT_PRIOR_BASELINE_FILES:
        _file_pin(baseline_ref[name], f"prior baseline {name}")

    def read(name: str) -> Any:
        return json.loads(paths[name].read_bytes(), object_pairs_hook=_unique_object)

    terminal = read("terminal")
    launch = read("launch")
    launcher_claim = read("launcher_claim")
    runner_claim = read("runner_claim")
    prior = read("runner_receipt")
    source = read("source_manifest")
    commit = read("commit_receipt")
    source_pins = read("source_pins")
    old_launch_path, old_launch_sha = HELDOUT_ORIGINAL_FILES["launch"]
    prior_identity = prior.get("heldout_continuation", {})
    expected_groups = [
        {
            "item_id": HELDOUT_ITEM_IDS[0],
            "status": "failed",
            "receipt_sha256": original["group_receipt"]["sha256"],
        },
        *({"item_id": item, "status": "unattempted"} for item in HELDOUT_ITEM_IDS[1:]),
    ]
    if (
        terminal.get("kind") != "HELDOUT_FACTUAL_BATCH_TERMINAL"
        or terminal.get("accepted") is not False
        or terminal.get("stage") != "sealed_runner"
        or terminal.get("failure_type") != "ValueError"
        or terminal.get("runner_returncode") != 1
        or terminal.get("launch") != original["launch"]
        or terminal.get("runner_receipt") != original["runner_receipt"]
        or terminal.get("exposure_ledger") != original["ledger"]
        or launch.get("kind") != "HELDOUT_FACTUAL_SEALED_CONTINUATION_LAUNCH"
        or launch.get("original_launch")
        != {"path": str(HELDOUT_ORIGINAL_CONTROL_ROOT / old_launch_path), "sha256": old_launch_sha}
        or launch.get("heldout_continuation") != zero_pin
        or launch.get("continuation_launch_claim") != original["launcher_claim"]
        or launch.get("new_exposure_reserved") is not False
        or launch.get("selected_preflight_reexecuted") is not False
        or Path(launch.get("output", "")) != partial / "batch-process/qa"
        or launch.get("exposure_ledger") != original["ledger"]
        or launch.get("selected_preflight") != original["selected_preflight"]
        or launch.get("selection") != original["plan"]
        or launch.get("source_pins") != original["source_pins"]
        or launch.get("reviews", {}).get("source_manifest") != original["source_manifest"]
        or launch.get("reviews", {}).get("commit_receipt") != original["commit_receipt"]
        or launcher_claim.get("kind") != "HELDOUT_CONTINUATION_LAUNCH_CLAIM"
        or launcher_claim.get("heldout_continuation") != zero_pin
        or launcher_claim.get("new_runtime_head") != HELDOUT_PARTIAL_RUNTIME_HEAD
        or launcher_claim.get("original_runtime_head") != HELDOUT_ORIGINAL_HEAD
        or launcher_claim.get("prior_attempts") != zero["prior_attempts"]
        or runner_claim
        != {
            "kind": "LOCOMO_HELDOUT_CONTINUATION_STARTED",
            "lineage_sha256": zero_pin["sha256"],
            "new_runtime_head": HELDOUT_PARTIAL_RUNTIME_HEAD,
            "original_runtime_head": HELDOUT_ORIGINAL_HEAD,
            "original_exposure_ledger_sha256": ledger_sha,
        }
        or Path(source.get("source_root", "")) != partial.parents[2]
        or source.get("heldout_selection") != original["plan"]
        or source.get("heldout_continuation") != zero_pin
        or commit.get("kind") != "EXACT_REVIEWED_SOURCE_COMMIT"
        or commit.get("head") != HELDOUT_PARTIAL_RUNTIME_HEAD
        or commit.get("clean") is not True
        or commit.get("source_manifest_sha256") != original["source_manifest"]["sha256"]
        or Path(source_pins.get("runtime", {}).get("root", "")) != partial.parents[2]
        or source_pins.get("runtime", {}).get("head") != HELDOUT_PARTIAL_RUNTIME_HEAD
        or source_pins.get("context_protocol") != caps
        or source_pins.get("inputs", {}).get("heldout_continuation") != zero_pin
        or prior.get("kind") != "LOCOMO_HELDOUT_LOCAL_QWEN_FACTUAL_QA"
        or prior.get("runtime_binding", {}).get("runtime_head") != HELDOUT_PARTIAL_RUNTIME_HEAD
        or prior.get("runtime_binding", {}).get("source_pins_sha256")
        != original["source_pins"]["sha256"]
        or prior.get("complete") is not False
        or prior.get("errors") != ["heldout_group_failed"]
        or prior.get("groups") != expected_groups
        or prior.get("heldout_schedule_sha256") != zero["original_heldout_schedule_sha256"]
        or prior.get("exposure_ledger_sha256") != ledger_sha
        or prior.get("selected_preflight_sha256") != preflight_sha
        or prior.get("question_accounting_sha256") != original["accounting"]["sha256"]
        or prior_identity.get("lineage_sha256") != zero_pin["sha256"]
        or prior_identity.get("prior_machine_payload_access") is not True
        or prior_identity.get("new_machine_payload_access") is not True
        or prior_identity.get("prior_attempts") != zero["prior_attempts"]
        or prior_identity.get("new_attempts") != spent
        or prior_identity.get("combined_attempts") != spent
    ):
        raise PreflightError("held-out partial continuation earlier launch or terminal differs")

    group = read("group_receipt")
    accounting = read("accounting")
    group_root = paths["group_receipt"].parent
    memory_summary_path = group_root / f"{HELDOUT_PRIOR_RUN}--{PROFILE_NAME}/summary.json"
    if group.get("integrity") != _heldout_group_integrity(group_root):
        raise PreflightError("held-out partial continuation prior group artifacts differ")
    memory_summary = json.loads(memory_summary_path.read_bytes(), object_pairs_hook=_unique_object)
    if (
        group.get("item_id") != HELDOUT_ITEM_IDS[0]
        or group.get("complete") is not False
        or group.get("execution") is not None
        or group.get("error") != "PreflightError"
        or memory_summary.get("aborted") is not True
        or memory_summary.get("abort_reason") != "PreflightError"
        or memory_summary.get("abort_message")
        != "actual Engine configuration differs from prestart audit"
        or memory_summary.get("loop_model_calls") != 0
        or memory_summary.get("judge_model_calls") != 0
        or any(
            memory_summary.get("summary", {}).get(name) != 0
            for name in ("n_errors", "n_queries", "n_scheduled", "n_unattempted", "model_calls")
        )
        or list((partial / "batch-process/qa/groups").glob("*/physical-attempts.jsonl"))
        != [paths["physical_ledger"]]
        or type(group.get("query_ids")) is not list
        or len(group["query_ids"]) != count
    ):
        raise PreflightError("held-out partial continuation expected pre-query failure differs")
    role_counts = _empty_arm_roles()
    role_counts[BASELINE] = _prior_role_counts(count)
    full = _generation_receipt(role_counts, limits["reader"] // 2)
    scoped = _generation_receipt(role_counts, count)
    for record, expected in ((prior, full), (accounting, full), (group, scoped)):
        if json.dumps(record.get("generation_attempts"), sort_keys=True) != json.dumps(
            expected, sort_keys=True
        ):
            raise PreflightError("held-out partial continuation spent attempts differ")
    return {
        **zero,
        "lineage_sha256": control_sha,
        "partial_runtime_head": HELDOUT_PARTIAL_RUNTIME_HEAD,
        "prior_attempts": spent,
        "prior_baseline": baseline_ref,
        "prior_group_receipt": original["group_receipt"],
        "new_limits": remaining,
    }


def _check_heldout_seal(
    binding: EvalRuntimeBinding,
    output: Path,
    exposure_ledger: Path | None,
    expected_exposure_ledger_sha256: str | None,
    *,
    reservation_head: str | None = None,
) -> None:
    from eval_local_qwen_profile import _unique_object

    plan = _input(binding, "heldout_plan")
    if plan.name != "heldout-plan.json" or plan.parent.name != "selection":
        raise PreflightError("held-out plan is outside the reviewed selection directory")
    expected_output = plan.parent.parent / "batch-process" / "qa"
    expected_ledger = expected_output.parent / "_logs" / "blind_exposure.jsonl"
    if (
        output.resolve() != expected_output
        or exposure_ledger is None
        or exposure_ledger.resolve(strict=True) != expected_ledger
        or not expected_exposure_ledger_sha256
    ):
        raise PreflightError("held-out QA requires its one-shot reserved exposure")
    ledger, _ = _file_pin(
        {"path": str(exposure_ledger), "sha256": expected_exposure_ledger_sha256},
        "held-out exposure ledger",
    )
    entries = ledger.read_text(encoding="utf-8").splitlines()
    if len(entries) != 1:
        raise PreflightError("held-out exposure ledger must have exactly one reservation")
    seal = json.loads(entries[0], object_pairs_hook=_unique_object)
    timestamp = datetime.fromisoformat(seal.pop("timestamp"))
    plan_sha = binding.inputs["heldout_plan"]["sha256"]
    sealed_head = binding.runtime_head if reservation_head is None else reservation_head
    if (
        timestamp.tzinfo != UTC
        or seal
        != {
            "set_id": "locomo-heldout-factual-956-categories-1-4",
            "slice_hash": HELDOUT_ROLE_SHA256,
            "arm": {
                "run_id": "heldout-memspine-vs-bm25",
                "commit": sealed_head,
                "flags_hash": plan_sha,
                "signature": f"{sealed_head}+{plan_sha}",
                "identity_status": "identity",
            },
            "ref_run": "bm25-qwen35-9b",
            "comparability_key": None,
            "verdict": "RESERVED_BEFORE_PAYLOAD",
            "reexpose": None,
            "prior_exposures": 0,
        }
        or type(seal["prior_exposures"]) is not int
    ):
        raise PreflightError("held-out launch lacks the reviewed exposure reservation")


def _write_heldout_json(path: Path, payload: Mapping[str, Any]) -> str:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, indent=2, sort_keys=True)
        stream.write("\n")
    return sha256_file(path)[1]


def _heldout_group_integrity(group_root: Path) -> dict[str, str]:
    artifacts = [
        path
        for directory in ("diagnostics", "runs")
        for path in sorted((group_root / directory).rglob("*"))
        if path.is_file()
    ]
    attempts = group_root / "physical-attempts.jsonl"
    if attempts.is_file():
        artifacts.append(attempts)
    integrity = {}
    for path in artifacts:
        if path.resolve(strict=True) != path:
            raise PreflightError("held-out group evidence path changed")
        integrity[path.relative_to(group_root).as_posix()] = sha256_file(path)[1]
    return integrity


def _completed_heldout_groups_match(root: Path, groups: Sequence[Mapping[str, Any]]) -> bool:
    """Recheck each completed group's original receipt and exact artifact inventory."""
    try:
        for group in groups:
            if group["status"] != "complete":
                continue
            group_root = root / "groups" / group["item_id"]
            path = group_root / "receipt.json"
            if path.resolve(strict=True) != path:
                return False
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != group["receipt_sha256"]:
                return False
            receipt = json.loads(raw)
            if (
                not isinstance(receipt, dict)
                or receipt.get("complete") is not True
                or receipt.get("item_id") != group["item_id"]
                or receipt.get("integrity") != _heldout_group_integrity(group_root)
            ):
                return False
    except (OSError, ValueError):
        return False
    return True


def _require_prior_baseline_unchanged(prior: PriorHeldoutBaseline) -> None:
    path, _ = _file_pin(prior.group_receipt, "prior held-out group receipt")
    if path.parent != prior.root or _heldout_group_integrity(prior.root) != prior.integrity:
        raise PreflightError("held-out partial continuation prior baseline artifacts changed")


def _admit_prior_baseline(
    continuation: Mapping[str, Any],
    selection: QwenSelection,
    binding: EvalRuntimeBinding,
) -> PriorHeldoutBaseline:
    from eval_local_qwen_profile import _unique_object

    reference = continuation["prior_baseline"]
    group_pin = continuation["prior_group_receipt"]
    path, _ = _file_pin(group_pin, "prior held-out group receipt")
    root = path.parent
    group = json.loads(path.read_bytes(), object_pairs_hook=_unique_object)
    if (
        reference["item_id"] != selection.item_id
        or reference["questions"] != len(selection.query_ids)
        or group.get("query_ids") != list(selection.query_ids)
        or group.get("categories") != list(selection.heldout_categories)
        or group.get("history_turns") != selection.heldout_history_turns
        or group.get("integrity") != _heldout_group_integrity(root)
    ):
        raise PreflightError("held-out prior baseline schedule or raw evidence differs")
    physical, _ = _file_pin(reference["physical_ledger"], "prior baseline physical ledger")
    counts = _heldout_attempt_counts(physical, selection, BASELINE, (BASELINE,))
    if counts != _prior_role_counts(len(selection.query_ids)):
        raise PreflightError("held-out prior baseline attempts are missing or uncertain")
    account = account_selected(root, selection=selection, execution_arms=(BASELINE,))[BASELINE]
    if account != group.get("arms", {}).get(BASELINE) or account["completed"] != len(
        selection.query_ids
    ):
        raise PreflightError("held-out prior baseline does not provide complete scored rows")
    # This validator reads the prior stream. Native reservations use a different, fresh ledger.
    validation_ledger = SharedAttemptLedger(
        selected_count=len(selection.query_ids), selection=selection, attempt_stream=physical
    )
    validation_ledger.by_arm[BASELINE].update(counts)
    _validate_accounted_arm(root, BASELINE, account, validation_ledger, selection)
    summary, _ = _file_pin(reference["summary"], "prior baseline summary")
    manifest = json.loads(summary.read_bytes(), object_pairs_hook=_unique_object)["manifest"]
    if (
        manifest["labels"].get("heldout_schedule_sha256")
        != continuation["original_heldout_schedule_sha256"]
        or manifest["labels"].get("selected_preflight_sha256")
        != continuation["original_selected_preflight_sha256"]
        or manifest["dataset"].get("content_sha256") != binding.inputs["heldout_corpus"]["sha256"]
    ):
        raise PreflightError("held-out prior baseline manifest differs from the frozen role")
    prior = PriorHeldoutBaseline(
        root, selection, group_pin, group["integrity"], reference, counts, account, manifest
    )
    _require_prior_baseline_unchanged(prior)
    return prior


def _build_heldout_memory_overlay(profile: Any, scratch: Path) -> dict[str, Any]:
    store = scratch / "memspine-eval-qwen" / "memspine.db"
    store.parent.mkdir()
    overlay = build_memory_overlay(profile, store, scratch_root=scratch)
    # Full tracing activates the same timer in the native adapter. Make it visible to its prestart audit.
    overlay["observability"] = {**overlay.get("observability", {}), "write_timers": True}
    return overlay


async def _run_heldout_groups(
    binding: EvalRuntimeBinding,
    corpus: Path,
    root: Path,
    profile: Any,
    diagnostic_pins: Mapping[str, Any],
    preflight_sha: str,
    server_before: Mapping[str, Any],
    continuation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one complete machine-only schedule, then execute its six paired groups."""
    inputs = _require_heldout_plan(binding.inputs)
    datasets = importlib.import_module("memspine_evals.datasets")
    _assert_eval_origins(binding.evaluation_source, binding)
    if continuation is not None:
        continuation["new_machine_payload_access"] = True
    dataset = datasets.LoCoMoDataset(
        corpus,
        revision_id=inputs["revision_id"],
        categories=HELDOUT_CATEGORIES,
        repair_evidence=False,
    )
    if (
        Path(dataset.info().source_path).resolve(strict=True) != corpus
        or sha256_file(corpus)[1] != inputs["corpus"]["sha256"]
    ):
        raise PreflightError("held-out adapter corpus source bytes differ from reviewed input")
    selections = validate_heldout_dataset(
        dataset, revision_id=inputs["revision_id"], corpus_sha256=inputs["corpus"]["sha256"]
    )
    schedules = [
        {
            "item_id": group.item_id,
            "query_ids": list(group.query_ids),
            "categories": list(group.heldout_categories),
            "history_turns": group.heldout_history_turns,
        }
        for group in selections
    ]
    all_ids = selections[0].heldout_query_ids
    caps = binding.context_protocol
    count = len(all_ids)
    if (
        tuple(group.item_id for group in selections) != HELDOUT_ITEM_IDS
        or tuple(key for group in selections for key in group.query_ids) != all_ids
        or any(group.heldout_query_ids != all_ids for group in selections)
        or len(set(all_ids)) != count
        or caps["arms"] != list(QA_ARMS)
        or caps["reader_attempts_max"] != 2 * count
        or caps["judge_attempts_max"] != 2 * count
        or caps["generation_attempts_max"] != 4 * count
    ):
        raise PreflightError("held-out execution groups do not cover the complete paired role")
    schedule_path = root / "heldout-schedule.json"
    schedule_sha = _write_heldout_json(
        schedule_path,
        {
            "kind": "LOCOMO_HELDOUT_FACTUAL_SCHEDULE",
            "item_ids": list(HELDOUT_ITEM_IDS),
            "query_ids": list(all_ids),
            "category_counts": caps["category_counts"],
            "groups": schedules,
            "item_ids_sha256": HELDOUT_ROLE_SHA256,
            "data_sha256": inputs["corpus"]["sha256"],
            "selected_preflight_sha256": preflight_sha,
        },
    )
    if (
        continuation is not None
        and schedule_sha != continuation["original_heldout_schedule_sha256"]
    ):
        raise PreflightError("held-out continuation schedule differs from the original")
    prior = None
    if continuation is not None and "prior_baseline" in continuation:
        prior = _admit_prior_baseline(continuation, selections[0], binding)
        prior_count = len(prior.selection.query_ids)
        new_count = 2 * count - prior_count
        if continuation["new_limits"] != {
            "reader": new_count,
            "judge": new_count,
            "generation": 2 * new_count,
        }:
            raise PreflightError("held-out partial continuation remaining cap differs")
    provenance = {
        "repair_evidence": False,
        "heldout_role_item_ids": list(HELDOUT_ITEM_IDS),
        "heldout_role_sha256": HELDOUT_ROLE_SHA256,
        "heldout_protocol_file_sha256": HELDOUT_PREFLIGHT_PROTOCOL_SHA256,
        "heldout_schedule_sha256": schedule_sha,
        "selected_preflight_sha256": preflight_sha,
    }
    totals = _empty_arm_roles()
    stats = (
        "selected",
        "attempted",
        "completed",
        "truncated",
        "finished",
        "scored",
        "query_errors",
        "eligible_errors",
        "unattempted",
    )
    all_accounting = {arm: dict.fromkeys(stats, 0) for arm in QA_ARMS}
    for account in all_accounting.values():
        account["questions"] = []
    groups = []
    failed = False
    evidence_changed = False
    for selection, schedule in zip(selections, schedules, strict=True):
        if not failed:
            try:
                if prior is not None:
                    _require_prior_baseline_unchanged(prior)
                    _file_pin(
                        {
                            "path": str(root.parent / "_logs/blind_exposure.jsonl"),
                            "sha256": continuation["original_exposure_ledger_sha256"],
                        },
                        "reused held-out exposure reservation",
                    )
                evidence_changed = not _completed_heldout_groups_match(root, groups)
            except (OSError, ValueError):
                evidence_changed = True
            failed = evidence_changed
        group_root = root / "groups" / selection.item_id
        reused = prior if prior is not None and selection == prior.selection else None
        execution_arms = (PROFILE_NAME,) if reused is not None else QA_ARMS
        ledger = SharedAttemptLedger(
            _empty_arm_roles(execution_arms),
            selected_count=len(selection.query_ids),
            selection=selection,
            attempt_stream=group_root / "physical-attempts.jsonl",
            prior_baseline=reused,
        )
        group = {"item_id": selection.item_id, "status": "unattempted"}
        run = None
        error = None
        if not failed:
            prior_tempdir = tempfile.tempdir
            try:
                group_root.mkdir(parents=True)
                scratch = group_root / "scratch"
                scratch.mkdir()
                tempfile.tempdir = str(scratch)
                if local_server_pin(binding) != server_before:
                    raise PreflightError("served model identity changed before held-out group")
                _file_pin({"path": str(schedule_path), "sha256": schedule_sha}, "held-out schedule")
                _file_pin(
                    {"path": str(root.parent / "selected-preflight.json"), "sha256": preflight_sha},
                    "selected preflight receipt",
                )
                overlay = _build_heldout_memory_overlay(profile, scratch)
                run = await run_selected_qa(
                    binding,
                    corpus,
                    overlay,
                    group_root,
                    diagnostic_pins,
                    ledger,
                    heldout_dataset=dataset,
                    selection=selection,
                    heldout_provenance=provenance,
                )
            except BaseException as exc:
                error = type(exc).__name__
            finally:
                tempfile.tempdir = prior_tempdir
        try:
            arms = account_selected(
                root / "unexecuted" if failed else group_root,
                selection=selection,
                execution_arms=execution_arms,
            )
        except BaseException as exc:
            error = error or type(exc).__name__
            arms = account_selected(
                root / "unexecuted", selection=selection, execution_arms=execution_arms
            )
        if reused is not None:
            arms = {BASELINE: reused.accounting, **arms}
        try:
            if run is not None:
                validate_success(group_root, arms, ledger, selection=selection)
                _file_pin({"path": str(schedule_path), "sha256": schedule_sha}, "held-out schedule")
        except BaseException as exc:
            error = error or type(exc).__name__
        attempt_receipt = ledger.receipt()
        if not failed:
            try:
                group["receipt_sha256"] = _write_heldout_json(
                    group_root / "receipt.json",
                    {
                        **schedule,
                        "generation_attempts": attempt_receipt,
                        "arms": arms,
                        "execution": run,
                        "integrity": _heldout_group_integrity(group_root),
                        **({"prior_baseline": reused.reference} if reused is not None else {}),
                        "complete": error is None,
                        "error": error,
                    },
                )
            except BaseException as exc:
                error = error or type(exc).__name__
            group["status"] = "failed" if error else "complete"
        groups.append(group)
        failed = failed or error is not None
        for arm, new_roles in ledger.by_arm.items():
            for role, role_counts in new_roles.items():
                subtotal = totals[arm][role]
                for count_field in fields(RoleCounts):
                    name = count_field.name
                    setattr(subtotal, name, getattr(subtotal, name) + getattr(role_counts, name))
        for arm, account in all_accounting.items():
            account["questions"].extend(arms[arm]["questions"])
            for stat in stats:
                account[stat] += arms[arm][stat]
    if not failed:
        try:
            if prior is not None:
                _require_prior_baseline_unchanged(prior)
            evidence_changed = not _completed_heldout_groups_match(root, groups)
        except (OSError, ValueError):
            evidence_changed = True
    by_arm_selected = (
        None if prior is None else {BASELINE: count - prior_count, PROFILE_NAME: count}
    )
    generation = _generation_receipt(totals, count, per_arm_selected=by_arm_selected)
    combined = generation
    if prior is not None:
        combined_totals = {
            **totals,
            BASELINE: {
                role: replace(
                    partial,
                    **{
                        column.name: getattr(partial, column.name)
                        + getattr(prior.counts[role], column.name)
                        for column in fields(RoleCounts)
                    },
                )
                for role, partial in totals[BASELINE].items()
            },
        }
        combined = _generation_receipt(combined_totals, count)
    for arm, account in all_accounting.items():
        account["roles"] = combined["by_arm"][arm]
        account["generation_dispatched"] = sum(
            role["attempted"] for role in account["roles"].values()
        )
    return {
        "selected_query_ids": list(all_ids),
        "heldout_schedule_sha256": schedule_sha,
        "groups": groups,
        "generation_attempts": generation,
        "arms": all_accounting,
        "prior_group_evidence_changed": evidence_changed,
        "complete": not failed and not evidence_changed,
    }


def execute(
    source_pins: Path,
    *,
    expected_pins_sha256: str,
    expected_head: str,
    expected_inventory_sha256: str,
    expected_bridge_sha256: str,
    output: Path,
    memory_only: bool = False,
    selected_preflight_receipt: Path | None = None,
    expected_selected_preflight_sha256: str | None = None,
    exposure_ledger: Path | None = None,
    expected_exposure_ledger_sha256: str | None = None,
    heldout_continuation: Path | None = None,
    expected_heldout_continuation_sha256: str | None = None,
    heldout_partial_continuation: Path | None = None,
    expected_heldout_partial_continuation_sha256: str | None = None,
) -> dict[str, Any]:
    """Run the reviewed profile through its checked QA protocol."""
    if os.environ.get("MEMSPINE_EVAL_THINK") == "on":
        raise PreflightError("thinking override exceeds selected Qwen output cap")
    binding = load_runtime_binding(
        source_pins,
        expected_pins_sha256=expected_pins_sha256,
        expected_head=expected_head,
        expected_inventory_sha256=expected_inventory_sha256,
        expected_bridge_sha256=expected_bridge_sha256,
    )
    heldout = binding.context_protocol.get("protocol_id") == HELDOUT_QWEN_PROTOCOL_ID
    late_pins = (
        selected_preflight_receipt,
        expected_selected_preflight_sha256,
        exposure_ledger,
        expected_exposure_ledger_sha256,
        heldout_continuation,
        expected_heldout_continuation_sha256,
        heldout_partial_continuation,
        expected_heldout_partial_continuation_sha256,
    )
    continuation = None
    partial = False
    continuation_claim = output.resolve().parent / "continuation-started.json"
    continuation_claim_sha = None
    if heldout:
        if memory_only:
            raise PreflightError("held-out QA requires both arms")
        if output.resolve().exists():
            raise PreflightError("held-out output already exists")
        partial = (
            "heldout_partial_continuation" in binding.inputs
            or heldout_partial_continuation is not None
            or expected_heldout_partial_continuation_sha256 is not None
            or output.resolve().parent.parent == HELDOUT_PARTIAL_CONTROL_ROOT
        )
        if partial:
            if (
                heldout_partial_continuation is None
                or not expected_heldout_partial_continuation_sha256
                or heldout_continuation is not None
                or expected_heldout_continuation_sha256 is not None
            ):
                raise PreflightError("reviewed held-out partial continuation is required")
            if continuation_claim.exists():
                raise PreflightError("held-out continuation already started")
            continuation = _check_partial_heldout_continuation(
                binding,
                output,
                heldout_partial_continuation,
                expected_heldout_partial_continuation_sha256,
                expected_selected_preflight_sha256,
                expected_exposure_ledger_sha256,
            )
        elif (
            "heldout_continuation" in binding.inputs
            or heldout_continuation is not None
            or expected_heldout_continuation_sha256 is not None
            or output.resolve().parent.parent == HELDOUT_RECOVERY_CONTROL_ROOT
        ):
            if heldout_continuation is None or not expected_heldout_continuation_sha256:
                raise PreflightError("reviewed held-out continuation is required")
            if continuation_claim.exists():
                raise PreflightError("held-out continuation already started")
            continuation = _check_heldout_continuation(
                binding,
                output,
                heldout_continuation,
                expected_heldout_continuation_sha256,
                expected_selected_preflight_sha256,
                expected_exposure_ledger_sha256,
            )
        _check_heldout_seal(
            binding,
            output,
            exposure_ledger,
            expected_exposure_ledger_sha256,
            reservation_head=continuation["original_runtime_head"] if continuation else None,
        )
        if (
            selected_preflight_receipt is None
            or selected_preflight_receipt.resolve(strict=True)
            != output.resolve().parent / "selected-preflight.json"
            or not expected_selected_preflight_sha256
        ):
            raise PreflightError("held-out selected preflight receipt is required")
        check_heldout_preflight_receipt(
            binding.inputs, selected_preflight_receipt, expected_selected_preflight_sha256
        )
    elif any(pin is not None for pin in late_pins):
        raise PreflightError("held-out launch evidence requires the held-out QA protocol")
    binding.check_inputs()
    source = check_stage(binding.runtime_root, binding)
    interpreter = check_interpreter(binding=binding)
    if continuation is not None:
        continuation_claim_sha = _write_heldout_json(
            continuation_claim,
            {
                "kind": "LOCOMO_HELDOUT_CONTINUATION_STARTED",
                "lineage_sha256": continuation["lineage_sha256"],
                "original_runtime_head": continuation["original_runtime_head"],
                "new_runtime_head": continuation["new_runtime_head"],
                "original_exposure_ledger_sha256": continuation["original_exposure_ledger_sha256"],
                **(
                    {"partial_runtime_head": continuation["partial_runtime_head"]}
                    if partial
                    else {}
                ),
            },
        )
    dev_json = validate_selection(binding)
    selection = None if heldout else _bound_selection(binding)
    if memory_only and selection.protocol_id != BOUNDED_QWEN_PROTOCOL_ID:
        raise PreflightError("memory-only execution requires a bounded selection")
    execution_arms = (PROFILE_NAME,) if memory_only else QA_ARMS
    fixture = _input(binding, "fixture")
    snapshot = Path(binding.cache["snapshot"]).resolve(strict=True)
    approved = check_fixture(fixture, binding, PROFILE)
    if "memspine_evals" in sys.modules or "memspine" in sys.modules:
        raise PreflightError("runtime or evaluation import preceded source selection")
    root = output.resolve()
    repo_results = (binding.harness_root / "tests/verification-results").resolve(strict=True)
    if root.exists() or not root.is_relative_to(repo_results):
        raise PreflightError("output must be fresh beneath reviewed harness results")
    before = inventory(binding.runtime_root)
    harness_before = inventory(binding.harness_root)
    if (
        inventory_digest(before) != binding.runtime_inventory_sha256
        or inventory_digest(harness_before) != binding.harness_inventory_sha256
        or subprocess.check_output(
            ["git", "-C", str(binding.harness_root), "status", "--porcelain"], text=True
        ).strip()
    ):
        raise PreflightError("reviewed source or worktree differs before run")
    root.mkdir(parents=True)
    scratch = root / "scratch"
    scratch.mkdir()
    for key in ("TEMP", "TMP", "TMPDIR", "XDG_CACHE_HOME"):
        os.environ[key] = str(scratch)
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["HF_HUB_CACHE"] = str(snapshot.parents[2])
    os.environ["HF_HOME"] = str(snapshot.parents[3])
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    sys.dont_write_bytecode = True
    tempfile.tempdir = str(scratch)
    assert_offline_environment(os.environ)
    errors: list[str] = []
    attempts = (
        None
        if heldout
        else SharedAttemptLedger(
            _empty_arm_roles(execution_arms),
            len(selection.query_ids),
            selection=selection if selection.requires_paired_ledger else None,
        )
    )
    preflight_receipt: dict[str, Any] | None = None
    execution: dict[str, Any] | None = None
    server_before: dict[str, Any] | None = None
    server_after: dict[str, Any] | None = None
    imports: dict[str, Any] | None = None
    import_failures: list[dict[str, Any]] = []
    phase = "preflight"
    try:
        preflight_receipt = preflight(
            binding.runtime_root,
            fixture,
            snapshot,
            root,
            root / "preflight.json",
            binding,
            PROFILE,
        )
        if approved.get("arm") != PROFILE_NAME:
            raise PreflightError("Qwen fixture arm differs")
        server_before = local_server_pin(binding)
        phase = "run"
        sys.path.insert(0, str(source.parent))
        sys.path.insert(0, str(binding.harness_root / "evals"))
        diagnostic_pins = {
            "preflight_sha256": sha256_file(root / "preflight.json")[1],
            "config_environment_sha256": preflight_receipt["config_environment_sha256"],
            "effective_config_sha256": preflight_receipt["config"]["effective_config_sha256"],
            "cache_file_sha256": {
                name: row["sha256"] for name, row in preflight_receipt["cache"]["files"].items()
            },
        }
        if heldout:
            execution = asyncio.run(
                _run_heldout_groups(
                    binding,
                    dev_json,
                    root,
                    approved["profile"],
                    diagnostic_pins,
                    expected_selected_preflight_sha256,
                    server_before,
                    continuation,
                )
            )
            if not execution["complete"]:
                errors.append(
                    "heldout_prior_group_evidence_changed"
                    if execution["prior_group_evidence_changed"]
                    else "heldout_group_failed"
                )
        else:
            store = scratch / "memspine-eval-qwen" / "memspine.db"
            overlay = build_memory_overlay(approved["profile"], store, scratch_root=scratch)
            execution = asyncio.run(
                run_selected_qa(binding, dev_json, overlay, root, diagnostic_pins, attempts)
            )
        phase = "validation"
        server_after = local_server_pin(binding)
        if server_after != server_before:
            raise PreflightError("served model identity changed during QA")
        if validate_selection(binding) != dev_json or (
            not heldout and _bound_selection(binding) != selection
        ):
            raise PreflightError("selected inputs changed")
        if heldout:
            if continuation is not None:
                check = (
                    _check_partial_heldout_continuation if partial else _check_heldout_continuation
                )
                check(
                    binding,
                    output,
                    heldout_partial_continuation if partial else heldout_continuation,
                    expected_heldout_partial_continuation_sha256
                    if partial
                    else expected_heldout_continuation_sha256,
                    expected_selected_preflight_sha256,
                    expected_exposure_ledger_sha256,
                )
                _file_pin(
                    {"path": str(continuation_claim), "sha256": continuation_claim_sha},
                    "held-out continuation claim",
                )
            _check_heldout_seal(
                binding,
                output,
                exposure_ledger,
                expected_exposure_ledger_sha256,
                reservation_head=continuation["original_runtime_head"] if continuation else None,
            )
            _file_pin(
                {
                    "path": str(selected_preflight_receipt),
                    "sha256": expected_selected_preflight_sha256,
                },
                "selected preflight receipt",
            )
        phase = "import_validation"
        check_import_origins(source, binding, PROFILE)
        _assert_eval_origins(binding.evaluation_source, binding)
    except BaseException as exc:
        errors.append(f"{phase}_failed:{type(exc).__name__}")
        if phase == "import_validation":
            import_failures.append(_import_failure_detail(exc, phase))
    try:
        runtime = (
            check_import_origins(source, binding, PROFILE)
            if "memspine.config.loader" in sys.modules
            else {}
        )
        evaluation = (
            _assert_eval_origins(binding.evaluation_source, binding)
            if "memspine_evals" in sys.modules
            else {}
        )
        imports = {
            "runtime": {
                name: {"path": path, "sha256": sha256_file(Path(path))[1]}
                for name, path in runtime.items()
            },
            "evaluation": {
                name: {"path": path, "sha256": sha256_file(Path(path))[1]}
                for name, path in evaluation.items()
            },
        }
    except BaseException as exc:
        errors.append(f"imports_failed:{type(exc).__name__}")
        import_failures.append(_import_failure_detail(exc, "post_imports"))
    try:
        binding.check_inputs()
        check_fixture(fixture, binding, PROFILE)
        check_interpreter(binding=binding)
        check_stage(binding.runtime_root, binding)
        assert_offline_environment(os.environ)
        if (
            before != inventory(binding.runtime_root)
            or harness_before != inventory(binding.harness_root)
            or preflight_receipt is None
            or config_env_pin(os.environ) != preflight_receipt["config_environment_sha256"]
        ):
            raise PreflightError("source or environment changed during QA")
        if server_before is not None and server_after is None:
            server_after = local_server_pin(binding)
        if server_before is not None and server_before != server_after:
            raise PreflightError("served model changed during QA")
    except BaseException as exc:
        errors.append(f"postcheck_failed:{type(exc).__name__}")
    if heldout:
        selected_query_ids = execution["selected_query_ids"] if execution is not None else []
        arms = execution["arms"] if execution is not None else {}
        count = binding.context_protocol["reader_attempts_max"] // 2
        scoped = (
            {BASELINE: count - continuation["prior_attempts"]["reader"], PROFILE_NAME: count}
            if partial
            else None
        )
        attempt_receipt = (
            execution["generation_attempts"]
            if execution is not None
            else _generation_receipt(_empty_arm_roles(), count, per_arm_selected=scoped)
        )
    else:
        selected_query_ids = list(selection.query_ids)
        arms = account_selected(root, selection=selection, execution_arms=execution_arms)
        attempt_receipt = attempts.receipt()
        for arm in execution_arms:
            arms[arm]["roles"] = attempt_receipt["by_arm"][arm]
            arms[arm]["generation_dispatched"] = sum(
                arms[arm]["roles"][role]["attempted"] for role in ("reader", "judge")
            )
    accounting_path = root / "question-accounting.json"
    accounting_sha256: str | None = None
    try:
        with accounting_path.open("x", encoding="utf-8") as stream:
            json.dump(
                {
                    "kind": "LOCOMO_SELECTED_QUESTION_ACCOUNTING_V1",
                    "selected_query_ids": selected_query_ids,
                    "arms": arms,
                    "generation_attempts": attempt_receipt,
                    "raw_harness_results_unchanged": True,
                    **({"execution_arms": list(execution_arms)} if memory_only else {}),
                },
                stream,
                indent=2,
                sort_keys=True,
            )
            stream.write("\n")
        accounting_sha256 = sha256_file(accounting_path)[1]
    except BaseException as exc:
        errors.append(f"question_accounting_persistence_failed:{type(exc).__name__}")
    if not heldout and execution is not None:
        try:
            validate_success(root, arms, attempts, selection=selection)
        except BaseException as exc:
            errors.append(f"accounting_failed:{type(exc).__name__}")
    receipt = {
        "kind": (
            "LOCOMO_HELDOUT_LOCAL_QWEN_FACTUAL_QA"
            if heldout
            else "LOCOMO_DEV_LOCAL_QWEN_CONV26_QA"
            if selection.is_pilot
            else "LOCOMO_DEV_LOCAL_QWEN_FULL_QA"
            if selection.is_full_dev
            else "LOCOMO_DEV_LOCAL_QWEN_ABSTENTION_QA"
            if selection.is_abstention
            else "LOCOMO_DEV_LOCAL_QWEN_BOUNDED_QA"
        ),
        "runtime_binding": binding.identity(),
        "interpreter": interpreter,
        "selected_query_ids": selected_query_ids,
        "preflight_sha256": (
            sha256_file(root / "preflight.json")[1] if (root / "preflight.json").is_file() else None
        ),
        "source_inventory_before": inventory_digest(before),
        "source_inventory_after": inventory_digest(inventory(binding.runtime_root)),
        "harness_inventory_before": inventory_digest(harness_before),
        "harness_inventory_after": inventory_digest(inventory(binding.harness_root)),
        "local_server_before": server_before,
        "local_server_after": server_after,
        "generation_attempts": attempt_receipt,
        "arms": arms,
        "question_accounting_path": (
            "question-accounting.json" if accounting_sha256 is not None else None
        ),
        "question_accounting_sha256": accounting_sha256,
        "execution": execution if not heldout else None,
        "actual_imports": imports,
        "import_failures": import_failures,
        "errors": errors,
        "complete": not errors and execution is not None,
    }
    if heldout:
        receipt.update(
            selected_item_ids=list(HELDOUT_ITEM_IDS),
            run_id=HELDOUT_QWEN_PROTOCOL_ID,
            heldout_schedule_sha256=execution["heldout_schedule_sha256"] if execution else None,
            selected_preflight_sha256=expected_selected_preflight_sha256,
            exposure_ledger_sha256=expected_exposure_ledger_sha256,
            groups=execution["groups"] if execution else [],
        )
    elif not selection.is_pilot:
        receipt.update(selected_item_ids=[selection.item_id], run_id=selection.run_id)
    if continuation is not None:
        new_attempts = {
            "reader": attempt_receipt["reader_attempts"],
            "judge": attempt_receipt["judge_attempts"],
            "generation": attempt_receipt["total_attempts"],
        }
        receipt_key = "heldout_partial_continuation" if partial else "heldout_continuation"
        receipt[receipt_key] = {
            **{
                key: value
                for key, value in continuation.items()
                if key not in ("prior_group_receipt", "new_limits")
            },
            "new_attempts": new_attempts,
            "combined_attempts": {
                role: count + continuation["prior_attempts"][role]
                for role, count in new_attempts.items()
            },
        }
    if memory_only:
        receipt["execution_arms"] = list(execution_arms)
    (root / "receipt.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    return receipt


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-pins", type=Path, required=True)
    parser.add_argument("--expected-pins-sha256", required=True)
    parser.add_argument("--expected-head", required=True)
    parser.add_argument("--expected-inventory-sha256", required=True)
    parser.add_argument("--expected-bridge-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--selected-preflight-receipt", type=Path)
    parser.add_argument("--expected-selected-preflight-sha256")
    parser.add_argument("--exposure-ledger", type=Path)
    parser.add_argument("--expected-exposure-ledger-sha256")
    parser.add_argument("--heldout-continuation", type=Path)
    parser.add_argument("--expected-heldout-continuation-sha256")
    parser.add_argument("--heldout-partial-continuation", type=Path)
    parser.add_argument("--expected-heldout-partial-continuation-sha256")
    args = parser.parse_args(argv)
    try:
        receipt = execute(
            args.source_pins,
            expected_pins_sha256=args.expected_pins_sha256,
            expected_head=args.expected_head,
            expected_inventory_sha256=args.expected_inventory_sha256,
            expected_bridge_sha256=args.expected_bridge_sha256,
            output=args.output,
            selected_preflight_receipt=args.selected_preflight_receipt,
            expected_selected_preflight_sha256=args.expected_selected_preflight_sha256,
            exposure_ledger=args.exposure_ledger,
            expected_exposure_ledger_sha256=args.expected_exposure_ledger_sha256,
            heldout_continuation=args.heldout_continuation,
            expected_heldout_continuation_sha256=args.expected_heldout_continuation_sha256,
            heldout_partial_continuation=args.heldout_partial_continuation,
            expected_heldout_partial_continuation_sha256=args.expected_heldout_partial_continuation_sha256,
        )
    except BaseException as exc:
        parser.exit(2, f"local_qwen_prestart_failed:{type(exc).__name__}\n")
    return 0 if receipt["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
