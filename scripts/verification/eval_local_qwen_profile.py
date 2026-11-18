"""Proposal-only, exact local Qwen CPU profile for LoCoMo DEV QA.

This module does not import a model, inspect environment secrets, or approve a
runtime. A later reviewed binding must independently pin source and cache bytes.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from eval_runtime_binding import EvalRuntimeBinding


class QwenProfileError(ValueError):
    """The proposed profile or independently reviewed inputs differ."""


QUERY_INSTRUCTION = (
    "Instruct: Given a question about a user's past conversations, "
    "retrieve memories that answer it\nQuery: "
)
SNAPSHOT_REVISION = "97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3"
MODEL_DIGEST = "56671c2ab9385f9cfcb404638e32cd62d88e3501d44822208363c010179a3c90"
PROFILE_VERSION_HASH = "0d4203e075d76258"
PROFILE_NAME = "LOCAL_QWEN_CPU_F32_QWEN35_9B"
PILOT_RUN_ID = "locomo-dev-local-qwen-conv26-qa-20261118"
MAX_QWEN_QUESTIONS = 8
PILOT_QUERY_IDS = tuple(f"conv-26/0-{index}" for index in range(MAX_QWEN_QUESTIONS))
FULL_DEV_PLAN_KIND = "ROOT_LOCOMO_DEV_FULL_SELECTION"
ABSTENTION_PLAN_KIND = "ROOT_LOCOMO_DEV_ABSTENTION_SELECTION"
ABSTENTION_COUNTS = {"conv-26": 47, "conv-30": 24, "conv-41": 41, "conv-42": 61}
HELDOUT_DEV_ITEM_IDS = tuple(ABSTENTION_COUNTS)
HELDOUT_ITEM_IDS = ("conv-43", "conv-44", "conv-47", "conv-48", "conv-49", "conv-50")
HELDOUT_CATEGORIES = (1, 2, 3, 4)
HELDOUT_CATEGORY_COUNTS = {"cat1": 171, "cat2": 191, "cat3": 64, "cat4": 530}
FACTUAL_READER_PROMPT_SHA256 = "83fc53c604167050b602df2b57e4b9b5971ba2a8e31612dd7f76641f86e6fe5f"
FACTUAL_JUDGE_PROMPT_SHA256 = "637ab3ef7cff543d6696360b60e79f888e65a4e527384d0d215606a4c639dbe4"
FACTUAL_DEV_QUESTION_COUNT = 584
ABSTENTION_SUITE_SHA256 = "0b4b1c33826d033b48919a86f906ede996f65185d0349b3019d4ca58df860869"
ABSTENTION_PROMPT_ID = "memspine/abstention"
ABSTENTION_PROMPT_SHA256 = "46328d6c438f93d56a152dce4299c39636f65192d6a97b3f261b80486a5600c5"
PRIOR_VERIFIED_STACK_SHA256 = "da584c434c53e04134e3707c35bc2cd5f9b87ddee4b2dcd47ca9ece4103f9095"
VERIFIED_STACK_SHA256 = "c66531b15f60380a928b21eee17e0d2fd2b9ebe02aba651ab8d7d3629293240b"
EMBEDDING_RESULT_SHA256 = "fece5fbb38bfaab87f8f502d15df4907a9ef86bbd26d97eacaaab97ff046a2b5"
LLM_RESULT_SHA256 = "6f5b119ab5a2fcaf2d4e7ab3a79f46dd20b34903fae2ed4e5a37f23b6f413339"
FIXTURE_SHA256 = "d7fbe50459dc9fdcbebf83454aa1ca9c2cfb32b4b5f029055ece8b839e663f53"
TOOLING_ROOT = Path(__file__).resolve().parents[2]
CANONICAL_FIXTURE = TOOLING_ROOT / "tests/fixtures/eval_pilot/local_qwen.json"
ROOT_VERIFIED_STACK = Path(
    "C:/Users/hembad/.codex/worktrees/locomo-qwen-runtime-fixes/memspine-restructure/"
    "tests/verification-results/qwen-runtime-fix-root-20261118-01/"
    "verified-stack-cpu-f32-amendment.json"
)
PRIOR_VERIFIED_STACK = Path(
    "C:/Users/hembad/.codex/worktrees/verification-tooling/memspine-restructure/"
    "tests/verification-results/rm145-pin-r1-20261117/"
    "local-qwen-smoke-20261117-01/verified-stack.json"
)
EMBEDDING_RESULT = Path(
    "C:/Users/hembad/.codex/worktrees/locomo-qwen-runtime-fixes/memspine-restructure/"
    "tests/verification-results/qwen-runtime-fix-root-20261118-01/"
    "dtype-diagnostic-02/result.json"
)
LLM_RESULT = Path(
    "C:/Users/hembad/.codex/worktrees/verification-tooling/memspine-restructure/"
    "tests/verification-results/rm145-pin-r1-20261117/"
    "local-qwen-smoke-20261117-01/llm-qwen35-result.json"
)
SNAPSHOT = Path(
    "C:/Users/hembad/.cache/huggingface/hub/models--Qwen--Qwen3-Embedding-0.6B/"
    f"snapshots/{SNAPSHOT_REVISION}"
)

EXPECTED: dict[str, Any] = {
    "kind": "LOCAL_QWEN_PROFILE_PROPOSAL_V1",
    "status": "proposal_only",
    "name": PROFILE_NAME,
    "root_verified_stack_sha256": VERIFIED_STACK_SHA256,
    "embedding": {
        "provider": "st",
        "logical_model_id": "Qwen/Qwen3-Embedding-0.6B",
        "snapshot_revision": SNAPSHOT_REVISION,
        "actual_model_path": str(SNAPSHOT),
        "dimension": 1024,
        "device": "cpu",
        "dtype": "float32",
        "provider_constructor_dtype": "float32",
        "normalisation": "l2",
        "query_instruction": QUERY_INSTRUCTION,
        "query_instruction_sha256": hashlib.sha256(QUERY_INSTRUCTION.encode()).hexdigest(),
        "profile_version_hash": PROFILE_VERSION_HASH,
        "trust_remote_code": False,
    },
    "memory": {
        "template": "base",
        "generative_roles": [],
        "rerank_chain": [],
        "deterministic_derivation": True,
        "read_mode": "replay",
        "fresh_store_required": True,
    },
    "reader_judge": {
        "model": "qwen3.5:9b",
        "model_digest": MODEL_DIGEST,
        "endpoint": "http://127.0.0.1:11434/v1",
        "literal_key": "not-needed",
        "reasoning_effort": "none",
        "temperature": 0,
        "top_p": 1,
        "presence_penalty": 0,
        "frequency_penalty": 0,
        "seed": 0,
        "max_output_tokens": 512,
        "timeout_seconds": 120,
        "concurrency": 1,
        "retries": 0,
    },
    "pilot": {
        "selected_factual_queries": 8,
        "arms": ["verbatim-bm25", PROFILE_NAME],
        "reader_attempts_max": 16,
        "judge_attempts_max": 16,
        "generation_attempts_max": 32,
    },
    "runtime_binding": None,
    "cache_file_pins": None,
}


def _full_dev_counts(count: int) -> dict[str, int]:
    return {
        "selected": count,
        "reader_attempts_max": 2 * count,
        "judge_attempts_max": 2 * count,
        "generation_attempts_max": 4 * count,
    }


def _full_dev_complement(
    factual_ids: Sequence[str] | None,
    paired_ids: Sequence[str] | None,
) -> tuple[dict[str, list[str]], list[str]]:
    """Subtract the audited paired IDs from the approved manifest in manifest order."""
    if (
        not isinstance(factual_ids, (list, tuple))
        or not factual_ids
        or any(not isinstance(key, str) for key in factual_ids)
        or len(set(factual_ids)) != len(factual_ids)
        or not isinstance(paired_ids, (list, tuple))
        or not paired_ids
        or any(not isinstance(key, str) for key in paired_ids)
        or len(set(paired_ids)) != len(paired_ids)
        or not set(paired_ids).issubset(factual_ids)
    ):
        raise QwenProfileError("full DEV factual IDs or prior paired IDs differ")
    paired = set(paired_ids)
    complement: dict[str, list[str]] = {}
    excluded = []
    for key in factual_ids:
        item_id, separator, local_id = key.partition("/")
        if (
            re.fullmatch(r"conv-[0-9]+", item_id) is None
            or not separator
            or re.fullmatch(r"[^/\s]+", local_id) is None
        ):
            raise QwenProfileError("full DEV factual IDs have invalid conversation membership")
        if key in paired:
            excluded.append(key)
        else:
            complement.setdefault(item_id, []).append(key)
    return complement, excluded


def _require_full_dev_plan(
    plan: object, complement: Mapping[str, list[str]], excluded: list[str]
) -> None:
    selected = sum(len(ids) for ids in complement.values())
    count_fields = {
        "factual_denominator": len(excluded) + selected,
        "adversarial_selected": 0,
        "test_selected": 0,
        "model_requests_in_selection": 0,
        **_full_dev_counts(selected),
    }
    fields = {
        "kind",
        "groups",
        "excluded_paired_ids",
        "factual_id_source",
        "independent32_audit",
        "pilot8_receipt",
        *count_fields,
    }
    if (
        not isinstance(plan, dict)
        or set(plan) != fields
        or plan["kind"] != FULL_DEV_PLAN_KIND
        or plan["excluded_paired_ids"] != excluded
        or any(
            type(plan[key]) is not int or plan[key] != count for key, count in count_fields.items()
        )
        or not isinstance(plan["groups"], list)
        or len(plan["groups"]) != len(complement)
    ):
        raise QwenProfileError("full DEV plan scope, exclusions or caps differ")
    _require_plan_groups(
        plan["groups"], complement, "full DEV plan conversation, ordered complement or caps differ"
    )


def _require_plan_groups(rows: list[Any], groups: Mapping[str, list[str]], error: str) -> None:
    for row, (item_id, ids) in zip(rows, groups.items(), strict=True):
        expected = {"item_id": item_id, "query_ids": ids, **_full_dev_counts(len(ids))}
        if (
            not isinstance(row, dict)
            or set(row) != {*expected, "file"}
            or any(
                type(row[key]) is not type(value) or row[key] != value
                for key, value in expected.items()
            )
        ):
            raise QwenProfileError(error)


def _ordered_dev_groups(ids: Sequence[str] | None) -> dict[str, list[str]]:
    if not isinstance(ids, (list, tuple)) or any(not isinstance(key, str) for key in ids):
        raise QwenProfileError("DEV selection requires qualified query IDs")
    item_positions = {item: offset for offset, item in enumerate(ABSTENTION_COUNTS)}
    groups: dict[str, list[str]] = {}
    last = (-1, -1)
    for key in ids:
        match = re.fullmatch(r"(conv-[0-9]+)/([0-9]+)-(0|[1-9][0-9]*)", key)
        if match is None:
            raise QwenProfileError("DEV selection requires qualified query IDs")
        item_id, index, position = match.groups()
        sample_position = item_positions.get(item_id)
        if sample_position is None or index != str(sample_position):
            raise QwenProfileError("DEV selection has invalid conversation membership")
        current = (sample_position, int(position))
        if current <= last:
            raise QwenProfileError("DEV selection has duplicate or out-of-order query IDs")
        last = current
        groups.setdefault(item_id, []).append(key)
    return groups


def _abstention_groups(
    factual_ids: Sequence[str] | None,
    abstention_ids: Sequence[str] | None,
    plan: object,
) -> dict[str, list[str]]:
    factual_groups = _ordered_dev_groups(factual_ids)
    groups = _ordered_dev_groups(abstention_ids)
    factual = {key for ids in factual_groups.values() for key in ids}
    abstention = {key for ids in groups.values() for key in ids}
    if (
        len(factual) != FACTUAL_DEV_QUESTION_COUNT
        or not factual.isdisjoint(abstention)
        or {item_id: len(ids) for item_id, ids in groups.items()} != ABSTENTION_COUNTS
    ):
        raise QwenProfileError("DEV abstention IDs, factual disjointness or denominators differ")
    count_fields = {
        "factual_denominator": len(factual),
        "test_selected": 0,
        "model_requests_in_selection": 0,
        **_full_dev_counts(len(abstention)),
    }
    if (
        not isinstance(plan, dict)
        or set(plan)
        != {
            "kind",
            "groups",
            "factual_id_source",
            "abstention_id_source",
            "projection_manifest",
            *count_fields,
        }
        or plan["kind"] != ABSTENTION_PLAN_KIND
        or any(
            type(plan[key]) is not int or plan[key] != count for key, count in count_fields.items()
        )
        or not isinstance(plan["groups"], list)
        or len(plan["groups"]) != len(groups)
    ):
        raise QwenProfileError("DEV abstention plan scope or caps differ")
    _require_plan_groups(plan["groups"], groups, "DEV abstention plan groups, order or caps differ")
    return groups


@dataclass(frozen=True, slots=True)
class QwenSelection:
    protocol_id: str
    item_id: str
    query_ids: tuple[str, ...]
    _full_dev_excluded_ids: tuple[str, ...] = field(init=False, default=(), repr=False)
    _abstention_query_ids: tuple[str, ...] = field(init=False, default=(), repr=False)
    _heldout_query_ids: tuple[str, ...] = field(init=False, default=(), repr=False)
    heldout_categories: tuple[str, ...] = field(init=False, default=())
    heldout_history_turns: int = field(init=False, default=0)

    @classmethod
    def from_ids(
        cls,
        protocol_id: object,
        value: object,
        *,
        factual_ids: Sequence[str] | None = None,
        paired_ids: Sequence[str] | None = None,
        full_dev_plan: object = None,
        abstention_ids: Sequence[str] | None = None,
        abstention_plan: object = None,
    ) -> QwenSelection:
        from eval_runtime_binding import (
            ABSTENTION_QWEN_PROTOCOL_ID,
            BOUNDED_QWEN_PROTOCOL_ID,
            FULL_DEV_QWEN_PROTOCOL_ID,
            QWEN_PROTOCOL_ID,
        )

        if protocol_id == QWEN_PROTOCOL_ID:
            if value != list(PILOT_QUERY_IDS):
                raise QwenProfileError("selected local Qwen factual query IDs differ")
            return cls(QWEN_PROTOCOL_ID, "conv-26", PILOT_QUERY_IDS)
        if protocol_id == ABSTENTION_QWEN_PROTOCOL_ID:
            groups = _abstention_groups(factual_ids, abstention_ids, abstention_plan)
            if not isinstance(value, list) or not value or not isinstance(value[0], str):
                raise QwenProfileError("DEV abstention selection requires qualified query IDs")
            item_id = value[0].partition("/")[0]
            if value != groups.get(item_id):
                raise QwenProfileError("DEV abstention selection differs from the ordered group")
            selection = cls(ABSTENTION_QWEN_PROTOCOL_ID, item_id, tuple(value))
            object.__setattr__(
                selection,
                "_abstention_query_ids",
                tuple(key for ids in groups.values() for key in ids),
            )
            return selection
        if protocol_id == FULL_DEV_QWEN_PROTOCOL_ID:
            complement, excluded = _full_dev_complement(factual_ids, paired_ids)
            _require_full_dev_plan(full_dev_plan, complement, excluded)
            if not isinstance(value, list) or not value or not isinstance(value[0], str):
                raise QwenProfileError("full DEV selection requires qualified query IDs")
            item_id = value[0].partition("/")[0]
            if item_id not in complement or value != complement[item_id]:
                raise QwenProfileError("full DEV selection differs from the ordered complement")
            selection = cls(FULL_DEV_QWEN_PROTOCOL_ID, item_id, tuple(value))
            object.__setattr__(selection, "_full_dev_excluded_ids", tuple(excluded))
            return selection
        if protocol_id != BOUNDED_QWEN_PROTOCOL_ID:
            raise QwenProfileError("selected local Qwen protocol differs")
        if (
            not isinstance(value, list)
            or not 1 <= len(value) <= MAX_QWEN_QUESTIONS
            or any(not isinstance(key, str) for key in value)
            or len(set(value)) != len(value)
        ):
            raise QwenProfileError(
                "bounded local Qwen requires one to eight distinct factual query IDs"
            )
        item_id = value[0].partition("/")[0]
        if re.fullmatch(r"conv-[0-9]+", item_id) is None or any(
            re.fullmatch(r"[^/\s]+", key.removeprefix(f"{item_id}/")) is None
            or not key.startswith(f"{item_id}/")
            for key in value
        ):
            raise QwenProfileError(
                "bounded local Qwen requires qualified IDs from one conversation"
            )
        if not set(PILOT_QUERY_IDS).isdisjoint(value):
            raise QwenProfileError("bounded local Qwen selection overlaps the pilot")
        return cls(BOUNDED_QWEN_PROTOCOL_ID, item_id, tuple(value))

    def require_factual_order(self, factual_ids: Sequence[str]) -> None:
        if self.is_full_dev:
            complement, _ = _full_dev_complement(factual_ids, self._full_dev_excluded_ids)
            if tuple(complement.get(self.item_id, ())) != self.query_ids:
                raise QwenProfileError("full DEV selection differs from the ordered complement")
            return
        selected = set(self.query_ids)
        if tuple(key for key in factual_ids if key in selected) != self.query_ids:
            raise QwenProfileError("bounded local Qwen factual query IDs or order differ")

    @property
    def is_pilot(self) -> bool:
        from eval_runtime_binding import QWEN_PROTOCOL_ID

        return self.protocol_id == QWEN_PROTOCOL_ID

    @property
    def is_full_dev(self) -> bool:
        from eval_runtime_binding import FULL_DEV_QWEN_PROTOCOL_ID

        return self.protocol_id == FULL_DEV_QWEN_PROTOCOL_ID

    @property
    def full_dev_validated(self) -> bool:
        return self.is_full_dev and bool(self._full_dev_excluded_ids)

    @property
    def is_abstention(self) -> bool:
        from eval_runtime_binding import ABSTENTION_QWEN_PROTOCOL_ID

        return self.protocol_id == ABSTENTION_QWEN_PROTOCOL_ID

    @property
    def abstention_query_ids(self) -> tuple[str, ...]:
        return self._abstention_query_ids

    @property
    def is_heldout(self) -> bool:
        from eval_runtime_binding import HELDOUT_QWEN_PROTOCOL_ID

        return self.protocol_id == HELDOUT_QWEN_PROTOCOL_ID

    @property
    def heldout_query_ids(self) -> tuple[str, ...]:
        return self._heldout_query_ids

    @property
    def requires_paired_ledger(self) -> bool:
        return self.is_full_dev or self.is_abstention or self.is_heldout

    @property
    def run_id(self) -> str:
        return PILOT_RUN_ID if self.is_pilot else f"{self.protocol_id}-{self.item_id}"


def validate_heldout_dataset(
    dataset: Any, *, revision_id: str, corpus_sha256: str
) -> tuple[QwenSelection, ...]:
    """Validate the full adapter role once before creating internal execution groups."""
    from eval_runtime_binding import HELDOUT_QWEN_PROTOCOL_ID

    info = dataset.info()
    if (
        (info.dataset_id, info.revision_id, info.content_sha256)
        != ("locomo", revision_id, corpus_sha256)
        or dataset.categories != HELDOUT_CATEGORIES
        or dataset.repair_evidence is not False
    ):
        raise QwenProfileError("held-out adapter identity or query policy differs")
    items = list(dataset.items())
    observed_ids = tuple(item.item_id for item in items)
    all_ids = (*HELDOUT_DEV_ITEM_IDS, *HELDOUT_ITEM_IDS)
    if (
        len(observed_ids) != len(all_ids)
        or set(observed_ids) != set(all_ids)
        or tuple(item_id for item_id in observed_ids if item_id in HELDOUT_ITEM_IDS)
        != HELDOUT_ITEM_IDS
    ):
        raise QwenProfileError("held-out adapter item membership or order differs")

    counts: Counter[str] = Counter()
    groups = []
    for index, item in enumerate(items):
        if item.item_id not in HELDOUT_ITEM_IDS:
            continue
        if not item.history or not item.queries:
            raise QwenProfileError("held-out adapter item lacks history or factual questions")
        ids = []
        labels = []
        last = -1
        for query in item.queries:
            match = re.fullmatch(r"(0|[1-9][0-9]*)-(0|[1-9][0-9]*)", query.query_id)
            if (
                match is None
                or match[1] != str(index)
                or int(match[2]) <= last
                or query.type_label not in HELDOUT_CATEGORY_COUNTS
                or type(query.meta.get("category")) is not int
                or query.type_label != f"cat{query.meta['category']}"
                or query.meta.get("adversarial") is not False
                or query.meta.get("abstention") is not False
                or query.after_turn is not None
                or not isinstance(query.gold, str)
                or not query.gold.strip()
            ):
                raise QwenProfileError("held-out factual schedule or full-history policy differs")
            last = int(match[2])
            ids.append(f"{item.item_id}/{query.query_id}")
            labels.append(query.type_label)
        counts.update(labels)
        group = QwenSelection(HELDOUT_QWEN_PROTOCOL_ID, item.item_id, tuple(ids))
        object.__setattr__(group, "heldout_categories", tuple(labels))
        object.__setattr__(group, "heldout_history_turns", len(item.history))
        groups.append(group)
    if dict(counts) != HELDOUT_CATEGORY_COUNTS:
        raise QwenProfileError("held-out factual category denominators differ")
    all_query_ids = tuple(query_id for group in groups for query_id in group.query_ids)
    for group in groups:
        object.__setattr__(group, "_heldout_query_ids", all_query_ids)
    return tuple(groups)


@dataclass(frozen=True, slots=True)
class LocalQwenProfile:
    fixture_path: Path
    fixture_sha256: str
    snapshot: Path
    name: str
    status: str = "proposal_only"


@dataclass(frozen=True, slots=True)
class VerifiedStack:
    evidence_path: Path
    evidence_sha256: str
    snapshot: Path
    cache_files: Mapping[str, Mapping[str, Any]]
    llm_digest: str


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name, value in pairs:
        if name in result:
            raise QwenProfileError("duplicate profile field")
        result[name] = value
    return result


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def load_proposal(path: Path, *, expected_sha256: str | None = None) -> LocalQwenProfile:
    """Parse exact selected bytes; absent independent SHA keeps proposal status."""
    source = path.resolve(strict=True)
    raw = source.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        raise QwenProfileError("profile fixture differs from independent pin")
    try:
        value = json.loads(raw, object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise QwenProfileError("invalid local Qwen profile JSON") from exc
    if _canonical(value) != _canonical(EXPECTED):
        raise QwenProfileError("local Qwen profile differs from selected proposal")
    return LocalQwenProfile(source, digest, SNAPSHOT, PROFILE_NAME)


def _require_canonical_profile(profile: LocalQwenProfile) -> None:
    """Recheck live canonical bytes; dataclass copies cannot authorize another model."""
    if type(profile) is not LocalQwenProfile:
        raise QwenProfileError("unselected Qwen profile object")
    canonical = load_proposal(CANONICAL_FIXTURE, expected_sha256=FIXTURE_SHA256)
    if profile != canonical:
        raise QwenProfileError("Qwen proposal identity differs from canonical fixture")
    observed = load_verified_stack(ROOT_VERIFIED_STACK)
    if (
        observed.evidence_sha256 != VERIFIED_STACK_SHA256
        or observed.snapshot != canonical.snapshot
        or observed.llm_digest != MODEL_DIGEST
    ):
        raise QwenProfileError("Root verified Qwen stack identity differs")


def load_verified_stack(
    path: Path, *, expected_sha256: str = VERIFIED_STACK_SHA256
) -> VerifiedStack:
    """Bind Root's observed metadata; this does not run or approve the stack."""
    source = path.resolve(strict=True)
    raw = source.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != expected_sha256:
        raise QwenProfileError("Root observed stack evidence changed")
    try:
        value = json.loads(raw, object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise QwenProfileError("invalid Root observed stack metadata") from exc
    if (
        not isinstance(value, dict)
        or value.get("kind") != "ROOT_VERIFIED_LOCAL_QWEN_STACK_AMENDMENT"
    ):
        raise QwenProfileError("unrecognized Root observed stack metadata")
    references = (
        ("prior_verified_stack", PRIOR_VERIFIED_STACK, PRIOR_VERIFIED_STACK_SHA256),
        ("embedding_result", EMBEDDING_RESULT, EMBEDDING_RESULT_SHA256),
        ("llm_result", LLM_RESULT, LLM_RESULT_SHA256),
    )
    for key, expected_path, expected_digest in references:
        reference = value.get(key)
        if (
            not isinstance(reference, dict)
            or set(reference) != {"path", "sha256"}
            or reference.get("sha256") != expected_digest
            or Path(reference["path"]).resolve(strict=True) != expected_path.resolve(strict=True)
            or hashlib.sha256(expected_path.read_bytes()).hexdigest() != expected_digest
        ):
            raise QwenProfileError(f"Root observed {key} proof differs")
    if value.get("prior_verified_stack_sha256") != PRIOR_VERIFIED_STACK_SHA256:
        raise QwenProfileError("prior observed stack proof differs")
    try:
        prior = json.loads(PRIOR_VERIFIED_STACK.read_bytes(), object_pairs_hook=_unique_object)
        result = json.loads(EMBEDDING_RESULT.read_bytes(), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise QwenProfileError("invalid referenced Root observed stack proof") from exc
    if (
        not isinstance(prior, dict)
        or prior.get("kind") != "ROOT_VERIFIED_LOCAL_QWEN_STACK"
        or not isinstance(result, dict)
        or result.get("kind") != "ROOT_EXPLICIT_CPU_FLOAT32_PARAMETER_DIAGNOSTIC"
        or result.get("accepted_source_head") != "7ea807f066d7591d3d8b1afc89bfd032f7363c6d"
        or result.get("prior_verified_stack", {}).get("sha256") != PRIOR_VERIFIED_STACK_SHA256
        or result.get("llm_calls") != 0
        or result.get("paid_calls") != 0
        or result.get("provider_closed") is not True
    ):
        raise QwenProfileError("referenced Root CPU float32 observation is incomplete")
    embedding = value.get("embedding")
    llm = value.get("llm")
    if not isinstance(embedding, dict) or not isinstance(llm, dict):
        raise QwenProfileError("incomplete Root observed stack metadata")
    expected_embedding = {
        "logical_model_id": EXPECTED["embedding"]["logical_model_id"],
        "snapshot": EXPECTED["embedding"]["actual_model_path"],
        "revision": SNAPSHOT_REVISION,
        "device": "cpu",
        "dtype": "float32",
        "dimension": 1024,
        "profile_version_hash": PROFILE_VERSION_HASH,
        "query_instruction_sha256": EXPECTED["embedding"]["query_instruction_sha256"],
        "five_case_top1": 5,
        "provider_closed": True,
        "provider_constructor_dtype": "float32",
        "constructor_model_kwargs": {"torch_dtype": "float32"},
        "floating_parameter_count": 310,
        "floating_parameter_numel": 595776512,
        "floating_parameter_dtypes": {"float32": 310},
        "floating_parameter_devices": {"cpu": 310},
        "output_dtype": "float32",
        "output_dim": 1024,
        "output_finite": True,
        "raw_encode_outputs": [
            {"dtype": "float32", "shape": [5, 1024], "finite": True},
            {"dtype": "float32", "shape": [15, 1024], "finite": True},
        ],
    }
    if any(
        _canonical(embedding.get(key)) != _canonical(expected)
        for key, expected in expected_embedding.items()
    ):
        raise QwenProfileError("Root observed embedding profile differs")
    result_fields = (
        "floating_parameter_count",
        "floating_parameter_numel",
        "floating_parameter_dtypes",
        "floating_parameter_devices",
        "output_dtype",
        "output_dim",
        "output_finite",
        "raw_encode_outputs",
        "five_case_top1",
        "profile_version_hash",
        "query_instruction_sha256",
    )
    if (
        any(_canonical(result.get(key)) != _canonical(embedding.get(key)) for key in result_fields)
        or result.get("constructor")
        != {
            "model": EXPECTED["embedding"]["actual_model_path"],
            "dim": 1024,
            "device": "cpu",
            "dtype": "float32",
            "trust_remote_code": False,
            "query_instruction": QUERY_INSTRUCTION,
            "model_kwargs": {"torch_dtype": "float32"},
        }
        or type(embedding["floating_parameter_count"]) is not int
        or embedding["floating_parameter_count"] <= 0
        or type(embedding["floating_parameter_numel"]) is not int
        or embedding["floating_parameter_numel"] <= 0
    ):
        raise QwenProfileError("loaded CPU float32 parameters differ from Root observation")
    expected_llm = {
        "model": "qwen3.5:9b",
        "digest": MODEL_DIGEST,
        "base_url": "http://127.0.0.1:11434/v1",
        "reasoning_effort": "none",
        "smoke_finish_reason": "stop",
    }
    if any(
        _canonical(llm.get(key)) != _canonical(expected) for key, expected in expected_llm.items()
    ):
        raise QwenProfileError("Root observed local LLM differs")
    if llm != prior.get("llm") or embedding.get("files") != prior.get("embedding", {}).get("files"):
        raise QwenProfileError("amended Qwen stack differs from original cache or LLM proof")
    if (
        value.get("paid_calls") != 0
        or value.get("benchmark_quality_claim") is not False
        or value.get("model_utility_source_unchanged") is not True
        or type(value.get("generation_smokes_total")) is not int
        or value["generation_smokes_total"] != 3
        or value.get("new_llm_calls_in_amendment") != 0
        or value.get("completed_locomopilot_generation_attempts") != 16
        or value.get("amendment_is_benchmark_quality_claim") is not False
    ):
        raise QwenProfileError("Root observed stack evidence is incomplete")
    files = embedding.get("files")
    if not isinstance(files, dict) or len(files) != 11:
        raise QwenProfileError("Root observed cache file pins are incomplete")
    for name, row in files.items():
        if (
            not isinstance(name, str)
            or not isinstance(row, dict)
            or set(row) != {"bytes", "sha256"}
            or type(row["bytes"]) is not int
            or row["bytes"] <= 0
            or type(row["sha256"]) is not str
            or len(row["sha256"]) != 64
        ):
            raise QwenProfileError("invalid Root observed cache file pin")
    return VerifiedStack(source, digest, SNAPSHOT, files, MODEL_DIGEST)


def _validate_snapshot_path(snapshot: Path) -> Path:
    resolved = snapshot.resolve(strict=True)
    if (
        resolved.name != SNAPSHOT_REVISION
        or resolved.parent.name != "snapshots"
        or resolved.parent.parent.name != "models--Qwen--Qwen3-Embedding-0.6B"
    ):
        raise QwenProfileError("Qwen snapshot repository or revision differs")
    return resolved


def prepare_cache_proposal(snapshot: Path) -> dict[str, Any]:
    """Hash all existing snapshot inputs without loading weights or approving them."""
    root = _validate_snapshot_path(snapshot)
    hub = root.parent.parent.parent
    files: dict[str, dict[str, Any]] = {}
    for entry in sorted(root.rglob("*")):
        if entry.is_dir():
            continue
        target = entry.resolve(strict=True)
        if not entry.is_file() or not target.is_relative_to(hub):
            raise QwenProfileError("Qwen cache input escaped its selected snapshot")
        relative = entry.relative_to(root).as_posix()
        digest = hashlib.sha256()
        size = 0
        with entry.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                size += len(chunk)
                digest.update(chunk)
        files[relative] = {"bytes": size, "sha256": digest.hexdigest()}
    if not files or not any(name.endswith(".safetensors") for name in files):
        raise QwenProfileError("Qwen cache snapshot is incomplete")
    for required in ("config.json", "modules.json"):
        if required not in files:
            raise QwenProfileError("Qwen cache snapshot is incomplete")
    return {"status": "proposal_only", "snapshot": str(root), "files": files}


def validate_cache_pins(
    snapshot: Path, pins: Mapping[str, Mapping[str, Any]], *, expected_snapshot: Path
) -> dict[str, Any]:
    """Compare every file to independently supplied pins, including symlink containment."""
    root = _validate_snapshot_path(snapshot)
    if root != expected_snapshot.resolve(strict=True):
        raise QwenProfileError("Qwen snapshot differs from independent pin")
    proposed = prepare_cache_proposal(root)
    observed = proposed["files"]
    if set(pins) != set(observed):
        raise QwenProfileError("Qwen cache manifest is incomplete or has extra files")
    for name, row in pins.items():
        if (
            not isinstance(name, str)
            or not isinstance(row, Mapping)
            or set(row) != {"bytes", "sha256"}
            or type(row["bytes"]) is not int
            or type(row["sha256"]) is not str
            or row["bytes"] != observed[name]["bytes"]
            or row["sha256"] != observed[name]["sha256"]
        ):
            raise QwenProfileError("Qwen cache file differs from independent pin")
    return {"snapshot": str(root), "files": observed}


def require_reviewed_context(
    profile: LocalQwenProfile,
    *,
    binding: EvalRuntimeBinding,
    actual_runtime_root: Path,
    actual_interpreter: Path,
) -> None:
    """Reuse the accepted binding checks; a BGE binding cannot authorize Qwen."""
    from eval_memory_preflight import check_interpreter, check_stage

    _require_canonical_profile(profile)
    if (
        profile.status != "proposal_only"
        or binding.inputs.get("fixture", {}).get("sha256") != profile.fixture_sha256
        or Path(binding.cache["snapshot"]).resolve(strict=True)
        != profile.snapshot.resolve(strict=True)
    ):
        raise QwenProfileError("reviewed Qwen runtime binding is absent")
    if actual_runtime_root.resolve(strict=True) != binding.runtime_root.resolve(strict=True):
        raise QwenProfileError("runtime source root differs from reviewed binding")
    if actual_interpreter.resolve(strict=True) != Path(binding.interpreter["path"]).resolve(
        strict=True
    ):
        raise QwenProfileError("interpreter differs from reviewed binding")
    binding.check_inputs()
    check_stage(actual_runtime_root, binding)
    check_interpreter(actual_interpreter, binding)


def assert_offline_environment(env: Mapping[str, str]) -> None:
    """Reject hidden config/think routes; caller must set offline flags before imports."""
    if env.get("HF_HUB_OFFLINE") != "1" or env.get("TRANSFORMERS_OFFLINE") != "1":
        raise QwenProfileError("offline model flags are required")
    if any(key.startswith("MEMSPINE_") for key in env):
        raise QwenProfileError("hidden Memspine environment override is present")


def validate_local_llm_inventory(model: str, digest: str, endpoint: str) -> None:
    """Compare read-only local inventory values before and after a future run."""
    if (model, digest, endpoint) != (
        EXPECTED["reader_judge"]["model"],
        MODEL_DIGEST,
        EXPECTED["reader_judge"]["endpoint"],
    ):
        raise QwenProfileError("selected local LLM identity changed")


def build_memory_overlay(
    profile: LocalQwenProfile, fresh_store: Path, *, scratch_root: Path
) -> dict[str, Any]:
    """Build a narrow base overlay; this is not an effective-config approval."""
    _require_canonical_profile(profile)
    scratch = scratch_root.resolve(strict=True)
    parent = fresh_store.parent.resolve(strict=True)
    if (
        fresh_store.exists()
        or fresh_store.is_symlink()
        or not parent.is_dir()
        or not parent.is_relative_to(scratch)
        or not parent.name.startswith("memspine-eval-")
    ):
        raise QwenProfileError("fresh run-owned store path required")
    if fresh_store.name != "memspine.db":
        raise QwenProfileError("unexpected store filename")
    return {
        "dotenv_path": None,
        "data_profile": "off",
        "model": {
            "embedding": {
                "provider": "st",
                "settings": {
                    "model": str(profile.snapshot),
                    "dim": 1024,
                    "device": "cpu",
                    "dtype": "float32",
                    "query_instruction": QUERY_INSTRUCTION,
                    "trust_remote_code": False,
                },
            },
            "rerank": {"chain": []},
            "llm": {},
            "placement": {
                "tiers": False,
                "catalogue": [],
                "catalogue_rerankers": "none",
                "detect_gpus": False,
            },
            "extraction": {
                "semantic": None,
                "prepass": None,
                "topic": None,
                "sensitivity": None,
            },
            "decider": {},
        },
        "read": {"default_mode": "replay", "record_access": False},
        "write": {"window_extract": "facts"},
        "storage": {
            "records": {
                "provider": "sqlite",
                "settings": {"path": "tempdir", "busy_timeout_s": 5.0},
            }
        },
    }


def reader_judge_proposal(profile: LocalQwenProfile) -> dict[str, Any]:
    """Return bounded local-only chat parameters, without constructing a client."""
    _require_canonical_profile(profile)
    return dict(EXPECTED["reader_judge"])
