"""ADR-104: the hosted Jev decider against a fake server on this machine. No live call."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from memspine.config.schema.model import DeciderChangeSlot, JevSettings
from memspine.exceptions import ConfigError
from memspine.ingest.windows import _decide_change
from memspine.providers.decider import build_change_decider, check_change_decider
from memspine.services.decider.decider import TASKS

KEY = "test-key-not-real"


class _Fake:
    def __init__(self) -> None:
        self.status = 200
        self.reply: Any = {"model": "jev-1.14.0", "answers": {"replaces": {"noul": 0.93}}}
        self.seen: list[tuple[str, str | None, dict[str, Any]]] = []


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[_Fake, dict[str, Any]]]:
    fake = _Fake()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            fake.seen.append((self.path, self.headers["Authorization"], body))
            data = json.dumps(fake.reply).encode()
            self.send_response(fake.status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_: Any) -> None: ...

    monkeypatch.setenv("TYPESAFE_API_KEY", KEY)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield fake, {"api_base": f"http://127.0.0.1:{httpd.server_port}"}
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


def _slot(settings: dict[str, Any], **more: Any) -> DeciderChangeSlot:
    return DeciderChangeSlot(provider="jev", settings=settings, **more)


async def test_request_and_answer_follow_the_documented_format(
    server: tuple[_Fake, dict[str, Any]],
) -> None:
    fake, settings = server
    decider = build_change_decider(_slot(settings))
    try:
        yes = await decider.decide("replaces", "I live in Porto.", "I live in Lisbon.")
        fake.reply = {"model": "jev-1.14.0", "answers": {"replaces": {"noul": 0.2}}}
        no = await decider.decide("replaces", "I live in Porto.", "I live in Lisbon.")
    finally:
        await decider.aclose()  # type: ignore[attr-defined]
    assert (yes.label, yes.confidence, yes.adapter) == ("replaces", 0.93, "jev-1.14.0")
    assert (no.label, no.confidence) == ("both", 0.8)
    path, auth, body = fake.seen[0]
    assert (path, auth) == ("/v1/systemone", f"Bearer {KEY}")
    assert body == {
        "model": "jev-latest",
        "state": "Earlier message: I live in Porto.\nLater message: I live in Lisbon.",
        "questions": {"replaces": {"type": "noul", "instructions": TASKS["replaces"].instructions}},
    }


def _engine(decider: Any, withheld: list[str]) -> Any:
    async def texts() -> list[str]:
        return withheld

    return SimpleNamespace(_change_decider=lambda: (decider, 0.6), _withheld_texts=texts)


@pytest.mark.parametrize(
    ("status", "reply"),
    [
        (400, {"detail": "bad"}),
        (401, {}),
        (429, {}),
        (503, {}),
        (200, {}),
        (200, {"answers": {"replaces": {"noul": "yes"}}}),
        (200, {"answers": {"replaces": {"noul": 1.7}}}),
        (200, {"answers": {"replaces": {"noul": 0.55}}}),  # below the floor
    ],
)
async def test_any_failure_leaves_the_case_open(
    server: tuple[_Fake, dict[str, Any]], status: int, reply: Any
) -> None:
    fake, settings = server
    fake.status, fake.reply = status, reply
    decider = build_change_decider(_slot(settings))
    try:
        assert (
            await _decide_change(_engine(decider, []))("I live in Porto.", "I live in X.") is None
        )
    finally:
        await decider.aclose()  # type: ignore[attr-defined]
    assert len(fake.seen) == 1  # no retry


async def test_text_above_the_privacy_limit_is_never_sent(
    server: tuple[_Fake, dict[str, Any]],
) -> None:
    fake, settings = server
    decider = build_change_decider(_slot(settings))
    secret = "My number is 5. I live in Porto. Bye."
    try:
        ask = _decide_change(_engine(decider, [secret]))
        assert await ask("I live in Porto.", "I live in Lisbon.") is None
        assert fake.seen == []
        assert await ask("I live in Faro.", "I live in Lisbon.") == (True, 0.93, "jev-1.14.0")
    finally:
        await decider.aclose()  # type: ignore[attr-defined]


def test_the_key_must_exist_at_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    with pytest.raises(ConfigError, match="TYPESAFE_API_KEY"):
        check_change_decider(_slot({}))
    with pytest.raises(ConfigError, match="not implemented"):
        check_change_decider(DeciderChangeSlot(provider="heuristic"))


@pytest.mark.parametrize(
    "bad",
    [
        {"api_base": "http://api.typesafe.ai"},
        {"api_base": "https://user:pw@api.typesafe.ai"},
        {"api_key": "in-the-config"},
    ],
)
def test_unsafe_settings_are_refused(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        JevSettings.model_validate(bad)
