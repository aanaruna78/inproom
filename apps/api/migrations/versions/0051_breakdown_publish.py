"""Breakdown publishing (INPROOM-331 / story INPROOM-49, agreed 2026-12-16).

- `breakdown_publish_runs`: publishing one approved review's proposal to Jira. At most one unfinished run
  per review. It keeps the publisher's tenant roles from the start (their project roles are checked again
  on every item, as for process steps).
- `breakdown_publish_items`: one per proposal item: its state, the Jira key it got, and why it failed.
- `breakdown_nodes`: `published_key`, `published_at`, `published_run_id`: the issue a node was published
  as. Never `jira_key` (the issue a node reuses or updates): that would change the approved payload.
- The job kind `breakdown_publish`.

Both new tables have forced tenant row-level security. The application role may select, insert and update
them, and delete neither.

Revision ID: 0051_breakdown_publish
Revises: 0050_breakdown_reviews
Create Date: 2026-12-16
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0051_breakdown_publish"
down_revision = "0050_breakdown_reviews"
branch_labels = None
depends_on = None

APP_ROLE = "inproom_app"
KINDS_BEFORE = (
    "'git','jira','confluence','connection','migration','derive','purge','sweep','code',"
    "'embed', 'graph', 'process', 'audit_purge', 'requirements', 'breakdown'"
)
KINDS = KINDS_BEFORE + ", 'breakdown_publish'"


def _id() -> sa.Column:
    return sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"))


def _tenant() -> sa.Column:
    return sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False)


def _at(name: str, nullable: bool = False) -> sa.Column:
    if nullable:
        return sa.Column(name, sa.DateTime(timezone=True))
    return sa.Column(name, sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


def _kinds(kinds: str) -> None:
    for table, name in (
        ("sync_jobs", "ck_sync_jobs_kind"),
        ("source_sync_state", "ck_source_sync_state_kind"),
    ):
        op.drop_constraint(name, table, type_="check")
        op.create_check_constraint(name, table, f"source_kind IN ({kinds})")


def upgrade() -> None:
    op.create_table(
        "breakdown_publish_runs",
        _id(),
        _tenant(),
        sa.Column("project_id", UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("review_id", UUID(as_uuid=True), sa.ForeignKey("breakdown_reviews.id"), nullable=False),
        sa.Column("instance_id", UUID(as_uuid=True), sa.ForeignKey("process_instances.id"), nullable=False),
        sa.Column("proposal_entry", sa.Integer, nullable=False),
        sa.Column("proposal_version", sa.Integer, nullable=False),
        sa.Column("proposal_sha256", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default=sa.text("'running'")),
        sa.Column("skip", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("error", JSONB),
        sa.Column("created_by", sa.Text, nullable=False),
        sa.Column("creator_roles", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("version", sa.Integer, nullable=False, server_default=sa.text("1")),
        _at("created_at"),
        _at("updated_at"),
        _at("finished_at", nullable=True),
        sa.CheckConstraint(
            "status IN ('running','waiting','held','stopped','finished','finished_with_failures')",
            name="ck_breakdown_publish_runs_status",
        ),
    )
    op.create_index(
        "uq_breakdown_publish_runs_open",
        "breakdown_publish_runs",
        ["review_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('running','waiting','held')"),
    )
    op.create_index(
        "ix_breakdown_publish_runs_project",
        "breakdown_publish_runs",
        ["tenant_id", "project_id", "created_at"],
    )
    op.create_table(
        "breakdown_publish_items",
        _id(),
        _tenant(),
        sa.Column("run_id", UUID(as_uuid=True), sa.ForeignKey("breakdown_publish_runs.id"), nullable=False),
        sa.Column("ref", sa.Text, nullable=False),
        sa.Column("parent_ref", sa.Text),
        sa.Column("node_id", UUID(as_uuid=True)),
        sa.Column("action", sa.Text, nullable=False),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column("state", sa.Text, nullable=False, server_default=sa.text("'pending'")),
        sa.Column("jira_key", sa.Text),
        sa.Column("link", sa.Text),
        sa.Column("retry_at", sa.DateTime(timezone=True)),
        sa.Column("code", sa.Text),
        sa.Column("reason", sa.Text),
        sa.Column("details", JSONB),
        sa.Column("attempts", sa.Integer, nullable=False, server_default=sa.text("0")),
        # a resume after a final failure sends it again as a new write (its own ledger key)
        sa.Column("send_round", sa.Integer, nullable=False, server_default=sa.text("1")),
        _at("updated_at"),
        sa.UniqueConstraint("run_id", "ref", name="uq_breakdown_publish_items_ref"),
        sa.CheckConstraint(
            "state IN ('pending','skipped','blocked','done','waiting','failed','held')",
            name="ck_breakdown_publish_items_state",
        ),
        sa.CheckConstraint("action IN ('create','update','reuse')", name="ck_breakdown_publish_items_action"),
    )
    op.create_index("ix_breakdown_publish_items_run", "breakdown_publish_items", ["tenant_id", "run_id"])
    op.add_column("breakdown_nodes", sa.Column("published_key", sa.Text))
    op.add_column("breakdown_nodes", sa.Column("published_at", sa.DateTime(timezone=True)))
    op.add_column("breakdown_nodes", sa.Column("published_run_id", UUID(as_uuid=True)))
    for table in ("breakdown_publish_runs", "breakdown_publish_items"):
        op.execute(f"GRANT SELECT, INSERT, UPDATE ON {table} TO {APP_ROLE}")
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            "USING (tenant_id = current_tenant()) WITH CHECK (tenant_id = current_tenant())"
        )
    _kinds(KINDS)


def downgrade() -> None:
    op.execute("DELETE FROM sync_jobs WHERE source_kind = 'breakdown_publish'")
    op.execute("DELETE FROM source_sync_state WHERE source_kind = 'breakdown_publish'")
    _kinds(KINDS_BEFORE)
    for column in ("published_run_id", "published_at", "published_key"):
        op.drop_column("breakdown_nodes", column)
    for table in ("breakdown_publish_items", "breakdown_publish_runs"):
        op.execute(f"REVOKE ALL ON {table} FROM {APP_ROLE}")
        op.drop_table(table)
