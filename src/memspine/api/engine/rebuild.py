"""Rebuild projections, change providers and report readiness."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Mapping
from typing import Any

from memspine.api.engine.state import EngineState
from memspine.api.engine.support import _graph_read_pinned
from memspine.exceptions import ConfigError, MemspineError
from memspine.memories.shared import shared_identity
from memspine.observability.logging import EVENT_REBUILD, get_logger
from memspine.providers.changes import ChangeCategory, ChangeStrategy, RevisionGuard, SqlChangeStore
from memspine.providers.control import EngineProviderChanges, ProviderChangeRuntime
from memspine.providers.engine_changes import build_engine_change_support
from memspine.providers.health import ProviderHealthReport, ProviderStatusService, ReadinessReport
from memspine.providers.recovery import CleanupQuiescenceGuard
from memspine.services.storage.graph_rebuild_port import (
    GraphRebuildQuiescenceGuard,
    GraphRebuildRecoveryRequest,
)
from memspine.services.storage.maintenance_admission import MaintenanceAdmissionGate
from memspine.services.storage.maintenance_port import (
    MaintenanceAdmissionToken,
    MaintenanceQuiescenceGuard,
    MaintenanceRecoveryRequest,
    validate_maintenance_recovery_proof,
)
from memspine.services.storage.provider_maintenance_sql import MaintenanceBusy
from memspine.store.replay import rebuild as replay_rebuild

_log = get_logger(__name__)


class RebuildPart(EngineState):
    """Rebuild projections, change providers and report readiness."""

    async def rebuild(self) -> dict[str, int]:
        """Rebuild every projector from seq 0 (D0.1). Raises off-window (D-45)."""
        storage = self._require_started()
        from memspine.services.graph.neo4j import Neo4jGraphStore

        if isinstance(self._graph, Neo4jGraphStore):
            from memspine.providers.graph_rebuild import (
                prepare_neo4j_rebuild,
                rebuild_neo4j_generation,
            )

            graph_projectors = [p for p in self._projectors if p.name == "graph"]
            if len(graph_projectors) != 1:
                raise ConfigError("Neo4j rebuild requires one active graph projector")
            prepared = await prepare_neo4j_rebuild(self)
            try:
                assert self._graph_gate is not None
                async with self._graph_gate.hold("mutation"):
                    counts = {
                        projector.name: await replay_rebuild(storage, projector)
                        for projector in self._projectors
                        if projector.name != "graph"
                    }
            except BaseException as primary:
                assert self._graph_routes is not None
                failed = dataclasses.replace(prepared, revision=2, state="failed")
                try:
                    await self._graph_routes.save_rebuild(failed, expected_revision=1)
                    await self._graph_routes.save_rebuild(
                        dataclasses.replace(failed, revision=3, state="target_cleaned"),
                        expected_revision=2,
                    )
                except BaseException as terminal_error:
                    primary.add_note(
                        "empty graph target terminalization was not proven: "
                        f"{type(terminal_error).__name__}"
                    )
                raise
            counts["graph"] = await rebuild_neo4j_generation(
                self, graph_projectors[0], prepared=prepared
            )
            storage = self._require_started()  # generation activation reopened the records client
        else:
            await storage.assert_full_event_history()
            maintenance = self._maintenance_gate
            if maintenance is None:
                raise ConfigError("in-place rebuild requires SQL records-side admission")
            async with maintenance.inplace() as coordinator:
                if self._graph_gate is None:
                    return await self._rebuild_inplace_owned(storage, maintenance, coordinator)
                async with self._graph_gate.hold("mutation"):
                    return await self._rebuild_inplace_owned(storage, maintenance, coordinator)
        await self._finish_rebuild(storage, counts)
        return counts

    async def _rebuild_inplace_owned(
        self,
        storage: Any,
        gate: MaintenanceAdmissionGate,
        coordinator: MaintenanceAdmissionToken,
    ) -> dict[str, int]:
        # A concurrent prune can change eligibility while admission drains.
        await storage.assert_full_event_history()
        while True:
            try:
                await gate.port.mark_destructive(coordinator)
                break
            except MaintenanceBusy:
                await asyncio.sleep(0.02)
        counts = {
            projector.name: await replay_rebuild(storage, projector)
            for projector in self._projectors
        }
        await self._finish_rebuild(storage, counts)
        return counts

    async def _finish_rebuild(self, storage: Any, counts: dict[str, int]) -> None:
        """Complete every derived and privacy cleanup before admission reopens."""
        if self._semantic is not None:
            self._semantic.invalidate_index()  # LSH state rebuilt from fresh rows
        # Replay re-deletes forgotten rows, and the pre-rebuild table lives on in
        # older versions: purge both, as the hard forget did (M7).
        purge = getattr(self._vector, "purge_deleted", None)
        if callable(purge):
            await purge()
        self._passive_sessions.clear()  # #53: passive flags were replayed
        if self._graph is not None:
            # F-16f G1: the replay re-feeds erasure-hidden dependants (their WRITE events stay in
            # the log until re-derivation); drop every lost id from the graph again, as the
            # erasure's graph purge step did (it applied to the removed Neo4j mirror before).
            lost = self.__dict__.get("_erasure_state")
            if lost is not None and lost.lost:
                for rid in lost.lost:
                    await self._graph.delete_node(rid)
                if self._entity_index is not None:  # RM-130: their entity links go too
                    for ns in await storage.list_namespaces():
                        await self._entity_index.purge_records(ns, lost.lost)
        await shared_identity.cleanup_invalid_assertions(self)
        _log.info(EVENT_REBUILD, counts=counts)

    async def recover_inplace_rebuild(
        self,
        request: MaintenanceRecoveryRequest,
        *,
        quiescence_guard: MaintenanceQuiescenceGuard,
    ) -> dict[str, int]:
        """Replay an interrupted in-place rebuild after exact quiescence proof.

        The request's operation id is the prior maintenance owner nonce, and
        its expected epoch/revision come from the durable maintenance row.
        An unstarted Engine is mandatory so its own workers cannot be the
        abandoned coordinator. The proof is checked again in the SQL CAS.
        """
        if self._started:
            raise ConfigError("in-place rebuild recovery requires an unstarted Engine")
        proof = await quiescence_guard.prove_quiescence(request)
        validate_maintenance_recovery_proof(request, proof)
        self.__dict__["_pending_inplace_recovery"] = True
        try:
            await self.start()
            maintenance = self._maintenance_gate
            if maintenance is None:
                raise ConfigError("in-place recovery requires SQL records-side admission")
            if request.deployment_id != maintenance.deployment_id:
                raise ConfigError("in-place recovery request belongs to another deployment")
            storage = self._require_started()
            async with maintenance.inplace((request, proof)) as coordinator:
                if self._graph_gate is None:
                    counts = await self._rebuild_inplace_owned(storage, maintenance, coordinator)
                else:
                    async with self._graph_gate.hold("mutation"):
                        counts = await self._rebuild_inplace_owned(
                            storage, maintenance, coordinator
                        )
        except BaseException:
            # A failed proof or replay never leaves a partially initialized
            # Engine serving a destructive projection.
            await self.stop()
            raise
        finally:
            self.__dict__.pop("_pending_inplace_recovery", None)
        # Install normal workers only after the replay has reopened admission.
        await self.stop()
        await self.start()
        return counts

    async def recover_graph_rebuild(
        self,
        request: GraphRebuildRecoveryRequest,
        *,
        quiescence_guard: GraphRebuildQuiescenceGuard,
    ) -> dict[str, int]:
        """Prove an interrupted coordinator stopped, then complete public rebuild.

        A pre-cutover operation is terminalized, its private copy cleaned, and
        replay starts afresh into a new generation.  A committed target is only
        reopened and cleaned; the old source is never reactivated.
        """
        if self._started:
            raise ConfigError("graph rebuild recovery requires an unstarted Engine")
        self._pending_graph_recovery = (request, quiescence_guard)
        self._graph_recovery_receipt = None
        try:
            await self.start()
        finally:
            self._pending_graph_recovery = None
        receipt = self._graph_recovery_receipt
        if receipt is None:
            raise ConfigError("graph recovery did not persist a receipt")
        from memspine.providers.graph_rebuild import cleanup_retained_neo4j

        await cleanup_retained_neo4j(self, required=True)
        if receipt.target_already_active:
            route = self._graph_route
            if route is None:
                raise ConfigError("committed graph recovery route changed before reopen")
            if route.proof_id != request.operation_id:
                assert self._graph_routes is not None
                continuation = await self._graph_routes.get_rebuild(route.proof_id)
                if (
                    continuation is None
                    or continuation.recovery_parent_operation_id != request.operation_id
                    or continuation.target != route
                    or continuation.state not in {"active", "cleaned"}
                ):
                    raise ConfigError("committed graph recovery continuation is not selected")
            return {"graph": route.checkpoint_seq}
        self._recovery_parent_operation_id = request.operation_id
        try:
            return await self.rebuild()
        finally:
            self._recovery_parent_operation_id = None

    def _provider_status_service(self) -> ProviderStatusService:
        self._require_started()
        assert self._resolved is not None
        service = ProviderStatusService(
            health_timeout_s=self._resolved.config.runtime.provider_services.health_timeout_s
        )
        for logical_id, result in self._provider_results.items():
            service.register_build_result(
                result,
                required=result.provider.category
                in {"storage", "vector", "graph", "lexical", "cache"},
                logical_id=logical_id,
            )
        return service

    async def provider_health(self) -> ProviderHealthReport:
        """Run bounded, read-only infrastructure probes; never call a paid model."""
        return await self._provider_status_service().health()

    def provider_changes(
        self,
        *,
        revision_guard: RevisionGuard | None = None,
        strategies: Mapping[tuple[ChangeCategory, str], ChangeStrategy] | None = None,
        plan_ttl_s: float | None = None,
        cleanup_quiescence_guard: CleanupQuiescenceGuard | None = None,
    ) -> EngineProviderChanges:
        """Construct explicit administrative change control over this deployment.

        Supply verified category strategies and revision/config sources. This
        call performs no migration, model probe or destructive cleanup.
        """
        self._require_started()
        runtime = self._provider_change_runtime
        supplied = (revision_guard is not None, strategies is not None, plan_ttl_s is not None)
        if any(supplied) and not all(supplied):
            raise ConfigError(
                "provider_changes requires all of revision_guard, strategies, and plan_ttl_s"
            )
        if not any(supplied):
            if runtime is None:
                raise ConfigError(
                    "provider_changes requires revision_guard, strategies, and plan_ttl_s "
                    "or Engine(provider_change_runtime=...)"
                )
            revision_guard = runtime.revision_guard
            strategies = runtime.strategies
            plan_ttl_s = runtime.plan_ttl_s
            cleanup_quiescence_guard = cleanup_quiescence_guard or runtime.cleanup_quiescence_guard
        assert revision_guard is not None and strategies is not None and plan_ttl_s is not None
        if (
            runtime is not None
            and revision_guard is runtime.revision_guard
            and strategies == runtime.strategies
            and plan_ttl_s == runtime.plan_ttl_s
            and cleanup_quiescence_guard is runtime.cleanup_quiescence_guard
            and self._provider_changes_controller is not None
        ):
            return self._provider_changes_controller
        controller = self._build_provider_changes_controller(
            ProviderChangeRuntime(
                revision_guard=revision_guard,
                strategies=strategies,
                plan_ttl_s=plan_ttl_s,
                cleanup_quiescence_guard=cleanup_quiescence_guard,
            )
        )
        if runtime is not None and revision_guard is runtime.revision_guard:
            self._provider_changes_controller = controller
        return controller

    def _build_provider_changes_controller(
        self, runtime: ProviderChangeRuntime
    ) -> EngineProviderChanges:
        self._require_started()
        if self._sql is None:
            raise ConfigError(
                "provider changes need a SQL records store: storage.records.provider "
                f"{self._config().storage.records.provider!r} keeps no change tables"
            )
        assert self._provider_owner_id is not None
        sql = self._sql

        def assert_active() -> None:
            self._require_started()
            if self._sql is not sql:
                raise MemspineError("provider change controller belongs to a previous Engine start")

        coordinator, _ = build_engine_change_support(
            sql=sql,
            revision_guard=runtime.revision_guard,
            strategies=runtime.strategies,
            plan_ttl_s=runtime.plan_ttl_s,
        )
        config = self._resolved.config if self._resolved is not None else None
        projections = config.runtime.service_switches.projections if config is not None else None
        return EngineProviderChanges(
            coordinator=coordinator,
            store=SqlChangeStore(sql.engine),
            deployment_id=self._provider_owner_id,
            assert_active=assert_active,
            cleanup_interval_s=(
                projections.cleanup_interval_s if projections is not None else None
            ),
            cleanup_batch_size=(projections.cleanup_batch_size if projections is not None else 50),
            cleanup_quiescence_guard=runtime.cleanup_quiescence_guard,
        )

    @_graph_read_pinned
    async def provider_catalog(self, *, probe_health: bool = False) -> list[dict[str, object]]:
        """Inspect registered and built services without exposing native settings.

        Each built logical service has its own row, including separate LLM
        roles. Infrastructure health checks are opt-in; no
        model quality calls or model downloads are performed.
        """
        from memspine.providers.inspection import inspect_providers, projection_diagnostics

        self._require_started()
        assert self._resolved is not None
        config = self._resolved.config
        configured: dict[str, str] = {}
        category_names = {
            "storage": config.storage.records.provider,
            "cache": config.storage.cache.provider,
            "vector": config.storage.vector.provider,
            "embedding": config.model.embedding.provider,
            "lexical": config.storage.lexical.provider,
        }
        for logical_id, result in self._provider_results.items():
            configured[logical_id] = category_names.get(
                result.provider.category, result.provider.name
            )
        configured["graph.primary"] = config.storage.graph.provider
        report = await self.readiness() if probe_health else None
        diagnostics = {}
        diagnostic_error = False
        try:
            assert self._provider_owner_id is not None
            if self._sql is not None:  # projection switch diagnostics live in SQL tables
                async with asyncio.timeout(config.runtime.provider_services.health_timeout_s):
                    diagnostics = await projection_diagnostics(self._sql, self._provider_owner_id)
        except Exception:
            diagnostic_error = True
        rows = inspect_providers(
            results=self._provider_results,
            resource_states={}
            if self._provider_resources is None
            else self._provider_resources.states,
            configured=configured,
            health=None if report is None else report.health,
            projector_catchup=None if report is None else report.projector_catchup,
            projections=diagnostics,
        )
        if diagnostic_error:
            for row in rows:
                if row["logical_service_id"] and row["category"] in {"vector", "lexical", "graph"}:
                    row["sanitized_error_code"] = "PROVIDER_INSPECTION_FAILED"
        return rows

    @_graph_read_pinned
    async def readiness(self) -> ReadinessReport:
        """Require responsive infrastructure and caught-up selected projections."""
        storage = self._require_started()
        assert self._resolved is not None
        catchup: dict[str, bool] = {}
        for projector in self._projectors:
            try:
                async with asyncio.timeout(
                    self._resolved.config.runtime.provider_services.health_timeout_s
                ):
                    offset = await storage.get_offset(projector.name)
                    catchup[projector.name] = not await storage.read_events(
                        after_seq=offset, limit=1
                    )
            except Exception:
                catchup[projector.name] = False
        report = await self._provider_status_service().readiness(projector_catchup=catchup)
        return dataclasses.replace(report, warm=self.warm_state())  # RM-74
