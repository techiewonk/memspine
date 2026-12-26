"""ADR-105: the local model behind ``model.decider.change`` is on in the default template."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memspine import Engine
from memspine.cli import app
from memspine.clients.weights import onnx_files
from memspine.clients.weights import opendecider as nano
from memspine.config.loader import load_config
from memspine.exceptions import MissingServiceError
from memspine.services.decider.decider import OpenDeciderDecider


def _change(template: str, **change: Any) -> Any:
    overrides = {"model": {"decider": change}} if change else {}
    return load_config(template=template, overrides=overrides).config.model.decider.change


@pytest.fixture
def hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """An empty cache and a recorded downloader: nothing leaves the machine."""
    import huggingface_hub

    calls: list[dict[str, Any]] = []

    def download(repo: str, filename: str, **kwargs: Any) -> str:
        calls.append({"repo": repo, "file": filename, **kwargs})
        return str(tmp_path / filename)

    monkeypatch.setattr(huggingface_hub, "try_to_load_from_cache", lambda *a, **k: None)
    monkeypatch.setattr(onnx_files, "hf_download", download)
    return calls


def test_the_default_template_uses_the_local_model_and_others_do_not() -> None:
    slot = _change("assistant")
    assert (slot.provider, slot.settings, slot.min_confidence) == (
        "opendecider",
        {"backend": "onnx"},
        0.6,
    )
    assert _change("base") is None and _change("core") is None


def test_it_can_be_turned_off_or_replaced_by_jev() -> None:
    assert _change("assistant", change=None) is None
    jev = _change("assistant", change={"provider": "jev"})
    assert jev.provider == "jev" and jev.settings == {}


def test_enabled_weights_download_at_their_pinned_revision_and_are_checked(
    hub: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    checked: list[str] = []
    monkeypatch.setattr(
        onnx_files, "verify_file", lambda path, pin, **k: checked.append(pin.sha256)
    )
    monkeypatch.setattr(nano, "NanoOnnx", lambda *args: args)
    nano.load_nano(backend="onnx")
    assert [(c["repo"], c["revision"], c["file"]) for c in hub] == [
        (repo, revision, pin.filename) for repo, revision, pin in nano.ONNX_PINS
    ]
    assert not any(c["local_files_only"] for c in hub)
    assert checked == [pin.sha256 for _, _, pin in nano.ONNX_PINS]


async def test_local_files_only_never_downloads(hub: list[dict[str, Any]]) -> None:
    decider = OpenDeciderDecider(backend="onnx", local_files_only=True)
    with pytest.raises(MissingServiceError, match="memspine models fetch"):
        await decider.decide("replaces", "I live in Porto.", "I live in Lisbon.")
    await decider.aclose()
    assert hub == []


@pytest.mark.parametrize("local_only", [False, True])
async def test_missing_weights_do_not_stop_a_start_or_download_there(
    hub: list[dict[str, Any]], local_only: bool
) -> None:
    eng = Engine(
        template="core",
        dotenv_path=None,
        storage={"records": {"provider": "sqlite", "settings": {"path": ":memory:"}}},
        model={
            "embedding": {"provider": "hash", "settings": {}},
            "decider": {
                "change": {
                    "provider": "opendecider",
                    "settings": {"backend": "onnx", "local_files_only": local_only},
                }
            },
        },
    )
    await eng.start()
    await eng.stop()
    assert hub == []


def test_models_fetch_covers_the_decider(
    hub: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(onnx_files, "verify_file", lambda *a, **k: None)
    args = ["models", "fetch", "--model", nano.DEFAULT_MODEL]
    done = CliRunner().invoke(app, args)
    assert done.exit_code == 0 and len(hub) == len(nano.ONNX_PINS)
    assert "onnx/model_q8.onnx sha256 ok" in done.output
    hub.clear()
    cold = CliRunner().invoke(app, [*args, "--check"])
    assert cold.exit_code == 1 and hub == []
