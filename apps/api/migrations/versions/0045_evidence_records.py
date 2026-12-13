"""The evidence ledger (INPROOM-299 / story INPROOM-45, agreed 2026-12-13).

One append-only chain per external mutation (today a tool write, chained by its effect key
`write:<proposal id>:<tool>`): one row per step (proposal, approval, sent, result, settled), each carrying the
SHA-256 of the previous row of its chain and its own. The application role may only insert and read, under
forced row-level security, so a written row stays as it was; deletion comes with retention (INPROOM-301).

Revision ID: 0045_evidence_records
Revises: 0044_tool_writes
Create Date: 2026-12-13
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0045_evidence_records"
down_revision = "0044_tool_writes"
branch_labels = None
depends_on = None

APP_ROLE = "inproom_app"
KINDS = "kind IN ('proposal','approval','sent','result','settled')"


def upgrade() -> None:
    op.create_table(
        "evidence_records",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("project_id", UUID(as_uuid=True), nullable=False),
        sa.Column("chain", sa.Text, nullable=False),
        sa.Column("instance_id", UUID(as_uuid=True), nullable=False),  # no FK: evidence outlives instances
        sa.Column("seq", sa.Integer, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("actor", JSONB, nullable=False),
        sa.Column("payload", JSONB, nullable=False),
        sa.Column("prev_sha256", sa.Text, nullable=False),
        sa.Column("sha256", sa.Text, nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", "chain", "seq", name="uq_evidence_records_seq"),
        sa.CheckConstraint("seq >= 1", name="ck_evidence_records_seq"),
        sa.CheckConstraint(KINDS, name="ck_evidence_records_kind"),
        sa.CheckConstraint("prev_sha256 ~ '^[0-9a-f]{64}$'", name="ck_evidence_records_prev"),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_evidence_records_sha256"),
    )
    op.create_index(
        "ix_evidence_records_project", "evidence_records", ["tenant_id", "project_id", "recorded_at"]
    )
    op.create_index("ix_evidence_records_instance", "evidence_records", ["tenant_id", "instance_id"])
    op.execute(f"GRANT SELECT, INSERT ON evidence_records TO {APP_ROLE}")
    op.execute("ALTER TABLE evidence_records ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE evidence_records FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON evidence_records "
        "USING (tenant_id = current_tenant()) WITH CHECK (tenant_id = current_tenant())"
    )


def downgrade() -> None:
    op.execute(f"REVOKE ALL ON evidence_records FROM {APP_ROLE}")
    op.drop_table("evidence_records")
