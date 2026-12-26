"""Read-only selector for the owned RM-136 integration fixture launcher.

The explicit override selects one genuine launcher file by absolute path and
hash. It never searches for another stack or starts/stops a service.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PATH_ENV = "MEMSPINE_TEST_OWNED_SERVICES_LAUNCHER"
HASH_ENV = "MEMSPINE_TEST_OWNED_SERVICES_LAUNCHER_SHA256"


@dataclass(frozen=True)
class LauncherPin:
    path: Path
    sha256: str
    root: Path
    state_path: Path
    explicit: bool

    def public_record(self) -> dict[str, object]:
        """Allowlisted fixture identity only; never serialize state or credentials."""
        return {
            "launcher_path": str(self.path),
            "launcher_sha256": self.sha256,
            "launcher_root": str(self.root),
            "launcher_state_path": str(self.state_path),
            "explicit_selection": self.explicit,
        }


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def select_launcher(
    candidate_path: Path,
    environment: Mapping[str, str] | None = None,
) -> tuple[Any, LauncherPin]:
    env = os.environ if environment is None else environment
    raw_path, raw_hash = env.get(PATH_ENV), env.get(HASH_ENV)
    has_path, has_hash = PATH_ENV in env, HASH_ENV in env
    if has_path != has_hash or (has_path and (not raw_path or not raw_hash)):
        raise RuntimeError(f"{PATH_ENV} and {HASH_ENV} must be set together")
    explicit = has_path
    selected = Path(raw_path) if explicit else candidate_path
    if explicit and not selected.is_absolute():
        raise RuntimeError("explicit owned-services launcher path must be absolute")
    try:
        path = selected.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise RuntimeError("selected owned-services launcher file is missing") from error
    if not path.is_file():
        raise RuntimeError("selected owned-services launcher is not a file")
    digest = _sha256(path)
    if explicit and (not re.fullmatch(r"[0-9a-f]{64}", str(raw_hash)) or digest != raw_hash):
        raise RuntimeError("selected owned-services launcher SHA-256 differs")
    spec = importlib.util.spec_from_file_location("rm165_selected_local_services", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("selected owned-services launcher cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    root = path.parent.parent.resolve()
    expected_state_dir = Path(tempfile.gettempdir()).resolve() / "memspine-rm136"
    expected_state = expected_state_dir / (
        hashlib.sha256(str(root).encode()).hexdigest()[:16] + ".json"
    )
    if (
        Path(module.__file__).resolve() != path
        or Path(module.ROOT).resolve() != root
        or Path(module.STATE_DIR).resolve() != expected_state_dir
        or Path(module.STATE).resolve() != expected_state
    ):
        raise RuntimeError("selected owned-services launcher ROOT/STATE identity differs")
    pin = LauncherPin(path, digest, root, expected_state, explicit)
    return module, pin


def require_state(state: dict[str, object] | None, pin: LauncherPin) -> dict[str, object] | None:
    if state is None and pin.explicit:
        raise RuntimeError("explicit owned-services launcher has no owned stack state")
    return state


def require_pin(actual: LauncherPin, expected: LauncherPin | None) -> None:
    if expected is not None and actual != expected:
        raise RuntimeError("owned RM-136 launcher identity changed during scratch test")


def assert_owned_services(launcher: Any, state: dict[str, object]) -> tuple[str, str, int, int]:
    """Verify all three owned containers before any test uses MongoDB/Neo4j."""
    ports = launcher.ports_for(state)
    project, owner = str(state["project"]), str(state["owner"])
    for service, port, internal in (
        ("postgres", ports["POSTGRES"], "5432/tcp"),
        ("mongo", ports["MONGO"], "27017/tcp"),
        ("neo4j", ports["NEO4J"], "7687/tcp"),
    ):
        ids = launcher.run(
            [
                "docker",
                "ps",
                "-a",
                "--filter",
                f"label=com.docker.compose.project={project}",
                "--filter",
                f"label=com.docker.compose.service={service}",
                "--format",
                "{{.ID}}",
            ]
        ).stdout.split()
        if len(ids) != 1:
            raise RuntimeError(f"owned {service} container is missing or ambiguous")
        inspected = (
            launcher.run(
                [
                    "docker",
                    "inspect",
                    "--format",
                    '{{index .Config.Labels "com.docker.compose.project"}}|'
                    '{{index .Config.Labels "com.docker.compose.service"}}|'
                    '{{index .Config.Labels "memspine.rm136.owner"}}|'
                    "{{.State.Status}}|{{json .NetworkSettings.Ports}}",
                    ids[0],
                ]
            )
            .stdout.strip()
            .split("|", 4)
        )
        if len(inspected) != 5 or inspected[:4] != [project, service, owner, "running"]:
            raise RuntimeError(f"owned {service} labels or status changed")
        if json.loads(inspected[4]).get(internal) != [
            {"HostIp": "127.0.0.1", "HostPort": str(port)}
        ]:
            raise RuntimeError(f"owned {service} port is not the expected loopback target")
    return project, owner, ports["MONGO"], ports["NEO4J"]
