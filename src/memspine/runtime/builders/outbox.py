"""Builders of the task runner and the durable outbox."""

from __future__ import annotations

import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from memspine.config.schema import MemspineConfig
from memspine.exceptions import ConfigError
from memspine.providers.connectors import acquire
from memspine.providers.contracts import SqlAccess
from memspine.providers.lifecycle import ProviderLifecycleManager
from memspine.runtime.builders.providers import shared_build_context
from memspine.runtime.builders.types import Capabilities, OutboxHandle, Wiring, WiringHooks
from memspine.runtime.outbox import SqlJobStore
from memspine.runtime.outbox_port import OutboxStore
from memspine.runtime.runner import InlineRunner as OutboxRunner
from memspine.services.storage.records_port import RecordsStore
from memspine.workers.inline import InlineRunner
from memspine.workers.runner import TaskRunner


async def build_runner(
    config: MemspineConfig, hooks: WiringHooks, _caps: Capabilities, wiring: Wiring
) -> TaskRunner:
    if config.workers.runner == "inline":
        return InlineRunner()
    if config.workers.runner == "temporal":
        settings = config.workers.temporal
        if settings is None:
            raise ConfigError(
                "workers.temporal.deployment_id is required when workers.runner='temporal'"
            )
        if hooks.pipeline_ctx is None:
            raise ConfigError("workers.runner='temporal' needs the pipeline_ctx wiring hook")
        from memspine.workers.temporal_runner import TemporalRunner

        queue = settings.task_queue or f"memspine-pipelines-v1-{settings.deployment_id}"
        resonate = config.workers.resonate
        return TemporalRunner(
            deployment_id=settings.deployment_id,
            address=settings.address,
            namespace=settings.namespace,
            task_queue=queue,
            tls=settings.tls,
            api_key=settings.api_key.get_secret_value() if settings.api_key is not None else None,
            journal_path=resonate.journal_path,
            context_factory=hooks.pipeline_ctx,
            rpc_timeout_s=settings.rpc_timeout_s,
            activity_timeout_s=settings.activity_timeout_s,
            workflow_timeout_s=settings.workflow_timeout_s,
            max_concurrent_activities=settings.max_concurrent_activities,
            retry_max_attempts=settings.retry_max_attempts,
            max_result_bytes=settings.max_result_bytes,
            resonate_task_timeout_s=resonate.task_timeout_s,
            step_timeout_s=resonate.step_timeout_s,
            step_lease_s=resonate.step_lease_s,
            journal_busy_timeout_s=resonate.journal_busy_timeout_s,
            resonate_max_concurrent_tasks=resonate.max_concurrent_tasks,
        )
    if config.workers.runner == "taskiq":
        from memspine.clients.redis import RedisConnector, RedisSpec
        from memspine.workers.taskiq_runner import TaskiqRunner

        connector, _resource = await acquire(
            shared_build_context(config, wiring),
            RedisConnector,
            RedisSpec(config.workers.broker_url),
            resource_id="connector:workers:taskiq",
        )
        return TaskiqRunner(connector=connector)
    raise ConfigError(
        f"unknown workers.runner {config.workers.runner!r} (valid: inline, temporal, taskiq)"
    )


@dataclass
class _EngineOutbox:
    """The outbox pieces one Engine's runners share (ADR-079): one job store (one schema
    check) per outbox database and one taskiq broker, with a distinct task per runner."""

    store: OutboxStore
    brokers: dict[tuple[str, str | None], Any] = field(default_factory=dict)
    task_names: set[str] = field(default_factory=set)

    def task_name(self, label: str) -> str:
        from memspine.runtime.transport import TASK_NAME

        base = TASK_NAME if label == "windows" else f"{TASK_NAME}.{label}"
        name, n = base, 1
        while name in self.task_names:
            n += 1
            name = f"{base}.{n}"
        self.task_names.add(name)
        return name


#: Per Engine (its lifecycle manager), per outbox sync engine. Weak keys: a stopped Engine's
#: manager is dropped with its entry.
_ENGINE_OUTBOXES: weakref.WeakKeyDictionary[ProviderLifecycleManager, dict[Any, _EngineOutbox]] = (
    weakref.WeakKeyDictionary()
)


