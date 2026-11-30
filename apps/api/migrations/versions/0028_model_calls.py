"""The model call ledger (INPROOM-236 / story INPROOM-37).

Revision ID: 0028_model_calls
Revises: 0027_memory_snapshots
Create Date: 2026-11-30

`model_calls`: one row per attempt of a model call. Metadata and hashes only: no prompt and no answer text.
Append-only for the application role, like audit_events. Forced RLS.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0028_model_calls"
down_revision = "0027_memory_snapshots"
branch_labels = None
depends_on = None

APP_ROLE = "inproom_app"


def upgrade() -> None:
    op.create_table(
        "model_calls",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", UUID(as_uuid=True), nullable=False),
        sa.Column("call_id", UUID(as_uuid=True), nullable=False),
        sa.Column("attempt", sa.Integer, nullable=False),
        sa.Column("task", sa.Text, nullable=False),
        sa.Column("prompt_version", sa.Text, nullable=False),
        sa.Column("model_name", sa.Text, nullable=False),
        sa.Column("adapter", sa.Text, nullable=False),
        sa.Column("location", sa.Text, nullable=False),
        sa.Column("model_requested", sa.Text, nullable=False),
        sa.Column("model_reported", sa.Text),
        sa.Column("provider_request_id", sa.Text),
        sa.Column("outcome", sa.Text, nullable=False),
        sa.Column("finish_reason", sa.Text),
        sa.Column("input_tokens", sa.Integer),  # null: not reported by the provider, which is not zero
        sa.Column("cached_input_tokens", sa.Integer),
        sa.Column("output_tokens", sa.Integer),
        sa.Column("reasoning_tokens", sa.Integer),
        sa.Column("latency_ms", sa.Integer, nullable=False),
        sa.Column("input_sha256", sa.Text, nullable=False),
        sa.Column("output_sha256", sa.Text),
        sa.Column("citations", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("actor", sa.Text, nullable=False),
        sa.Column("trace_id", sa.Text),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("call_id", "attempt", name="uq_model_calls_attempt"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"], name="fk_model_calls_project"
        ),
    )
    op.create_index("ix_model_calls_project", "model_calls", ["project_id", "id"])
    op.execute(f"GRANT SELECT, INSERT ON model_calls TO {APP_ROLE}")
    op.execute(f"GRANT USAGE ON SEQUENCE model_calls_id_seq TO {APP_ROLE}")
    op.execute("ALTER TABLE model_calls ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE model_calls FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON model_calls "
        "USING (tenant_id = current_tenant()) WITH CHECK (tenant_id = current_tenant())"
    )


def downgrade() -> None:
    op.execute(f"REVOKE ALL ON model_calls FROM {APP_ROLE}")
    op.drop_table("model_calls")
