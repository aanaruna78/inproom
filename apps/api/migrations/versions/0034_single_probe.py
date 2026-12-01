"""One recovery probe at a time, for as long as it lasts (INPROOM-254 / story INPROOM-39).

Revision ID: 0034_single_probe
Revises: 0033_model_capacity
Create Date: 2026-12-01

0033 excluded other callers for SKIP seconds only, but a probe may take longer. `model_health.probe` is now
the lease of the probe: while that lease is live the model is skipped, and only the probe's own result says
whether the model has recovered. The signatures stay, so running API processes get the fix at once.
"""

from alembic import op

revision = "0034_single_probe"
down_revision = "0033_model_capacity"
branch_labels = None
depends_on = None

FAILURES, SKIP = 5, 30


def functions(probe: bool) -> list[str]:
    """`probe`: with the single probe; without it, they behave as in 0033."""

    def new(sql: str, old: str = "") -> str:
        return sql if probe else old

    live = "EXISTS (SELECT 1 FROM model_slots p WHERE p.lease = {} AND p.expires_at > now())"
    return [
        f"""
CREATE OR REPLACE FUNCTION acquire_model_slot(p_model text, p_max integer, p_ttl integer,
                                              OUT outcome text, OUT lease uuid)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    until timestamptz;
    {new("probing uuid;")}
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended(p_model, 39));
    DELETE FROM model_slots s WHERE s.model = p_model AND s.expires_at <= now();
    SELECT h.down_until {new(", h.probe INTO until, probing", "INTO until")}
        FROM model_health h WHERE h.model = p_model;
    IF until > now() {new("OR " + live.format("probing"))} THEN
        outcome := 'down';
        RETURN;
    END IF;
    IF p_max IS NOT NULL AND (SELECT count(*) FROM model_slots s WHERE s.model = p_model) >= p_max THEN
        outcome := 'busy';
        RETURN;
    END IF;
    INSERT INTO model_slots AS s (model, expires_at) VALUES (p_model, now() + make_interval(secs => p_ttl))
        RETURNING s.lease INTO lease;
    IF until IS NOT NULL THEN -- it was down: this caller tries it, the others keep skipping it
        UPDATE model_health h SET down_until = now() + interval '{SKIP} seconds' {new(", probe = lease")}
            WHERE h.model = p_model;
    END IF;
    outcome := 'ok';
END $$
""",
        f"""
CREATE OR REPLACE FUNCTION release_model_slot(p_lease uuid, p_model text, p_result text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended(p_model, 39));
    DELETE FROM model_slots s WHERE s.lease = p_lease;
    {
            new(f'''IF EXISTS (SELECT 1 FROM model_health h WHERE h.model = p_model
               AND {live.format("h.probe")}) THEN
        RETURN; -- an older call ended (its own lease is gone): it says nothing about the recovery
    END IF;
    UPDATE model_health h SET probe = NULL WHERE h.model = p_model AND h.probe = p_lease;''')
        }
    IF p_result = 'ok' THEN
        DELETE FROM model_health h WHERE h.model = p_model;
    ELSIF p_result = 'failed' THEN
        INSERT INTO model_health AS h (model, failures) VALUES (p_model, 1)
            ON CONFLICT (model) DO UPDATE SET failures = h.failures + 1;
        UPDATE model_health h SET down_until = now() + interval '{SKIP} seconds'
            WHERE h.model = p_model AND h.failures >= {FAILURES};
    END IF;
END $$
""",
        f"""
CREATE OR REPLACE FUNCTION model_states() RETURNS TABLE (model text, in_use bigint, down boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT coalesce(s.model, h.model), coalesce(s.n, 0),
           coalesce(h.down_until > now(), false) {new("OR " + live.format("h.probe"))}
      FROM (SELECT x.model, count(*) AS n FROM model_slots x WHERE x.expires_at > now() GROUP BY 1) s
      FULL JOIN model_health h ON h.model = s.model
$$
""",
    ]


def upgrade() -> None:
    op.execute("ALTER TABLE model_health ADD COLUMN probe uuid")
    for body in functions(probe=True):
        op.execute(body)


def downgrade() -> None:
    for body in functions(probe=False):
        op.execute(body)
    op.execute("ALTER TABLE model_health DROP COLUMN probe")
