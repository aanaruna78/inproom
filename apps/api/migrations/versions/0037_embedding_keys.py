"""Which key made each vector (INPROOM-267 / story INPROOM-249).

Revision ID: 0037_embedding_keys
Revises: 0036_model_budgets
Create Date: 2026-12-03

`chunk_embeddings.key_id` and `key_version`: the project's own model key that embedded the text, or
null for the deployment's key or none. Provenance only: vectors stay shared within the tenant by (tenant,
model, sha256). No foreign key, on purpose: model keys are never deleted, and a key check on every insert
would take a lock on `model_keys` against rotations and revocations (compare INPROOM-265).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0037_embedding_keys"
down_revision = "0036_model_budgets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chunk_embeddings", sa.Column("key_id", UUID(as_uuid=True)))
    op.add_column("chunk_embeddings", sa.Column("key_version", sa.Integer))
    op.create_check_constraint(
        "ck_chunk_embeddings_key", "chunk_embeddings", "(key_id IS NULL) = (key_version IS NULL)"
    )


def downgrade() -> None:
    op.drop_constraint("ck_chunk_embeddings_key", "chunk_embeddings", type_="check")
    op.drop_column("chunk_embeddings", "key_version")
    op.drop_column("chunk_embeddings", "key_id")
