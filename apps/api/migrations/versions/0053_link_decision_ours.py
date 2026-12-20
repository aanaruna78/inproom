"""What the node held when a person took Jira's value (INPROOM-340 / story INPROOM-50).

`breakdown_link_decisions.ours`: the node's value for the field right after the decision. Jira's description
cannot be split back into the node's sections, so the node keeps its own; while its value is still `ours`,
there is nothing to send, and editing it later proposes it again.

A node revision written by taking Jira's value has its own cause, `jira_taken`.

Revision ID: 0053_link_decision_ours
Revises: 0052_breakdown_links
Create Date: 2026-12-20
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0053_link_decision_ours"
down_revision = "0052_breakdown_links"
branch_labels = None
depends_on = None

CAUSE = "ck_breakdown_node_revisions_cause"
BEFORE = "cause IN ('user_create','user_edit','ai_accept','match_decision')"
AFTER = "cause IN ('user_create','user_edit','ai_accept','match_decision','jira_taken')"


def _causes(allowed: str) -> None:
    op.drop_constraint(CAUSE, "breakdown_node_revisions", type_="check")
    op.create_check_constraint(CAUSE, "breakdown_node_revisions", allowed)


def upgrade() -> None:
    op.add_column("breakdown_link_decisions", sa.Column("ours", JSONB))
    _causes(AFTER)


def downgrade() -> None:
    op.execute("UPDATE breakdown_node_revisions SET cause = 'user_edit' WHERE cause = 'jira_taken'")
    _causes(BEFORE)
    op.drop_column("breakdown_link_decisions", "ours")
