"""Breakdown review (INPROOM-323 / story INPROOM-48, agreed 2026-12-14).

- `breakdown_reviews`: a review of a breakdown tree: the `breakdown-review` process instance that carries its
  proposals and votes (INPROOM-43), its status and the last submitted version. At most one open review
  (`in_review` or `changes_requested`) per tree.
- `breakdown_review_comments` (insert-only): an approver's comment on one item of one proposal version.

Both have forced tenant row-level security. The application role may select and insert both, update reviews,
and delete neither.

Revision ID: 0050_breakdown_reviews
Revises: 0049_inventory_security
Create Date: 2026-12-14
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0050_breakdown_reviews"
down_revision = "0049_inventory_security"
branch_labels = None
depends_on = None

APP_ROLE = "inproom_app"


def _id() -> sa.Column:
    return sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"))


def _tenant() -> sa.Column:
    return sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False)


def _at(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


def upgrade() -> None:
    op.create_table(
        "breakdown_reviews",
        _id(),
        _tenant(),
        sa.Column("project_id", UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("tree_id", UUID(as_uuid=True), sa.ForeignKey("breakdown_trees.id"), nullable=False),
        sa.Column(
            "instance_id",
            UUID(as_uuid=True),
            sa.ForeignKey("process_instances.id"),
            nullable=False,
            unique=True,
        ),
        sa.Column("status", sa.Text, nullable=False, server_default=sa.text("'in_review'")),
        sa.Column("submission", sa.Integer, nullable=False, server_default=sa.text("1")),
        sa.Column("proposal_entry", sa.Integer, nullable=False),
        sa.Column("proposal_version", sa.Integer, nullable=False),
        sa.Column("submitted_by", sa.Text, nullable=False),
        sa.Column("version", sa.Integer, nullable=False, server_default=sa.text("1")),
        _at("created_at"),
        _at("updated_at"),
        sa.CheckConstraint(
            "status IN ('in_review','changes_requested','approved','rejected')",
            name="ck_breakdown_reviews_status",
        ),
    )
    op.create_index(
        "uq_breakdown_reviews_open",
        "breakdown_reviews",
        ["tree_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('in_review','changes_requested')"),
    )
    op.create_index("ix_breakdown_reviews_tree", "breakdown_reviews", ["tenant_id", "tree_id", "created_at"])
    op.create_table(
        "breakdown_review_comments",
        _id(),
        _tenant(),
        sa.Column("review_id", UUID(as_uuid=True), sa.ForeignKey("breakdown_reviews.id"), nullable=False),
        sa.Column("proposal_version", sa.Integer, nullable=False),
        sa.Column("ref", sa.Text, nullable=False),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("author", sa.Text, nullable=False),
        _at("created_at"),
    )
    op.create_index(
        "ix_breakdown_review_comments_review", "breakdown_review_comments", ["tenant_id", "review_id"]
    )
    for table, grants in (
        ("breakdown_reviews", "SELECT, INSERT, UPDATE"),
        ("breakdown_review_comments", "SELECT, INSERT"),
    ):
        op.execute(f"GRANT {grants} ON {table} TO {APP_ROLE}")
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            "USING (tenant_id = current_tenant()) WITH CHECK (tenant_id = current_tenant())"
        )


def downgrade() -> None:
    for table in ("breakdown_review_comments", "breakdown_reviews"):
        op.execute(f"REVOKE ALL ON {table} FROM {APP_ROLE}")
        op.drop_table(table)
