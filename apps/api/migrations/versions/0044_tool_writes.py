"""Tool writes in the effect ledger (INPROOM-293 / story INPROOM-44).

A tool write is an effect keyed by the approved proposal and the tool (`write:<proposal id>:<tool>`), so an
approved proposal is written at most once on its own. process_effects gains the proposal, the tool, and
when the write was last sent (a write that started longer ago than its adapter's timeout is treated as
unknown). The new status `not_sent` records a failure before anything reached the provider: the next call
sends it.

Revision ID: 0044_tool_writes
Revises: 0043_proposal_process_version
Create Date: 2026-12-13
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0044_tool_writes"
down_revision = "0043_proposal_process_version"
branch_labels = None
depends_on = None

OLD = "status IN ('started','succeeded','failed','unknown','settled')"
NEW = "status IN ('started','succeeded','failed','unknown','settled','not_sent')"


def upgrade() -> None:
    op.add_column(
        "process_effects",
        sa.Column("proposal_id", UUID(as_uuid=True), sa.ForeignKey("process_proposals.id")),
    )
    op.add_column("process_effects", sa.Column("tool", sa.Text))
    op.add_column("process_effects", sa.Column("sent_at", sa.DateTime(timezone=True)))
    op.drop_constraint("ck_process_effects_status", "process_effects", type_="check")
    op.create_check_constraint("ck_process_effects_status", "process_effects", NEW)


def downgrade() -> None:
    op.execute("UPDATE process_effects SET status = 'failed' WHERE status = 'not_sent'")
    op.drop_constraint("ck_process_effects_status", "process_effects", type_="check")
    op.create_check_constraint("ck_process_effects_status", "process_effects", OLD)
    for column in ("sent_at", "tool", "proposal_id"):
        op.drop_column("process_effects", column)
