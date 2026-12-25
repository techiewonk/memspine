"""Helpers of the Engine facade: ledgers, admission decorators and namespace locks."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from functools import wraps
from typing import TYPE_CHECKING, Any, Concatenate, Literal, TypeVar, cast

from sqlalchemy import Engine as SyncSqlEngine

from memspine.config.schema import MemspineConfig
from memspine.economy import ledger as _economy_ledger
from memspine.exceptions import ConfigError
from memspine.observability.logging import get_logger
from memspine.runtime.container import derived_base
from memspine.store.semantic_cap import SemanticCapAcceptance

if TYPE_CHECKING:
    from memspine.api.engine.state import EngineState

_log = get_logger(__name__)


class _EngineTeardownError(RuntimeError):
    """Sanitized summary of cleanup steps that did not complete."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


#: R02 / I75 v2: legs that vote from the same evidence form one *source family*. A leg that
#: replays or re-filters another leg's order (the perspective leg replays the vector order by
#: subject) is not an independent vote; keyword legs and temporal legs are separate evidence.
#: The leg -> family table is the typed ``read_legs`` registry (memspine.read.registry).


_T = TypeVar("_T")


#: Services the Phase-0 engine always constructs (core install, D-03).
_CORE_SERVICES = frozenset({"storage", "secrets"})


def _build_cost_ledger(
    config: MemspineConfig, sql_engine: SyncSqlEngine | None = None
) -> _economy_ledger.WriteCostLedger:
    """W2-12: the cost ledger, with the optional budget (which needs the durable outbox, since
    paused work is kept there, marked underived)."""
    spec = config.economy.budget
    # FU-SLEEP (economy.ledger_persist); None = in-process
    store = _build_ledger_store(config, sql_engine)
    if spec is None:
        return _economy_ledger.WriteCostLedger(store=store)
    if not config.workers.outbox:
        raise ConfigError(
            "economy.budget pauses derivation by parking the work in the outbox: "
            "set workers.outbox: true (or remove economy.budget)"
        )
    return _economy_ledger.WriteCostLedger(
        budget=_economy_ledger.Budget(
            max_calls=spec.max_calls, max_tokens=spec.max_tokens, period_s=spec.period_s
        ),
        store=store,
    )


def _build_ledger_store(
    config: MemspineConfig, sql_engine: SyncSqlEngine | None
) -> _economy_ledger.LedgerStore | None:
    """FU-SLEEP (``economy.ledger_persist``): the ledger rows, in the ``cost_entry`` table of the
    storage database (RM-111 WP5: encrypted with it on SQLite, shared on Postgres; ``sql_engine``
    is its sync engine). None when the flag is off, or when there is no durable database to keep
    them in (``:memory:`` storage: logged)."""
    if not config.economy.ledger_persist:
        return None
    if sql_engine is None:
        _log.warning(
            "ledger_persist.in_memory",
            detail="no durable storage database: the cost ledger is not persisted",
        )
        return None
    return _economy_ledger.LedgerStore(sql_engine)


def _seam_target(config: MemspineConfig, engine_token: str) -> dict[str, str]:
    """RM-75: the storage identity a per-store seam (cost / ops ledger) is shared under. An
    in-memory store is unique per EngineState, so its seams are too."""
    base = derived_base(config)
    return {"engine": engine_token} if base == ":memory:" else {"base": base}


def _graph_read_pinned[E: EngineState, **P, R](
    fn: Callable[Concatenate[E, P], Awaitable[R]],
) -> Callable[Concatenate[E, P], Coroutine[Any, Any, R]]:
    """Keep a single generation pinned across a public read and nested effects."""

    @wraps(fn)
    async def wrapped(engine: E, *args: P.args, **kwargs: P.kwargs) -> R:
        async with engine._operation_hold("read"):
            return await fn(engine, *args, **kwargs)

    return cast("Callable[Concatenate[E, P], Coroutine[Any, Any, R]]", wrapped)


def _graph_mutation_pinned[E: EngineState, **P, R](
    fn: Callable[Concatenate[E, P], Awaitable[R]],
) -> Callable[Concatenate[E, P], Coroutine[Any, Any, R]]:
    """Admit a public writer before it can take namespace or intake locks."""

    @wraps(fn)
    async def wrapped(engine: E, *args: P.args, **kwargs: P.kwargs) -> R:
        async with engine._operation_hold("mutation"):
            return await fn(engine, *args, **kwargs)

    return cast("Callable[Concatenate[E, P], Coroutine[Any, Any, R]]", wrapped)


def _hard_forget_pinned[E: EngineState, **P, R](
    fn: Callable[Concatenate[E, P], Awaitable[R]],
) -> Callable[Concatenate[E, P], Coroutine[Any, Any, R]]:
    """Checkpoint the final holder DELETE after hard-erasure compaction."""

    @wraps(fn)
    async def wrapped(engine: E, *args: P.args, **kwargs: P.kwargs) -> R:
        async with engine._operation_hold("mutation"):
            result = await fn(engine, *args, **kwargs)
        hard = kwargs.get("hard", args[2] if len(args) > 2 else False)
        if hard and engine._sql is not None:
            if isinstance(result, SemanticCapAcceptance) and result.status == "stale":
                return result
            await engine._sql.checkpoint()
        return result

    return cast("Callable[Concatenate[E, P], Coroutine[Any, Any, R]]", wrapped)


class _AdmittedNamespaceLock(asyncio.Lock):
    """Admit direct worker writes before they can own a namespace lock."""

    def __init__(self, engine: EngineState) -> None:
        super().__init__()
        self._engine = engine
        self._admissions: dict[asyncio.Task[Any], Any] = {}

    async def __aenter__(self) -> None:
        admission = self._engine._operation_hold("mutation")
        await admission.__aenter__()
        try:
            await super().acquire()
        except BaseException:
            await admission.__aexit__(None, None, None)
            raise
        task = asyncio.current_task()
        assert task is not None
        self._admissions[task] = admission

    async def acquire(self) -> Literal[True]:
        raise RuntimeError("namespace lock requires async-with admission")

    def release(self) -> None:
        raise RuntimeError("namespace lock requires async-with admission")

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        task = asyncio.current_task()
        assert task is not None
        admission = self._admissions.pop(task)
        super().release()
        await admission.__aexit__(exc_type, exc, tb)


class _AdmittedNamespaceLocks(dict[str, asyncio.Lock]):
    def __init__(self, engine: EngineState) -> None:
        super().__init__()
        self._engine = engine

    def setdefault(self, key: str, default: asyncio.Lock | None = None) -> asyncio.Lock:
        if key not in self:
            self[key] = _AdmittedNamespaceLock(self._engine)
        return self[key]

    def __setitem__(self, key: str, value: asyncio.Lock) -> None:
        if not isinstance(value, _AdmittedNamespaceLock) or value._engine is not self._engine:
            raise RuntimeError("namespace locks must preserve graph admission")
        super().__setitem__(key, value)
