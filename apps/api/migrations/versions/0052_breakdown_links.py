"""Links between published breakdown nodes and their Jira issues (INPROOM-339 / story INPROOM-50, agreed
2026-12-20).

- `breakdown_links`: one per node that is in Jira: the issue, how it compares with what INPROOM last
  published (`state`), the live values last read, and when. A check only reads Jira.
- `breakdown_link_decisions`: what a person decided about a difference: take Jira's value, keep ours, or
  unlink the issue; always with the Jira value they saw. Append-only for the application role.
- The job kind `breakdown_links`.

Both tables have forced tenant row-level security. The application role deletes from neither.

Revision ID: 0052_breakdown_links
Revises: 0051_breakdown_publish
Create Date: 2026-12-20
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0052_breakdown_links"
down_revision = "0051_breakdown_publish"
branch_labels = None
depends_on = None

APP_ROLE = "inproom_app"
KINDS_BEFORE = (
    "'git','jira','confluence','connection','migration','derive','purge','sweep','code',"
    "'embed', 'graph', 'process', 'audit_purge', 'requirements', 'breakdown', 'breakdown_publish'"
)
KINDS = KINDS_BEFORE + ", 'breakdown_links'"


def _id() -> sa.Column:
    return sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"))


def _tenant() -> sa.Column:
    return sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False)


def _kinds(kinds: str) -> None:
    for table, name in (
        ("sync_jobs", "ck_sync_jobs_kind"),
        ("source_sync_state", "ck_source_sync_state_kind"),
    ):
        op.drop_constraint(name, table, type_="check")
        op.create_check_constraint(name, table, f"source_kind IN ({kinds})")


def upgrade() -> None:
    op.create_table(
        "breakdown_links",
        _id(),
        _tenant(),
        sa.Column("project_id", UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("node_id", UUID(as_uuid=True), sa.ForeignKey("breakdown_nodes.id"), nullable=False),
        sa.Column("source_id", UUID(as_uuid=True), nullable=False),
        sa.Column("jira_key", sa.Text, nullable=False),
        sa.Column("issue_id", sa.Text),
        sa.Column("state", sa.Text, nullable=False, server_default=sa.text("'unchecked'")),
        sa.Column("baseline", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("live", JSONB),
        sa.Column("differences", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("live_updated", sa.Text),
        sa.Column("live_status", sa.Text),
        sa.Column("moved_to", sa.Text),
        sa.Column("reason", sa.Text),
        sa.Column("checked_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("node_id", name="uq_breakdown_links_node"),
        sa.CheckConstraint(
            "state IN ('unchecked','in_sync','changed','missing','moved','withheld','unlinked')",
            name="ck_breakdown_links_state",
        ),
    )
    op.create_index(
        "ix_breakdown_links_source", "breakdown_links", ["tenant_id", "project_id", "source_id", "issue_id"]
    )
    op.create_table(
        "breakdown_link_decisions",
        _id(),
        _tenant(),
        sa.Column("project_id", UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("node_id", UUID(as_uuid=True), sa.ForeignKey("breakdown_nodes.id"), nullable=False),
        sa.Column("jira_key", sa.Text, nullable=False),
        sa.Column("choice", sa.Text, nullable=False),
        sa.Column("field", sa.Text),
        sa.Column("seen", JSONB),
        sa.Column("reason", sa.Text),
        sa.Column("created_by", sa.Text, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.CheckConstraint("choice IN ('take','keep','unlink')", name="ck_breakdown_link_decisions_choice"),
        sa.CheckConstraint("(choice = 'unlink') = (field IS NULL)", name="ck_breakdown_link_decisions_field"),
    )
    op.create_index(
        "ix_breakdown_link_decisions_node",
        "breakdown_link_decisions",
        ["tenant_id", "node_id", "created_at"],
    )
    for table, grants in (
        ("breakdown_links", "SELECT, INSERT, UPDATE"),
        ("breakdown_link_decisions", "SELECT, INSERT"),
    ):
        op.execute(f"GRANT {grants} ON {table} TO {APP_ROLE}")
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            "USING (tenant_id = current_tenant()) WITH CHECK (tenant_id = current_tenant())"
        )
    _kinds(KINDS)


def downgrade() -> None:
    op.execute("DELETE FROM sync_jobs WHERE source_kind = 'breakdown_links'")
    op.execute("DELETE FROM source_sync_state WHERE source_kind = 'breakdown_links'")
    _kinds(KINDS_BEFORE)
    for table in ("breakdown_link_decisions", "breakdown_links"):
        op.execute(f"REVOKE ALL ON {table} FROM {APP_ROLE}")
        op.drop_table(table)
