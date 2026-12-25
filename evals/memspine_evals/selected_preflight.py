"""Byte-only preflight for an explicitly selected evaluation slice.

This runs before dataset construction. It reads split/protocol metadata and streams
source bytes for hashes; it never decodes benchmark records or answers.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .manifest import sha256_file
from .split import ids_hash
from .tokens import HFTokenCounter, load_exact_reader_tokenizer_counter

REPO = Path(__file__).resolve().parents[2]
PROTOCOL = REPO / "evals" / "analysis" / "selected_protocol_2026_11_16.json"
_LOCOMO_QUERY_POLICY = {"categories": [1, 2, 3, 4], "repair_evidence": False}
_OPBENCH_TASKS = ("irrelevance_easy", "irrelevance_hard", "sycophancy", "diversity")
_OPBENCH_QUERY_POLICY = {
    "tasks": list(_OPBENCH_TASKS),
    "both_personas": False,
    "per_task": None,
}

# Mirrors MemspineConfig.model_fields, which config.loader._env_layer accepts as
# MEMSPINE_<root>[__...] overrides. Keep this byte-only preflight independent of
# Engine/config construction; the synthetic schema-parity test catches drift.
_ENGINE_CONFIG_ROOTS = frozenset(
    {
        "profile",
        "data_profile",
        "data_shape",
        "strict_services",
        "event_log",
        "deployment",
        "storage",
        "model",
        "graph",
        "read",
        "write",
        "offline",
        "ingest",
        "integrity",
        "firewall",
        "isolation",
        "workers",
        "runtime",
        "economy",
        "retention",
        "audit",
        "observability",
        "consent",
        "privacy",
        "rest",
        "prompts",
        "memories",
        "namespaces",
        "plugins",
    }
)


def _has_engine_config_environment_override() -> bool:
    return any(
        key.startswith("MEMSPINE_")
        and key.removeprefix("MEMSPINE_").split("__", 1)[0].lower() in _ENGINE_CONFIG_ROOTS
        for key in os.environ
    )


class SelectedPreflightError(ValueError):
    """The selected run is not bound to the frozen inputs and protocol."""


@dataclass(frozen=True)
class SelectedRun:
    dataset: str
    adapter_dataset_id: str
    role: str
    item_ids: tuple[str, ...]
    item_ids_sha256: str
    split_sha256: str
    split_file_sha256: str
    protocol_file_sha256: str
    data_sha256: str
    source_files: dict[str, str]
    authority_sha256: dict[str, str]
    research_repo_revision_at_pin: str
    revision_id: str
    cost_policy: str
    protocol_fields: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result.pop("item_ids")  # the existing run's extra_limits already records them
        return result


def bind_selected_reader_tokenizer(
    selected: SelectedRun | Mapping[str, Any],
    *,
    token_count: str,
    tokenizer_id: str | None,
    loaded: HFTokenCounter | None = None,
) -> tuple[HFTokenCounter | None, dict[str, Any]]:
    """Verify selected runtime tokenizer and bind its loaded bytes to run provenance.

    Metadata-only preflight does not call this function. A CLI call may pass the
    exact already-loaded object to the direct runner; a direct call resolves it once.
    """
    pin = selected.to_dict() if isinstance(selected, SelectedRun) else dict(selected)
    fields = pin.get("protocol_fields")
    if not isinstance(fields, dict):
        raise SelectedPreflightError("selected protocol fields are missing")
    if fields.get("mode") == "qa":
        if fields.get("token_count") != token_count:
            raise SelectedPreflightError("selected token-count mode differs from the protocol")
        expected_id = fields.get("tokenizer_id")
        if token_count == "reader" and expected_id != tokenizer_id:
            raise SelectedPreflightError("selected reader tokenizer ID differs from the protocol")
    elif token_count != "heuristic":
        raise SelectedPreflightError("selected retrieval requires heuristic token counting")
    if token_count != "reader":
        return None, pin
    if fields.get("mode") != "qa" or not tokenizer_id:
        raise SelectedPreflightError("selected reader tokenizer needs an exact QA identity")
    try:
        counter = loaded or load_exact_reader_tokenizer_counter(tokenizer_id)
    except RuntimeError as exc:
        raise SelectedPreflightError(str(exc)) from exc
    if not isinstance(counter, HFTokenCounter) or not counter._selected_verified:
        raise SelectedPreflightError("selected loaded reader tokenizer identity is unverified")
    descriptor = dict(counter.describe())
    digest = descriptor.get("content_sha256")
    if (
        descriptor.get("tokenizer") != tokenizer_id
        or descriptor.get("counter_id") != f"hf-{tokenizer_id}"
        or not isinstance(digest, str)
        or len(digest) != 64
        or not descriptor.get("snapshot_revision")
    ):
        raise SelectedPreflightError("selected loaded reader tokenizer identity is unverified")
    previous = fields.get("loaded_tokenizer")
    if previous is not None and previous != descriptor:
        raise SelectedPreflightError("selected loaded reader tokenizer differs from run pin")
    pin["protocol_fields"] = {**fields, "loaded_tokenizer": descriptor}
    return counter, pin


def verify_adapter_info(info: Any, selected: SelectedRun | Mapping[str, Any]) -> None:
    """Reject adapter bytes/revision drift before a selected run creates output."""
    pin = selected.to_dict() if isinstance(selected, SelectedRun) else selected
    expected = {
        "dataset_id": pin.get("adapter_dataset_id"),
        "revision_id": pin.get("revision_id"),
        "content_sha256": pin.get("data_sha256"),
    }
    for field, value in expected.items():
        if not isinstance(value, str) or not value or getattr(info, field, None) != value:
            raise SelectedPreflightError(
                f"selected adapter {field} differs from preflight pin; no run was started"
            )


def verify_query_policy(
    dataset: Any, selected: SelectedRun | Mapping[str, Any], *, categories: tuple[int, ...] | None
) -> None:
    """Bind actual adapter/config query shaping to the selected identity before output."""
    pin = selected.to_dict() if isinstance(selected, SelectedRun) else selected
    name = pin.get("dataset")
    fields = pin.get("protocol_fields")
    policy = fields.get("query_policy") if isinstance(fields, Mapping) else None
    if name == "locomo":
        if (
            policy != _LOCOMO_QUERY_POLICY
            or categories != (1, 2, 3, 4)
            or getattr(dataset, "categories", None) != (1, 2, 3, 4)
            or getattr(dataset, "repair_evidence", None) is not False
        ):
            raise SelectedPreflightError("selected LoCoMo query policy changed")
    elif name == "op_bench":
        if (
            policy != _OPBENCH_QUERY_POLICY
            or tuple(getattr(dataset, "tasks", ())) != _OPBENCH_TASKS
            or getattr(dataset, "both_personas", None) is not False
            or getattr(dataset, "per_task", object()) is not None
        ):
            raise SelectedPreflightError("selected OP-Bench query policy changed")


def _selected_query_policy(args: Any, spec: Mapping[str, Any]) -> dict[str, Any] | None:
    if args.dataset == "locomo":
        if spec.get("query_policy") != _LOCOMO_QUERY_POLICY:
            raise SelectedPreflightError("selected LoCoMo query policy pin is missing or changed")
        raw = args.categories
        if raw is None:
            raise SelectedPreflightError("selected LoCoMo requires --categories 1,2,3,4")
        try:
            parsed = tuple(int(part.strip()) for part in raw.split(","))
        except ValueError as exc:
            raise SelectedPreflightError("selected LoCoMo requires --categories 1,2,3,4") from exc
        if parsed != (1, 2, 3, 4) or args.repair_evidence:
            raise SelectedPreflightError(
                "selected LoCoMo requires categories 1,2,3,4 and no evidence repair"
            )
        return dict(_LOCOMO_QUERY_POLICY)
    if args.dataset == "op_bench":
        if spec.get("query_policy") != _OPBENCH_QUERY_POLICY:
            raise SelectedPreflightError("selected OP-Bench query policy pin is missing or changed")
        tasks = tuple(t for t in (args.opbench_tasks or "").split(",") if t.strip())
        if (tasks and tasks != _OPBENCH_TASKS) or args.both_personas:
            raise SelectedPreflightError("selected OP-Bench requires all tasks and first persona")
        return dict(_OPBENCH_QUERY_POLICY)
    return None


def _load_json(path: Path, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise SelectedPreflightError(f"{label} is missing: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise SelectedPreflightError(f"{label} is malformed: {path}") from exc
    if not isinstance(value, dict):
        raise SelectedPreflightError(f"{label} must be a JSON object: {path}")
    return value


def _ids(value: Any, field: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise SelectedPreflightError(f"{field} must be a nonempty ID list")
    if any(not isinstance(x, str) or not x.strip() for x in value):
        raise SelectedPreflightError(f"{field} contains an invalid ID")
    if len(set(value)) != len(value):
        raise SelectedPreflightError(f"{field} contains duplicate IDs")
    return tuple(value)


def _ordered_hash(ids: tuple[str, ...]) -> str:
    return hashlib.sha256("\n".join(ids).encode("utf-8")).hexdigest()


def _local_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and parsed.hostname in {
        "localhost",
        "127.0.0.1",
        "::1",
    }


def _validate_local_model_config(config: dict[str, Any]) -> None:
    """Fail closed on remote or unclassified model bindings in a selected QA arm."""
    model = config.get("model") or {}
    if not isinstance(model, dict):
        raise SelectedPreflightError("selected engine model block must be an object")
    local_providers = {
        "ollama",
        "vllm",
        "llamacpp_server",
        "lmstudio",
        "openai_compatible",
        "onnx",
        "st",
        "qwen3",
        "jina",
        "gliner2",
        "heuristic",
        "hash",
        "none",
    }

    def walk(value: Any) -> None:
        if isinstance(value, list):
            for child in value:
                walk(child)
            return
        if not isinstance(value, dict):
            return
        provider = value.get("provider")
        if provider is not None:
            if not isinstance(provider, str) or provider not in local_providers:
                raise SelectedPreflightError("selected engine has a remote/unknown model provider")
            if provider == "openai_compatible":
                settings = value.get("settings") or {}
                if not isinstance(settings, dict) or not any(
                    isinstance(settings.get(key), str) and _local_url(settings[key])
                    for key in ("api_base", "base_url", "endpoint")
                ):
                    raise SelectedPreflightError(
                        "selected openai_compatible model needs an explicit loopback endpoint"
                    )
        for key, child in value.items():
            if key in {"api_base", "base_url", "endpoint"} and isinstance(child, str):
                if not _local_url(child):
                    raise SelectedPreflightError("selected engine model endpoint is not loopback")
            walk(child)

    walk(model)


def _stream_into(h: Any, path: Path) -> None:
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1 << 20), b""):
            h.update(chunk)


def _source_hash(args: Any, spec: dict[str, Any]) -> tuple[str, dict[str, str]]:
    path = Path(args.path or "")
    kind = spec.get("data_kind")
    if kind == "file":
        if not path.is_file():
            raise SelectedPreflightError(f"selected data file is missing: {path}")
        actual = sha256_file(path)
        files = {next(iter(spec["files"])): actual}
    elif kind == "op_bench_pair":
        data = path / "data" if (path / "data").is_dir() else path
        history = data / "locomo10.json"
        tasks = data / "locomo10_overpersonalized.json"
        if not history.is_file() or not tasks.is_file():
            raise SelectedPreflightError("selected OP-Bench history and task files are required")
        h = hashlib.sha256()
        files = {}
        for source in (history, tasks):
            h.update(source.name.encode("utf-8") + b"\0")
            _stream_into(h, source)
            key = f"evals/data/opbench_src/data/{source.name}"
            files[key] = sha256_file(source)
        actual = h.hexdigest()
    elif kind == "convomem_directory":
        data = path / "core_benchmark" / "evidence_questions"
        if not data.is_dir():
            raise SelectedPreflightError(f"selected ConvoMem evidence directory is missing: {data}")
        sources = sorted(data.rglob("*.json"))
        if len(sources) != spec.get("file_count"):
            raise SelectedPreflightError("selected ConvoMem file count changed")
        h = hashlib.sha256()
        for source in sources:
            h.update(source.relative_to(data).as_posix().encode("utf-8") + b"\0")
            _stream_into(h, source)
        actual = h.hexdigest()
        files = {"evals/data/convomem/core_benchmark/evidence_questions": actual}
        if args.per_stratum != 1000 or args.filler != 0:
            raise SelectedPreflightError("selected ConvoMem requires --per-stratum 1000 --filler 0")
    else:
        raise SelectedPreflightError(f"unsupported selected data kind {kind!r}")
    if files != spec.get("files") or actual != spec.get("adapter_content_sha256"):
        raise SelectedPreflightError(
            "selected source bytes do not match the frozen file/adapter hashes"
        )
    return actual, files


def preflight_selected_run(
    args: Any, *, protocol_path: Path = PROTOCOL, repo: Path = REPO
) -> SelectedRun | None:
    """Verify role, IDs, bytes and applicable protocol fields before adapter creation."""
    if not args.selected_split and not args.split_role:
        if args.item_ids and args.item_ids.startswith("@"):
            candidate = Path(args.item_ids[1:])
            if candidate.suffix == ".json" and not candidate.is_file():
                raise SelectedPreflightError(f"item-id JSON is missing: {candidate}")
            if candidate.suffix == ".json" and candidate.is_file():
                try:
                    payload = json.loads(candidate.read_text(encoding="utf-8"))
                except (UnicodeError, json.JSONDecodeError) as exc:
                    raise SelectedPreflightError("item-id JSON is malformed") from exc
                if isinstance(payload, dict) and (
                    "dev_items" in payload or "blind_items" in payload
                ):
                    raise SelectedPreflightError(
                        "a split JSON needs --selected-split and explicit --split-role"
                    )
        return None
    if not args.selected_split or not args.split_role:
        raise SelectedPreflightError("--selected-split and --split-role must be given together")
    if args.protocol:
        raise SelectedPreflightError("selected local protocol does not allow --protocol presets")
    if args.bedrock or args.memspine_llm != "none":
        raise SelectedPreflightError("selected local protocol does not allow cloud model bindings")
    if args.item_ids or args.query_ids or args.items or args.opbench_per_task:
        raise SelectedPreflightError(
            "selected runs cannot add item/query/sample truncation filters"
        )
    if os.environ.get("MEMSPINE_EVAL_MAX_QUERIES"):
        raise SelectedPreflightError("selected runs cannot use MEMSPINE_EVAL_MAX_QUERIES")
    if args.with_memspine and _has_engine_config_environment_override():
        raise SelectedPreflightError("selected engine config environment override is not frozen")
    if args.no_runtime_capture:
        raise SelectedPreflightError("selected runs require runtime capture")

    protocol = _load_json(Path(protocol_path), "selected protocol pin")
    datasets = protocol.get("datasets")
    if protocol.get("schema_version") != 1 or not isinstance(datasets, dict):
        raise SelectedPreflightError("selected protocol pin has an unsupported schema")
    research_revision = protocol.get("research_repo_revision_at_pin")
    if not isinstance(research_revision, str) or not research_revision:
        raise SelectedPreflightError("selected protocol research revision pin is missing")
    spec = datasets.get(args.dataset)
    if not isinstance(spec, dict):
        raise SelectedPreflightError(f"dataset {args.dataset!r} has no selected-run pin")
    if args.dataset == "prefeval" and spec.get("status"):
        raise SelectedPreflightError("selected split is missing for PrefEval")
    if not isinstance(spec.get("files"), dict) or not spec["files"]:
        raise SelectedPreflightError(f"dataset {args.dataset!r} has no selected source-file pin")
    query_policy = _selected_query_policy(args, spec)
    split_path = Path(args.selected_split)
    if split_path.name != spec.get("split_file"):
        raise SelectedPreflightError("selected split filename does not match dataset pin")
    split = _load_json(split_path, "selected split")
    expected_dataset = spec.get("dataset_id")
    if not isinstance(expected_dataset, str) or not expected_dataset:
        raise SelectedPreflightError("selected adapter dataset_id pin is missing")
    if split.get("dataset_id") != expected_dataset:
        raise SelectedPreflightError("requested dataset does not match selected split dataset_id")
    dev, heldout = (
        _ids(split.get("dev_items"), "dev_items"),
        _ids(split.get("heldout_items"), "heldout_items"),
    )
    if set(dev) & set(heldout):
        raise SelectedPreflightError("development and heldout IDs overlap")
    if split.get("split_sha256") != spec.get("split_sha256"):
        raise SelectedPreflightError("selected split_sha256 changed")
    if split.get("split_sha256") and ids_hash(dev, heldout) != split["split_sha256"]:
        raise SelectedPreflightError("selected split IDs do not match split_sha256")
    blind = split.get("blind") is True
    if blind:
        blind_ids = _ids(split.get("blind_items"), "blind_items")
        if blind_ids != dev:
            raise SelectedPreflightError("historical blind_items/dev_items alias changed")
        if args.split_role != "blind":
            raise SelectedPreflightError("sealed blind split only permits --split-role blind")
        selected = blind_ids
    else:
        if args.split_role == "blind":
            raise SelectedPreflightError("nonblind split has no blind_items")
        selected = dev if args.split_role == "dev" else heldout
    digest = _ordered_hash(selected)
    if digest != (spec.get("role_id_sha256") or {}).get(args.split_role):
        raise SelectedPreflightError("selected role IDs/order do not match frozen ID hash")

    authority = protocol.get("authority")
    if not isinstance(authority, dict) or not authority:
        raise SelectedPreflightError("selected protocol authority pins are missing")
    authority_hashes = {}
    for name, record in authority.items():
        if not isinstance(record, dict) or not isinstance(record.get("path"), str):
            raise SelectedPreflightError("selected protocol authority entry is malformed")
        doc = repo / record["path"]
        if not doc.is_file() or sha256_file(doc) != record.get("sha256"):
            raise SelectedPreflightError(f"selected authority {name} is missing or hash-mismatched")
        authority_hashes[name] = record["sha256"]

    if args.dataset == "op_bench":
        revision = split.get("adapter_revision_id")
        if split.get("source_files") != spec.get("files") or split.get(
            "adapter_content_sha256"
        ) != spec.get("adapter_content_sha256"):
            raise SelectedPreflightError("OP-Bench two-file binding is missing or changed")
    else:
        revision = split.get("revision_id")
        if split.get("content_sha256") != spec.get("adapter_content_sha256"):
            raise SelectedPreflightError("selected split content hash changed")
    if not isinstance(revision, str) or args.revision != revision:
        raise SelectedPreflightError(f"selected run requires --revision {revision}")
    data_sha, files = _source_hash(args, spec)

    if args.mode == "retrieval":
        if args.token_count != "heuristic" or args.tokenizer_id:
            raise SelectedPreflightError("selected retrieval requires heuristic token counting")
        if not args.retrieval_only or args.max_model_calls not in (None, 0):
            raise SelectedPreflightError(
                "selected retrieval requires --retrieval-only and zero model calls"
            )
        if args.dense or args.hybrid or args.with_memspine or args.memspine_llm != "none":
            raise SelectedPreflightError(
                "selected no-model retrieval permits lexical baselines only"
            )
        arms = set((args.only_systems or "").split(","))
        if not arms or not arms <= {"no-memory", "naive-rag-bm25", "verbatim-bm25", "full-context"}:
            raise SelectedPreflightError("selected no-model retrieval needs explicit lexical arms")
        args.max_model_calls = 0
        cost_policy = "no reader/judge/model calls; other unobserved compute cost unknown"
    elif args.mode == "qa" and not args.retrieval_only:
        if args.bedrock or urlparse(args.base_url).hostname not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            raise SelectedPreflightError("selected QA research arm requires a local model endpoint")
        if not args.reader_model or not (args.judge_model or args.reader_model):
            raise SelectedPreflightError("selected QA needs reader and judge model identities")
        arms = set((args.only_systems or "").split(","))
        if (
            not arms
            or not arms
            <= {"no-memory", "naive-rag-bm25", "verbatim-bm25", "full-context", "memspine"}
            or ("memspine" in arms) != bool(args.with_memspine)
        ):
            raise SelectedPreflightError("selected QA needs explicit matching system arms")
        if not args.qa_prompt or not args.judge_prompt:
            raise SelectedPreflightError("selected QA needs reader and judge prompt IDs")
        if args.dense or args.hybrid:
            raise SelectedPreflightError(
                "selected QA dense/hybrid needs a frozen embedding asset pin"
            )
        if args.token_count == "reader" and not args.tokenizer_id:
            raise SelectedPreflightError("selected reader-token counting needs --tokenizer-id")
        if not isinstance(args.max_model_calls, int) or args.max_model_calls <= 0:
            raise SelectedPreflightError("selected QA needs a positive --max-model-calls cap")
        if args.server_ctx <= args.budget + 8 or args.top_p <= 0 or args.top_p > 1:
            raise SelectedPreflightError("selected QA context or sampler fields are invalid")
        if args.sampler_seed is None:
            args.sampler_seed = args.seed
        if args.max_usd is not None and args.max_usd <= 0:
            raise SelectedPreflightError("selected QA --max-usd must be positive")
        cost_policy = "record per-stage tokens/calls/latency; unobserved costs remain unknown"
    else:
        raise SelectedPreflightError("selected mode and --retrieval-only are inconsistent")
    if args.budget <= 0 or args.top_k <= 0 or args.seed < 0:
        raise SelectedPreflightError("selected budget, top-k or seed is invalid")
    if args.memspine_config:
        try:
            cfg = json.loads(args.memspine_config)
        except json.JSONDecodeError as exc:
            raise SelectedPreflightError("selected engine config is malformed JSON") from exc
        if not isinstance(cfg, dict):
            raise SelectedPreflightError("selected engine config must be a JSON object")
        _validate_local_model_config(cfg)
    else:
        cfg = {}
    config_sha = hashlib.sha256(json.dumps(cfg, sort_keys=True).encode("utf-8")).hexdigest()
    protocol_fields = {
        "mode": args.mode,
        "budget_tokens": args.budget,
        "top_k": args.top_k,
        "seed": args.seed,
        "arms": sorted(arms),
        "engine_override_sha256": config_sha,
        "max_model_calls": args.max_model_calls,
        "max_usd": args.max_usd,
    }
    if query_policy is not None:
        protocol_fields["query_policy"] = query_policy
    if args.mode == "qa":
        protocol_fields.update(
            reader_model=args.reader_model,
            judge_model=args.judge_model or args.reader_model,
            qa_prompt=args.qa_prompt,
            judge_prompt=args.judge_prompt,
            token_count=args.token_count,
            tokenizer_id=args.tokenizer_id or "heuristic-chars4",
            sampler={
                "presence_penalty": args.presence_penalty,
                "frequency_penalty": args.frequency_penalty,
                "top_p": args.top_p,
                "seed": args.sampler_seed,
            },
            server_ctx=args.server_ctx,
            strict_ctx=args.strict_ctx,
        )
    return SelectedRun(
        dataset=args.dataset,
        adapter_dataset_id=expected_dataset,
        role=args.split_role,
        item_ids=selected,
        item_ids_sha256=digest,
        split_sha256=split.get("split_sha256") or "",
        split_file_sha256=sha256_file(split_path),
        protocol_file_sha256=sha256_file(protocol_path),
        data_sha256=data_sha,
        source_files=files,
        authority_sha256=authority_hashes,
        research_repo_revision_at_pin=research_revision,
        revision_id=revision,
        cost_policy=cost_policy,
        protocol_fields=protocol_fields,
    )
