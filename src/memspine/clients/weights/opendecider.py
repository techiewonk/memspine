"""OpenDecider-nano inference, ported to memspine (no ``opendecider`` package).

Derived from OpenDecider (https://github.com/manjunathshiva/opendecider, tag v0.8.1, commit
4fa58ce on main at the time of the port), ``opendecider/nano.py``, ``prompt.py`` (``nano_ids``,
``text_ids``) and ``questions.py`` (``options``). Copyright 2026 Manjunath Janardhan,
licensed under the Apache License, Version 2.0 (http://www.apache.org/licenses/LICENSE-2.0).
Changes: only the inference path of the nano model is kept (no server, MCP, framework
integrations, guardrails or remote backends); the typed-question layer is reduced to what
memspine needs (``noul`` yes/no); length-bucketed batching, ``torch.inference_mode``, thread
control, an ONNX Runtime backend, process-shared refcounted weights and a snapshot loader are
added. See the
NOTICE file in the repository root.

The model (``manjunathshiva/opendecider-nano``, Apache-2.0, ~395M parameters) is a bidirectional
ModernBERT encoder (``jhu-clsp/ettin-encoder-400m``, fully fine-tuned) plus an MLP head
(Linear-GELU-LayerNorm-Linear, ``head.safetensors``). One question is encoded as

    [CLS] question: <instr> [SEP] [MASK] opt1: d1 [MASK] opt2: d2 ... [SEP] input: <state> [SEP]

The hidden state at each ``[MASK]`` marker goes through the head to one logit per option, and
the softmax over a question's options is its probability distribution. There is no separate
temperature: calibration is in the weights. The state is truncated first (``max_len`` 2,048
tokens in total), so every option survives. Weights are stored in bf16 and run in fp32 by
default, as the model was evaluated.
"""

from __future__ import annotations

import json
import math
import os
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from memspine.clients.weights.onnx_catalogue import PinnedFile
from memspine.clients.weights.shared import SharedWeights, WeightRegistry

__all__ = [
    "DEFAULT_MODEL",
    "ONNX_PINS",
    "ONNX_REPO",
    "NanoModel",
    "NanoOnnx",
    "fetch_onnx",
    "load_nano",
    "missing_onnx",
    "nano_ids",
    "nano_weights",
    "noul_options",
    "physical_cores",
]

DEFAULT_MODEL = "manjunathshiva/opendecider-nano"
ONNX_REPO = "manjunathshiva/opendecider-nano-ONNX"
#: The published 8-bit weight-only build (MatMulNBits, block 32): ``logits`` [batch, tokens].
_ONNX_FILE = "onnx/model_q8.onnx"
#: Every file the ``onnx`` backend of :data:`DEFAULT_MODEL` reads: (repo, revision, pin).
ONNX_PINS: tuple[tuple[str, str, PinnedFile], ...] = (
    (
        DEFAULT_MODEL,
        "1e1f0a7322e446c5ae9bbe840df11680f18a752a",
        PinnedFile(
            "opendecider.json",
            330,
            "ec0f4e9caa4cd95e2f30ab0e849cf62ce197ce0dcd3bf5fb1eb3eb12f7b480ba",
        ),
    ),
    (
        DEFAULT_MODEL,
        "1e1f0a7322e446c5ae9bbe840df11680f18a752a",
        PinnedFile(
            "tokenizer.json",
            3583228,
            "6c8aaa9a542084f2457eab775d4eeb51f92a70c0fd9de28d5edb0ddec3c08d30",
        ),
    ),
    (
        ONNX_REPO,
        "5137ae7b4f1cf8c55f1d05d3f5cdd3694d92da3e",
        PinnedFile(
            _ONNX_FILE,
            594006972,
            "3920323e41bb107f28566be7b45e6cb55a2bdc1951b27a6e62625857e22542c4",
        ),
    ),
)
_FILES = (
    "config.json",
    "model.safetensors",
    "head.safetensors",
    "opendecider.json",
    "tokenizer.json",
    "tokenizer_config.json",
)

# A fast tokenizer keeps ``split_special_tokens`` as state for its next encode, so two threads
# sharing one could swap it mid-prompt: every encode holds this lock.
_ENCODING = threading.RLock()


def noul_options(criteria: Mapping[str, str] | None = None) -> dict[str, str]:
    """A yes/no ("noul") question's options, as the model was trained: yes before no."""
    crit = criteria or {}
    return {"yes": crit.get("true", "Yes"), "no": crit.get("false", "No")}