def _engine_outbox(
    resources: ProviderLifecycleManager, key: Any, factory: Callable[[], OutboxStore]
) -> _EngineOutbox:
    per_engine = _ENGINE_OUTBOXES.setdefault(resources, {})
    shared = per_engine.get(key)
    if shared is None:
        store = factory()
        if not isinstance(store, OutboxStore):
            raise ConfigError("records provider did not supply a durable outbox job book")
        shared = per_engine[key] = _EngineOutbox(store)
    return shared


def _engine_broker(
    resources: ProviderLifecycleManager, shared: _EngineOutbox, kind: Any, url: str | None
) -> Any:
    from memspine.runtime.transport import make_broker, shutdown_broker

    broker = shared.brokers.get((kind, url))
    if broker is None:
        broker = shared.brokers[(kind, url)] = make_broker(kind, url)

        async def close() -> None:
            await shutdown_broker(broker)

        resources.own(f"outbox:broker:{id(broker):x}", close)
    return broker


def make_outbox_runner(
    config: MemspineConfig,
    sql: SqlAccess | None,
    resources: ProviderLifecycleManager,
    commit_lock: Callable[[str], Any] | None = None,
    *,
    label: str = "windows",
    storage: RecordsStore | None = None,
) -> OutboxRunner:
    """Build an inline runner over the Engine's outbox store on the storage database.

    The sync SQLAlchemy engine is an owned lease from the storage provider, so
    runtime does not inspect or retain a vendor client. Every runner of one Engine shares
    one job store and (under the taskiq transport) one broker; ``label`` names the
    runner's broker task (``windows`` keeps the task the worker entry point consumes).
    """
    if sql is not None:
        lease = sql.sync_lease(resources, "outbox")
        parts = _engine_outbox(
            resources, lease.engine, lambda: SqlJobStore(lease.engine, close_engine=False)
        )
    else:
        factory = getattr(storage, "outbox_store", None)
        if storage is None or not callable(factory):
            raise ConfigError("workers.outbox requires a durable records outbox job book")
        parts = _engine_outbox(resources, storage, factory)
    runner: OutboxRunner
    if config.workers.runner == "temporal":
        if config.workers.transport != "inline":
            raise ConfigError("workers.runner='temporal' requires workers.transport='inline'")
        from memspine.runtime.temporal_outbox import TemporalOutboxRunner
        from memspine.workers.temporal_runner import _configuration_fingerprint

        settings = config.workers.temporal
        assert settings is not None  # validated by WorkersConfig
        runner = TemporalOutboxRunner(
            parts.store,
            commit_lock=commit_lock,
            deployment_id=settings.deployment_id,
            config_fingerprint=_configuration_fingerprint(config),
            activity_timeout_s=settings.activity_timeout_s,
            retry_max_attempts=settings.retry_max_attempts,
        )
    elif config.workers.transport == "taskiq":  # RT-01: the same outbox, ids sent over taskiq
        from memspine.runtime.transport import TransportRunner

        kind = config.workers.transport_broker
        runner = TransportRunner(
            parts.store,
            broker=_engine_broker(resources, parts, kind, config.workers.broker_url),
            local_drain=kind == "memory",
            commit_lock=commit_lock,
            task_name=parts.task_name(label),
        )
    else:
        runner = OutboxRunner(parts.store, commit_lock=commit_lock)
    if config.runtime.scheduler:  # RT-02: backpressure + SLO ledger + background priority
        from memspine.observability import bindings as _bindings
        from memspine.runtime import scheduler as _sched

        # the starting engine bound the scheduler of its own settings; a bare runner gets a
        # private policy
        shared: _sched.Scheduler = _bindings.resolve("scheduler", None) or _sched.Scheduler(
            config.runtime
        )
        runner.configure_scheduler(shared.backpressure, shared.ledger)
    return runner


def build_outbox(config: MemspineConfig, wiring: Wiring, _storage: RecordsStore) -> OutboxHandle:
    """Provider: the runner when ``workers.outbox`` is on (after storage, so the schema exists)."""
    if not config.workers.outbox:
        return OutboxHandle(None)
    return OutboxHandle(
        make_outbox_runner(config, wiring.sql, wiring.resources, label="outbox", storage=_storage)
    )
