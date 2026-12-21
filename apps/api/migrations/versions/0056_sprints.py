"""Jira sprints and issue facts for the sprint board (INPROOM-351 / story INPROOM-51, agreed 2026-12-21).

- `jira_sprints`: the sprints of a Jira source's boards, as the last sync read them. For active and future
  sprints, the ids of this project's issues in the sprint and how many issues of other projects it holds.
- `jira_issue_facts`: one row per synced issue: what the board needs (status, assignee, points, team,
  sprints). A withheld issue keeps only its id and sprints, so it can be counted and never shown.
- `jira_sprint_reads`: per source, the last sprint read's outcome and when a full sync last built the facts.

All three have forced tenant row-level security. Rows of a source removed from its project are deleted by
the project's purge job.

Revision ID: 0056_sprints
Revises: 0055_breakdown_move
Create Date: 2026-12-21
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0056_sprints"
down_revision = "0055_breakdown_move"
branch_labels = None
depends_on = None

APP_ROLE = "inproom_app"
TABLES = ("jira_sprints", "jira_issue_facts", "jira_sprint_reads")


def _id() -> sa.Column:
    return sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"))


def _scope() -> list[sa.Column]:
    return [
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("project_id", UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("source_id", UUID(as_uuid=True), nullable=False),
    ]


def _times() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    ]


def upgrade() -> None:
    op.create_table(
        "jira_sprints",
        _id(),
        *_scope(),
        sa.Column("sprint_id", sa.Text, nullable=False),
        sa.Column("board_id", sa.Text, nullable=False),
        sa.Column("board_name", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("state", sa.Text, nullable=False),
        sa.Column("goal", sa.Text),
        sa.Column("start_at", sa.DateTime(timezone=True)),
        sa.Column("end_at", sa.DateTime(timezone=True)),
        sa.Column("complete_at", sa.DateTime(timezone=True)),
        sa.Column("issue_ids", JSONB),
        sa.Column("outside_count", sa.Integer),
        sa.Column("issues_read_at", sa.DateTime(timezone=True)),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
        *_times(),
        sa.UniqueConstraint("source_id", "sprint_id", name="uq_jira_sprints_source_sprint"),
        sa.CheckConstraint("state IN ('future','active','closed')", name="ck_jira_sprints_state"),
    )
    op.create_index("ix_jira_sprints_project", "jira_sprints", ["tenant_id", "project_id", "source_id"])
    op.create_table(
        "jira_issue_facts",
        _id(),
        *_scope(),
        sa.Column("issue_id", sa.Text, nullable=False),
        sa.Column("key", sa.Text),
        sa.Column("issue_type", sa.Text),
        sa.Column("parent_key", sa.Text),
        sa.Column("status", sa.Text),
        sa.Column("category", sa.Text),
        sa.Column("assignee_id", sa.Text),
        sa.Column("assignee_name", sa.Text),
        sa.Column("points", sa.Float),
        sa.Column("team", sa.Text),
        sa.Column("sprint_ids", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("withheld", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("updated", sa.Text),
        *_times(),
        sa.UniqueConstraint("source_id", "issue_id", name="uq_jira_issue_facts_source_issue"),
        sa.CheckConstraint(
            "category IS NULL OR category IN ('todo','in_progress','done')",
            name="ck_jira_issue_facts_category",
        ),
        sa.CheckConstraint(
            "NOT withheld OR (key IS NULL AND issue_type IS NULL AND parent_key IS NULL AND status IS NULL "
            "AND category IS NULL AND assignee_id IS NULL AND assignee_name IS NULL AND points IS NULL "
            "AND team IS NULL)",
            name="ck_jira_issue_facts_withheld",
        ),
    )
    op.create_index(
        "ix_jira_issue_facts_project", "jira_issue_facts", ["tenant_id", "project_id", "source_id"]
    )
    op.create_index("ix_jira_issue_facts_sprints", "jira_issue_facts", ["sprint_ids"], postgresql_using="gin")
    op.create_table(
        "jira_sprint_reads",
        _id(),
        *_scope(),
        sa.Column("boards", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("read_at", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.Text),
        sa.Column("error_message", sa.Text),
        sa.Column("facts_full_at", sa.DateTime(timezone=True)),
        *_times(),
        sa.UniqueConstraint("source_id", name="uq_jira_sprint_reads_source"),
    )
    for table in TABLES:
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO {APP_ROLE}")
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            "USING (tenant_id = current_tenant()) WITH CHECK (tenant_id = current_tenant())"
        )


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"REVOKE ALL ON {table} FROM {APP_ROLE}")
        op.drop_table(table)
