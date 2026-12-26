"""Offline checks for exact owned launcher selection and service identity."""

from __future__ import annotations

import importlib.util
import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest


def _helper():
    path = Path(__file__).resolve().parents[1] / "integration/rm165_owned_launcher.py"
    spec = importlib.util.spec_from_file_location("rm165_owned_launcher_unit", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _launcher_file(root: Path) -> Path:
    path = root / "scripts/local_services.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        "from pathlib import Path\n"
        "import hashlib, tempfile\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "STATE_DIR = Path(tempfile.gettempdir()).resolve() / 'memspine-rm136'\n"
        "STATE = STATE_DIR / (hashlib.sha256(str(ROOT).encode()).hexdigest()[:16] + '.json')\n"
        "def load_state(): return None\n",
        encoding="utf-8",
    )
    return path


def test_default_and_valid_explicit_selection_are_pinned(tmp_path: Path) -> None:
    helper = _helper()
    candidate = _launcher_file(tmp_path / "candidate")
    default_module, default_pin = helper.select_launcher(candidate, {})
    assert default_pin.path == candidate.resolve()
    assert default_pin.root == candidate.parent.parent.resolve()
    assert default_pin.state_path == default_module.STATE
    assert default_pin.explicit is False
    assert helper.require_state(default_module.load_state(), default_pin) is None
    external = _launcher_file(tmp_path / "external")
    digest = helper._sha256(external)
    env = {helper.PATH_ENV: str(external.resolve()), helper.HASH_ENV: digest}
    module, pin = helper.select_launcher(candidate, env)
    assert pin.explicit and pin.path == external.resolve() and pin.sha256 == digest
    assert external.parent.parent.resolve() == module.ROOT
    assert set(pin.public_record()) == {
        "launcher_path",
        "launcher_sha256",
        "launcher_root",
        "launcher_state_path",
        "explicit_selection",
    }
    assert "password" not in str(pin.public_record()).lower()
    helper.require_pin(pin, pin)
    with pytest.raises(RuntimeError, match="no owned stack state"):
        helper.require_state(module.load_state(), pin)


def test_explicit_selection_failures_have_no_fallback(tmp_path: Path) -> None:
    helper = _helper()
    candidate = _launcher_file(tmp_path / "candidate")
    external = _launcher_file(tmp_path / "external")
    digest = helper._sha256(external)
    with pytest.raises(RuntimeError, match="must be set together"):
        helper.select_launcher(candidate, {helper.PATH_ENV: str(external)})
    with pytest.raises(RuntimeError, match="must be set together"):
        helper.select_launcher(candidate, {helper.HASH_ENV: digest})
    with pytest.raises(RuntimeError, match="must be set together"):
        helper.select_launcher(candidate, {helper.PATH_ENV: "", helper.HASH_ENV: digest})
    with pytest.raises(RuntimeError, match="must be absolute"):
        helper.select_launcher(candidate, {helper.PATH_ENV: "relative.py", helper.HASH_ENV: digest})
    with pytest.raises(RuntimeError, match="missing"):
        helper.select_launcher(
            candidate, {helper.PATH_ENV: str(tmp_path / "missing.py"), helper.HASH_ENV: digest}
        )
    with pytest.raises(RuntimeError, match="SHA-256 differs"):
        helper.select_launcher(
            candidate, {helper.PATH_ENV: str(external), helper.HASH_ENV: "0" * 64}
        )
    changed_root = tmp_path / "changed" / "scripts/local_services.py"
    changed_root.parent.mkdir(parents=True)
    changed_root.write_text(
        "from pathlib import Path\nROOT=Path('wrong')\nSTATE_DIR=ROOT\nSTATE=ROOT\n"
    )
    with pytest.raises(RuntimeError, match="ROOT/STATE"):
        helper.select_launcher(
            candidate,
            {helper.PATH_ENV: str(changed_root), helper.HASH_ENV: helper._sha256(changed_root)},
        )


def test_changed_path_or_bytes_refuse_reuse(tmp_path: Path) -> None:
    helper = _helper()
    candidate = _launcher_file(tmp_path / "candidate")
    first = _launcher_file(tmp_path / "first")
    _, original = helper.select_launcher(
        candidate,
        {
            helper.PATH_ENV: str(first),
            helper.HASH_ENV: helper._sha256(first),
        },
    )
    second = _launcher_file(tmp_path / "second")
    _, switched = helper.select_launcher(
        candidate,
        {
            helper.PATH_ENV: str(second),
            helper.HASH_ENV: helper._sha256(second),
        },
    )
    with pytest.raises(RuntimeError, match="identity changed"):
        helper.require_pin(switched, original)
    first.write_text(first.read_text() + "# changed\n")
    with pytest.raises(RuntimeError, match="SHA-256 differs"):
        helper.select_launcher(
            candidate, {helper.PATH_ENV: str(first), helper.HASH_ENV: original.sha256}
        )


def test_engine_fixture_default_skips_but_explicit_missing_state_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    helper = _helper()
    candidate = _launcher_file(tmp_path / "candidate")
    launcher, pin = helper.select_launcher(candidate, {})
    path = Path(__file__).resolve().parents[1] / "integration/test_rm165_engine_graph_rebuild.py"
    sys.path.insert(0, str(path.parent))
    try:
        spec = importlib.util.spec_from_file_location("rm165_engine_fixture_unit", path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        monkeypatch.setattr(module, "select_launcher", lambda _candidate: (launcher, pin))
        with pytest.raises(pytest.skip.Exception):
            module._owned_services()
        monkeypatch.setattr(
            module, "select_launcher", lambda _candidate: (launcher, replace(pin, explicit=True))
        )
        with pytest.raises(RuntimeError, match="no owned stack state"):
            module._owned_services()
    finally:
        sys.path.remove(str(path.parent))


def test_exact_postgres_mongo_neo4j_ownership_checks_without_docker() -> None:
    helper = _helper()
    state = {"project": "memspine-rm136-abc", "owner": "owner-marker", "password": "secret"}
    ports = {"POSTGRES": 15432, "MONGO": 27018, "NEO4J": 17687}
    services = {
        "postgres": (15432, "5432/tcp"),
        "mongo": (27018, "27017/tcp"),
        "neo4j": (17687, "7687/tcp"),
    }

    class Fake:
        def __init__(self, *, bad_service: str | None = None) -> None:
            self.calls: list[list[str]] = []
            self.bad_service = bad_service

        def ports_for(self, _state: object) -> dict[str, int]:
            return ports

        def run(self, args: list[str]) -> SimpleNamespace:
            self.calls.append(args)
            if args[1] == "ps":
                service = args[args.index("--filter", args.index("--filter") + 1) + 1].split("=")[
                    -1
                ]
                return SimpleNamespace(stdout=f"id-{service}\n")
            service = args[-1].removeprefix("id-")
            port, internal = services[service]
            owner = "wrong-owner" if service == self.bad_service else state["owner"]
            raw = {internal: [{"HostIp": "127.0.0.1", "HostPort": str(port)}]}
            return SimpleNamespace(
                stdout=f"{state['project']}|{service}|{owner}|running|{json.dumps(raw)}"
            )

    fake = Fake()
    assert helper.assert_owned_services(fake, state) == (
        "memspine-rm136-abc",
        "owner-marker",
        27018,
        17687,
    )
    assert [call[-1] for call in fake.calls if call[1] == "inspect"] == [
        "id-postgres",
        "id-mongo",
        "id-neo4j",
    ]
    with pytest.raises(RuntimeError, match="postgres labels or status changed"):
        helper.assert_owned_services(Fake(bad_service="postgres"), state)
