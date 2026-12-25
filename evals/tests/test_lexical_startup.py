"""The no-model lexical CLI path starts without the MemSpine runtime or network."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from memspine_evals.experiments import C01Config, _capture_runtime
from memspine_evals.provenance import capture_runtime
from memspine_evals.readers import inference_shape
from memspine_evals.runner import (
    _ANSWER_STOP,
    _ANSWER_WORD,
    ANSWER_CONTENT_WORDS_VERSION,
    _answer_content_words,
)
from memspine_evals.systems.baselines import NoMemorySystem

from memspine.core.language import language_scope, looks_english
from memspine.models.encoders.query import shape


def test_inference_shape_uses_the_shared_language_guard() -> None:
    english = "Would she enjoy a visit to the mountains?"
    nonenglish = "Would 彼女は新しい仕事を好きになる?"
    assert looks_english(english)
    assert not looks_english(nonenglish)
    outside = inference_shape(nonenglish)
    english_outside = inference_shape(english)
    assert outside[0]
    with language_scope(True):
        assert inference_shape(english) == english_outside
        assert inference_shape(nonenglish) == (False, "")
    assert inference_shape(nonenglish) == outside


def test_standalone_answer_words_match_shared_shape_rule() -> None:
    assert _ANSWER_STOP == shape._STOP
    assert _ANSWER_WORD.pattern == shape._CONTENT_WORD.pattern
    for phrase in (
        "",
        "The Alice's party was on 7 May 2023.",
        "what, which; who? how MANY list all every each",
        "José and Zoë met in café 42; 東京 123 x a",
        "under_score hyphen-word U.S.A. 00 2 17",
    ):
        assert _answer_content_words(phrase) == shape.content_words(phrase)
    assert ANSWER_CONTENT_WORDS_VERSION == "n47-query-shape-content-words-v1"


def test_unused_engine_runtime_capture_records_no_engine_path() -> None:
    runtime = capture_runtime(argv=[], environ={}, engine_used=False)
    assert runtime["memspine_file"] is None
    assert runtime["engine_git_describe"] == "unknown"
    filtered = _capture_runtime(
        C01Config(include_memspine=True, capture_runtime=True), [NoMemorySystem()]
    )
    assert filtered["memspine_file"] is None


def test_synthetic_lexical_cli_needs_no_runtime_import_or_external_network(
    tmp_path: Path,
) -> None:
    repo = Path(__file__).resolve().parents[2]
    script = r"""
import importlib.abc
import json
import runpy
import sys
import traceback

blocked_imports = []
internal_socketpair_events = 0

class NoRuntime(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "memspine" or fullname.startswith("memspine."):
            if not blocked_imports:
                blocked_imports.append({
                    "module": fullname,
                    "stack": [
                        {"file": frame.filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1],
                         "function": frame.name, "line": frame.lineno}
                        for frame in traceback.extract_stack()[-12:]
                    ],
                })
            else:
                blocked_imports.append({"module": fullname})
            raise AssertionError("unexpected runtime import")
        return None

def no_network(event, args):
    global internal_socketpair_events
    if event in {"socket.connect", "socket.bind", "socket.getaddrinfo"}:
        # Windows asyncio uses a loopback socketpair as its internal wakeup pipe.
        internal_pipe = any(
            frame.name == "_fallback_socketpair" and frame.filename.endswith("socket.py")
            for frame in traceback.extract_stack()
        )
        if event == "socket.getaddrinfo" or not internal_pipe:
            raise AssertionError("unexpected network activity")
        internal_socketpair_events += 1

sys.meta_path.insert(0, NoRuntime())
sys.addaudithook(no_network)
sys.argv = ["memspine_evals", *sys.argv[1:]]
try:
    runpy.run_module("memspine_evals", run_name="__main__")
except SystemExit as exc:
    code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
else:
    code = 0
print("LEXICAL_AUDIT=" + json.dumps({"blocked_imports": blocked_imports,
                                    "internal_socketpair_events": internal_socketpair_events,
                                    "runtime_modules": [name for name in sys.modules
                                                        if name == "memspine" or name.startswith("memspine.")]}))
raise SystemExit(code)
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join((str(repo / "evals"), str(repo / "src")))
    command = [
        sys.executable,
        "-c",
        script,
        "c0-1",
        "--dataset",
        "synthetic",
        "--mode",
        "retrieval",
        "--retrieval-only",
        "--only-systems",
        "no-memory,verbatim-bm25",
        "--max-model-calls",
        "0",
        "--items",
        "1",
        "--out",
        str(tmp_path),
        "--run-id",
        "synthetic-lexical-guard",
    ]
    done = subprocess.run(command, cwd=repo, env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    audit_line = next(
        line for line in done.stdout.splitlines() if line.startswith("LEXICAL_AUDIT=")
    )
    audit = json.loads(audit_line.removeprefix("LEXICAL_AUDIT="))
    assert audit["blocked_imports"] == [], audit["blocked_imports"][:1]
    assert audit["runtime_modules"] == []
    rows_by_arm = {}
    for arm in ("no-memory", "verbatim-bm25"):
        path = tmp_path / f"synthetic-lexical-guard--{arm}" / "results.jsonl"
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        results = [row for row in rows if row.get("kind") == "result"]
        assert len(results) == 3
        assert all(row["status"] == "completed" and not row.get("error") for row in results)
        assert all(row["model_calls"] == 0 for row in results)
        assert all(
            row["meta"].get("ans_words_rule") == ANSWER_CONTENT_WORDS_VERSION for row in results
        )
        rows_by_arm[arm] = results
    assert {(row["item_id"], row["query_id"]) for row in rows_by_arm["no-memory"]} == {
        (row["item_id"], row["query_id"]) for row in rows_by_arm["verbatim-bm25"]
    }
    assert all(not row["retrieved_ids"] for row in rows_by_arm["no-memory"])
    assert all(row["retrieved_ids"] for row in rows_by_arm["verbatim-bm25"])
    assert any(row["recall"].get("R@1", 0) > 0 for row in rows_by_arm["verbatim-bm25"])
    assert (tmp_path / "synthetic-lexical-guard" / "COMPARISON.md").is_file()
