"""Durable exclusive fence for destructive in-place projection rebuilds."""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing = set(inspector.get_table_names())
    if "provider_inplace_rebuild" in existing:
        columns = {column["name"] for column in inspector.get_columns("provider_inplace_rebuild")}
        if columns != {"deployment_id", "owner_nonce", "epoch", "revision", "state"}:
            raise RuntimeError("in-place rebuild fence has a non-current schema")
    else:
        op.create_table(
            "provider_inplace_rebuild",
            sa.Column("deployment_id", sa.String(256), primary_key=True),
            sa.Column("owner_nonce", sa.String(128)),
            sa.Column("epoch", sa.Integer(), nullable=False),
            sa.Column("revision", sa.Integer(), nullable=False),
            sa.Column("state", sa.String(16), nullable=False),
        )
    if "provider_maintenance_holders" in existing:
        columns = {
            column["name"] for column in inspector.get_columns("provider_maintenance_holders")
        }
        if columns != {
            "holder_id",
            "deployment_id",
            "owner_nonce",
            "epoch",
            "kind",
            "operation_id",
            "created_at",
        }:
            raise RuntimeError("maintenance holder table has a non-current schema")
    else:
        op.create_table(
            "provider_maintenance_holders",
            sa.Column("holder_id", sa.String(128), primary_key=True),
            sa.Column("deployment_id", sa.String(256), nullable=False, index=True),
            sa.Column("owner_nonce", sa.String(128), nullable=False),
            sa.Column("epoch", sa.Integer(), nullable=False),
            sa.Column("kind", sa.String(16), nullable=False),
            sa.Column("operation_id", sa.String(128)),
            sa.Column("created_at", sa.String(64), nullable=False),
        )


def downgrade() -> None:
    raise RuntimeError("an in-place rebuild fence cannot be downgraded safely")
