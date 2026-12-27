"""SystemAdapter for memspine itself.

Deliberately thin: it uses the public facade only (``ingest_messages`` in,
``assemble`` out), because an adapter that reaches into internals would
evaluate a configuration no user can reproduce. Each item gets a fresh
in-memory engine, so nothing leaks between conversations.

Imports are lazy. The harness core must stay runnable in an environment where
memspine's own dependencies are not installed — otherwise the baselines, which
need none of them, could not be run either.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
import re
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any

from .. import trace_full
from ..contracts import DepositResult, EvalItem, Evidence, RetrievedContext, Turn
from ..store_cache import StoreCache
from ..tokens import HeuristicTokenCounter, TokenCounter

_DATE_FORMATS = (
    "%I:%M %p on %d %B, %Y",  # LoCoMo: "1:56 pm on 8 May, 2023"
    "%I:%M %p on %d %b, %Y",
    "%Y/%m/%d (%a) %H:%M",  # LongMemEval haystack dates: "2023/05/20 (Sat) 02:21"
    "%b %d, %Y, %H:%M:%S",  # HaluMem: "Sep 04, 2025, 20:32:28"
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d",
)
_USAGE_KEYS = ("calls", "prompt", "completion")
#: #33: the counters of one ``Engine.usage()`` entry (per named prompt).
_PROMPT_USAGE_KEYS = ("calls", "input_tokens", "output_tokens", "estimated_calls")


def engine_version() -> str:
    """memspine's version without starting an engine (R3-11): the manifest is built
    before the first item resets the system, so ``describe()`` cannot wait for it."""
    try:
        import memspine

        version = getattr(memspine, "__version__", None)
        if version:
            return str(version)
    except ImportError:
        pass
    try:
        from importlib.metadata import PackageNotFoundError
        from importlib.metadata import version as dist_version

        return dist_version("memspine")
    except (ImportError, PackageNotFoundError):
        return "not-installed"


_NAIVE_WARNED: set[str] = set()


def stamp_zone(name: str) -> tzinfo:
    """F5: an IANA zone name -> tzinfo (``UTC`` needs no tz database)."""
    if name.upper() == "UTC":
        return UTC
    from zoneinfo import ZoneInfo

    return ZoneInfo(name)


def _note_naive(zone: tzinfo) -> None:
    """F5: benchmark stamps ("1:56 pm on 8 May, 2023") carry no offset. They are read in
    ``zone`` (default UTC, so a stamp is stored as written); say so once per zone."""
    key = str(zone)
    if key not in _NAIVE_WARNED:
        _NAIVE_WARNED.add(key)
        logging.getLogger(__name__).warning(
            "dataset timestamps are naive wall-clock times; reading them in %s (no conversion). "
            "Pass --stamp-timezone <IANA name> if the dataset states its zone.",
            key,
        )


def parse_turn_time(stamp: str | None, zone: tzinfo = UTC) -> datetime | None:
    """Benchmark session stamps -> aware datetime (None if absent or unknown format).
    A stamp without an offset is read in ``zone`` (F5; default UTC, with a one-time warning)."""
    if not stamp:
        return None
    text = re.sub(r"\s+", " ", stamp.strip())
    for fmt in _DATE_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        _note_naive(zone)
        return parsed.replace(tzinfo=zone)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo:
        return parsed
    _note_naive(zone)
    return parsed.replace(tzinfo=zone)


def parse_turn_stamp(turn: Turn, zone: tzinfo = UTC) -> datetime | None:
    """F3 [INJ-3]: the turn's event time. A missing stamp is None; a non-empty stamp that
    :func:`parse_turn_time` cannot read is an error, not a silent fall back to "now"."""
    stamp = turn.timestamp
    parsed = parse_turn_time(stamp, zone)
    if parsed is None and stamp and str(stamp).strip():
        raise ValueError(
            f"turn {turn.turn_id!r} (session {turn.session_id!r}) has an unparseable timestamp "
            f"{stamp!r}; add its format to _DATE_FORMATS (it would be stored as 'now')"
        )
    return parsed


_DATE_ONLY = re.compile(r"^\s*\d{4}-\d{2}-\d{2}\s*$")


def stamp_source_time(turn: Turn, parsed: datetime | None) -> Any:
    """The value the stamping stage reads as the message's source time.

    A date-only stamp ("2024-03-02") is passed as the original string so ``write.stamping`` keeps
    ``precision=day``; the parsed datetime (midnight) would read as an exact instant
    (``precision=second``). Anything with a time of day passes the parsed datetime."""
    raw = turn.timestamp
    if isinstance(raw, str) and _DATE_ONLY.match(raw):
        return raw.strip()
    return parsed


#: D7 [INJ-6]: the forensic logs ``MEMSPINE_FORENSICS_DIR`` collects.
FORENSIC_LOGS = ("forensics.jsonl", "ingest.jsonl", "write_trace.jsonl")


def prepare_forensics_dir(directory: str, environ: Mapping[str, str] | None = None) -> None:
    """D7 [INJ-6]: refuse to append to a forensics directory that already holds logs, unless
    ``MEMSPINE_FORENSICS_OVERWRITE=1`` (then the old logs are removed)."""
    import os

    env = os.environ if environ is None else environ
    existing = [name for name in FORENSIC_LOGS if (Path(directory) / name).exists()]
    if not existing:
        return
    if env.get("MEMSPINE_FORENSICS_OVERWRITE") == "1":
        for name in existing:
            (Path(directory) / name).unlink()
        return
    raise RuntimeError(
        f"MEMSPINE_FORENSICS_DIR={directory!r} already contains {', '.join(existing)}; a second "
        "run would append to them and mix two runs. Use a fresh directory, or set "
        "MEMSPINE_FORENSICS_OVERWRITE=1 to delete the old logs."
    )


#: ``storage.records.settings.path`` sentinel: one fresh file-backed store per item (see ``_build_engine``).
TEMPDIR_STORAGE = "tempdir"


#: C1: how context lines that are final search hits are marked for the reader.
MARK_HITS_MODES = ("off", "star", "rank")


def hit_rank_map(stages: Mapping[str, Any]) -> dict[str, int]:
    """record_id -> 1-based rank of each final search hit (``stages["final"]``)."""
    return {str(rid): i + 1 for i, (rid, _score) in enumerate(stages.get("final", []))}


def mark_hit_line(line: str, rank: int | None, mode: str) -> str:
    """Prefix a rendered context line when it is search hit ``rank`` (None = neighbour)."""
    if rank is None or mode == "off":
        return line
    if mode == "star":
        return f"* {line}"
    if mode == "rank":
        return f"[hit {rank}] {line}"
    raise ValueError(f"unknown mark_hits mode {mode!r}")


#: R2-4: how the rendered context lines are ordered.
CONTEXT_ORDERS = ("chrono", "hits_first", "hit_blocks")
#: Separator line between the ranked hits and the rest (``hits_first``).
OTHER_LINES_HEADER = "Other related conversation:"


def order_context(
    record_ids: Sequence[str], ranks: Mapping[str, int], order: str
) -> list[int | str]:
    """Order the context lines; entries are indices into ``record_ids`` or a literal line.

    ``chrono`` (and any order without hit ranks) keeps the engine's order. ``hits_first``:
    the hits in rank order, a header line, then the other lines in engine order.
    ``hit_blocks``: per hit in rank order its block (the hit plus the non-hit lines nearest
    to it in the context, ties to the higher rank, engine order inside the block), blocks
    separated by a blank line; every line appears once. Non-hit lines in a context with no
    hit stay in engine order.
    """
    if order not in CONTEXT_ORDERS:
        raise ValueError(f"unknown context_order {order!r}")
    n = len(record_ids)
    hits = sorted(
        (i for i in range(n) if record_ids[i] in ranks), key=lambda i: ranks[record_ids[i]]
    )
    if order == "chrono" or not hits:
        return list(range(n))
    rest = [i for i in range(n) if record_ids[i] not in ranks]
    if order == "hits_first":
        return [*hits, *([OTHER_LINES_HEADER, *rest] if rest else [])]
    blocks: dict[int, list[int]] = {h: [h] for h in hits}
    for i in rest:
        # nearest hit by position; hits is rank-ordered so min() breaks ties by rank
        owner = min(hits, key=lambda h: abs(h - i))
        blocks[owner].append(i)
    out: list[int | str] = []
    for h in hits:
        if out:
            out.append("")
        out.extend(sorted(blocks[h]))
    return out


class MemspineSystem:
    """Drives ``memspine.Engine`` through the two-verb contract."""

    def __init__(
        self,
        template: str = "base",
        namespace: str = "eval",
        config: Mapping[str, Any] | None = None,
        counter: TokenCounter | None = None,
        system_id: str = "memspine",
        record_deposit_calls: bool = True,
        dated: bool = True,
        read_mode: str | None = None,
        build_sleep: bool = False,
        sleep_calls_per_session: int = 1,
        batch_turns: int = 1,
        as_of_question_date: bool = False,
        mark_hits: str = "off",
        context_order: str = "chrono",
        perspective_metadata: bool | None = None,
        stamp_timezone: str = "UTC",
        inspect: bool | None = None,
        inspect_content: bool = True,
        asset_pack: str | None = None,
        as_app: bool = False,
        store_cache: str | None = None,
    ) -> None:
        self.system_id = system_id
        #: REL-08: send each message as an app does, the plain text with who sent it, so that
        #: "I live in ..." can become a fact about that person. Off: "Name: text" without a sender.
        self._as_app = as_app
        #: REL-08: where built memories are kept (``--store-cache``). Needs a file store.
        self._store_cache = StoreCache(store_cache) if store_cache else None
        self._store_key: str | None = None
        self._store_hit = False
        self._store_reusable = True
        self._store_lock: sqlite3.Connection | None = None
        #: TI-1 (Trace Inspector): the engine runs with ``observability.inspect`` and the tap writes
        #: jsonl into ``<forensics dir>/tap/``; every FX key, ``cuts`` and ``window`` are kept in
        #: ``forensics.jsonl``; each turn write / query runs inside ``inspect_scope``. None = on
        #: exactly when ``MEMSPINE_INSPECT=1``.
        if inspect is None:
            import os

            inspect = os.environ.get("MEMSPINE_INSPECT") == "1"
        self._inspect = bool(inspect)
        self._inspect_content = bool(inspect_content)
        #: F5: the zone the dataset's naive wall-clock stamps are read in (IANA name).
        self._zone = stamp_zone(stamp_timezone)
        #: RM-146 (ADR-090 civil time): the same zone is declared on every dated message as
        #: ``tz``, so a date-only or naive stamp resolves in it instead of staying civil text.
        self._zone_name = "UTC" if stamp_timezone.upper() == "UTC" else stamp_timezone
        if context_order not in CONTEXT_ORDERS:
            raise ValueError(
                f"context_order must be one of {CONTEXT_ORDERS}, got {context_order!r}"
            )
        #: R2-4: line order of the rendered context (chrono | hits_first | hit_blocks).
        self._context_order = context_order
        if mark_hits not in MARK_HITS_MODES:
            raise ValueError(f"mark_hits must be one of {MARK_HITS_MODES}, got {mark_hits!r}")
        #: C1: mark the lines that are final search hits (``star`` | ``rank``); the
        #: neighbour-window lines stay unmarked. ``off`` renders as before.
        self._mark_hits = mark_hits
        #: N34: read as of each question's date (LongMemEval ``question_date``), so a
        #: turn recorded after the question was asked is never retrieved.
        self._as_of_question_date = as_of_question_date
        self._question_as_of: Any = None
        # ``template`` names a config template (base, personal, coding, ...);
        # the *profile* is a field those templates set. Conflating them would
        # silently evaluate the default engine while claiming another.
        self.template = template
        self.namespace = namespace
        self.config = dict(config or {})
        self._asset_pack = None if asset_pack is None else Path(asset_pack).resolve()
        #: I5 / I39: send each turn's speaker (a LoCoMo participant name) and chat role
        #: (``user`` / ``assistant``) to ``ingest_messages`` as message metadata, and the
        #: asker (``persona`` / ``asker`` in a question's meta) to the read. The stored
        #: text is the same either way. None = on exactly when the config enables the
        #: perspective layer (``memories.episodic.policies.perspective``), so default runs
        #: write what they always wrote.
        policies = ((self.config.get("memories") or {}).get("episodic") or {}).get("policies") or {}
        self._perspective_metadata = (
            bool(policies.get("perspective"))
            if perspective_metadata is None
            else bool(perspective_metadata)
        )
        #: I25: left to the config (and so to a data profile's presets) unless set explicitly.
        self._perspective_auto = perspective_metadata is None
        self._shape: dict[str, Any] = {}
        self._asker: str | None = None
        self._read_session: str | None = None
        self._counter = counter or HeuristicTokenCounter()
        self._record_deposit_calls = record_deposit_calls
        self._dated = dated
        #: None = ``assemble`` (the default arm); else an ``Engine.read`` mode
        #: (``replay`` / ``auto`` / ``full``, C7'). Replay orders context
        #: chronologically, so R@k is not comparable with ranked arms.
        self._read_mode = read_mode
        #: run ``Engine.sleep()`` once the history is in (``build``), so write-time
        #: stages (mine_facts, anticipate, reflect_profile, ...) take part in a run.
        self._build_sleep = build_sleep
        #: R3-10: the declared lower bound on sleep-cycle model calls per session. The
        #: runner sets ``remaining_model_calls`` before ``build``; a sleep whose estimate
        #: exceeds it is refused up front instead of being charged after it ran.
        self.sleep_calls_per_session = sleep_calls_per_session
        self.remaining_model_calls: int | None = None
        self._sessions: set[str] = set()
        self._engine: Any = None
        self._version = engine_version()
        # record_id -> turn_id, so retrieved records map back to gold units.
        self._origin: dict[str, str] = {}
        #: turn_id -> who said it, for the rendered line (``as_app``: not in the stored text)
        self._speakers: dict[str, str] = {}
        #: G9: up to this many turns of one session go into one ``ingest_messages``
        #: call (one batched embedding). 1 = one call per turn, the original path.
        self.batch_turns = max(1, int(batch_turns))
        self._buffer: list[Turn] = []
        #: D7: ids the runner hands over; written into every forensic log row
        self._run_id: str | None = None
        self._query_id: str | None = None
        self._forensics_ready = False
        #: ``--trace-full``: the run's trace folder (None: off). Set by the runner.
        self._trace_dir: str | None = None
        self._trace_ready = False

    def describe(self) -> Mapping[str, Any]:
        return {
            "system_id": self.system_id,
            "version": self._version,
            "kind": "engine",
            "template": self.template,
            "namespace": self.namespace,
            "config": self.config,
            "record_access": bool((self.config.get("read") or {}).get("record_access", False)),
            "dated_rendering": self._dated,
            "read_mode": self._read_mode or "assemble",
            "build_sleep": self._build_sleep,
            "sleep_calls_per_session": self.sleep_calls_per_session,
            # Listed only when on, so default runs keep their config hash.
            **({"batch_turns": self.batch_turns} if self.batch_turns > 1 else {}),
            **({"as_of_question_date": True} if self._as_of_question_date else {}),
            **(
                {"data_shape": self._shape}
                if self._shape and self.config.get("data_profile")
                else {}
            ),
            **({"mark_hits": self._mark_hits} if self._mark_hits != "off" else {}),
            **({"context_order": self._context_order} if self._context_order != "chrono" else {}),
            **({"asset_pack": str(self._asset_pack)} if self._asset_pack is not None else {}),
            **({"as_app": True} if self._as_app else {}),
            "token_counter": dict(self._counter.describe()),
        }

    def declare_shape(self, shape: Any) -> None:
        """I25: the data shape of the item about to be loaded (``DataShape`` or mapping).

        Used only when the config sets ``data_profile``; it becomes the engine's
        ``data_shape``, from which ``data_profile: auto`` picks presets. A ``data_shape``
        already in the config is the deployer's and is never replaced."""
        self._shape = shape.to_dict() if hasattr(shape, "to_dict") else dict(shape or {})

    async def _build_engine(self) -> Any:
        try:
            import memspine
        except ImportError as exc:  # pragma: no cover - needs the engine installed
            raise RuntimeError(
                "MemspineSystem needs the memspine package — run `uv sync --all-extras` "
                "in the repo root, or evaluate the baselines only"
            ) from exc
        self._version = getattr(memspine, "__version__", "unknown")
        overrides: dict[str, Any] = {
            "storage": {
                "records": {
                    "provider": "sqlite",
                    "settings": {"path": ":memory:", "busy_timeout_s": 5.0},
                }
            },
            **self.config,
        }
        # ``storage.records.settings.path: "tempdir"``: a fresh file-backed store per item, removed on
        # close. LanceDB's in-memory tables commit ~18 MB of memory per write that is
        # never released (7.5 GB for one LoCoMo conversation), so parallel paid runs
        # exhaust the machine's commit limit; a file-backed store peaks at ~0.8 GB.
        # ADR-081: the SQLite path lives in the `storage.records` slot.
        storage = dict(overrides.get("storage") or {})
        records = dict(storage.get("records") or {})
        storage_settings = dict(records.get("settings") or {})
        if storage_settings.get("path") == TEMPDIR_STORAGE:
            import tempfile

            if getattr(self, "_tempdir", None) is None:  # else: a saved memory was put there
                self._tempdir = tempfile.mkdtemp(prefix="memspine-eval-")
            storage_settings["path"] = str(Path(self._tempdir) / "memspine.db")
            records["settings"] = storage_settings
            storage["records"] = records
            overrides["storage"] = storage
        if self._asset_pack is not None:
            registry_path = self._asset_pack / "assets.db"
            documents_path = self._asset_pack / "documents"
            if not registry_path.is_file() or not documents_path.is_dir():
                raise ValueError(
                    f"asset_pack must contain assets.db and documents/: {self._asset_pack}"
                )
            storage = dict(overrides.get("storage") or {})
            storage["documents"] = {
                "provider": "filesystem",
                "settings": {"root": str(documents_path), "fsync": False},
            }
            overrides["storage"] = storage
        # Never load a .env: the harness passes only what a run needs (a repo .env
        # can hold unrelated secrets, and a benchmark must not depend on it).
        overrides.setdefault("dotenv_path", None)
        if self._trace_dir:  # --trace-full: per-step write timings (I73), timing only
            observability = dict(overrides.get("observability") or {})
            overrides["observability"] = {**observability, "write_timers": True}
        if self._inspect:  # TI-1: inspect events into the tap jsonl sink next to the forensics logs
            observability = dict(overrides.get("observability") or {})
            tap_cfg = dict(observability.get("tap") or {})
            tap_dir = self._log_dirs()[0] if self._log_dirs() else "runs/_tap"
            tap_cfg.setdefault("enabled", True)
            tap_cfg.setdefault("sink", "jsonl")
            tap_cfg.setdefault("dir", str(Path(tap_dir) / "tap"))
            overrides["observability"] = {
                **observability,
                "inspect": True,
                "inspect_content": self._inspect_content,
                "tap": tap_cfg,
            }
        # Questions must be independent: with access recording on, every search
        # refreshes last_accessed_at, so records retrieved for early questions
        # rank higher (recency) for later ones. Off unless a run asks for it.
        read = dict(overrides.get("read") or {})
        read.setdefault("record_access", False)
        overrides["read"] = read
        profile_on = str(overrides.get("data_profile", "off")).strip().lower() != "off"
        if profile_on and self._shape and "data_shape" not in overrides:
            overrides["data_shape"] = dict(self._shape)
        engine = await memspine.open(template=self.template, **overrides)
        if self._asset_pack is not None:
            await self._load_asset_pack(engine)
        if profile_on and self._perspective_auto:
            # a preset may have switched the perspective layer on: send speaker and role too
            policy = engine._memory_policy(engine.config, "episodic").get("perspective")
            self._perspective_metadata = bool(policy)
        return engine

    async def _load_asset_pack(self, engine: Any) -> None:
        """Seed one fresh eval store from a precomputed asset pack."""
        from dataclasses import replace

        from sqlalchemy.ext.asyncio import create_async_engine

        from memspine.services.assets import SqlAssetRegistry

        assert self._asset_pack is not None
        source_engine = create_async_engine(
            f"sqlite+aiosqlite:///{(self._asset_pack / 'assets.db').as_posix()}"
        )
        source = SqlAssetRegistry(source_engine)
        target = engine._asset_registry()
        try:
            for entry in await source.all(self.namespace):
                await target.update(replace(entry, namespace=self.namespace, record_id=None))
        finally:
            await source_engine.dispose()

    @property
    def _memory(self) -> Any:
        """The scoped handle of this conversation (``namespace`` = the item id's store)."""
        from memspine import Memory

        return Memory(self._engine, self.namespace)

    def _calls(self) -> int | None:
        """Total model calls the engine has made (None when it cannot say)."""
        counts = getattr(self._engine, "model_calls", None)
        return sum(counts().values()) if callable(counts) else None

    def _port_counts(self) -> dict[str, int]:
        """E03 / E04: network calls (public-knowledge searches and image downloads) and vision
        calls the engine has made so far; empty for an engine without the ports."""
        out: dict[str, int] = {}
        asset = getattr(self._engine, "asset_stats", None)
        external = getattr(self._engine, "external_stats", None)
        a = dict(asset()) if callable(asset) else {}
        e = dict(external()) if callable(external) else {}
        if a or e:
            out["network_calls"] = int(a.get("fetches", 0)) + int(e.get("network_calls", 0))
            out["vision_calls"] = int(a.get("vision_calls", 0))
        return out

    def _rerank_stats(self) -> dict[str, Any] | None:
        """``Engine.rerank_stats()`` (C-5), None for an engine without it."""
        stats = getattr(self._engine, "rerank_stats", None)
        return dict(stats()) if callable(stats) else None

    def _embed_model(self) -> str | None:
        """C-6: the paid (OpenAICompat) embedder's model id, None for a local one."""
        embedding = dict((self.config.get("model") or {}).get("embedding") or {})
        settings = dict(embedding.get("settings") or {})
        return (
            str(settings.get("model")) if embedding.get("provider") == "openai_compatible" else None
        )

    def _rerank_model(self) -> str | None:
        """C-6: the paid (OpenAICompat) reranker's model id, None for a local one or none."""
        chain = ((self.config.get("model") or {}).get("rerank") or {}).get("chain") or []
        first = dict(chain[0]) if chain else {}  # ADR-082: the first chain entry is primary
        settings = dict(first.get("settings") or {})
        return str(settings.get("model")) if first.get("provider") == "openai_compatible" else None

    def _embed_services(self, texts: list[str]) -> dict[str, float]:
        """C-6: estimated embedding tokens for ``texts`` (the harness token counter; the
        engine does not report its embedder's usage), keyed ``embed:<model>``."""
        model = self._embed_model()
        if model is None or not texts:
            return {}
        return {f"embed:{model}": float(sum(self._counter.count(t) for t in texts))}

    def _usage(self) -> dict[str, dict[str, Any]]:
        """Per-role engine LLM use so far (``Engine.model_usage``), {} when unavailable."""
        usage = getattr(self._engine, "model_usage", None)
        return dict(usage()) if callable(usage) else {}

    @staticmethod
    def _usage_delta(
        before: Mapping[str, Mapping[str, Any]], after: Mapping[str, Mapping[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """Per-role calls and tokens spent between two ``_usage`` snapshots."""
        delta: dict[str, dict[str, Any]] = {}
        for role, now in after.items():
            then = before.get(role, {})
            diff = {k: int(now.get(k, 0)) - int(then.get(k, 0)) for k in _USAGE_KEYS}
            if any(diff.values()):
                delta[role] = {"model": now.get("model", ""), **diff}
        return delta

    def _prompt_usage(self) -> dict[str, dict[str, Any]]:
        """#33: per-prompt engine LLM use so far (``Engine.usage``), {} when unavailable."""
        usage = getattr(self._engine, "usage", None)
        return dict(usage()) if callable(usage) else {}

    @staticmethod
    def _prompt_delta(
        before: Mapping[str, Mapping[str, Any]], after: Mapping[str, Mapping[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """#33: per-prompt calls and tokens spent between two ``_prompt_usage`` snapshots,
        so cost per cycle can be attributed to the loop stage each prompt serves."""
        delta: dict[str, dict[str, Any]] = {}
        for key, now in after.items():
            then = before.get(key, {})
            diff = {k: int(now.get(k, 0)) - int(then.get(k, 0)) for k in _PROMPT_USAGE_KEYS}
            if any(diff.values()):
                delta[key] = {"prompt_id": now.get("prompt_id"), "roles": now.get("roles"), **diff}
        return delta

    def begin_run(self, run_id: str) -> None:
        """D7 [INJ-6]: the runner announces the run before anything is ingested. Fails fast
        when the forensics directory already holds another run's logs."""
        import os

        self._run_id = run_id
        directory = os.environ.get("MEMSPINE_FORENSICS_DIR")
        if directory and not self._forensics_ready:
            prepare_forensics_dir(directory)
            self._forensics_ready = True
        if self._trace_dir and not self._trace_ready:
            prepare_forensics_dir(self._trace_dir)
            self._trace_ready = True

    def set_trace_dir(self, path: str | None) -> None:
        """``--trace-full``: the runner names the run's trace folder before anything is ingested.
        Turns on the per-record write trace, the extra read-path fields and the engine's
        write timers (``observability.write_timers``)."""
        self._trace_dir = str(path) if path else None

    def _log_dirs(self) -> list[str]:
        """Where per-record / per-question logs go: the forensics dir and the trace folder."""
        import os

        dirs = [os.environ.get("MEMSPINE_FORENSICS_DIR"), self._trace_dir]
        return [d for i, d in enumerate(dirs) if d and d not in dirs[:i]]

    def _scope(self, **keys: Any) -> Any:
        """TI-1: ``inspect_scope(run_id, item, **keys)`` when inspecting; else a null context."""
        import contextlib

        if not self._inspect:
            return contextlib.nullcontext()
        from memspine.observability.inspect import inspect_scope

        # as this engine: with another engine alive in the process, unbound code reads no switches
        with contextlib.nullcontext() if self._engine is None else self._engine.bound():
            return inspect_scope(run_id=self._run_id, item=getattr(self, "_item_id", None), **keys)

    def set_query_id(self, query_id: str) -> None:
        """D7: the id of the question about to be asked (forensics rows carry it)."""
        self._query_id = query_id

    async def reset(self, item_id: str) -> None:
        self._item_id = item_id
        await self.close()
        self._origin = {}
        self._sessions = set()
        self._buffer = []
        self._speakers = {}
        self._load_store()
        self._engine = await self._build_engine()

    def declare_item(self, item: EvalItem) -> None:
        """The item about to be loaded, for ``--store-cache``. A memory is used again only when
        every question comes after the last message."""
        self._store_key = None
        if self._store_cache is None:
            return
        path = ((self.config.get("storage") or {}).get("records") or {}).get("settings") or {}
        if path.get("path") != TEMPDIR_STORAGE:
            raise ValueError(f"--store-cache needs storage.records.settings.path {TEMPDIR_STORAGE}")
        arm = {**self.describe(), "zone": self._zone_name}
        self._store_key = self._store_cache.key(item, arm)
        self._store_reusable = not any(q.after_turn for q in item.queries)

    def _load_store(self) -> None:
        self._store_hit = False
        if self._store_cache is None or self._store_key is None:
            return
        folder, self._store_lock = self._store_cache.claim(self._store_key)
        self._tempdir = str(folder)
        if not self._store_reusable:
            return
        origin = self._store_cache.load(self._store_key, folder)
        if origin is not None:
            self._store_hit = True
            self._origin, self._speakers = dict(origin["origin"]), dict(origin["speakers"])

    async def _save_store(self) -> None:
        """Save the finished memory; its engine starts again, as in a run that uses it later."""
        if self._store_cache is None or self._store_key is None or self._engine is None:
            return
        await self._engine.stop()
        self._engine = None
        origin = {"origin": self._origin, "speakers": self._speakers}
        self._store_cache.save(self._store_key, Path(str(self._tempdir)), origin)
        self._engine = await self._build_engine()

    async def insert(self, turn: Turn) -> DepositResult:
        if self._store_hit:
            return DepositResult(meta={"store_cache": "hit"})
        if self._engine is None:
            self._engine = await self._build_engine()
        self._sessions.add(turn.session_id)
        if self.batch_turns <= 1:
            return await self._deposit([turn])
        # G9 batching: a session boundary flushes the previous session first, so
        # one ingest_messages call never mixes session ids, group ids or episodes.
        results: list[DepositResult] = []
        if self._buffer and self._buffer[0].session_id != turn.session_id:
            results.append(await self.flush())
        self._buffer.append(turn)
        if len(self._buffer) >= self.batch_turns:
            results.append(await self.flush())
        if not results:
            return DepositResult(meta={"buffered": len(self._buffer)})
        return _merge_deposits(results)

    def _message(self, turn: Turn, text: str) -> dict[str, Any]:
        """One ``ingest_messages`` entry. Default: role ``user`` for every turn (the stored
        content carries the speaker name). With perspective metadata: ``sender.name`` = the
        turn's speaker, and the chat role when the speaker is ``user`` / ``assistant``."""
        message: dict[str, Any]
        if self._as_app:
            who = str(turn.speaker or "").strip() or "user"
            message = {
                "role": "assistant" if who.lower() == "assistant" else "user",
                "content": text,
                "sender": {"id": who.lower(), "name": who},
            }
        elif not self._perspective_metadata:
            message = {"role": "user", "content": text}
        else:
            who = str(turn.speaker or "").strip()
            role = who.lower() if who.lower() in ("user", "assistant") else "user"
            message = {"role": role, "content": text}
            if who:
                message["sender"] = {"name": who}
        # Dataset identities are stable across batching and fresh evaluation runs.
        # A conversation belongs to one session in the canonical intake contract.
        message["message_id"] = turn.turn_id
        message["conversation_id"] = (
            f"{getattr(self, '_item_id', self.namespace)}:{turn.session_id}"
        )
        # E04: with ``ingest.assets: on`` the turn's attachment identity (original URI, source
        # caption, source turn id) goes to the engine; otherwise the message is as before.
        attachments = turn.meta.get("attachments") if turn.meta else None
        if attachments and (self.config.get("ingest") or {}).get("assets") == "on":
            message["attachments"] = [dict(a) for a in attachments]
        return message

    async def flush(self) -> DepositResult:
        """Write the buffered turns (G9). The runner calls it before every query
        and before ``build``; ``query`` and ``build`` also call it themselves, so
        no read ever sees a history that is missing buffered turns."""
        if not self._buffer or self._engine is None:
            return DepositResult()
        turns, self._buffer = self._buffer, []
        return await self._deposit(turns)

    def _write_scope(self) -> Any:
        """``--trace-full``: capture the engine's write-side events (firewall signals and
        verdict, conflict-ladder rule) of the write inside the block; a no-op otherwise."""
        import contextlib

        from memspine.core import trace_sink

        return trace_sink.write_forensics() if self._trace_dir else contextlib.nullcontext([])

    async def _engine_write(
        self, turns: list[Turn], texts: list[str], session_id: str
    ) -> list[Any]:
        if len(turns) == 1:
            one: dict[str, Any] = self._message(turns[0], texts[0])
            stamp = parse_turn_stamp(turns[0], self._zone)
            if stamp is not None:
                # the stamping stage (write.stamping) reads the source time from the message, as in the
                # batch path below; valid_from alone left single-turn writes undated (precision unknown)
                one["created_at"] = stamp_source_time(turns[0], stamp)
                one["tz"] = self._zone_name
            records = await self._engine.ingest_messages(
                [one],
                namespace=self.namespace,
                session_id=session_id,
                group_id=session_id,
                valid_from=stamp,
            )
        else:
            messages: list[dict[str, Any]] = []
            for turn, text in zip(turns, texts, strict=True):
                message: dict[str, Any] = self._message(turn, text)
                stamp = parse_turn_stamp(turn, self._zone)
                if stamp is not None:
                    message["created_at"] = stamp_source_time(turn, stamp)
                    message["tz"] = self._zone_name
                messages.append(message)
            records = await self._engine.ingest_messages(
                messages,
                namespace=self.namespace,
                session_id=session_id,
                group_id=session_id,
            )
        return list(records)

    async def _deposit(self, turns: list[Turn]) -> DepositResult:
        """One ``ingest_messages`` call for turns of ONE session."""
        # The speaker NAME is content ("Ana: ..."), not a provenance role:
        # passing it as the role dropped names from the stored text and gave
        # every speaker an unknown-role trust. The session stamp becomes the
        # record's event time (valid_from), so dated questions are answerable.
        session_id = turns[0].session_id
        texts = [turn.text if self._as_app else f"{turn.speaker}: {turn.text}" for turn in turns]
        before = self._calls()
        usage_before = self._usage()
        prompts_before = self._prompt_usage()
        turn_keys: dict[str, Any] = {"turn_id": turns[0].turn_id, "session": session_id}
        if len(turns) > 1:
            turn_keys["turn_ids"] = [t.turn_id for t in turns]
        with self._scope(**turn_keys), self._write_scope() as write_events:
            records = await self._engine_write(turns, texts, session_id)
        self._write_events = write_events
        ids: list[str] = []
        for record, turn_id in _align(records, turns, texts):
            record_id = str(record.record_id)
            self._origin[record_id] = turn_id
            ids.append(record_id)
        if self._as_app:
            self._speakers.update((turn.turn_id, turn.speaker) for turn in turns)
        self._write_ingest_log(records, turns, texts)
        meta: dict[str, Any] = {}
        n_quarantined = sum(1 for record in records if getattr(record, "quarantined", False))
        if n_quarantined:
            meta["n_quarantined"] = n_quarantined
        if len(turns) > 1:
            meta["batched_turns"] = [turn.turn_id for turn in turns]
        services = self._embed_services(texts)
        if services:
            meta["engine_services"] = services
        after = self._calls()
        if before is None or after is None:
            # An engine without ``model_calls()`` cannot report write cost; the
            # flag marks the gap rather than letting the ledger imply a free write.
            return DepositResult(
                n_records=len(ids),
                record_ids=tuple(ids),
                model_calls=0,
                meta={
                    **meta,
                    "cost_observable": False,
                    "cost_unknown_reason": "engine does not expose model_calls()",
                },
            )
        engine_llm = self._usage_delta(usage_before, self._usage())
        if engine_llm:
            meta["engine_llm"] = engine_llm
        engine_prompts = self._prompt_delta(prompts_before, self._prompt_usage())
        if engine_prompts:
            meta["engine_prompts"] = engine_prompts
        return DepositResult(
            n_records=len(ids),
            record_ids=tuple(ids),
            model_calls=after - before,
            meta=meta,
        )

    async def build(self, *, completion_deadline: float | None = None) -> DepositResult:
        """After the history is in: run the sleep cycle when ``build_sleep`` is on.

        Its model calls (one per session per LLM stage) are measured and land in
        the synthesise (K) bucket; queries pinned mid-stream run before it.
        """
        if self._store_hit:
            return DepositResult()
        result = await self._finish_build(completion_deadline=completion_deadline)
        await self._save_store()
        return result

    async def _finish_build(self, *, completion_deadline: float | None) -> DepositResult:
        if completion_deadline is not None:
            if (
                not math.isfinite(completion_deadline)
                or completion_deadline <= asyncio.get_running_loop().time()
            ):
                raise ValueError("completion deadline has expired")
        flushed = await self.flush()
        if completion_deadline is None:
            windows = await self._flush_windows(final=True)
        else:
            remaining = completion_deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError("completion deadline expired before final window flush")
            windows = await self._flush_windows(final=True, timeout_s=remaining)
        if windows is not None:  # W1: call 1 of the window write, billed with the write cost
            flushed = DepositResult(
                n_records=flushed.n_records,
                record_ids=flushed.record_ids,
                latency_ms=flushed.latency_ms,
                model_calls=flushed.model_calls + windows.model_calls,
                meta={**flushed.meta, **windows.meta},
            )
        if self._engine is not None:
            await self._write_derived_trace()
            await self._inspect_snapshot("post_ingest")
        close_calls = 0
        if self._engine is not None:
            # FX-EVAL: call 2 per ingested session, before the sleep so its L2 records exist for reads
            c0 = self._calls()
            closed = await self._close_sessions()
            c1 = self._calls()
            close_calls = c1 - c0 if c0 is not None and c1 is not None else 0
            if closed:
                flushed = DepositResult(
                    n_records=flushed.n_records,
                    record_ids=flushed.record_ids,
                    latency_ms=flushed.latency_ms,
                    model_calls=flushed.model_calls + close_calls,
                    meta={**flushed.meta, "session_close": closed},
                )
        if not self._build_sleep or self._engine is None:
            return flushed
        estimate = self.sleep_calls_per_session * max(len(self._sessions), 1)
        if hasattr(self._engine, "_llm") and not getattr(self._engine._llm, "roles", None):
            # Plan v3.2 (W5 rule miner): an engine with no LLM bound makes no model
            # calls at sleep, whatever stages are on.
            estimate = 0
        if self.remaining_model_calls is not None and estimate > self.remaining_model_calls:
            from ..runner import ModelCallBudgetExceeded

            raise ModelCallBudgetExceeded(
                f"sleep needs >= {estimate} model calls ({len(self._sessions)} sessions x "
                f"{self.sleep_calls_per_session}); only {self.remaining_model_calls} remain"
            )
        before = self._calls()
        usage_before = self._usage()
        prompts_before = self._prompt_usage()
        with self._scope(phase="sleep"):
            stats = await self._await_sleep(await self._memory.sleep())
        await self._write_derived_trace()  # --trace-full: what the sleep cycle derived
        await self._inspect_snapshot("post_sleep")
        after = self._calls()
        meta: dict[str, Any] = {"sleep": {name: dict(stage) for name, stage in stats.items()}}
        if flushed.meta.get("session_close"):
            meta["session_close"] = flushed.meta["session_close"]
        engine_llm = self._usage_delta(usage_before, self._usage())
        if engine_llm:
            meta["engine_llm"] = engine_llm
        engine_prompts = self._prompt_delta(prompts_before, self._prompt_usage())
        if engine_prompts:
            meta["engine_prompts"] = engine_prompts
        if windows is not None:  # W1: the window calls ran just before the sleep; keep them
            meta["window_extract"] = windows.meta.get("window_extract", {})
            for key in ("engine_llm", "engine_prompts"):
                meta[key] = _merge_usage(windows.meta.get(key), meta.get(key))
                if not meta[key]:
                    del meta[key]
        if before is None or after is None:
            # R3-10: unknown is not zero; the ledger must not report a free sleep.
            meta["cost_observable"] = False
            meta["cost_unknown_reason"] = "engine does not expose model_calls()"
            return DepositResult(model_calls=0, meta=meta)
        return DepositResult(model_calls=after - before + flushed.model_calls, meta=meta)

    async def _close_sessions(self) -> dict[str, Any]:
        """FX-EVAL: with ``offline.session_close`` on, fire the session-close stage (call 2:
        summary, L2 episodes, profile ops) once per ingested session, before the build sleep.

        The eval adapter never ran it: the stage is not in the sleep cycle and only the window
        machinery or ``Engine.close_session`` fires it. With ``write.window_extract`` set by the arm,
        the final window flush already fired it for every open session, so this is skipped. The stage is
        idempotent (a done marker per session), so a repeat is a cheap no-op. A failure is
        recorded, never raised: the model is an enhancer."""
        offline = self.config.get("offline") or {}
        by_arm = (self.config.get("write") or {}).get("window_extract", "off") != "off"
        if self._engine is None or not offline.get("session_close") or by_arm:
            return {}
        close = getattr(self._engine, "close_session", None)
        if not callable(close):
            return {}
        out: dict[str, Any] = {}
        for sid in sorted(self._sessions):
            try:
                with self._scope(phase="session_close", session=sid):
                    out[sid] = await close(self.namespace, sid)
            except Exception as exc:
                out[sid] = {"status": "error", "reason": f"{type(exc).__name__}: {exc}"}
        return out

    @staticmethod
    async def _await_sleep(result: Any) -> dict[str, Any]:
        """FX-EVAL: ``offline.sleep`` makes ``sleep()`` return a ``SleepHandle`` at once; wait
        for the cycle and use its stage stats. A plain stats dict passes through."""
        wait = getattr(result, "wait", None)
        if callable(wait) and not isinstance(result, dict):
            return dict(await wait())
        return result

    def _windows_on(self) -> bool:
        """The engine reads its windows: set by the arm, a data profile or the template."""
        if self._engine is None:
            return False
        config = getattr(self._engine, "config", None)
        if config is None:  # a stub engine of the tests
            return (self.config.get("write") or {}).get("window_extract", "off") != "off"
        return bool(config.write.window_extract != "off")

    async def _flush_windows(
        self, *, final: bool, timeout_s: float | None = None
    ) -> DepositResult | None:
        """W1 (``write.window_extract``): run the window calls (call 1) the ingest queued.

        Before a mid-stream query only the closed windows run (``final=False``); at ``build``
        the open ones too. The model calls ride on the result (write cost); the G-W13 write
        counters (windows, calls per layer, parse failures, sections dropped, facts dropped as
        ungrounded, windows per session) land in ``meta["window_extract"]`` and as one
        ``window_stats`` row of ``ingest.jsonl``. None when the arm has no window write."""
        if not self._windows_on():
            return None
        flush = getattr(self._engine, "flush_windows", None)
        if not callable(flush):
            return None
        before = self._calls()
        usage_before = self._usage()
        prompts_before = self._prompt_usage()
        with self._scope(phase="flush_windows"):
            if timeout_s is None:
                stats = dict(await flush(self.namespace, final=final))
            else:
                if timeout_s <= 0:
                    raise TimeoutError("completion deadline expired before final window flush")
                stats = dict(await flush(self.namespace, final=final, timeout_s=timeout_s))
        after = self._calls()
        meta: dict[str, Any] = {"window_extract": stats}
        engine_llm = self._usage_delta(usage_before, self._usage())
        if engine_llm:
            meta["engine_llm"] = engine_llm
        engine_prompts = self._prompt_delta(prompts_before, self._prompt_usage())
        if engine_prompts:
            meta["engine_prompts"] = engine_prompts
        from ..cost import cost_block

        write_cost = cost_block(self._engine, self.namespace)  # W2-12: {} unless economy.ledger
        if write_cost:
            meta["write_cost"] = write_cost
        self._write_window_log(stats, final=final)
        if before is None or after is None:
            meta["cost_observable"] = False
            return DepositResult(model_calls=0, meta=meta)
        return DepositResult(model_calls=after - before, meta=meta)

    def _write_window_log(self, stats: Mapping[str, Any], *, final: bool) -> None:
        """One ``window_stats`` row in ``ingest.jsonl`` (the write-quality counters so far)."""
        import json
        from pathlib import Path

        row = {
            "kind": "window_stats",
            "run_id": self._run_id,
            "item": getattr(self, "_item_id", None),
            "final": final,
            **stats,
        }
        for directory in self._log_dirs():
            out = Path(directory)
            out.mkdir(parents=True, exist_ok=True)
            with (out / "ingest.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, default=str) + "\n")

    def set_query_meta(self, meta: Mapping[str, Any]) -> None:
        """N34: extract the date, perspective and session fields used for runtime reads.

        The rest of the evaluation metadata stays outside the engine. ``query`` passes
        the resolved date and session as read arguments and installs the asker scope.
        """
        self._question_as_of = (
            parse_question_date(meta.get("question_date"), self._zone)
            if self._as_of_question_date
            else None
        )
        asker = meta.get("asker") or meta.get("persona")
        read_cfg = self.config.get("read") or {}
        wants_asker = (
            self._perspective_metadata
            or read_cfg.get("user_header") == "on"
            or read_cfg.get("owner_check", "off") != "off"
        )
        self._asker = str(asker) if asker and wants_asker else None
        #: I64: the session a re-injection penalty counts in: the question's own session id,
        #: else the persona / asker (one OP-Bench persona = one conversation); LoCoMo has
        #: neither, so the penalty never applies there.
        sid = meta.get("session_id") or asker
        self._read_session = (
            str(sid) if sid and float(read_cfg.get("reinjection_penalty") or 0.0) > 0.0 else None
        )

    def _write_ingest_log(self, records: list[Any], turns: list[Turn], texts: list[str]) -> None:
        """Injection audit (``MEMSPINE_FORENSICS_DIR``): one line per record written.

        Records the source turn next to what the engine stored: content fidelity, the event time
        it was filed under (``valid_from``), grouping and type, so a later miss can be traced back
        to a write-side defect (dropped or merged turn, wrong date, altered text).
        """
        import json
        from pathlib import Path

        directories = self._log_dirs()
        if not directories:
            return
        by_turn = {turn_id: record for record, turn_id in _align(records, turns, texts)}
        # I73: the batch's per-step write timings (observability.write_timers), taken as a
        # delta and carried on the batch's first line only; absent when the timers are off.
        taker = getattr(self._engine, "write_timers", None)
        timers = taker(reset=True) if callable(taker) else {}
        lines = []
        for position, (turn, text) in enumerate(zip(turns, texts, strict=True)):
            record = by_turn.get(turn.turn_id)
            stored = getattr(record, "content", None)
            valid_from = getattr(record, "valid_from", None)
            lines.append(
                json.dumps(
                    {
                        "run_id": self._run_id,
                        "item": getattr(self, "_item_id", None),
                        "turn": turn.turn_id,
                        "session": turn.session_id,
                        "speaker": turn.speaker,
                        "source_timestamp": turn.timestamp,
                        "source_text": text,
                        "written": record is not None,
                        "record_id": str(record.record_id) if record is not None else None,
                        "stored_text": stored,
                        "text_identical": stored == text if stored is not None else None,
                        "valid_from": valid_from.isoformat() if valid_from else None,
                        "memory_type": str(getattr(record, "memory_type", None)),
                        "group_id": getattr(record, "group_id", None),
                        "session_id": getattr(record, "session_id", None),
                        "batch_size": len(turns),
                        # F2 [INJ-2]: what the firewall did with the record
                        "quarantined": getattr(record, "quarantined", None),
                        "trust": getattr(record, "trust", None),
                        "status": _enum_value(getattr(record, "status", None)),
                        **({"write_timers": timers} if timers and position == 0 else {}),
                    }
                )
            )
        for directory in directories:
            out = Path(directory)
            out.mkdir(parents=True, exist_ok=True)
            with (out / "ingest.jsonl").open("a", encoding="utf-8") as fh:
                fh.writelines(line + "\n" for line in lines)
        if self._trace_dir:
            # --trace-full: the stored record's tags / firewall stamp + deterministic signals
            rows = []
            events = list(getattr(self, "_write_events", None) or [])
            used: set[int] = set()
            for turn, text in zip(turns, texts, strict=True):
                row = trace_full.write_trace_row(by_turn.get(turn.turn_id), turn.turn_id, text)
                row.update(run_id=self._run_id, item=getattr(self, "_item_id", None))
                rid = row.get("record_id")
                mine = [i for i, e in enumerate(events) if rid and e.get("record_id") == rid]
                used.update(mine)
                row["engine_events"] = [events[i] for i in mine]
                if timers and turn is turns[0]:
                    row["write_timers"] = timers
                rows.append(row)
            if rows:
                rows[0]["engine_events_unmatched"] = [
                    e for i, e in enumerate(events) if i not in used
                ]
            _append_jsonl(Path(self._trace_dir) / "write_trace.jsonl", rows)

    async def _inspect_snapshot(self, phase: str) -> None:
        """TI-2 (``MEMSPINE_INSPECT=1`` or ``--inspect``): dump the store (records, links, sleep
        markers) to ``<forensics dir>/inspect/``. Read-only; a failure is logged, never raised.
        ``MEMSPINE_INSPECT_CONTENT=0`` leaves the text out."""
        import os

        if os.environ.get("MEMSPINE_INSPECT") != "1" or self._engine is None:
            return
        from pathlib import Path

        dirs = self._log_dirs()
        fallback = Path("runs/_analysis/inspect") / str(self._run_id or "run")
        target = Path(dirs[0]) / "inspect" if dirs else fallback
        try:
            from ..inspect.snapshot import dump_snapshot

            await dump_snapshot(
                self._engine,
                self.namespace,
                target,
                phase,
                origin_map=self._origin,
                content=os.environ.get("MEMSPINE_INSPECT_CONTENT", "1") != "0",
                run_id=self._run_id,
                item=getattr(self, "_item_id", None),
            )
        except Exception as exc:  # the inspector must never break a run
            import warnings

            warnings.warn(
                f"inspect snapshot ({phase}) failed: {type(exc).__name__}: {exc}", stacklevel=2
            )

    async def _write_derived_trace(self) -> None:
        """--trace-full: records in the store that no source turn produced (mined facts, cards,
        summaries) with their parents; one ``derived`` line each, appended to write_trace.jsonl.
        Called before and after the sleep cycle; ids already written are not repeated."""
        from pathlib import Path

        directory = self._trace_dir
        if not directory or self._engine is None:
            return
        seen = getattr(self, "_derived_seen", None)
        if seen is None:
            seen = self._derived_seen = set()
        try:
            records = await self._engine._storage.list_records(self.namespace)
        except Exception:  # an engine whose storage is not reachable from here
            return
        rows = []
        for record in records:
            rid = str(record.record_id)
            if rid in self._origin or rid in seen:
                continue
            seen.add(rid)
            row = trace_full.derived_row(record, self._origin)
            row.update(run_id=self._run_id, item=getattr(self, "_item_id", None))
            rows.append(row)
        _append_jsonl(Path(directory) / "write_trace.jsonl", rows)

    def _write_forensics(
        self, directory: str, query: str, stages: dict[str, Any], assembled: Any
    ) -> None:
        """One JSON line per question: every retrieval stage, ranked, with turn ids.

        Scores are the engine's own (RRF-normalised for fusion, raw cross-encoder for the
        reranker). ``turn`` is the dataset turn a record was written from; offline joining with
        the gold evidence (``evals/forensics_report.py``) names the stage that lost it.
        """
        import json
        from pathlib import Path

        def rank(pairs: list[tuple[Any, float]]) -> list[dict[str, Any]]:
            return [
                {
                    "r": i + 1,
                    "turn": self._origin.get(str(rid), str(rid)),
                    "score": round(float(s), 5),
                }
                for i, (rid, s) in enumerate(pairs)
            ]

        row = {
            "run_id": self._run_id,
            "query_id": self._query_id,
            "item": getattr(self, "_item_id", None),
            "namespace": self.namespace,
            "query": query,
            "vector": rank(stages.get("vector", [])),
            "lexical": rank(stages.get("lexical", [])),
            "extra_legs": {name: rank(hits) for name, hits in stages.get("extra_legs", [])},
            "fused": rank(stages.get("fused", [])),
            "pool": rank(stages.get("pool", [])),
            "reranker": stages.get("reranker"),
            # I24: trigger decisions the engine records (absent when the path did not run)
            **{
                k: stages[k]
                for k in (
                    "bridge_gate",
                    "bridge_phrases",
                    "decider",
                    # I74: the read-path decider decisions and the relevance-gate info
                    "decisions",
                    "relevance_calibration",
                    "relevance_bypass",
                    # I67: the agentic read's steps (action, query, new ids, calls, seconds)
                    "agentic",
                    "agentic_steps",
                )
                if k in stages
            },
            "rerank_scores": rank(stages.get("rerank_scores", [])),
            "final": rank(stages.get("final", [])),
            "context_records": [
                {"turn": self._origin.get(str(r.record_id), str(r.record_id)), "text": r.content}
                for r in getattr(assembled, "records", [])
            ],
            "context_tokens": getattr(assembled, "tokens_used", None),
        }
        if self._trace_dir and str(Path(directory)) == str(Path(self._trace_dir)):
            # --trace-full: the read-path facts the sink holds but the default row drops
            row["trace_full"] = {
                "query_analysis": trace_full.query_analysis(query),
                **{
                    k: _jsonable(stages[k])
                    for k in ("perspective", "read_overlay", "abstain_on_raw", "dedupe_dropped")
                    if k in stages
                },
                "records": [
                    {
                        "turn": self._origin.get(str(r.record_id), str(r.record_id)),
                        "record_id": str(r.record_id),
                        "tags": list(getattr(r, "tags", []) or []),
                        "valid_from": trace_full._iso(getattr(r, "valid_from", None)),
                        "trust": getattr(r, "trust", None),
                        "memory_type": str(getattr(r, "memory_type", None)),
                    }
                    for r in getattr(assembled, "records", []) or []
                ],
                "final_not_in_context": [
                    e["turn"]
                    for e in row["final"]
                    if e["turn"] not in {c["turn"] for c in row["context_records"]}
                ],
                "cuts": [
                    {**c, "turn": self._origin.get(str(c["id"]), str(c["id"]))}
                    for c in stages.get("cuts", [])
                ],
                "window": [
                    {
                        "anchor": self._origin.get(str(w["anchor"]), str(w["anchor"])),
                        "neighbours": [self._origin.get(str(n), str(n)) for n in w["neighbours"]],
                        "skipped": {
                            self._origin.get(str(k), str(k)): v for k, v in w["skipped"].items()
                        },
                    }
                    for w in stages.get("window", [])
                ],
                "assembled": {
                    "abstained": getattr(assembled, "abstained", None),
                    "tokens_used": getattr(assembled, "tokens_used", None),
                    "boundary_index": getattr(assembled, "boundary_index", None),
                    "n_records": len(getattr(assembled, "records", []) or []),
                },
            }
        if self._inspect:
            # TI-1 (gap F10): the default row drops 15 FX keys, and ``cuts`` / ``window`` exist only
            # under --trace-full. Inspect keeps all of them, with rids mapped to dataset turns.
            origin = self._origin

            def as_turn(rid: Any) -> str:
                return origin.get(str(rid), str(rid))

            row["inspect"] = {
                "fx": {k: _jsonable(v) for k, v in stages.items() if k not in ("cuts", "window")},
                "cuts": [{**c, "turn": as_turn(c["id"])} for c in stages.get("cuts", [])],
                "window": [
                    {
                        "anchor": as_turn(w["anchor"]),
                        "neighbours": [as_turn(n) for n in w["neighbours"]],
                        "skipped": {as_turn(k): v for k, v in w["skipped"].items()},
                    }
                    for w in stages.get("window", [])
                ],
                "context_rids": [
                    {"rid": str(r.record_id), "turn": as_turn(r.record_id)}
                    for r in getattr(assembled, "records", []) or []
                ],
            }
        out = Path(directory)
        out.mkdir(parents=True, exist_ok=True)
        with (out / "forensics.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, default=str if self._inspect else None) + "\n")

    def _stated_in(self, record: Any) -> dict[str, Any]:
        """The turns a stored fact comes from (``as_app``); a turn itself needs none."""
        if not self._as_app or str(record.record_id) in self._origin:
            return {}
        parents = getattr(getattr(record, "source", None), "parents", None) or ()
        turns = [self._origin[p] for p in map(str, parents) if p in self._origin]
        return {"source_turns": turns}

    async def query(self, text: str, budget_tokens: int, top_k: int) -> RetrievedContext:
        if self._engine is None:
            raise RuntimeError("query before reset/insert — no engine started")
        # A no-op when the runner already flushed; otherwise its write cost is
        # carried in this query's cost so the run total stays complete.
        flushed = await self.flush()
        windows = await self._flush_windows(final=False)
        if windows is not None and windows.model_calls:
            flushed = DepositResult(
                n_records=flushed.n_records,
                record_ids=flushed.record_ids,
                latency_ms=flushed.latency_ms,
                model_calls=flushed.model_calls + windows.model_calls,
                meta=flushed.meta,
            )
        before = self._calls()
        usage_before = self._usage()
        prompts_before = self._prompt_usage()
        rerank_before = self._rerank_stats()
        ports_before = self._port_counts()
        as_of = {"as_of": self._question_as_of} if self._question_as_of is not None else {}
        if self._read_session:
            as_of = {**as_of, "session_id": self._read_session}

        log_dirs = self._log_dirs()
        from memspine.models.encoders.query.perspective import asker_scope
        from memspine.observability.trace import search_forensics

        with (
            search_forensics() as stages,
            asker_scope(self._asker),
            self._scope(query_id=self._query_id),
        ):
            if trace_full.capturing():
                stages["context_capture_rankings"] = []
                stages["context_capture_assembly"] = []
            if self._read_mode:
                result = await self._memory.read(
                    text,
                    mode=self._read_mode,
                    budget_tokens=budget_tokens,
                    top_k=top_k,
                    **as_of,
                )
                assembled = result.context
            else:
                assembled = await self._memory.compose(
                    text,
                    budget_tokens=budget_tokens,
                    top_k=top_k,
                    **as_of,
                )
        if "context_capture_rankings" in stages:

            def ids(record_ids: list[str]) -> dict[str, list[str | None]]:
                # A derived record without an origin mapping has a record ID only.
                return {
                    "record_ids": record_ids,
                    "turn_ids": [self._origin.get(record_id) for record_id in record_ids],
                }

            trace_full.record(
                "ranked_candidates",
                boundary="memspine.search_ranked_before_record_gate",
                passes=[ids(ranked) for ranked in stages["context_capture_rankings"]],
            )
            trace_full.record(
                "packing",
                boundary="memspine.assembly_policy",
                passes=[
                    {"input": ids(before), "output": ids(after)}
                    for before, after in stages["context_capture_assembly"]
                ],
            )
        for log_dir in log_dirs:
            self._write_forensics(log_dir, text, stages, assembled)
        after = self._calls()
        engine_llm = self._usage_delta(usage_before, self._usage())
        engine_prompts = self._prompt_delta(prompts_before, self._prompt_usage())
        rerank_meta = self._rerank_meta(rerank_before, self._rerank_stats())
        services = self._embed_services([text])
        if rerank_meta.get("rerank_calls") and self._rerank_model() is not None:
            services[f"rerank:{self._rerank_model()}"] = float(rerank_meta["rerank_calls"])
        lines: list[str] = []
        evidence: list[Evidence] = []
        offset = 0
        # D1: the final search hits' ranks always travel with the evidence (meta["hit_rank"],
        # None = neighbour line) so a replay-mode context can be truncated by hit rank.
        all_hit_ranks = hit_rank_map(stages) if "final" in stages else None
        hit_ranks = all_hit_ranks if self._mark_hits != "off" and all_hit_ranks else {}
        records = list(assembled.records)
        # R2-4: line order. Entries are record indices, or literal separator lines that carry
        # no evidence; spans below are offsets in the final text, whatever the order.
        entries = order_context(
            [str(r.record_id) for r in records], all_hit_ranks or {}, self._context_order
        )
        for entry in entries:
            if isinstance(entry, str):
                lines.append(entry)
                offset += len(entry) + 1
                continue
            rank = entry
            record = records[rank]
            # Dated rendering: absolute event dates next to every retrieved line
            # (the single largest temporal-question lever in the literature).
            when = getattr(record, "valid_from", None)
            undated = "ts_defaulted" in (getattr(record, "tags", None) or ())  # I7
            prefix = (
                f"[{when:%Y-%m-%d}] " if self._dated and when is not None and not undated else ""
            )
            record_id = str(record.record_id)
            said_by = self._speakers.get(self._origin.get(record_id, ""))
            line = mark_hit_line(
                f"{prefix}{f'{said_by}: ' if said_by else ''}{record.content}",
                hit_ranks.get(record_id),
                self._mark_hits,
            )
            lines.append(line)
            evidence.append(
                Evidence(
                    turn_id=self._origin.get(record_id, record_id),
                    score=1.0 / (rank + 1),
                    meta={
                        "memory_type": getattr(record, "memory_type", None),
                        "unit_id": record_id,
                        **(
                            {"hit_rank": all_hit_ranks.get(record_id)}
                            if all_hit_ranks is not None
                            else {}
                        ),
                        "span": (offset, offset + len(line)),
                        **self._stated_in(record),
                    },
                )
            )
            offset += len(line) + 1
        body = "\n".join(lines)
        cost: dict[str, Any] = (
            {"model_calls": after - before + flushed.model_calls}
            if before is not None and after is not None
            else {
                "model_calls": 0,
                "cost_observable": False,
                "cost_unknown_reason": "engine does not expose model_calls()",
            }
        )
        return RetrievedContext(
            text=body,
            tokens=getattr(assembled, "tokens_used", 0) or self._counter.count(body),
            evidence=tuple(evidence),
            truncated=False,
            boundary_index=getattr(assembled, "boundary_index", None),
            meta={
                "abstained": getattr(assembled, "abstained", False),
                **(
                    {"evidence_signal": dataclasses.asdict(signal)}
                    if (signal := getattr(assembled, "evidence", None)) is not None
                    else {}
                ),
                "n_records": len(evidence),
                **({"n_marked_hits": len(hit_ranks)} if self._mark_hits != "off" else {}),
                "read_mode": self._read_mode or "assemble",
                "ranked": self._read_mode is None,
                **({"flushed_records": flushed.n_records} if flushed.n_records else {}),
                # query-side calls (rewrites, relevance filter, planner LLMs)
                **cost,
                **({"engine_llm": engine_llm} if engine_llm else {}),
                **({"engine_prompts": engine_prompts} if engine_prompts else {}),
                **rerank_meta,
                **({"engine_services": services} if services else {}),
                **{
                    k: v - ports_before.get(k, 0)
                    for k, v in self._port_counts().items()
                    if v - ports_before.get(k, 0)
                },
            },
        )

    @staticmethod
    def _rerank_meta(
        before: Mapping[str, Any] | None, after: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        """C-5: this query's rerank audit: the configured mode, whether a rerank returned
        scores (``reranked``), and its attempts and failures. {} without the counters."""
        if before is None or after is None:
            return {}
        calls = int(after.get("calls", 0)) - int(before.get("calls", 0))
        failures = int(after.get("failures", 0)) - int(before.get("failures", 0))
        return {
            "rerank_mode": after.get("mode"),
            "reranked": calls - failures > 0,
            "rerank_calls": calls,
            "rerank_failures": failures,
            **({"rerank_unavailable": True} if after.get("unavailable") else {}),
        }

    async def close(self) -> None:
        if self._engine is not None:
            await self._engine.stop()
            self._engine = None
        tempdir = getattr(self, "_tempdir", None)
        if tempdir:
            import shutil

            shutil.rmtree(tempdir, ignore_errors=True)
            self._tempdir = None
        if self._store_lock is not None:
            self._store_lock.close()
            self._store_lock = None


def _merge_usage(
    first: Mapping[str, Mapping[str, Any]] | None, second: Mapping[str, Mapping[str, Any]] | None
) -> dict[str, dict[str, Any]]:
    """Two per-role (or per-prompt) usage deltas as one: the integer fields add up."""
    merged: dict[str, dict[str, Any]] = {k: dict(v) for k, v in (first or {}).items()}
    for key, entry in (second or {}).items():
        into = merged.setdefault(key, {k: v for k, v in entry.items() if not isinstance(v, int)})
        for field, value in entry.items():
            if isinstance(value, int) and not isinstance(value, bool):
                into[field] = int(into.get(field, 0)) + value
    return merged


def _append_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    import json

    if rows:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.writelines(json.dumps(r, default=str) + chr(10) for r in rows)


def _jsonable(value: Any) -> Any:
    """Plain JSON data for a forensics sink value (tuples, enums, dataclasses)."""
    import dataclasses

    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _jsonable(dataclasses.asdict(value))
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return _enum_value(value) if hasattr(value, "value") else str(value)


def _enum_value(value: Any) -> Any:
    """An enum member's value (``RecordStatus.ACTIVATED`` -> ``"activated"``), else as is."""
    return getattr(value, "value", value)


def _align(records: list[Any], turns: list[Turn], texts: list[str]) -> list[tuple[Any, str]]:
    """Pair each written record with the turn it came from.

    ``ingest_messages`` returns records in message order, one per turn unless the
    engine skipped a turn (role or recalled-memory filters). Equal counts zip.
    Otherwise each record is matched, in order, to the next turn with identical
    content; a record that matches none (its content was redacted) takes the
    next unmatched turn.
    """
    if len(records) == len(turns):
        return [(record, turn.turn_id) for record, turn in zip(records, turns, strict=True)]
    pairs: list[tuple[Any, str]] = []
    cursor = 0
    for record in records:
        content = getattr(record, "content", None)
        match = next((i for i in range(cursor, len(turns)) if texts[i] == content), None)
        index = cursor if match is None else match
        if index >= len(turns):
            break
        pairs.append((record, turns[index].turn_id))
        cursor = index + 1
    return pairs


def _merge_deposits(results: list[DepositResult]) -> DepositResult:
    """One insert's view of the flushes it triggered (a session boundary and a
    full buffer can both happen on the same turn)."""
    if len(results) == 1:
        return results[0]
    meta: dict[str, Any] = {}
    for result in results:
        for key, value in result.meta.items():
            if key == "batched_turns":
                meta.setdefault(key, []).extend(value)
            elif key == "n_quarantined":
                meta[key] = int(meta.get(key, 0)) + int(value)
            elif key == "engine_services":
                services = meta.setdefault(key, {})
                for name, units in value.items():
                    services[name] = services.get(name, 0.0) + float(units)
            elif key == "engine_llm":
                merged = meta.setdefault(key, {})
                for role, usage in value.items():
                    slot = merged.setdefault(
                        role, {"model": usage.get("model", ""), **dict.fromkeys(_USAGE_KEYS, 0)}
                    )
                    for usage_key in _USAGE_KEYS:
                        slot[usage_key] += int(usage.get(usage_key, 0))
            else:
                meta[key] = value
    return DepositResult(
        n_records=sum(r.n_records for r in results),
        record_ids=tuple(i for r in results for i in r.record_ids),
        model_calls=sum(r.model_calls for r in results),
        meta=meta,
    )


def parse_question_date(value: Any, zone: tzinfo = UTC) -> datetime | None:
    """N34: LongMemEval's ``question_date`` ("2023/05/30 (Tue) 23:40") in ``zone`` (default
    UTC, the zone the turn stamps are read in), else None."""
    import re

    if not value:
        return None
    m = re.match(
        r"\s*(\d{4})[/-](\d{1,2})[/-](\d{1,2})(?:\s*\(\w+\))?(?:[ T]+(\d{1,2}):(\d{2}))?",
        str(value),
    )
    if not m:
        # I8: a question date in an unknown format must not silently drop the anchor.
        logging.getLogger(__name__).warning("unparseable question_date %r: no as-of anchor", value)
        return None
    y, mo, d = int(m[1]), int(m[2]), int(m[3])
    hh, mm = int(m[4] or 23), int(m[5] or 59)
    return datetime(y, mo, d, hh, mm, tzinfo=zone)