def physical_cores() -> int:
    """Physical CPU cores (the default for intra-op threads)."""
    try:
        import psutil

        n = psutil.cpu_count(logical=False)
        if n:
            return int(n)
    except ImportError:
        pass
    return max(1, (os.cpu_count() or 2) // 2)


def _text_ids(tok: Any, text: str) -> list[int]:
    """``text`` as token ids with no special tokens; special-token text is read as plain text."""
    with _ENCODING:
        return list(tok.encode(text, add_special_tokens=False, split_special_tokens=True))


def nano_ids(
    tok: Any, state: Any, instructions: str, options: Mapping[str, str | None], max_len: int
) -> tuple[list[int], bool]:
    """The model's input ids and whether the state was shortened to fit ``max_len``."""
    st = state if isinstance(state, str) else json.dumps(state, ensure_ascii=False)
    q = _text_ids(tok, f"question: {instructions}")
    opts: list[int] = []
    for k, v in options.items():
        opts += [tok.mask_token_id, *_text_ids(tok, f" {k}: {v}" if v and v != k else f" {k}")]
    s = _text_ids(tok, f"input: {st}")
    room = max(max_len - len(q) - len(opts) - 4, 0)
    ids = [
        tok.cls_token_id,
        *q,
        tok.sep_token_id,
        *opts,
        tok.sep_token_id,
        *s[:room],
        tok.sep_token_id,
    ]
    return ids, len(s) > room


class _Base:
    """Tokenisation, length-bucketed batching and the softmax over [MASK] logits.
    Subclasses implement ``_forward(rows)`` -> the logits at each row's [MASK] markers."""

    tok: Any
    max_len: int
    mask_id: int
    #: micro-batch cap (see ``decide_many``)
    max_batch = 16

    def _forward(self, rows: list[list[int]]) -> list[list[float]]:
        raise NotImplementedError

    def decide_many(
        self,
        items: Sequence[tuple[Any, str, Mapping[str, str | None]]],
        info: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, float]]:
        """``[(state, instructions, options)]`` -> ``[{option: probability}]``.

        Inputs are sorted by token length and cut into micro-batches of at most ``max_batch``
        rows, so a short question is not padded to a long neighbour; results come back in the
        input order. ``info`` (if given) receives ``{"input_tokens", "truncated"}`` per item."""
        if not items:
            return []
        built = [nano_ids(self.tok, s, ins, opts, self.max_len) for s, ins, opts in items]
        if info is not None:
            info.extend({"input_tokens": len(b), "truncated": tr} for b, tr in built)
        order = sorted(range(len(items)), key=lambda i: len(built[i][0]))
        out: list[dict[str, float] | None] = [None] * len(items)
        for start in range(0, len(order), self.max_batch):
            chunk = order[start : start + self.max_batch]
            logits = self._forward([built[i][0] for i in chunk])
            for i, row_logits in zip(chunk, logits, strict=True):
                opts = items[i][2]
                if len(row_logits) != len(opts):  # anything else would mis-assign probabilities
                    raise RuntimeError(
                        f"expected {len(opts)} option markers, found {len(row_logits)}"
                    )
                top = max(row_logits)
                exps = [math.exp(x - top) for x in row_logits]
                total = sum(exps)
                out[i] = dict(zip(opts, (e / total for e in exps), strict=True))
        return [o for o in out if o is not None]

    def yes_probability(
        self, states: Sequence[str], instructions: str, criteria: Mapping[str, str] | None = None
    ) -> list[float]:
        """P(yes) of one yes/no question about each state."""
        options = noul_options(criteria)
        return [p["yes"] for p in self.decide_many([(s, instructions, options) for s in states])]


