"""AI epic and story breakdown (INPROOM-313 / story INPROOM-47, agreed 2026-12-14).

- `breakdown_trees`: one draft tree per project, with its target Jira source and the schema snapshot version
  its nodes were validated against.
- `breakdown_nodes`: Epics, Stories and Subtasks (parent rules are enforced by the API), with origin, the work
  item contract, which fields a human set, the author's original description, sources, model metadata, the
  migration match and a deterministic `ref` that survives regeneration.
- `breakdown_node_revisions` (insert-only): every change of a node.
- `breakdown_runs`: a generation run (a `breakdown` job), at most one active per tree.
- `breakdown_suggestions`: what a run proposes (child nodes and field patches), decided per field and child.

Every table has forced tenant row-level security. The application role may select and insert everywhere,
update trees, nodes, runs and suggestions, and delete nothing. The sync queue gains the `breakdown` job kind.

Revision ID: 0048_breakdown
Revises: 0047_requirement_intake
Create Date: 2026-12-14
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0048_breakdown"
down_revision = "0047_requirement_intake"
branch_labels = None
depends_on = None

APP_ROLE = "inproom_app"
KINDS_OLD = (
    "'git','jira','confluence','connection','migration','derive','purge','sweep','code','embed','graph',"
    "'process','audit_purge','requirements'"
)
KINDS_NEW = KINDS_OLD + ",'breakdown'"
INSERT_ONLY = ("breakdown_node_revisions",)
UPDATABLE = ("breakdown_trees", "breakdown_nodes", "breakdown_runs", "breakdown_suggestions")


def _id() -> sa.Column:
    return sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"))


def _tenant() -> sa.Column:
    return sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False)


def _project(**kw) -> sa.Column:
    return sa.Column("project_id", UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False, **kw)


def _tree() -> sa.Column:
    return sa.Column("tree_id", UUID(as_uuid=True), sa.ForeignKey("breakdown_trees.id"), nullable=False)


def _node(name: str = "node_id", nullable: bool = False) -> sa.Column:
    return sa.Column(name, UUID(as_uuid=True), sa.ForeignKey("breakdown_nodes.id"), nullable=nullable)


def _json(name: str, default: str) -> sa.Column:
    return sa.Column(name, JSONB, nullable=False, server_default=sa.text(f"'{default}'::jsonb"))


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
        "breakdown_trees",
        _id(),
        _tenant(),
        _project(unique=True),
        sa.Column(
            "jira_source_id",
            UUID(as_uuid=True),
            sa.ForeignKey("project_jira_sources.id", ondelete="SET NULL"),  # a removed source: no target
        ),
        sa.Column("schema_version", sa.Integer),
        sa.Column("version", sa.Integer, nullable=False, server_default=sa.text("1")),
        sa.Column("created_by", sa.Text, nullable=False),
        _at("created_at"),
        sa.Column("updated_by", sa.Text, nullable=False),
        _at("updated_at"),
    )
    op.create_table(
        "breakdown_nodes",
        _id(),
        _tenant(),
        _project(),
        _tree(),
        _node("parent_id", nullable=True),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("ref", sa.Text, nullable=False),
        sa.Column("position", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("origin", sa.Text, nullable=False),
        sa.Column("title", sa.Text, nullable=False),
        _json("fields", "{}"),
        _json("field_origins", "{}"),
        sa.Column("original_description", sa.Text, nullable=False, server_default=sa.text("''")),
        _json("source_refs", "[]"),
        sa.Column("model", JSONB),
        sa.Column("match", JSONB),
        sa.Column("jira_key", sa.Text),
        _json("validation", "[]"),
        sa.Column("revision", sa.Integer, nullable=False, server_default=sa.text("1")),
        sa.Column("version", sa.Integer, nullable=False, server_default=sa.text("1")),
        sa.Column("created_by", sa.Text, nullable=False),
        _at("created_at"),
        sa.Column("updated_by", sa.Text, nullable=False),
        _at("updated_at"),
        sa.UniqueConstraint("tree_id", "ref", name="uq_breakdown_nodes_ref"),
        sa.CheckConstraint("kind IN ('epic','story','subtask')", name="ck_breakdown_nodes_kind"),
        sa.CheckConstraint("origin IN ('user','ai','imported')", name="ck_breakdown_nodes_origin"),
        sa.CheckConstraint("char_length(title) BETWEEN 1 AND 300", name="ck_breakdown_nodes_title"),
        sa.CheckConstraint(
            "char_length(original_description) <= 20000", name="ck_breakdown_nodes_description"
        ),
    )
    op.create_index("ix_breakdown_nodes_tree", "breakdown_nodes", ["tenant_id", "tree_id", "parent_id"])
    op.create_table(
        "breakdown_node_revisions",
        _id(),
        _tenant(),
        _node(),
        sa.Column("n", sa.Integer, nullable=False),
        sa.Column("parent_id", UUID(as_uuid=True)),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("fields", JSONB, nullable=False),
        sa.Column("field_origins", JSONB, nullable=False),
        sa.Column("match", JSONB),
        sa.Column("cause", sa.Text, nullable=False),
        sa.Column("created_by", sa.Text, nullable=False),
        _at("created_at"),
        sa.UniqueConstraint("node_id", "n", name="uq_breakdown_node_revisions_n"),
        sa.CheckConstraint(
            "cause IN ('user_create','user_edit','ai_accept','match_decision')",
            name="ck_breakdown_node_revisions_cause",
        ),
    )
    op.create_table(
        "breakdown_runs",
        _id(),
        _tenant(),
        _project(),
        _tree(),
        sa.Column("action", sa.Text, nullable=False),
        _node(nullable=True),
        sa.Column(
            "baseline_id", UUID(as_uuid=True), sa.ForeignKey("requirement_baselines.id"), nullable=True
        ),
        _json("options", "{}"),
        sa.Column("status", sa.Text, nullable=False, server_default=sa.text("'queued'")),
        _json("steps", "[]"),
        _json("progress", "{}"),
        sa.Column("error", JSONB),
        sa.Column("attempts", sa.Integer, nullable=False, server_default=sa.text("0")),
        _json("calls", "[]"),
        sa.Column("requested_by", sa.Text, nullable=False),
        _json("requester_roles", "[]"),
        _at("created_at"),
        _at("started_at", nullable=True),
        _at("finished_at", nullable=True),
        sa.CheckConstraint(
            "action IN ('generate','expand','regenerate','suggest_missing')", name="ck_breakdown_runs_action"
        ),
        sa.CheckConstraint(
            "status IN ('queued','running','succeeded','failed')", name="ck_breakdown_runs_status"
        ),
    )
    op.create_index(
        "uq_breakdown_runs_active",
        "breakdown_runs",
        ["tree_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued','running')"),
    )
    op.create_index("ix_breakdown_runs_tree", "breakdown_runs", ["tenant_id", "tree_id", "created_at"])
    op.create_table(
        "breakdown_suggestions",
        _id(),
        _tenant(),
        sa.Column("run_id", UUID(as_uuid=True), sa.ForeignKey("breakdown_runs.id"), nullable=False),
        _tree(),
        sa.Column("step", sa.Text, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        _node(nullable=True),
        sa.Column(
            "parent_suggestion_id",
            UUID(as_uuid=True),
            sa.ForeignKey("breakdown_suggestions.id"),
            nullable=True,
        ),
        sa.Column("position", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("payload", JSONB, nullable=False),
        sa.Column("match", JSONB),
        sa.Column("based_on_version", sa.Integer),
        sa.Column("state", sa.Text, nullable=False, server_default=sa.text("'pending'")),
        sa.Column("decided_by", sa.Text),
        _at("decided_at", nullable=True),
        sa.Column("version", sa.Integer, nullable=False, server_default=sa.text("1")),
        _at("created_at"),
        sa.CheckConstraint("kind IN ('child','patch')", name="ck_breakdown_suggestions_kind"),
        sa.CheckConstraint(
            "state IN ('pending','accepted','rejected','stale','superseded')",
            name="ck_breakdown_suggestions_state",
        ),
    )
    op.create_index(
        "ix_breakdown_suggestions_tree", "breakdown_suggestions", ["tenant_id", "tree_id", "state"]
    )
    for table in INSERT_ONLY + UPDATABLE:
        grants = "SELECT, INSERT" + (", UPDATE" if table in UPDATABLE else "")
        op.execute(f"GRANT {grants} ON {table} TO {APP_ROLE}")
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            "USING (tenant_id = current_tenant()) WITH CHECK (tenant_id = current_tenant())"
        )
    _kinds(KINDS_NEW)


def downgrade() -> None:
    op.execute("DELETE FROM sync_jobs WHERE source_kind = 'breakdown'")
    op.execute("DELETE FROM source_sync_state WHERE source_kind = 'breakdown'")
    _kinds(KINDS_OLD)
    for table in (
        "breakdown_suggestions",
        "breakdown_runs",
        "breakdown_node_revisions",
        "breakdown_nodes",
        "breakdown_trees",
    ):
        op.execute(f"REVOKE ALL ON {table} FROM {APP_ROLE}")
        op.drop_table(table)
