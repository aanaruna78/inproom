"""Tenant process definitions (INPROOM-274 / story INPROOM-41).

Revision ID: 0038_process_definitions
Revises: 0037_embedding_keys
Create Date: 2026-12-03

One row per published version of a tenant's process. Immutable: the application role may insert and read,
never update or delete. Built-in packages (sdlc, stlc) live in the repository, not here. Forced RLS.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0038_process_definitions"
down_revision = "0037_embedding_keys"
branch_labels = None
depends_on = None

APP_ROLE = "inproom_app"


def upgrade() -> None:
    op.create_table(
        "process_definitions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("key", sa.Text, nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("source", sa.Text, nullable=False),
        sa.Column("format", sa.Text, nullable=False),
        sa.Column("definition", JSONB, nullable=False),
        sa.Column("sha256", sa.Text, nullable=False),
        sa.Column("published_by", sa.Text, nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("tenant_id", "key", "version", name="uq_process_definitions_version"),
        sa.CheckConstraint("version >= 1", name="ck_process_definitions_version"),
        sa.CheckConstraint("format IN ('yaml','json')", name="ck_process_definitions_format"),
    )
    op.execute(f"GRANT SELECT, INSERT ON process_definitions TO {APP_ROLE}")
    op.execute("ALTER TABLE process_definitions ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE process_definitions FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON process_definitions "
        "USING (tenant_id = current_tenant()) WITH CHECK (tenant_id = current_tenant())"
    )


def downgrade() -> None:
    op.execute(f"REVOKE ALL ON process_definitions FROM {APP_ROLE}")
    op.drop_table("process_definitions")
