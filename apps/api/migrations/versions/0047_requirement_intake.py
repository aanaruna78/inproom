"""Requirement intake (INPROOM-305 / story INPROOM-46, agreed 2026-12-13).

- `requirement_drafts`: a project's draft, typed text plus linked documents, with a version for If-Match
  and the number of its current revision.
- `requirement_revisions` (insert-only): every save, with each document pinned to its revision and SHA-256.
- `requirement_draft_documents`: which project uploads a draft uses; unlinking keeps the document.
- `requirement_analyses`: one analysis of one exact revision, run as a `requirements` job; at most one active
  (queued, waiting or running) per revision.
- `extracted_requirements` and `requirement_findings`: what an analysis understood and flagged, each cited,
  reviewed in place (no deletes).
- `requirement_notes` and `requirement_baselines` (insert-only): notes, and approved baselines for E07.

Every table has forced tenant row-level security. The application role may select and insert everywhere,
update only drafts, links, analyses, requirements and findings, and delete nothing. The sync queue gains the
`requirements` job kind.

Revision ID: 0047_requirement_intake
Revises: 0046_audit_retention
Create Date: 2026-12-13
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0047_requirement_intake"
down_revision = "0046_audit_retention"
branch_labels = None
depends_on = None

APP_ROLE = "inproom_app"
KINDS_OLD = (
    "'git','jira','confluence','connection','migration','derive','purge','sweep','code','embed','graph',"
    "'process','audit_purge'"
)
KINDS_NEW = KINDS_OLD + ",'requirements'"
REQUIREMENT_KINDS = "'functional','non_functional','constraint','assumption'"
FINDING_KINDS = (
    "'ambiguity','conflict','duplicate','missing_constraint','open_question','missing_acceptance_criteria',"
    "'vague_wording','insufficient_detail','low_confidence','parse_failed','source_inaccessible','uncited'"
)
INSERT_ONLY = ("requirement_revisions", "requirement_notes", "requirement_baselines")
UPDATABLE = (
    "requirement_drafts",
    "requirement_draft_documents",
    "requirement_analyses",
    "extracted_requirements",
    "requirement_findings",
)


def _id() -> sa.Column:
    return sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"))


def _tenant() -> sa.Column:
    return sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False)


def _project() -> sa.Column:
    return sa.Column("project_id", UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False)


def _draft(**kw) -> sa.Column:
    return sa.Column(
        "draft_id", UUID(as_uuid=True), sa.ForeignKey("requirement_drafts.id"), nullable=False, **kw
    )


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
        "requirement_drafts",
        _id(),
        _tenant(),
        _project(),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("text", sa.Text, nullable=False, server_default=sa.text("''")),
        sa.Column("status", sa.Text, nullable=False, server_default=sa.text("'draft'")),
        sa.Column("version", sa.Integer, nullable=False, server_default=sa.text("1")),
        sa.Column("revision", sa.Integer, nullable=False, server_default=sa.text("1")),
        sa.Column("created_by", sa.Text, nullable=False),
        _at("created_at"),
        sa.Column("updated_by", sa.Text, nullable=False),
        _at("updated_at"),
        sa.CheckConstraint("status IN ('draft','analyzed','approved')", name="ck_requirement_drafts_status"),
        sa.CheckConstraint("char_length(title) BETWEEN 1 AND 300", name="ck_requirement_drafts_title"),
        sa.CheckConstraint("char_length(text) <= 50000", name="ck_requirement_drafts_text"),
    )
    op.create_index(
        "ix_requirement_drafts_project", "requirement_drafts", ["tenant_id", "project_id", "updated_at"]
    )
    op.create_table(
        "requirement_revisions",
        _id(),
        _tenant(),
        _draft(),
        sa.Column("n", sa.Integer, nullable=False),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("documents", JSONB, nullable=False),
        sa.Column("sha256", sa.Text, nullable=False),
        sa.Column("created_by", sa.Text, nullable=False),
        _at("created_at"),
        sa.UniqueConstraint("draft_id", "n", name="uq_requirement_revisions_n"),
        sa.CheckConstraint("n >= 1", name="ck_requirement_revisions_n"),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_requirement_revisions_sha256"),
    )
    op.create_table(
        "requirement_draft_documents",
        _tenant(),
        _draft(primary_key=True),
        sa.Column("document_id", sa.Text, primary_key=True, nullable=False),
        sa.Column("added_by", sa.Text, nullable=False),
        _at("added_at"),
        _at("removed_at", nullable=True),
    )
    op.create_table(
        "requirement_analyses",
        _id(),
        _tenant(),
        _project(),
        _draft(),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default=sa.text("'queued'")),
        sa.Column("error", JSONB),
        sa.Column("attempts", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("requested_by", sa.Text, nullable=False),
        sa.Column("requester_roles", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("call_id", UUID(as_uuid=True)),
        sa.Column("task", sa.Text, nullable=False),
        sa.Column("prompt_version", sa.Text, nullable=False),
        sa.Column("model", sa.Text),
        _at("created_at"),
        _at("started_at", nullable=True),
        _at("finished_at", nullable=True),
        sa.CheckConstraint(
            "status IN ('queued','waiting','running','succeeded','failed')",
            name="ck_requirement_analyses_status",
        ),
    )
    op.create_index(
        "uq_requirement_analyses_active",
        "requirement_analyses",
        ["draft_id", "revision"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued','waiting','running')"),
    )
    op.create_index("ix_requirement_analyses_draft", "requirement_analyses", ["tenant_id", "draft_id"])
    op.create_table(
        "extracted_requirements",
        _id(),
        _tenant(),
        sa.Column(
            "analysis_id", UUID(as_uuid=True), sa.ForeignKey("requirement_analyses.id"), nullable=False
        ),
        _draft(),
        sa.Column("n", sa.Integer, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("original_text", sa.Text, nullable=False),
        sa.Column("confidence", sa.Text, nullable=False),
        sa.Column("source", sa.Text, nullable=False),
        sa.Column("anchors", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("review", sa.Text, nullable=False, server_default=sa.text("'proposed'")),
        sa.Column("reviewed_by", sa.Text),
        _at("reviewed_at", nullable=True),
        sa.Column("version", sa.Integer, nullable=False, server_default=sa.text("1")),
        _at("created_at"),
        sa.UniqueConstraint("analysis_id", "n", name="uq_extracted_requirements_n"),
        sa.CheckConstraint(f"kind IN ({REQUIREMENT_KINDS})", name="ck_extracted_requirements_kind"),
        sa.CheckConstraint(
            "confidence IN ('high','medium','low')", name="ck_extracted_requirements_confidence"
        ),
        sa.CheckConstraint("source IN ('model','user')", name="ck_extracted_requirements_source"),
        sa.CheckConstraint(
            "review IN ('proposed','confirmed','edited','rejected')", name="ck_extracted_requirements_review"
        ),
        sa.CheckConstraint("char_length(text) BETWEEN 1 AND 4000", name="ck_extracted_requirements_text"),
    )
    op.create_table(
        "requirement_findings",
        _id(),
        _tenant(),
        sa.Column(
            "analysis_id", UUID(as_uuid=True), sa.ForeignKey("requirement_analyses.id"), nullable=False
        ),
        _draft(),
        sa.Column("n", sa.Integer, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("detail", sa.Text, nullable=False),
        sa.Column("anchors", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("requirements", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("resolved", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("resolution", sa.Text),
        sa.Column("resolved_by", sa.Text),
        _at("resolved_at", nullable=True),
        sa.Column("version", sa.Integer, nullable=False, server_default=sa.text("1")),
        sa.UniqueConstraint("analysis_id", "n", name="uq_requirement_findings_n"),
        sa.CheckConstraint(f"kind IN ({FINDING_KINDS})", name="ck_requirement_findings_kind"),
    )
    op.create_table(
        "requirement_notes",
        _id(),
        _tenant(),
        _draft(),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("author", sa.Text, nullable=False),
        _at("created_at"),
        sa.CheckConstraint("char_length(text) BETWEEN 1 AND 10000", name="ck_requirement_notes_text"),
    )
    op.create_table(
        "requirement_baselines",
        _id(),
        _tenant(),
        _project(),
        _draft(),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column(
            "analysis_id", UUID(as_uuid=True), sa.ForeignKey("requirement_analyses.id"), nullable=False
        ),
        sa.Column("requirements", JSONB, nullable=False),
        sa.Column("open_questions", JSONB, nullable=False),
        sa.Column("sha256", sa.Text, nullable=False),
        sa.Column("approved_by", sa.Text, nullable=False),
        _at("approved_at"),
        sa.UniqueConstraint("draft_id", "revision", name="uq_requirement_baselines_revision"),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_requirement_baselines_sha256"),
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
    op.execute("DELETE FROM sync_jobs WHERE source_kind = 'requirements'")
    op.execute("DELETE FROM source_sync_state WHERE source_kind = 'requirements'")
    _kinds(KINDS_OLD)
    for table in (
        "requirement_baselines",
        "requirement_notes",
        "requirement_findings",
        "extracted_requirements",
        "requirement_analyses",
        "requirement_draft_documents",
        "requirement_revisions",
        "requirement_drafts",
    ):
        op.execute(f"REVOKE ALL ON {table} FROM {APP_ROLE}")
        op.drop_table(table)
