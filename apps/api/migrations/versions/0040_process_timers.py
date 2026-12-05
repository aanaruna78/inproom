"""Process timers and the starter's roles (INPROOM-280 / story INPROOM-42).

Revision ID: 0040_process_timers
Revises: 0039_process_instances
Create Date: 2026-12-05

- process_instances.starter_roles: the tenant roles the starter's token carried. The worker runs agent steps
  as the starter and has no token, so it rebuilds their access from these roles and their current memberships.
- enqueue_due_process_timers(tenant): SECURITY DEFINER. Queues one `process` job per active instance whose
  stage is overdue (hints {"timer": entry}), joining a job already queued for it. The worker raises the
  timeout only if the instance is still in that entry.
- process_instances gets the owner-only, read-only sync_maintenance policy the function needs.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0040_process_timers"
down_revision = "0039_process_instances"
branch_labels = None
depends_on = None

APP_ROLE = "inproom_app"
SIGNATURE = "enqueue_due_process_timers(uuid)"
FUNCTION = """
CREATE FUNCTION enqueue_due_process_timers(p_tenant uuid DEFAULT NULL)
RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    queued integer := 0;
BEGIN
    WITH due AS (
        SELECT id, tenant_id, project_id, entry
          FROM process_instances
         WHERE status = 'active' AND due_at <= now() AND (p_tenant IS NULL OR tenant_id = p_tenant)
         ORDER BY due_at
         LIMIT 500
    ), inserted AS (
        INSERT INTO sync_jobs (tenant_id, project_id, source_kind, source_id, reason, mode, hints)
        SELECT tenant_id, project_id, 'process', id, 'schedule', 'incremental',
               jsonb_build_object('timer', entry)
          FROM due
        ON CONFLICT (source_kind, source_id) WHERE status = 'QUEUED'
        DO UPDATE SET hints = sync_jobs.hints || EXCLUDED.hints
        RETURNING 1
    )
    SELECT count(*) INTO queued FROM inserted;
    RETURN queued;
END;
$$;
"""


def upgrade() -> None:
    op.add_column(
        "process_instances",
        sa.Column("starter_roles", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
    )
    op.execute("CREATE POLICY sync_maintenance ON process_instances FOR SELECT TO CURRENT_USER USING (true)")
    op.execute(FUNCTION)
    op.execute(f"REVOKE ALL ON FUNCTION {SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {SIGNATURE} TO {APP_ROLE}")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION IF EXISTS {SIGNATURE}")
    op.execute("DROP POLICY IF EXISTS sync_maintenance ON process_instances")
    op.drop_column("process_instances", "starter_roles")
