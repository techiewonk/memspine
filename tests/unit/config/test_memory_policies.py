"""A misspelt memory policy or option is refused when the configuration is loaded (BASE-03)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from memspine.config.loader import load_config
from memspine.config.schema import MemspineConfig
from memspine.exceptions import ConfigError
from memspine.runtime import memory_policies
from memspine.runtime.container import EngineSpec, resolve_config
from memspine.services.secrets.env import EnvSecrets

_ROOT = Path(__file__).resolve().parents[3]


def _load(memory_type: str, policies: dict[str, Any]) -> MemspineConfig:
    memories = {memory_type: {"enabled": True, "policies": policies}}
    return load_config(template="core", overrides={"memories": memories}).config


@pytest.mark.parametrize(
    ("memory_type", "policies", "named"),
    [
        ("semantic", {"decya": {}}, "semantic.policies.decya: unknown policy"),
        ("episodic", {"subject_taging": True}, "subject_taging: unknown policy"),
        ("episodic", {"conflict": {}}, "episodic.policies.conflict: unknown policy"),
        ("episodic", {"consolidation": {"mine_fact": True}}, "mine_fact"),
        ("episodic", {"perspective": "heuristics"}, "policies.perspective"),
        ("episodic", {"perspective": {"mode": "decider", "context": {"ownr": "a"}}}, "ownr"),
        ("semantic", {"extract_graph": {"max_round": 2}}, "max_round"),
        ("semantic", {"write_pipeline": "grph"}, "write_pipeline"),
        ("semantic", {"retention": {"legal_hold": []}}, "legal_hold"),
        ("associative", {"related": {"dept": 2}}, "dept"),
        ("procedural", {"lessons": {"injct": True}}, "injct"),
        ("procedural", {"task_state": "yes"}, "task_state"),
        ("working", {"page_size": {}}, "page_size"),
    ],
)
def test_a_wrong_name_or_option_is_refused(
    memory_type: str, policies: dict[str, Any], named: str
) -> None:
    with pytest.raises(ConfigError, match=re.escape(named)):
        _load(memory_type, policies)


def test_a_prebuilt_config_is_checked_too() -> None:
    memories = {"semantic": {"enabled": True, "policies": {"decya": {}}}}
    tree = load_config(template="core").config.model_dump() | {"memories": memories}
    spec = EngineSpec(config=MemspineConfig.model_validate(tree))
    with pytest.raises(ConfigError, match="unknown policy"):
        resolve_config(spec, EnvSecrets(dotenv_path=None))


@pytest.mark.parametrize("value", [None, False, True])
def test_a_switch_takes_yaml_on_off_and_nothing(value: object) -> None:
    _load("episodic", {"perspective": value, "subject_tagging": value})
    _load("semantic", {"extract_graph": value, "fact_projection": value})
    _load("associative", {"entity_nodes": value, "rule_edges": value})


def test_every_policy_the_guide_names_is_known() -> None:
    guide = (_ROOT / "docs/USAGE.md").read_text(encoding="utf-8")
    named = set(re.findall(r"memories\.([a-z]+)\.policies\.([a-z_]+)", guide))
    assert named
    for memory_type, policy in named:
        known = {**memory_policies._ANY_TYPE, **memory_policies._POLICIES[memory_type]}
        assert policy in known, f"{memory_type}.{policy}"
