"""Audit and evidence retention (INPROOM-301 / story INPROOM-45, agreed 2026-12-13).

- `tenant_audit_settings`: one row per tenant with `retention_years` (1 to 10); no row means 7.
- `purge_audit_evidence(tenant, cutoff)`: SECURITY DEFINER, the only path that deletes evidence or audit
  events (the application role still cannot). It deletes the tenant's evidence chains whose last record is
  older than the cutoff, unless their write is still open (started, unknown, not_sent, or settled to be sent
  again), and the tenant's audit events older than the cutoff. It refuses a cutoff less than a year ago (the
  shortest retention), so no caller can purge recent evidence. It returns the counts.
- `enqueue_due_audit_purges(interval, tenant)`: SECURITY DEFINER, one coalesced `audit_purge` job per due
  tenant (source_id = tenant id, no project), like 0014's sweeps. The worker's schedule tick calls it.
- FORCE ROW LEVEL SECURITY applies to the functions' owner too, so the tables they touch get owner-only
  `sync_maintenance` policies (as 0007 and 0013 did).

Revision ID: 0046_audit_retention
Revises: 0045_evidence_records
Create Date: 2026-12-13
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0046_audit_retention"
down_revision = "0045_evidence_records"
branch_labels = None
depends_on = None

APP_ROLE = "inproom_app"
KINDS_OLD = (
    "'git','jira','confluence','connection','migration','derive','purge','sweep','code','embed','graph',"
    "'process'"
)
KINDS_NEW = KINDS_OLD + ",'audit_purge'"
PURGE = "purge_audit_evidence(uuid, timestamptz)"
ENQUEUE = "enqueue_due_audit_purges(integer, uuid)"
MAINTAINED = ("evidence_records", "audit_events", "process_effects")

FUNCTIONS = """
CREATE FUNCTION purge_audit_evidence(p_tenant uuid, p_cutoff timestamptz)
RETURNS TABLE (chains integer, records integer, events integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_chains integer := 0;
    v_records integer := 0;
    v_events integer := 0;
BEGIN
    IF p_tenant IS NULL OR p_cutoff IS NULL OR p_cutoff > now() - interval '1 year' THEN
        RAISE EXCEPTION 'audit purge refused: the cutoff must be at least a year ago (got %)', p_cutoff
            USING ERRCODE = 'check_violation';
    END IF;
    WITH finished AS (
        SELECT r.chain
          FROM evidence_records r
         WHERE r.tenant_id = p_tenant
         GROUP BY r.chain
        HAVING max(r.recorded_at) < p_cutoff
           AND NOT EXISTS (
               SELECT 1 FROM process_effects f
                WHERE f.tenant_id = p_tenant AND f.key = r.chain
                  AND f.status IN ('started','unknown','not_sent','settled'))
    ), gone AS (
        DELETE FROM evidence_records r USING finished f
         WHERE r.tenant_id = p_tenant AND r.chain = f.chain
        RETURNING r.chain
    )
    SELECT count(DISTINCT chain), count(*) INTO v_chains, v_records FROM gone;
    DELETE FROM audit_events a WHERE a.tenant_id = p_tenant AND a.occurred_at < p_cutoff;
    GET DIAGNOSTICS v_events = ROW_COUNT;
    RETURN QUERY SELECT v_chains, v_records, v_events;
END;
$$;

CREATE FUNCTION enqueue_due_audit_purges(p_interval_seconds integer, p_tenant uuid DEFAULT NULL)
RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    queued integer := 0;
BEGIN
    WITH due AS (
        SELECT t.id AS tenant_id
          FROM tenants t
          LEFT JOIN source_sync_state st ON st.source_kind = 'audit_purge' AND st.source_id = t.id
         WHERE (st.next_due_at IS NULL OR st.next_due_at <= now())
           AND (p_tenant IS NULL OR t.id = p_tenant)
    ), inserted AS (
        INSERT INTO sync_jobs (tenant_id, project_id, source_kind, source_id, reason, mode)
        SELECT tenant_id, NULL, 'audit_purge', tenant_id, 'schedule', 'incremental' FROM due
        ON CONFLICT (source_kind, source_id) WHERE status = 'QUEUED' DO NOTHING
        RETURNING 1
    ), scheduled AS (
        INSERT INTO source_sync_state (tenant_id, project_id, source_kind, source_id, next_due_at)
        SELECT tenant_id, NULL, 'audit_purge', tenant_id, now() + make_interval(secs => p_interval_seconds)
          FROM due
        ON CONFLICT (source_kind, source_id) DO UPDATE SET next_due_at = EXCLUDED.next_due_at
        RETURNING 1
    )
    SELECT count(*) INTO queued FROM inserted;
    RETURN queued;
END;
$$;
"""


def _kinds(kinds: str) -> None:
    for table, name in (
        ("sync_jobs", "ck_sync_jobs_kind"),
        ("source_sync_state", "ck_source_sync_state_kind"),
    ):
        op.drop_constraint(name, table, type_="check")
        op.create_check_constraint(name, table, f"source_kind IN ({kinds})")


def upgrade() -> None:
    op.create_table(
        "tenant_audit_settings",
        sa.Column("tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), primary_key=True),
        sa.Column("retention_years", sa.Integer, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_by", sa.Text, nullable=False),
        sa.CheckConstraint("retention_years BETWEEN 1 AND 10", name="ck_tenant_audit_settings_years"),
    )
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON tenant_audit_settings TO {APP_ROLE}")
    op.execute("ALTER TABLE tenant_audit_settings ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE tenant_audit_settings FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON tenant_audit_settings "
        "USING (tenant_id = current_tenant()) WITH CHECK (tenant_id = current_tenant())"
    )
    _kinds(KINDS_NEW)
    for table in MAINTAINED:
        op.execute(
            f"CREATE POLICY sync_maintenance ON {table} TO CURRENT_USER USING (true) WITH CHECK (true)"
        )
    op.execute(FUNCTIONS)
    for signature in (PURGE, ENQUEUE):
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {APP_ROLE}")


def downgrade() -> None:
    for signature in (PURGE, ENQUEUE):
        op.execute(f"DROP FUNCTION IF EXISTS {signature}")
    for table in MAINTAINED:
        op.execute(f"DROP POLICY IF EXISTS sync_maintenance ON {table}")
    op.execute("DELETE FROM sync_jobs WHERE source_kind = 'audit_purge'")
    op.execute("DELETE FROM source_sync_state WHERE source_kind = 'audit_purge'")
    _kinds(KINDS_OLD)
    op.execute(f"REVOKE ALL ON tenant_audit_settings FROM {APP_ROLE}")
    op.drop_table("tenant_audit_settings")
