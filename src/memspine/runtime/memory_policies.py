"""Check ``memories.<type>.policies`` when the configuration is loaded (BASE-03).

The policies are an open mapping in the schema, and most are read only when a stage first runs.
A misspelt name or option was therefore accepted and silently did nothing. This table lists every
policy the code reads, per memory type, with its options; anything else is a config error.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, Field, StrictBool, TypeAdapter, ValidationError

from memspine.compose.compression import CompressionPolicy
from memspine.config.schema import MemspineConfig
from memspine.core.policies.base import BindablePolicy, PolicyOptions
from memspine.core.policies.conflict import ConflictPolicy
from memspine.core.policies.consolidation import ConsolidationPolicy
from memspine.core.policies.dedup import DedupPolicy
from memspine.core.policies.retention import RetentionPolicy
from memspine.core.policies.trust import TrustPolicy
from memspine.exceptions import ConfigError
from memspine.store.records import PiiTier

__all__ = ["check_memory_policies"]


class PerspectiveContext(PolicyOptions):
    owner: str | None = None
    speakers: list[str] = Field(default_factory=list)


class Perspective(PolicyOptions):
    mode: Literal["off", "heuristic", "decider"] = "heuristic"
    axes: list[str] | None = None
    ack: bool = False
    context: PerspectiveContext | None = None


class Sessions(PolicyOptions):
    passive_after: int | float | str | None = None


class ExtractGraph(PolicyOptions):
    max_rounds: int = 1
    min_confidence: float = 0.0
    granularity: Literal["record", "session"] = "record"
    resolve: Literal["off", "rules", "llm"] | Literal[False] | None = None
    entity_types: list[str] | None = None
    relation_types: list[str] | None = None
    cardinality: dict[str, Literal["one", "many"]] | None = None
    event_identity: Literal["plain", "dated"] = "plain"
    close_ended: bool = False
    contradictions: bool = False


class SemanticWrite(PolicyOptions):
    reflexion: bool = True


class Related(PolicyOptions):
    strategy: Literal["ppr", "bfs", "rrf"] = "ppr"
    depth: int = 2
    max_degree: int | None = None
    fetch_multiplier: int = 4


class EntityNodes(PolicyOptions):
    blocklist: list[str] | None = None
    allowed: list[str] | None = None
    turn_mentions: bool = False


class EntitySummaries(PolicyOptions):
    free_chars: int = Field(default=1, ge=1)
    batch_size: int = Field(default=1, ge=1)


class RuleEdges(PolicyOptions):
    causal: bool = True
    kinship: bool = True
    lookback: int = Field(default=1, ge=1)
    min_overlap: int = Field(default=1, ge=1)


class Lessons(PolicyOptions):
    inject: bool = False
    max: int = Field(default=1, ge=1)
    min_similarity: float = 0.0


class Trajectory(PolicyOptions):
    expand: bool = False
    radius: int = Field(default=1, ge=0)
    cap: int = Field(default=1, ge=0)


#: ``None`` in a policy value means "not set" everywhere.
_SWITCH = StrictBool | None
_ANY_TYPE: dict[str, Any] = {
    "retention": RetentionPolicy,
    "compression": CompressionPolicy,
    "pii_default_tier": PiiTier | None,
}
_POLICIES: dict[str, dict[str, Any]] = {
    "working": {"page_size": int},
    "episodic": {
        "consolidation": ConsolidationPolicy,
        "perspective": Perspective | Literal["off", "heuristic", "decider"] | _SWITCH,
        "sessions": Sessions | None,
        "subject_tagging": _SWITCH,
        "forget_detector": _SWITCH,
        "correction_detector": _SWITCH,
    },
    "semantic": {
        "conflict": ConflictPolicy,
        "dedup": DedupPolicy,
        "trust": TrustPolicy,
        "extract_graph": ExtractGraph | _SWITCH,
        "write": SemanticWrite | None,
        "write_pipeline": Literal["single", "graph"],
        "entity_extraction": Literal["off", "llm", "gliner"] | Literal[False] | None,
        "grounded_facts": Literal["off", "gliner"] | Literal[False] | None,
        "fact_projection": Literal["on", "off"] | _SWITCH,
    },
    "procedural": {
        "enabled": _SWITCH,
        "recall_k": int | None,
        "lessons": Lessons | _SWITCH,
        "trajectory": Trajectory | _SWITCH,
        "task_state": _SWITCH,
        "quarantine_lesson": _SWITCH,
        "auto_verify_on_reward": _SWITCH,
    },
    "associative": {
        "related": Related,
        "entity_nodes": EntityNodes | _SWITCH,
        "entity_summaries": EntitySummaries | _SWITCH,
        "rule_edges": RuleEdges | _SWITCH,
    },
    "prospective": {"enabled": _SWITCH},
    "shared": {"observer_views": _SWITCH},
}


def _problem(expected: Any, value: Any) -> str | None:
    """Why ``value`` is not a legal value of one policy, or None."""
    if isinstance(expected, type) and issubclass(expected, BindablePolicy):
        expected = expected.Options | None
    if isinstance(value, Mapping):  # name the wrong option, not every shape it could have had
        models = [m for m in getattr(expected, "__args__", (expected,)) if _is_options(m)]
        expected = models[0] if models else expected
    try:
        TypeAdapter(expected).validate_python(dict(value) if isinstance(value, Mapping) else value)
    except (ValidationError, ValueError) as error:
        if not isinstance(error, ValidationError):
            return str(error)
        return "; ".join(
            f"{'.'.join(str(part) for part in issue['loc']) or 'value'}: {issue['msg']}"
            for issue in error.errors(include_url=False, include_input=False)
        )
    return None


def _is_options(model: Any) -> bool:
    return isinstance(model, type) and issubclass(model, BaseModel)


def check_memory_policies(config: MemspineConfig) -> None:
    """Raise :class:`ConfigError` for a policy or option that nothing reads."""
    for memory_type, memory in config.memories.items():
        known = {**_ANY_TYPE, **_POLICIES.get(memory_type, {})}
        for name, value in memory.policies.items():
            path = f"memories.{memory_type}.policies.{name}"
            if name not in known:
                raise ConfigError(f"{path}: unknown policy (known: {sorted(known)})")
            problem = _problem(known[name], value)
            if problem is not None:
                raise ConfigError(f"{path}: {problem}")
