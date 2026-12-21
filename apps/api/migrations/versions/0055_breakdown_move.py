"""Moving, copying and restoring breakdown items (INPROOM-345 / story INPROOM-97, agreed 2026-12-21).

- `breakdown_nodes.removal_id`: what one removal took out together, so a restore brings it back together.
- `breakdown_node_revisions.node_version` and `position`: the item's version after the revision (a refused
  save shows what changed since the version the person had) and its place among its siblings.
- Revision causes `user_move`, `user_copy` and `restored`.

Downgrading relabels those causes `user_edit` and drops the columns.

Revision ID: 0055_breakdown_move
Revises: 0054_breakdown_remove
Create Date: 2026-12-21
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0055_breakdown_move"
down_revision = "0054_breakdown_remove"
branch_labels = None
depends_on = None

CAUSE = "ck_breakdown_node_revisions_cause"
BEFORE = "cause IN ('user_create','user_edit','ai_accept','match_decision','jira_taken','removed')"
AFTER = (
    "cause IN ('user_create','user_edit','ai_accept','match_decision','jira_taken','removed',"
    "'user_move','user_copy','restored')"
)


def _causes(allowed: str) -> None:
    op.drop_constraint(CAUSE, "breakdown_node_revisions", type_="check")
    op.create_check_constraint(CAUSE, "breakdown_node_revisions", allowed)


def upgrade() -> None:
    op.add_column("breakdown_nodes", sa.Column("removal_id", UUID(as_uuid=True)))
    op.add_column("breakdown_node_revisions", sa.Column("node_version", sa.Integer))
    op.add_column("breakdown_node_revisions", sa.Column("position", sa.Integer))
    _causes(AFTER)


def downgrade() -> None:
    op.execute(
        "UPDATE breakdown_node_revisions SET cause = 'user_edit' "
        "WHERE cause IN ('user_move','user_copy','restored')"
    )
    _causes(BEFORE)
    op.drop_column("breakdown_node_revisions", "position")
    op.drop_column("breakdown_node_revisions", "node_version")
    op.drop_column("breakdown_nodes", "removal_id")
