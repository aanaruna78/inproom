"""Breakdown matching against the migration inventory (INPROOM-315 / story INPROOM-47).

- The migration inventory records each issue's Jira security level (INPROOM-315 / story INPROOM-47).

Breakdown matching offers inventory issues as candidates, and secured issues must never appear there unless
the source's security policy allows their level (INPROOM-188). Inventory rows scanned before this column
existed have no level; matching treats such an inventory as stale until the next scan.
- Breakdown runs gain the `match` action: match the tree's Epics and Stories against the existing Jira scope.

Revision ID: 0049_inventory_security
Revises: 0048_breakdown
Create Date: 2026-12-14
"""

import sqlalchemy as sa
from alembic import op

revision = "0049_inventory_security"
down_revision = "0048_breakdown"
branch_labels = None
depends_on = None


ACTIONS = "'generate','expand','regenerate','suggest_missing'"


def _actions(values: str, valid: bool = True) -> None:
    op.drop_constraint("ck_breakdown_runs_action", "breakdown_runs", type_="check")
    op.execute(
        f"ALTER TABLE breakdown_runs ADD CONSTRAINT ck_breakdown_runs_action CHECK (action IN ({values}))"
        + ("" if valid else " NOT VALID")
    )


def upgrade() -> None:
    op.add_column("migration_issues", sa.Column("security_level", sa.Text(), nullable=True))
    _actions(ACTIONS + ",'match'")


def downgrade() -> None:
    _actions(ACTIONS, valid=False)  # past match runs stay as history; new ones are refused
    op.drop_column("migration_issues", "security_level")
