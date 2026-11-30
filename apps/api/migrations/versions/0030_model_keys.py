"""Customer model keys and their project grants (INPROOM-240 / story INPROOM-38).

Revision ID: 0030_model_keys
Revises: 0029_secret_envelopes
Create Date: 2026-11-30

`model_keys` holds only envelope ciphertext (app.connectors.kms), and none once revoked. Rows are
never deleted.
`model_key_grants`: at most one key per project and model. Forced RLS on both.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0030_model_keys"
down_revision = "0029_secret_envelopes"
branch_labels = None
depends_on = None

APP_ROLE = "inproom_app"
GRANTS = {"model_keys": "SELECT, INSERT, UPDATE", "model_key_grants": "SELECT, INSERT, DELETE"}

_FUNCTION = (
    "CREATE OR REPLACE FUNCTION secret_tenants() RETURNS SETOF uuid LANGUAGE sql STABLE "
    "SECURITY DEFINER SET search_path = public, pg_temp "
)


def _now(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


def upgrade() -> None:
    op.create_table(
        "model_keys",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("adapter", sa.Text, nullable=False),
        sa.Column("base_url", sa.Text, nullable=False),
        sa.Column("origin", sa.Text, nullable=False),
        sa.Column("version", sa.Integer, nullable=False, server_default="1"),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("verified", sa.Boolean, nullable=False),
        sa.Column("key_hash", sa.Text, nullable=False),
        sa.Column("kms_provider", sa.Text),
        sa.Column("key_id", sa.Text),
        sa.Column("wrapped_key", sa.Text),
        sa.Column("nonce", sa.LargeBinary),
        sa.Column("ciphertext", sa.LargeBinary),
        sa.Column("last_used_at", sa.DateTime(timezone=True)),
        sa.Column("last_rejected_at", sa.DateTime(timezone=True)),
        sa.Column("created_by", sa.Text, nullable=False),
        _now("created_at"),
        _now("updated_at"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_model_keys_tenant_id"),
        sa.UniqueConstraint("tenant_id", "name", name="uq_model_keys_name"),
        sa.CheckConstraint("status IN ('ACTIVE','REVOKED')", name="ck_model_keys_status"),
        sa.CheckConstraint(
            "num_nonnulls(kms_provider, key_id, wrapped_key, nonce, ciphertext) = "
            "CASE status WHEN 'ACTIVE' THEN 5 ELSE 0 END",
            name="ck_model_keys_secret",
        ),
    )
    op.create_table(
        "model_key_grants",
        sa.Column("tenant_id", UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", UUID(as_uuid=True), nullable=False),
        sa.Column("model_name", sa.Text, nullable=False),
        sa.Column("key_id", UUID(as_uuid=True), nullable=False),
        sa.Column("granted_by", sa.Text, nullable=False),
        _now("created_at"),
        sa.PrimaryKeyConstraint("project_id", "model_name", name="pk_model_key_grants"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "project_id"],
            ["projects.tenant_id", "projects.id"],
            name="fk_model_key_grants_project",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "key_id"],
            ["model_keys.tenant_id", "model_keys.id"],
            name="fk_model_key_grants_key",
        ),
    )
    op.create_index("ix_model_key_grants_key", "model_key_grants", ["key_id"])
    for table, privileges in GRANTS.items():
        op.execute(f"GRANT {privileges} ON {table} TO {APP_ROLE}")
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            "USING (tenant_id = current_tenant()) WITH CHECK (tenant_id = current_tenant())"
        )

    # secret_tenants() runs as the migration owner, whom forced RLS also binds (as in 0007).
    owner = op.get_bind().execute(sa.text("SELECT current_user")).scalar()
    op.execute(f'CREATE POLICY sync_maintenance ON model_keys FOR SELECT TO "{owner}" USING (true)')
    op.execute(
        _FUNCTION + "AS $$ SELECT tenant_id FROM source_connections UNION SELECT tenant_id FROM model_keys $$"
    )


def downgrade() -> None:
    op.execute(_FUNCTION + "AS $$ SELECT DISTINCT tenant_id FROM source_connections $$")
    for table in reversed(GRANTS):
        op.execute(f"REVOKE ALL ON {table} FROM {APP_ROLE}")
        op.drop_table(table)
