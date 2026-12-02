"""Token budgets: a tenant ceiling and project budgets, reserved before each model attempt (INPROOM-256 /
story INPROOM-40).

Revision ID: 0036_model_budgets
Revises: 0035_model_routes
Create Date: 2026-12-02

- `model_budgets`: the tenant's monthly ceiling (null: unlimited) and its version. Project budgets are in the
  project settings.
- `model_usage_tenant` and `model_usage_project`: per calendar month (UTC), tokens `used` and `reserved`. An
  attempt reserves its most before it is sent; settling moves what it used from `reserved` to `used`. A
  reservation that is never settled (the process died) stays counted: it may have been billed.
- `model_attempts` and `model_calls` gain the reservation, what was charged, and the budget version.
All forced RLS.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0036_model_budgets"
down_revision = "0035_model_routes"
branch_labels = None
depends_on = None

APP_ROLE = "inproom_app"
TABLES = ("model_budgets", "model_usage_tenant", "model_usage_project")


def _counters() -> list[sa.Column]:
    return [
        sa.Column("month", sa.Date, nullable=False),
        sa.Column("used", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("reserved", sa.BigInteger, nullable=False, server_default="0"),
    ]


def upgrade() -> None:
    op.create_table(
        "model_budgets",
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), primary_key=True),
        sa.Column("monthly_tokens", sa.BigInteger),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("updated_by", sa.Text, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("monthly_tokens > 0", name="ck_model_budgets_positive"),
    )
    op.create_table(
        "model_usage_tenant",
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False),
        *_counters(),
        sa.PrimaryKeyConstraint("tenant_id", "month", name="pk_model_usage_tenant"),
    )
    op.create_table(
        "model_usage_project",
        sa.Column("tenant_id", UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", UUID(as_uuid=True), nullable=False),
        *_counters(),
        sa.PrimaryKeyConstraint("project_id", "month", name="pk_model_usage_project"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "project_id"],
            ["projects.tenant_id", "projects.id"],
            name="fk_model_usage_project_project",
        ),
    )
    for table in TABLES:
        op.execute(f"GRANT SELECT, INSERT, UPDATE ON {table} TO {APP_ROLE}")
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            "USING (tenant_id = current_tenant()) WITH CHECK (tenant_id = current_tenant())"
        )
    op.add_column(
        "model_attempts", sa.Column("reserved_tokens", sa.BigInteger, nullable=False, server_default="0")
    )
    op.add_column(
        "model_attempts", sa.Column("budget_version", sa.Integer, nullable=False, server_default="0")
    )
    op.add_column("model_calls", sa.Column("reserved_tokens", sa.BigInteger))  # null: before INPROOM-256
    op.add_column("model_calls", sa.Column("charged_tokens", sa.BigInteger))
    op.add_column("model_calls", sa.Column("budget_version", sa.Integer))


def downgrade() -> None:
    for column in ("budget_version", "charged_tokens", "reserved_tokens"):
        op.drop_column("model_calls", column)
    for column in ("budget_version", "reserved_tokens"):
        op.drop_column("model_attempts", column)
    for table in reversed(TABLES):
        op.execute(f"REVOKE ALL ON {table} FROM {APP_ROLE}")
        op.drop_table(table)
