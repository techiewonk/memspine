"""The examples a new user copies must work (BASE-02, RM-215).

Checked without any network or model download:

* every ``yaml`` block of the user guides loads as a configuration;
* every ``python`` block compiles, its memspine imports exist and its literal
  ``Engine(...)`` arguments are a valid configuration, and the ``engine`` methods it calls take those
  arguments;
* every ``memspine[extra]`` and every configuration key named in the README exists;
* the README quickstart and each script in ``examples/`` run in an empty folder with an
  empty model cache, as on a new computer.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import os
import re
import subprocess
import sys
import textwrap
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import BaseModel

from memspine import Engine
from memspine.config.loader import load_config
from memspine.config.schema import MemspineConfig

_ROOT = Path(__file__).resolve().parents[2]
_GUIDES = (
    "README.md",
    "docs/USAGE.md",
    "docs/FEATURES.md",
    "docs/PROVIDER_DEFAULTS.md",
    "docs/PROVIDER_DEPLOYMENT_RUNBOOK.md",
    "docs/PROVIDER_OPERATIONS.md",
    "docs/PROVIDER_PLUGIN_EXAMPLE.md",
    "docs/PROVIDER_UPGRADE_GUIDE.md",
    "docs/MULTI_MODEL_PROFILES.md",
    "docs/GLINER25_STRUCTURED_EXTRACTION.md",
)
_FENCE = re.compile(r"^([ \t]*)```(python|yaml)\n(.*?)^\1```", re.M | re.S)


def _blocks(kind: str) -> Iterator[Any]:
    for guide in _GUIDES:
        text = (_ROOT / guide).read_text(encoding="utf-8")
        for match in _FENCE.finditer(text):
            if match[2] == kind:
                line = text.count("\n", 0, match.start()) + 1
                yield pytest.param(textwrap.dedent(match[3]), id=f"{guide}:{line}")


def _any_secret(name: str) -> str:
    """Stands in for the environment: every ``${secret:NAME}`` has a value."""
    return "mongodb://localhost/db" if "MONGODB" in name else "postgresql://localhost/db"


def _load(options: dict[str, Any]) -> None:
    options = dict(options)
    template = options.pop("template", None) or "core"
    load_config(template=template, env={}, overrides=options, secret_resolver=_any_secret)


@pytest.mark.parametrize("source", list(_blocks("yaml")))
def test_yaml_example_is_a_valid_configuration(source: str) -> None:
    options = yaml.safe_load(source)
    assert isinstance(options, dict)
    _load(options)


@pytest.mark.parametrize(
    "path", sorted((_ROOT / "docs/examples").glob("*.yaml")), ids=lambda p: p.name
)
def test_example_configuration_file_is_valid(path: Path) -> None:
    _load(yaml.safe_load(path.read_text(encoding="utf-8")))


def _check_import(node: ast.ImportFrom) -> None:
    assert node.module is not None
    module = importlib.import_module(node.module)
    for alias in node.names:
        if not hasattr(module, alias.name):
            importlib.import_module(f"{node.module}.{alias.name}")


@pytest.mark.parametrize("source", list(_blocks("python")))
def test_python_example_uses_the_current_api(source: str) -> None:
    flags = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT | ast.PyCF_ONLY_AST
    tree = compile(source, "<example>", "exec", flags)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("memspine"):
            _check_import(node)
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "Engine":
            options: dict[str, Any] = {}
            for keyword in node.keywords:
                if keyword.arg in (None, "user_config", "dotenv_path"):
                    continue
                try:
                    options[str(keyword.arg)] = ast.literal_eval(keyword.value)
                except ValueError:
                    continue  # a variable of the example, not a literal
            _load(options)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and getattr(node.func.value, "id", "") in ("engine", "eng")
        ):
            method = getattr(Engine, node.func.attr, None)
            assert method is not None, f"Engine has no {node.func.attr}()"
            names = [k.arg for k in node.keywords if k.arg]
            inspect.signature(method).bind_partial(
                None, *(None for _ in node.args), **dict.fromkeys(names)
            )


@pytest.mark.parametrize(
    "path", sorted((_ROOT / "docs/examples").glob("*.py")), ids=lambda p: p.name
)
def test_example_script_imports_exist(path: Path) -> None:
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("memspine"):
            _check_import(node)


def test_every_named_extra_exists() -> None:
    project = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    extras = set(project["optional-dependencies"])
    missing = {
        f"{guide}: {name}"
        for guide in _GUIDES
        for group in re.findall(
            r"memspine\[([a-z][a-z0-9_,-]*)\]", (_ROOT / guide).read_text(encoding="utf-8")
        )
        for name in group.split(",")
        if name not in extras
    }
    assert not missing


def _key_exists(key: str) -> bool:
    model: Any = MemspineConfig
    for part in key.split("."):
        if not (isinstance(model, type) and issubclass(model, BaseModel)):
            return True  # an open mapping: names below it are not schema fields
        if part not in model.model_fields:
            return False
        model = model.model_fields[part].annotation
    return True


def test_every_configuration_key_in_the_readme_exists() -> None:
    text = (_ROOT / "README.md").read_text(encoding="utf-8")
    keys = {
        key
        for key in re.findall(r"`([a-z_]+(?:\.[a-z_]+)+)", text)
        if key.split(".")[0]
        in {*MemspineConfig.model_fields, "vector", "graph", "lexical", "cache"}
    }
    assert keys
    assert not {key for key in keys if not _key_exists(key)}


def _quickstart() -> str:
    text = (_ROOT / "README.md").read_text(encoding="utf-8")
    found = [m[3] for m in _FENCE.finditer(text) if m[2] == "python" and "asyncio.run(" in m[3]]
    assert len(found) == 1
    return found[0]


_SCRIPTS = sorted((_ROOT / "examples").glob("*.py"))


@pytest.mark.parametrize("script", [None, *_SCRIPTS], ids=lambda s: s.name if s else "README")
def test_example_runs_on_a_new_computer(script: Path | None, tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    source = _quickstart() if script is None else script.read_text(encoding="utf-8")
    (work / "example.py").write_text(source, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MEMSPINE_", "HF_"))}
    env |= {
        "HF_HOME": str(tmp_path / "models"),
        "HF_HUB_OFFLINE": "1",
        "PYTHONUTF8": "1",
        "PYTHONPATH": str(_ROOT / "src"),
    }
    done = subprocess.run(
        [sys.executable, "example.py"],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    if script is None:
        assert "Alice prefers her coffee black" in done.stdout
