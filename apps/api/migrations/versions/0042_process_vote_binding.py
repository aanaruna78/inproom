"""Votes bound to proposal versions (INPROOM-286 / story INPROOM-43).

Revision ID: 0042_process_vote_binding
Revises: 0041_process_proposals
Create Date: 2026-12-13

process_votes gains the proposal it approves or rejects, that proposal's SHA-256 as the voter saw it, the
voter's tenant roles at the vote, and the approval's expiry. A person votes once per proposal version while
that vote is fresh; after their approval expires or they lose the right, they may approve the same version
again. The runtime checks this under the instance lock, so the old (instance, entry, voter) constraint goes
and an index on (proposal, voter) remains. Votes recorded before this release name no proposal and never
count.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0042_process_vote_binding"
down_revision = "0041_process_proposals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "process_votes", sa.Column("proposal_id", UUID(as_uuid=True), sa.ForeignKey("process_proposals.id"))
    )
    op.add_column("process_votes", sa.Column("proposal_sha256", sa.Text))
    op.add_column(
        "process_votes",
        sa.Column("voter_roles", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
    )
    op.add_column("process_votes", sa.Column("expires_at", sa.DateTime(timezone=True)))
    op.drop_constraint("uq_process_votes_voter", "process_votes", type_="unique")
    op.create_index("ix_process_votes_proposal_voter", "process_votes", ["proposal_id", "voter"])


def downgrade() -> None:
    op.drop_index("ix_process_votes_proposal_voter", "process_votes")
    op.execute("DELETE FROM process_votes WHERE proposal_id IS NOT NULL")  # bound votes: no meaning before
    op.create_unique_constraint("uq_process_votes_voter", "process_votes", ["instance_id", "entry", "voter"])
    for column in ("expires_at", "voter_roles", "proposal_sha256", "proposal_id"):
        op.drop_column("process_votes", column)
