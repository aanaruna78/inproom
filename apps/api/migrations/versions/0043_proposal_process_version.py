"""Proposals keep the process version they were submitted under (INPROOM-291 / story INPROOM-43).

A proposal is assessed against the approval policy of its own definition version (definitions are
immutable), never the instance's current one. Otherwise migrating an instance to a version with a lower
quorum, another scope or a shorter expiry would reinterpret the votes of its earlier stage entries.

Existing rows are backfilled from the journal: the version in force at a proposal's entry is the
`from_version` of the first migration after that entry, or else the instance's current version. Forced row
security is lifted on the three tables for the backfill only, so the owner sees every tenant's rows.

Revision ID: 0043_proposal_process_version
Revises: 0042_process_vote_binding
Create Date: 2026-12-13
"""

import sqlalchemy as sa
from alembic import op

revision = "0043_proposal_process_version"
down_revision = "0042_process_vote_binding"
branch_labels = None
depends_on = None

TABLES = ("process_proposals", "process_steps", "process_instances")


def upgrade() -> None:
    op.add_column("process_proposals", sa.Column("process_version", sa.Integer))
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        UPDATE process_proposals p SET process_version = COALESCE(
            (SELECT (s.detail->>'from_version')::int FROM process_steps s
              WHERE s.instance_id = p.instance_id AND s.kind = 'migrate' AND s.entry > p.entry
              ORDER BY s.entry LIMIT 1),
            (SELECT i.process_version FROM process_instances i WHERE i.id = p.instance_id))
        """
    )
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.alter_column("process_proposals", "process_version", nullable=False)


def downgrade() -> None:
    op.drop_column("process_proposals", "process_version")
