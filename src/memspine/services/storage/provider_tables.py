"""Provider management tables in the authoritative SQL schema."""

from __future__ import annotations

from sqlalchemy import JSON, Column, Integer, String, Table

from memspine.services.storage.sqlite.schema import metadata as provider_metadata

__all__ = ["provider_metadata"]

_plans = Table(
    "provider_change_plans",
    provider_metadata,
    Column("plan_id", String(128), primary_key=True),
    Column("deployment_id", String(256), nullable=False, index=True),
    Column("payload", JSON, nullable=False),
)

_operations = Table(
    "provider_change_operations",
    provider_metadata,
    Column("operation_id", String(128), primary_key=True),
    Column("plan_id", String(128), nullable=False, unique=True),
    Column("deployment_id", String(256), nullable=False, index=True),
    Column("status", String(32), nullable=False),
    Column("operation_revision", Integer, nullable=False),
    Column("fence_epoch", Integer, nullable=False),
    Column("payload", JSON, nullable=False),
)

_fences = Table(
    "provider_change_fences",
    provider_metadata,
    Column("deployment_id", String(256), primary_key=True),
    Column("epoch", Integer, nullable=False),
    Column("active_operation_id", String(128)),
)

_cleanup_fence_recoveries = Table(
    "provider_cleanup_fence_recoveries",
    provider_metadata,
    Column("recovery_id", String(128), primary_key=True),
    Column("deployment_id", String(256), nullable=False, index=True),
    Column("operation_id", String(128), nullable=False, index=True),
    Column("proof_id", String(128), nullable=False, unique=True),
    Column("recovered_at", String(64), nullable=False),
    Column("payload", JSON, nullable=False),
)

_generation_rows = Table(
    "provider_projection_generations",
    provider_metadata,
    Column("deployment_id", String(256), primary_key=True),
    Column("logical_service_id", String(256), primary_key=True),
    Column("generation_id", String(256), primary_key=True),
    Column("status", String(32), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("payload", JSON, nullable=False),
)

_switch_rows = Table(
    "provider_projection_switches",
    provider_metadata,
    Column("switch_id", String(128), primary_key=True),
    Column("deployment_id", String(256), nullable=False, index=True),
    Column("status", String(32), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("payload", JSON, nullable=False),
)

# RM-165: one durable admission state for the deployed graph generation.  The
# actual route certificate lives in provider_projector_bindings, not here.
_graph_admission = Table(
    "provider_graph_admission",
    provider_metadata,
    Column("deployment_id", String(256), primary_key=True),
    Column("generation_id", String(128), nullable=False),
    Column("epoch", Integer, nullable=False),
    Column("state", String(16), nullable=False),
    Column("operation_id", String(128)),
    Column("revision", Integer, nullable=False),
)

_graph_holders = Table(
    "provider_graph_holders",
    provider_metadata,
    Column("holder_id", String(128), primary_key=True),
    Column("owner_nonce", String(128), nullable=False),
    Column("deployment_id", String(256), nullable=False, index=True),
    Column("generation_id", String(128), nullable=False),
    Column("epoch", Integer, nullable=False),
    Column("kind", String(16), nullable=False),
    Column("operation_id", String(128)),
    Column("created_at", String(64), nullable=False),
)

_graph_rebuilds = Table(
    "provider_graph_rebuilds",
    provider_metadata,
    Column("operation_id", String(128), primary_key=True),
    Column("deployment_id", String(256), nullable=False, index=True),
    Column("schema_version", Integer, nullable=False),
    Column("revision", Integer, nullable=False),
    Column("state", String(32), nullable=False),
    Column("payload", JSON, nullable=False),
)

# An in-place projector rebuild destroys the selected projection.  This fence
# is separate from graph generation draining, which still permits source reads.
_inplace_rebuild = Table(
    "provider_inplace_rebuild",
    provider_metadata,
    Column("deployment_id", String(256), primary_key=True),
    Column("owner_nonce", String(128)),
    Column("epoch", Integer, nullable=False),
    Column("revision", Integer, nullable=False),
    Column("state", String(16), nullable=False),
)

_maintenance_holders = Table(
    "provider_maintenance_holders",
    provider_metadata,
    Column("holder_id", String(128), primary_key=True),
    Column("deployment_id", String(256), nullable=False, index=True),
    Column("owner_nonce", String(128), nullable=False),
    Column("epoch", Integer, nullable=False),
    Column("kind", String(16), nullable=False),
    Column("operation_id", String(128)),
    Column("created_at", String(64), nullable=False),
)
