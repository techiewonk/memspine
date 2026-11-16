"""RM-165 current-format graph route schema guard.

The first development cycle creates a complete baseline at 0001. This head
revision rejects older development stores without adopting or relabeling their
bindings; operators recreate those stores from the event/source inputs.
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import inspect, select

from memspine.services.storage.sqlite.schema import provider_projector_bindings

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    inspector = inspect(connection)
    required = {
        "provider_graph_admission",
        "provider_graph_holders",
        "provider_graph_rebuilds",
    }
    existing = set(inspector.get_table_names())
    binding_columns = {
        column["name"] for column in inspector.get_columns("provider_projector_bindings")
    }
    if not required <= existing or "route_certificate" not in binding_columns:
        raise RuntimeError(
            "RM-165 requires the current complete records schema; this older development "
            "store cannot be upgraded in place. Preserve it, then create a fresh records "
            "store from authoritative event/source inputs."
        )
    graph_bindings = connection.execute(
        select(provider_projector_bindings.c.route_certificate).where(
            provider_projector_bindings.c.projector_name == "graph"
        )
    )
    if any(row.route_certificate is None for row in graph_bindings):
        raise RuntimeError(
            "RM-165 refuses a graph binding without a current route certificate; "
            "preserve this development store and recreate it in the current format."
        )


def downgrade() -> None:
    raise RuntimeError("RM-165 route certificates cannot be downgraded safely")
