"""Tenant model defaults, and the region of a model call (INPROOM-250 / story INPROOM-39).

Revision ID: 0032_model_regions
Revises: 0031_model_call_keys
Create Date: 2026-12-01
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, UUID

revision = "0032_model_regions"
down_revision = "0031_model_call_keys"
branch_labels = None
depends_on = None

APP_ROLE = "inproom_app"
TABLE = "tenant_model_defaults"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), primary_key=True),
        sa.Column("policy", sa.Text, nullable=False),
        sa.Column("regions", ARRAY(sa.Text), nullable=False, server_default=sa.text("'{}'::text[]")),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("updated_by", sa.Text, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "policy IN ('cloud_allowed','local_only')", name="ck_tenant_model_defaults_policy"
        ),
    )
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON {TABLE} TO {APP_ROLE}")
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} "
        "USING (tenant_id = current_tenant()) WITH CHECK (tenant_id = current_tenant())"
    )
    op.add_column("model_calls", sa.Column("region", sa.Text))


def downgrade() -> None:
    op.drop_column("model_calls", "region")
    op.execute(f"REVOKE ALL ON {TABLE} FROM {APP_ROLE}")
    op.drop_table(TABLE)
