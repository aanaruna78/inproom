"""Envelope encryption of connector secrets (INPROOM-239 / story INPROOM-38).

Revision ID: 0029_secret_envelopes
Revises: 0028_model_calls
Create Date: 2026-11-30

connection_secrets gains `kms_provider` and `wrapped_key`; null in both means the row predates envelopes.
secret_tenants(): SECURITY DEFINER, tenant ids only, for `make rewrap-secrets` (each tenant's rows are then
read under RLS). The downgrade refuses while envelope rows exist: without the wrapped key they could
never be read.
"""

import sqlalchemy as sa
from alembic import op

revision = "0029_secret_envelopes"
down_revision = "0028_model_calls"
branch_labels = None
depends_on = None

APP_ROLE = "inproom_app"


def upgrade() -> None:
    op.add_column("connection_secrets", sa.Column("kms_provider", sa.Text))
    op.add_column("connection_secrets", sa.Column("wrapped_key", sa.Text))
    op.create_check_constraint(
        "ck_connection_secrets_envelope",
        "connection_secrets",
        "(kms_provider IS NULL) = (wrapped_key IS NULL)",
    )
    op.execute(
        "CREATE FUNCTION secret_tenants() RETURNS SETOF uuid LANGUAGE sql STABLE "
        "SECURITY DEFINER SET search_path = public, pg_temp "
        "AS $$ SELECT DISTINCT tenant_id FROM source_connections $$"
    )
    op.execute("REVOKE ALL ON FUNCTION secret_tenants() FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION secret_tenants() TO {APP_ROLE}")


def downgrade() -> None:
    op.execute("ALTER TABLE connection_secrets NO FORCE ROW LEVEL SECURITY")  # the owner must see every row
    found = op.get_bind().execute(
        sa.text("SELECT count(*) FROM connection_secrets WHERE wrapped_key IS NOT NULL")
    )
    if found.scalar():
        raise RuntimeError("connection_secrets holds envelope rows; revoke those connections first")
    op.execute("ALTER TABLE connection_secrets FORCE ROW LEVEL SECURITY")
    op.execute("DROP FUNCTION secret_tenants()")
    op.drop_constraint("ck_connection_secrets_envelope", "connection_secrets")
    op.drop_column("connection_secrets", "wrapped_key")
    op.drop_column("connection_secrets", "kms_provider")
