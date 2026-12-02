"""Routing per task and versions with every model call (INPROOM-255 / story INPROOM-40).

Revision ID: 0035_model_routes
Revises: 0034_single_probe
Create Date: 2026-12-02

`model_attempts`: one row per attempt, written BEFORE the request is sent, so an attempt whose process dies
during the call is still on record (its result is then unknown, and it may have been billed). Append-only
for the application role, like `model_calls`, which records the result. Forced RLS.
`model_calls` gains what the attempt ran under: the prompt hash, the routing and the settings versions.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0035_model_routes"
down_revision = "0034_single_probe"
branch_labels = None
depends_on = None

APP_ROLE = "inproom_app"
TABLE = "model_attempts"
VERSIONS = (
    ("prompt_sha256", sa.Text),
    ("route_version", sa.Text),
    ("settings_version", sa.Integer),
    ("defaults_version", sa.Integer),
)


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", UUID(as_uuid=True), nullable=False),
        sa.Column("call_id", UUID(as_uuid=True), nullable=False),
        sa.Column("attempt", sa.Integer, nullable=False),
        sa.Column("task", sa.Text, nullable=False),
        sa.Column("model_name", sa.Text, nullable=False),
        *(sa.Column(name, kind, nullable=False) for name, kind in VERSIONS),
        sa.Column("actor", sa.Text, nullable=False),
        sa.Column("trace_id", sa.Text),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("call_id", "attempt", name="uq_model_attempts_attempt"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "project_id"],
            ["projects.tenant_id", "projects.id"],
            name="fk_model_attempts_project",
        ),
    )
    op.create_index("ix_model_attempts_project", TABLE, ["project_id", "id"])
    op.execute(f"GRANT SELECT, INSERT ON {TABLE} TO {APP_ROLE}")
    op.execute(f"GRANT USAGE ON SEQUENCE {TABLE}_id_seq TO {APP_ROLE}")
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} "
        "USING (tenant_id = current_tenant()) WITH CHECK (tenant_id = current_tenant())"
    )
    for name, kind in VERSIONS:
        op.add_column("model_calls", sa.Column(name, kind))  # null: recorded before INPROOM-255


def downgrade() -> None:
    for name, _ in VERSIONS:
        op.drop_column("model_calls", name)
    op.execute(f"REVOKE ALL ON {TABLE} FROM {APP_ROLE}")
    op.drop_table(TABLE)