class NanoModel(_Base):
    """PyTorch backend: encoder + head under ``torch.inference_mode``; on CPU ``threads``
    intra-op threads (default: the physical cores)."""

    def __init__(
        self,
        path: str | Path,
        device: str = "cpu",
        dtype: str = "float32",
        threads: int | None = None,
    ) -> None:
        import torch
        from safetensors.torch import load_file
        from torch import nn
        from transformers import AutoModel, AutoTokenizer

        path = Path(path)
        meta = json.loads((path / "opendecider.json").read_text(encoding="utf-8"))
        if meta.get("kind") != "nano":
            raise ValueError(f"{path} is not an opendecider-nano checkpoint: {meta.get('kind')!r}")
        self._torch = torch
        if device == "cpu":
            torch.set_num_threads(threads or physical_cores())
        self.tok = AutoTokenizer.from_pretrained(path)
        dt = getattr(torch, dtype)
        try:
            self.enc = AutoModel.from_pretrained(path, dtype=dt)
        except TypeError:  # transformers < 4.56 names it torch_dtype
            self.enc = AutoModel.from_pretrained(path, torch_dtype=dt)
        d = self.enc.config.hidden_size
        self.head = nn.Sequential(nn.Linear(d, d), nn.GELU(), nn.LayerNorm(d), nn.Linear(d, 1))
        self.head.load_state_dict(
            {k: v.float() for k, v in load_file(str(path / "head.safetensors")).items()}
        )
        self.head.to(dt)
        self.enc.to(device).eval()
        self.head.to(device).eval()
        self.device = device
        self.max_len = int(meta.get("max_len", 2048))
        self.mask_id = self.tok.mask_token_id
        self._lock = threading.Lock()

    def _forward(self, rows: list[list[int]]) -> list[list[float]]:
        torch = self._torch
        longest, pad = max(len(r) for r in rows), self.tok.pad_token_id
        x = torch.tensor([r + [pad] * (longest - len(r)) for r in rows], device=self.device)
        att = torch.tensor(
            [[1] * len(r) + [0] * (longest - len(r)) for r in rows], device=self.device
        )
        out: list[list[float]] = []
        with self._lock, torch.inference_mode():
            h = self.enc(input_ids=x, attention_mask=att).last_hidden_state
            for r, row in enumerate(rows):
                pos = torch.tensor(
                    [i for i, t in enumerate(row) if t == self.mask_id], device=self.device
                )
                out.append(self.head(h[r, pos]).squeeze(-1).float().tolist())
        return out


class _LightTokenizer:
    """The model's ``tokenizer.json`` through ``tokenizers`` alone (no transformers), with the
    few names :func:`nano_ids` uses. Special-token text is always read as plain text."""

    def __init__(self, path: Path) -> None:
        from tokenizers import Tokenizer

        self._tok = Tokenizer.from_file(str(path))
        self._tok.encode_special_tokens = True
        self.cls_token_id = self._id("[CLS]")
        self.sep_token_id = self._id("[SEP]")
        self.mask_token_id = self._id("[MASK]")
        self.pad_token_id = self._id("[PAD]")

    def _id(self, token: str) -> int:
        found = self._tok.token_to_id(token)
        if found is None:
            raise ValueError(f"the decider tokenizer has no {token} token")
        return int(found)

    def encode(self, text: str, **_: Any) -> list[int]:
        return list(self._tok.encode(text, add_special_tokens=False).ids)


class NanoOnnx(_Base):
    """ONNX Runtime backend over the published 8-bit weight-only build
    (``manjunathshiva/opendecider-nano-ONNX``, ``onnx/model_q8.onnx``, 570 MB), CPU provider,
    graph optimisation ALL, ``threads`` intra-op threads. The graph returns one logit per
    token; the answer reads the [MASK] positions. Needs ``onnxruntime``."""

    def __init__(self, path: str | Path, onnx_file: str | Path, threads: int | None = None) -> None:
        import numpy as np
        import onnxruntime as ort

        path = Path(path)
        meta = json.loads((path / "opendecider.json").read_text(encoding="utf-8"))
        self._np = np
        self.tok = _LightTokenizer(path / "tokenizer.json")
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = threads or physical_cores()
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.session = ort.InferenceSession(
            str(onnx_file), opts, providers=["CPUExecutionProvider"]
        )
        self.max_len = int(meta.get("max_len", 2048))
        self.mask_id = self.tok.mask_token_id

    def _forward(self, rows: list[list[int]]) -> list[list[float]]:
        np = self._np
        longest, pad = max(len(r) for r in rows), self.tok.pad_token_id
        ids = np.array([r + [pad] * (longest - len(r)) for r in rows], dtype=np.int64)
        att = np.array([[1] * len(r) + [0] * (longest - len(r)) for r in rows], dtype=np.int64)
        logits = self.session.run(["logits"], {"input_ids": ids, "attention_mask": att})[0]
        return [
            [float(logits[r, i]) for i, t in enumerate(row) if t == self.mask_id]
            for r, row in enumerate(rows)
        ]


def missing_onnx(cache_dir: str | None = None) -> list[str]:
    """The pinned ``onnx`` files that are not in the Hugging Face cache; no network."""
    from huggingface_hub import try_to_load_from_cache

    return [
        pin.filename
        for repo, revision, pin in ONNX_PINS
        if not isinstance(
            try_to_load_from_cache(repo, pin.filename, cache_dir=cache_dir, revision=revision), str
        )
    ]


