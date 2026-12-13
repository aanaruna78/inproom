"""Proposals (INPROOM-285 / story INPROOM-43).

Revision ID: 0041_process_proposals
Revises: 0040_process_timers
Create Date: 2026-12-13

- process_proposals: what an approval stage approves. One immutable version per submission (1, 2, 3... per
  stage entry), with its sources pinned to exact revisions and a SHA-256 of its canonical content. Insert and
  read only: revising a proposal adds a version.
Votes are bound to proposals in 0042 (INPROOM-286).
Tenant-scoped with forced RLS.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0041_process_proposals"
down_revision = "0040_process_timers"
branch_labels = None
depends_on = None

APP_ROLE = "inproom_app"


def upgrade() -> None:
    op.create_table(
        "process_proposals",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("instance_id", UUID(as_uuid=True), sa.ForeignKey("process_instances.id"), nullable=False),
        sa.Column("entry", sa.Integer, nullable=False),
        sa.Column("stage", sa.Text, nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("summary", sa.Text, nullable=False),
        sa.Column("body", JSONB, nullable=False),
        sa.Column("target", JSONB),
        sa.Column("sources", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("sha256", sa.Text, nullable=False),
        sa.Column("proposer", sa.Text, nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("instance_id", "entry", "version", name="uq_process_proposals_version"),
        sa.CheckConstraint("version >= 1", name="ck_process_proposals_version"),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_process_proposals_sha256"),
    )
    op.create_index("ix_process_proposals_instance", "process_proposals", ["instance_id", "entry", "version"])
    op.execute(f"GRANT SELECT, INSERT ON process_proposals TO {APP_ROLE}")
    op.execute("ALTER TABLE process_proposals ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE process_proposals FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON process_proposals "
        "USING (tenant_id = current_tenant()) WITH CHECK (tenant_id = current_tenant())"
    )


def downgrade() -> None:
    op.execute("REVOKE ALL ON process_proposals FROM inproom_app")
    op.drop_table("process_proposals")
