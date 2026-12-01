"""Which customer key paid for a model call (INPROOM-241 / story INPROOM-38).

Revision ID: 0031_model_call_keys
Revises: 0030_model_keys
Create Date: 2026-11-30

model_calls gains `key_id` and `key_version`; null in both: no customer key was used. Still append-only.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0031_model_call_keys"
down_revision = "0030_model_keys"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("model_calls", sa.Column("key_id", UUID(as_uuid=True)))
    op.add_column("model_calls", sa.Column("key_version", sa.Integer))
    op.create_check_constraint(
        "ck_model_calls_key", "model_calls", "(key_id IS NULL) = (key_version IS NULL)"
    )
    op.create_foreign_key(
        "fk_model_calls_key", "model_calls", "model_keys", ["tenant_id", "key_id"], ["tenant_id", "id"]
    )


def downgrade() -> None:
    op.drop_constraint("fk_model_calls_key", "model_calls")
    op.drop_constraint("ck_model_calls_key", "model_calls")
    op.drop_column("model_calls", "key_version")
    op.drop_column("model_calls", "key_id")
