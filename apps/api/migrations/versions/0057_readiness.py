"""Story readiness and dependency analysis (INPROOM-355 / story INPROOM-52, agreed 2026-12-28).

- `jira_issue_facts` gains `kind` (the canonical type from the source's mapping) and `links` (the issue's
  Jira links, by Jira id and direction). A full sync builds them for every issue, recorded in
  `jira_sprint_reads.links_full_at`; until then a source cannot be analysed.
- `readiness_runs`: one analysis of a sprint or of the backlog of one Jira source (a `readiness` job).
- `readiness_results`: per story of a run, pinned to the story's record revision, its status and checks.
- `readiness_findings`: why a story is not ready, each with its citations.
- `readiness_overrides`: a product owner or admin marked a story ready, bound to one revision (INPROOM-357).

All four have forced tenant row-level security. Run, result and finding rows are never updated after their
run settles, except a run's own status and counts.

Revision ID: 0057_readiness
Revises: 0056_sprints
Create Date: 2026-12-28
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0057_readiness"
down_revision = "0056_sprints"
branch_labels = None
depends_on = None

APP_ROLE = "inproom_app"
TABLES = ("readiness_runs", "readiness_results", "readiness_findings", "readiness_overrides")
KINDS_BEFORE = (
    "'git','jira','confluence','connection','migration','derive','purge','sweep','code',"
    "'embed', 'graph', 'process', 'audit_purge', 'requirements', 'breakdown', 'breakdown_publish', "
    "'breakdown_links'"
)
KINDS = KINDS_BEFORE + ", 'readiness'"


def _id() -> sa.Column:
    return sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"))


def _scope() -> list[sa.Column]:
    return [
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("project_id", UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("source_id", UUID(as_uuid=True), nullable=False),
    ]


def _at(name: str, nullable: bool = False) -> sa.Column:
    if nullable:
        return sa.Column(name, sa.DateTime(timezone=True))
    return sa.Column(name, sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


def _jsonb(name: str, default: str) -> sa.Column:
    return sa.Column(name, JSONB, nullable=False, server_default=sa.text(f"'{default}'::jsonb"))


def _kinds(kinds: str) -> None:
    for table, name in (
        ("sync_jobs", "ck_sync_jobs_kind"),
        ("source_sync_state", "ck_source_sync_state_kind"),
    ):
        op.drop_constraint(name, table, type_="check")
        op.create_check_constraint(name, table, f"source_kind IN ({kinds})")


def upgrade() -> None:
    op.add_column("jira_issue_facts", sa.Column("kind", sa.Text))
    op.add_column("jira_issue_facts", _jsonb("links", "[]"))
    op.create_check_constraint(
        "ck_jira_issue_facts_withheld_links",
        "jira_issue_facts",
        "NOT withheld OR (kind IS NULL AND links = '[]'::jsonb)",
    )
    op.add_column("jira_sprint_reads", sa.Column("links_full_at", sa.DateTime(timezone=True)))
    _kinds(KINDS)
    op.create_table(
        "readiness_runs",
        _id(),
        *_scope(),
        sa.Column("scope", sa.Text, nullable=False),
        sa.Column("sprint_id", UUID(as_uuid=True)),  # jira_sprints.id; NULL for the backlog
        sa.Column("status", sa.Text, nullable=False, server_default=sa.text("'queued'")),
        sa.Column("requested_by", sa.Text, nullable=False),
        _jsonb("requester_roles", "[]"),
        sa.Column("fingerprint", sa.Text),  # the pinned story revisions, once the run started
        sa.Column("pinned", JSONB),  # [{issue_id, key, revision_id, sha256}], set when the run starts
        _jsonb("counts", "{}"),
        _jsonb("model", "{}"),
        sa.Column("error", JSONB),
        sa.Column("attempts", sa.Integer, nullable=False, server_default=sa.text("0")),
        _at("created_at"),
        _at("started_at", nullable=True),
        _at("finished_at", nullable=True),
        sa.CheckConstraint("scope IN ('sprint','backlog')", name="ck_readiness_runs_scope"),
        sa.CheckConstraint("(scope = 'sprint') = (sprint_id IS NOT NULL)", name="ck_readiness_runs_sprint"),
        sa.CheckConstraint(
            "status IN ('queued','running','succeeded','partial','failed')", name="ck_readiness_runs_status"
        ),
    )
    op.create_index(
        "ix_readiness_runs_project", "readiness_runs", ["tenant_id", "project_id", "created_at", "id"]
    )
    op.create_index(
        "ix_readiness_runs_active",
        "readiness_runs",
        ["source_id", "scope", "sprint_id"],
        postgresql_where=sa.text("status IN ('queued','running')"),
    )
    op.create_table(
        "readiness_results",
        _id(),
        *_scope(),
        sa.Column("run_id", UUID(as_uuid=True), sa.ForeignKey("readiness_runs.id"), nullable=False),
        sa.Column("issue_id", sa.Text, nullable=False),
        sa.Column("key", sa.Text, nullable=False),
        sa.Column("summary", sa.Text, nullable=False),
        sa.Column("revision_id", UUID(as_uuid=True)),
        sa.Column("revision_sha256", sa.Text),
        sa.Column("status", sa.Text, nullable=False),
        _jsonb("checks", "[]"),
        _jsonb("dependencies", "{}"),
        _at("created_at"),
        sa.UniqueConstraint("run_id", "issue_id", name="uq_readiness_results_run_issue"),
        sa.CheckConstraint(
            "status IN ('ready','clarification','review')", name="ck_readiness_results_status"
        ),
    )
    op.create_index(
        "ix_readiness_results_issue",
        "readiness_results",
        ["tenant_id", "source_id", "issue_id", "created_at"],
    )
    op.create_table(
        "readiness_findings",
        _id(),
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("result_id", UUID(as_uuid=True), sa.ForeignKey("readiness_results.id"), nullable=False),
        sa.Column("n", sa.Integer, nullable=False),
        sa.Column("check", sa.Text, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("leads_to", sa.Text, nullable=False),
        sa.Column("detail", sa.Text, nullable=False),
        _jsonb("citations", "[]"),
        _at("created_at"),
        sa.UniqueConstraint("result_id", "n", name="uq_readiness_findings_result_n"),
        sa.CheckConstraint("leads_to IN ('clarification','review')", name="ck_readiness_findings_leads_to"),
    )
    op.create_table(
        "readiness_overrides",
        _id(),
        *_scope(),
        sa.Column("issue_id", sa.Text, nullable=False),
        sa.Column("revision_sha256", sa.Text, nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("set_by", sa.Text, nullable=False),
        _at("set_at"),
        sa.Column("withdrawn_by", sa.Text),
        _at("withdrawn_at", nullable=True),
    )
    op.create_index(
        "uq_readiness_overrides_current",
        "readiness_overrides",
        ["source_id", "issue_id"],
        unique=True,
        postgresql_where=sa.text("withdrawn_at IS NULL"),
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
    op.execute("DELETE FROM sync_jobs WHERE source_kind = 'readiness'")
    op.execute("DELETE FROM source_sync_state WHERE source_kind = 'readiness'")
    _kinds(KINDS_BEFORE)
    op.drop_column("jira_sprint_reads", "links_full_at")
    op.drop_constraint("ck_jira_issue_facts_withheld_links", "jira_issue_facts", type_="check")
    op.drop_column("jira_issue_facts", "links")
    op.drop_column("jira_issue_facts", "kind")
