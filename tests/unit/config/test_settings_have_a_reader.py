"""No setting is accepted and then ignored (BASE-03, RM-216).

Every field of the configuration schema must be named somewhere in the code outside the
schema. This is a name check, not proof of an effect, but a setting that fails it certainly
does nothing. A setting whose name is common can still slip through.
"""

from __future__ import annotations

import re
import typing
from pathlib import Path

import pytest
from pydantic import BaseModel

from memspine.config.loader import load_config
from memspine.config.schema import MemspineConfig
from memspine.exceptions import ConfigError

_SRC = Path(__file__).resolve().parents[3] / "src" / "memspine"

#: Fields without a reader, each with the reason it is accepted.
_ACCEPTED = {
    # facts about the data that adapters declare; the guide says no preset uses them yet
    "data_shape.has_question_date",
    "data_shape.abstention_possible",
    # safety statements with one legal value: any other value is rejected
    "runtime.service_switches.models.historical_derivation",
    "runtime.service_switches.storage.auto_delete_source",
    # applied (warmup_exclude) or restricted to "off" (model_server) inside the schema
    "runtime.shared_resources.warmup_exclude",
    "runtime.shared_resources.model_server",
    # read by the evaluation harness only (evals/, docs/USAGE.md says so); the engine ignores it
    "read.inference_mode",
}

#: Library calls that share a name with a setting and are not its reader.
_NOT_A_READER = ("torch.inference_mode",)


def _models(annotation: object) -> list[type[BaseModel]]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    return [m for arg in typing.get_args(annotation) for m in _models(arg)]


def _unread() -> set[str]:
    code = "\n".join(
        path.read_text(encoding="utf-8")
        for path in _SRC.rglob("*.py")
        if "config/schema" not in path.as_posix()
    )
    for call in _NOT_A_READER:
        code = code.replace(call, "")
    names = set(re.findall(r"\.([a-z_][a-z0-9_]*)\b", code))
    names |= set(re.findall(r"[\"']([a-z_][a-z0-9_]*)[\"']", code))
    unread: set[str] = set()
    seen: set[tuple[type[BaseModel], str]] = set()

    def walk(model: type[BaseModel], prefix: str) -> None:
        if (model, prefix) in seen or prefix.count(".") > 8:
            return
        seen.add((model, prefix))
        for name, field in model.model_fields.items():
            if name not in names:
                unread.add(prefix + name)
            for child in _models(field.annotation):
                walk(child, f"{prefix}{name}.")

    walk(MemspineConfig, "")
    return unread


def test_every_setting_is_read_by_the_code() -> None:
    assert _unread() == _ACCEPTED


@pytest.mark.parametrize("policies", [{"decay": {"half_life_days": 1}}, {"anything": True}])
def test_namespace_policies_are_rejected_with_the_reason(policies: dict[str, object]) -> None:
    with pytest.raises(ConfigError, match=r"namespaces\.org/a\.policies is not applied yet"):
        load_config(template="core", overrides={"namespaces": {"org/a": {"policies": policies}}})


def test_an_empty_namespace_entry_is_still_accepted() -> None:
    config = load_config(template="core", overrides={"namespaces": {"org/a": {"policies": {}}}})
    assert "org/a" in config.config.namespaces