def fetch_onnx(*, cache_dir: str | None = None, local_files_only: bool = False) -> list[Path]:
    """The pinned ``onnx`` files, in :data:`ONNX_PINS` order, each checked by size and SHA-256.
    ``local_files_only`` reads the cache and never the network (``MissingServiceError``).
    A damaged cached file is downloaded again once before the fetch fails."""
    from memspine.clients.weights.onnx_files import fetch_hint, hf_download, verify_file
    from memspine.exceptions import MissingServiceError, WeightIntegrityError

    if local_files_only and (missing := missing_onnx(cache_dir)):
        raise MissingServiceError(
            f"decider weights {DEFAULT_MODEL} ({', '.join(missing)} not in the Hugging Face cache)",
            hint=fetch_hint(DEFAULT_MODEL),
        )

    def download(repo: str, name: str, revision: str, *, force: bool) -> Path:
        return Path(
            hf_download(
                repo,
                name,
                revision=revision,
                cache_dir=cache_dir,
                local_files_only=local_files_only,
                force_download=force,
            )
        )

    paths: list[Path] = []
    for repo, revision, pin in ONNX_PINS:
        path = download(repo, pin.filename, revision, force=False)
        try:
            verify_file(path, pin, model=DEFAULT_MODEL)
        except WeightIntegrityError:
            if local_files_only:
                raise
            path = download(repo, pin.filename, revision, force=True)
            verify_file(path, pin, model=DEFAULT_MODEL)
        paths.append(path)
    return paths


def _snapshot(name: str, files: Sequence[str] = _FILES, *, local_files_only: bool = False) -> Path:
    path = Path(name)
    if path.is_dir():
        return path
    from huggingface_hub import snapshot_download

    return Path(
        snapshot_download(name, allow_patterns=list(files), local_files_only=local_files_only)
    )


def load_nano(
    name: str = DEFAULT_MODEL,
    device: str = "cpu",
    dtype: str = "float32",
    *,
    backend: str = "torch",
    threads: int | None = None,
    local_files_only: bool = False,
) -> _Base:
    """Load the model for ``name`` (a Hub id or a local folder) for (device, dtype, backend,
    threads). Uncached: share a load through :func:`nano_weights`. ``backend="onnx"`` uses the
    published 8-bit ONNX build on CPU, at pinned revisions for the default model.
    ``local_files_only`` never downloads. Raises ``MissingServiceError(extra="decider")`` when
    the dependencies are absent."""
    if backend not in ("torch", "onnx"):
        raise ValueError(f"decider backend must be 'torch' or 'onnx', got {backend!r}")
    try:
        if backend == "onnx":
            import onnxruntime  # noqa: F401
            import tokenizers  # noqa: F401
        else:
            import safetensors  # noqa: F401
            import torch
            import transformers  # noqa: F401
    except ImportError as exc:
        from memspine.exceptions import MissingServiceError

        raise MissingServiceError("opendecider decider", extra="decider") from exc
    # Named only when set, so a plain load keeps the hub's own defaults.
    offline: dict[str, Any] = {"local_files_only": True} if local_files_only else {}
    if backend == "onnx":
        if name == DEFAULT_MODEL:
            meta, _tokenizer, weights = fetch_onnx(local_files_only=local_files_only)
            return NanoOnnx(meta.parent, weights, threads)
        path = _snapshot(name, ("opendecider.json", "tokenizer.json"), **offline)
        from huggingface_hub import hf_hub_download

        return NanoOnnx(path, hf_hub_download(ONNX_REPO, _ONNX_FILE, **offline), threads)
    path = _snapshot(name, **offline)
    dev = device
    if device == "auto":
        dev = "cuda" if torch.cuda.is_available() else "cpu"
    return NanoModel(path, dev, dtype, threads)


def nano_weights(
    name: str = DEFAULT_MODEL,
    device: str = "cpu",
    dtype: str = "float32",
    *,
    backend: str = "torch",
    threads: int | None = None,
    registry: WeightRegistry | None = None,
    loader: Any = None,
    local_files_only: bool = False,
) -> SharedWeights[_Base]:
    """A lazy lease on the decider weights for (name, device, dtype, backend, threads): the
    process registry shares one load among every holder and frees it with the last release
    (ADR-079 / RM-73). A failed load is not cached; the next use retries. ``loader``
    defaults to :func:`load_nano` (resolved at call time so tests can patch it).
    ``local_files_only`` is how to load, not which weights, so it does not split the share."""
    if backend not in ("torch", "onnx"):
        raise ValueError(f"decider backend must be 'torch' or 'onnx', got {backend!r}")

    def _load() -> _Base:
        load = loader if loader is not None else load_nano
        offline: dict[str, Any] = {"local_files_only": True} if local_files_only else {}
        return load(name, device, dtype, backend=backend, threads=threads, **offline)

    return SharedWeights(
        "model.decider.opendecider",
        {"model": name},
        {"device": device, "dtype": dtype, "backend": backend, "threads": threads},
        _load,
        warm=lambda model: model.yes_probability(["warm-up"], "Is this a warm-up?"),
        registry=registry,
    )
