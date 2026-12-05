"""Durable process instances (INPROOM-279 / story INPROOM-42).

Revision ID: 0039_process_instances
Revises: 0038_process_definitions
Create Date: 2026-12-05

- process_instances: one running (or finished) process per row; its state moves only through the engine.
- process_steps: the journal. Insert and read only: a step is never changed or removed.
- process_evidence: evidence attached to a stage entry. Insert and read only.
- process_votes: one approve or reject per person per stage entry. Insert and read only.
- process_effects: the effect ledger. Every external action is recorded here before it is sent.
- sync_jobs gains the `process` kind: agent steps and timers run on the existing leased queue.
All tables are tenant-scoped with forced RLS.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0039_process_instances"
down_revision = "0038_process_definitions"
branch_labels = None
depends_on = None

APP_ROLE = "inproom_app"
KINDS_OLD = (
    "'git','jira','confluence','connection','migration','derive','purge','sweep','code','embed','graph'"
)
KINDS_NEW = KINDS_OLD + ",'process'"
GRANTS = {
    "process_instances": "SELECT, INSERT, UPDATE",
    "process_steps": "SELECT, INSERT",
    "process_evidence": "SELECT, INSERT",
    "process_votes": "SELECT, INSERT",
    "process_effects": "SELECT, INSERT, UPDATE",
}


def _kinds(kinds: str) -> None:
    for table, name in (
        ("sync_jobs", "ck_sync_jobs_kind"),
        ("source_sync_state", "ck_source_sync_state_kind"),
    ):
        op.drop_constraint(name, table, type_="check")
        op.create_check_constraint(name, table, f"source_kind IN ({kinds})")


def _tenant() -> sa.Column:
    return sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False)


def _instance() -> sa.Column:
    return sa.Column("instance_id", UUID(as_uuid=True), sa.ForeignKey("process_instances.id"), nullable=False)


def _at(name: str = "at") -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


def upgrade() -> None:
    op.create_table(
        "process_instances",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        _tenant(),
        sa.Column("project_id", UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("process_key", sa.Text, nullable=False),
        sa.Column("process_version", sa.Integer, nullable=False),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("inputs", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("stage", sa.Text, nullable=False),
        sa.Column("entry", sa.Integer, nullable=False, server_default="1"),
        sa.Column("status", sa.Text, nullable=False, server_default="active"),
        sa.Column("attempt", sa.Integer, nullable=False, server_default="1"),
        sa.Column("proposer", sa.Text),
        sa.Column("hold", JSONB),
        sa.Column("due_at", sa.DateTime(timezone=True)),
        sa.Column("started_by", sa.Text, nullable=False),
        _at("created_at"),
        _at("updated_at"),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "status IN ('active','held','completed','failed','cancelled')", name="ck_process_instances_status"
        ),
        sa.CheckConstraint("entry >= 1 AND attempt >= 1", name="ck_process_instances_counts"),
    )
    op.create_index(
        "ix_process_instances_project", "process_instances", ["project_id", "status", "created_at"]
    )
    op.create_index(
        "ix_process_instances_due",
        "process_instances",
        ["due_at"],
        postgresql_where=sa.text("status = 'active' AND due_at IS NOT NULL"),
    )
    op.create_table(
        "process_steps",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        _tenant(),
        _instance(),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("entry", sa.Integer, nullable=False),
        sa.Column("from_stage", sa.Text),
        sa.Column("to_stage", sa.Text, nullable=False),
        sa.Column("outcome", sa.Text),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("attempt", sa.Integer, nullable=False),
        sa.Column("actor", sa.Text, nullable=False),
        sa.Column("system", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("evidence", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("detail", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        _at(),
        sa.CheckConstraint(
            "kind IN ('start','move','hold','resume','cancel','settle','migrate')",
            name="ck_process_steps_kind",
        ),
    )
    op.create_index("ix_process_steps_instance", "process_steps", ["instance_id", "id"])
    op.create_table(
        "process_evidence",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        _tenant(),
        _instance(),
        sa.Column("entry", sa.Integer, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("ref", sa.Text, nullable=False),
        sa.Column("added_by", sa.Text, nullable=False),
        _at(),
        sa.UniqueConstraint("instance_id", "entry", "kind", "ref", name="uq_process_evidence"),
    )
    op.create_table(
        "process_votes",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        _tenant(),
        _instance(),
        sa.Column("entry", sa.Integer, nullable=False),
        sa.Column("stage", sa.Text, nullable=False),
        sa.Column("voter", sa.Text, nullable=False),
        sa.Column("decision", sa.Text, nullable=False),
        sa.Column("comment", sa.Text),
        _at(),
        sa.UniqueConstraint("instance_id", "entry", "voter", name="uq_process_votes_voter"),
        sa.CheckConstraint("decision IN ('approve','reject')", name="ck_process_votes_decision"),
    )
    op.create_table(
        "process_effects",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        _tenant(),
        _instance(),
        sa.Column("key", sa.Text, nullable=False),
        sa.Column("entry", sa.Integer, nullable=False),
        sa.Column("attempt", sa.Integer, nullable=False),
        sa.Column("action", sa.Text, nullable=False),
        sa.Column("repeatable", sa.Boolean, nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default="started"),
        sa.Column("sends", sa.Integer, nullable=False, server_default="1"),
        sa.Column("request_sha256", sa.Text, nullable=False),
        sa.Column("result", JSONB),
        sa.Column("error", JSONB),
        _at("created_at"),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("tenant_id", "key", name="uq_process_effects_key"),
        sa.CheckConstraint(
            "status IN ('started','succeeded','failed','unknown','settled')", name="ck_process_effects_status"
        ),
    )
    for table, grants in GRANTS.items():
        op.execute(f"GRANT {grants} ON {table} TO {APP_ROLE}")
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            "USING (tenant_id = current_tenant()) WITH CHECK (tenant_id = current_tenant())"
        )
    _kinds(KINDS_NEW)


def downgrade() -> None:
    op.execute("DELETE FROM sync_jobs WHERE source_kind = 'process'")
    op.execute("DELETE FROM source_sync_state WHERE source_kind = 'process'")
    _kinds(KINDS_OLD)
    for table in reversed(list(GRANTS)):
        op.execute(f"REVOKE ALL ON {table} FROM {APP_ROLE}")
        op.drop_table(table)
