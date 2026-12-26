"""Entity merges, aliases and shared identity."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from memspine.api import ops_identity
from memspine.api.engine.state import EngineState
from memspine.api.engine.support import _graph_mutation_pinned, _graph_read_pinned
from memspine.exceptions import MissingServiceError
from memspine.memories.shared import shared_identity
from memspine.read.pipeline import scope_guard
from memspine.schemas.durable.common import SourceRef
from memspine.store.records import MemoryRecord
from memspine.store.scope import validate_namespace
from memspine.trust.privacy import current_principal, read_scope


class IdentityPart(EngineState):
    """Entity merges, aliases and shared identity."""

    # ── associative verbs (P6: M13.6 / D-40 / ADR-015) ───────────────────────

    async def _authorize_identity_change(self, namespace: str, verb: str) -> None:
        """Check the current viewer while the identity marker's namespace lock is held."""
        if current_principal() is None and scope_guard.viewer_required(self):
            scope_guard.invalidate_multi_party_cache(self, namespace)
        if (
            current_principal() is None
            and scope_guard.viewer_required(self)
            and await scope_guard.is_multi_party(self, namespace)
        ):
            raise scope_guard.refuse(verb, namespace, "viewer_required")

    @_graph_mutation_pinned
    async def merge_entities(
        self,
        keep: str,
        absorb: str,
        evidence: Sequence[str],
        namespace: str = "default",
        *,
        actor: str = "user",
    ) -> None:
        """Merge two namespace-owned entities with live cited evidence (ADR-089)."""
        self._require_started()
        ns = validate_namespace(namespace)
        if self._associative is None or self._entity_index is None:
            raise MissingServiceError(
                "associative entity identity",
                hint="enable memories.associative with policies.entity_nodes: true",
            )
        await self._associative.merge_entities(
            ns,
            keep,
            absorb,
            evidence,
            actor=actor,
            authorize=lambda: self._authorize_identity_change(ns, "merge_entities"),
        )

    @_graph_mutation_pinned
    async def merge_shared_entities(
        self,
        keep: str,
        absorb: str,
        *,
        grantee_namespace: str,
        grant: SourceRef,
        evidence: Sequence[SourceRef],
        actor: str = "user",
    ) -> shared_identity.SharedIdentityBinding:
        """Bind a foreign owner entity in the grantee view using cited identity evidence."""
        self._require_started()
        ns = validate_namespace(grantee_namespace)
        if self._associative is None or self._entity_index is None or self._shared is None:
            raise MissingServiceError(
                "shared associative entity identity",
                hint="enable shared and associative with policies.entity_nodes: true",
            )
        try:
            with shared_identity.defer_cleanup():
                async with self._namespace_lock(ns):
                    await self._authorize_identity_change(ns, "merge_shared_entities")
                    return await shared_identity.create_binding(
                        self,
                        keep=keep,
                        absorb=absorb,
                        grantee_namespace=ns,
                        grant=grant,
                        evidence=evidence,
                        actor=actor,
                    )
        finally:
            await shared_identity.cleanup_invalid_assertions(self)

    @_graph_mutation_pinned
    async def assert_shared_identity(
        self,
        keep: str,
        absorb: str,
        *,
        grantee_namespace: str,
        grant: SourceRef,
        source_evidence: Sequence[SourceRef],
        actor: str = "user",
    ) -> MemoryRecord:
        """Record an explicit cited assertion over two qualified owned identities."""
        self._require_started()
        ns = validate_namespace(grantee_namespace)
        if self._associative is None or self._entity_index is None or self._shared is None:
            raise MissingServiceError(
                "shared associative entity identity",
                hint="enable shared and associative with policies.entity_nodes: true",
            )
        try:
            with shared_identity.defer_cleanup():
                async with self._namespace_lock(ns):
                    await self._authorize_identity_change(ns, "assert_shared_identity")
                    return await shared_identity.create_assertion(
                        self,
                        keep=keep,
                        absorb=absorb,
                        grantee_namespace=ns,
                        grant=grant,
                        source_evidence=source_evidence,
                        actor=actor,
                    )
        finally:
            await shared_identity.cleanup_invalid_assertions(self)

    @_graph_read_pinned
    async def shared_identity_bindings(
        self,
        namespace: str = "default",
        *,
        known_at: datetime | None = None,
        purpose: str | None = None,
    ) -> list[shared_identity.SharedIdentityBinding]:
        """Current authorized identity paths in this grantee view at known time."""
        self._require_started()
        ns = validate_namespace(namespace)
        await self._authorize_identity_change(ns, "shared_identity_bindings")
        with read_scope(purpose):
            return await shared_identity.visible_bindings(self, ns, known_at=known_at)

    @_graph_read_pinned
    @scope_guard.viewer_guarded("shared_entity_records")
    async def shared_entity_records(
        self,
        entity_id: str,
        namespace: str = "default",
        *,
        known_at: datetime | None = None,
        purpose: str | None = None,
    ) -> list[MemoryRecord]:
        """Read one unified grantee identity view over live owned source records."""
        self._require_started()
        ns = validate_namespace(namespace)
        await self._authorize_identity_change(ns, "shared_entity_records")
        with read_scope(purpose) as outer:
            records = await ops_identity.entity_records(self, entity_id, ns, known_at=known_at)
            if outer:
                await self._audit_read(
                    "shared_entity_records", ns, [record.record_id for record in records]
                )
        return records

    @_graph_mutation_pinned
    async def add_entity_alias(
        self,
        entity: str,
        alias: str,
        evidence: Sequence[str],
        namespace: str = "default",
        *,
        actor: str = "user",
    ) -> None:
        """Add an evidence-bound alias to a namespace-owned entity (ADR-089)."""
        self._require_started()
        ns = validate_namespace(namespace)
        if self._associative is None or self._entity_index is None:
            raise MissingServiceError(
                "associative entity identity",
                hint="enable memories.associative with policies.entity_nodes: true",
            )
        await self._associative.add_entity_alias(
            ns,
            entity,
            alias,
            evidence,
            actor=actor,
            authorize=lambda: self._authorize_identity_change(ns, "add_entity_alias"),
        )
