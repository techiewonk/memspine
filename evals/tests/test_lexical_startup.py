"""The no-model lexical CLI path starts without the MemSpine runtime or network."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from memspine_evals.readers import inference_shape

from memspine.core.language import language_scope, looks_english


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


def test_synthetic_lexical_cli_needs_no_runtime_import_or_external_network(
    tmp_path: Path,
) -> None:
    repo = Path(__file__).resolve().parents[2]
    script = r"""
import importlib.abc
import runpy
import sys
import traceback

class NoRuntime(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "memspine" or fullname.startswith("memspine."):
            raise AssertionError("unexpected runtime import")
        return None

def no_network(event, args):
    if event in {"socket.connect", "socket.bind", "socket.getaddrinfo"}:
        # Windows asyncio uses a loopback socketpair as its internal wakeup pipe.
        internal_pipe = any(
            frame.name == "_fallback_socketpair" and frame.filename.endswith("socket.py")
            for frame in traceback.extract_stack()
        )
        if event == "socket.getaddrinfo" or not internal_pipe:
            raise AssertionError("unexpected network activity")

sys.meta_path.insert(0, NoRuntime())
sys.addaudithook(no_network)
sys.argv = ["memspine_evals", *sys.argv[1:]]
runpy.run_module("memspine_evals", run_name="__main__")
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
    assert (tmp_path / "synthetic-lexical-guard" / "COMPARISON.md").is_file()
