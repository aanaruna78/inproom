"""Removing breakdown items (INPROOM-344 / story INPROOM-50, agreed 2026-12-20).

`breakdown_nodes.removed_at`, `removed_by` and `removed_reason`: a removed node leaves the tree and everything
computed from it. Its row stays, with its revisions, decisions and publish history, and so does its `ref`,
which is never given to another node. The revision a removal writes has its own cause, `removed`.

Downgrading puts removed nodes back in the tree: export or settle them first.

Revision ID: 0054_breakdown_remove
Revises: 0053_link_decision_ours
Create Date: 2026-12-20
"""

import sqlalchemy as sa
from alembic import op

revision = "0054_breakdown_remove"
down_revision = "0053_link_decision_ours"
branch_labels = None
depends_on = None

CAUSE = "ck_breakdown_node_revisions_cause"
BEFORE = "cause IN ('user_create','user_edit','ai_accept','match_decision','jira_taken')"
AFTER = "cause IN ('user_create','user_edit','ai_accept','match_decision','jira_taken','removed')"


def _causes(allowed: str) -> None:
    op.drop_constraint(CAUSE, "breakdown_node_revisions", type_="check")
    op.create_check_constraint(CAUSE, "breakdown_node_revisions", allowed)


def upgrade() -> None:
    op.add_column("breakdown_nodes", sa.Column("removed_at", sa.DateTime(timezone=True)))
    op.add_column("breakdown_nodes", sa.Column("removed_by", sa.Text))
    op.add_column("breakdown_nodes", sa.Column("removed_reason", sa.Text))
    op.create_check_constraint(
        "ck_breakdown_nodes_removed", "breakdown_nodes", "(removed_at IS NULL) = (removed_by IS NULL)"
    )
    _causes(AFTER)


def downgrade() -> None:
    op.execute("UPDATE breakdown_node_revisions SET cause = 'user_edit' WHERE cause = 'removed'")
    _causes(BEFORE)
    op.drop_constraint("ck_breakdown_nodes_removed", "breakdown_nodes", type_="check")
    for column in ("removed_reason", "removed_by", "removed_at"):
        op.drop_column("breakdown_nodes", column)
