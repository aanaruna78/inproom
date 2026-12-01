"""Model capacity and health, shared by all API processes (INPROOM-251 / story INPROOM-39).

Revision ID: 0033_model_capacity
Revises: 0032_model_regions
Create Date: 2026-12-01

`model_slots` (leases of calls in flight) and `model_health` are deployment-wide and hold no tenant data. The
application role has no access to the tables, only to three narrow SECURITY DEFINER functions (as in 0007).
A lease ends by itself after a crash. After FAILURES failures in a row a model is skipped for SKIP seconds;
then one caller is let through, and the others wait for its result.
"""

from alembic import op

revision = "0033_model_capacity"
down_revision = "0032_model_regions"
branch_labels = None
depends_on = None

APP_ROLE = "inproom_app"
FAILURES, SKIP = 5, 30

TABLES = """
CREATE TABLE model_slots (
    lease uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    model text NOT NULL,
    expires_at timestamptz NOT NULL
);
CREATE INDEX ix_model_slots_model ON model_slots (model);
CREATE TABLE model_health (
    model text PRIMARY KEY,
    failures integer NOT NULL DEFAULT 0,
    down_until timestamptz
);
"""

FUNCTIONS = {
    "acquire_model_slot(text, integer, integer)": f"""
CREATE FUNCTION acquire_model_slot(p_model text, p_max integer, p_ttl integer,
                                   OUT outcome text, OUT lease uuid)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    until timestamptz;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended(p_model, 39));
    DELETE FROM model_slots s WHERE s.model = p_model AND s.expires_at <= now();
    SELECT h.down_until INTO until FROM model_health h WHERE h.model = p_model;
    IF until > now() THEN
        outcome := 'down';
        RETURN;
    END IF;
    IF p_max IS NOT NULL AND (SELECT count(*) FROM model_slots s WHERE s.model = p_model) >= p_max THEN
        outcome := 'busy';
        RETURN;
    END IF;
    IF until IS NOT NULL THEN -- it was down: this caller tries it, the others keep skipping it
        UPDATE model_health h SET down_until = now() + interval '{SKIP} seconds' WHERE h.model = p_model;
    END IF;
    INSERT INTO model_slots AS s (model, expires_at) VALUES (p_model, now() + make_interval(secs => p_ttl))
        RETURNING s.lease INTO lease;
    outcome := 'ok';
END $$
""",
    "release_model_slot(uuid, text, text)": f"""
CREATE FUNCTION release_model_slot(p_lease uuid, p_model text, p_result text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended(p_model, 39));
    DELETE FROM model_slots s WHERE s.lease = p_lease;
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
    "model_states()": """
CREATE FUNCTION model_states() RETURNS TABLE (model text, in_use bigint, down boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT coalesce(s.model, h.model), coalesce(s.n, 0), coalesce(h.down_until > now(), false)
      FROM (SELECT x.model, count(*) AS n FROM model_slots x WHERE x.expires_at > now() GROUP BY 1) s
      FULL JOIN model_health h ON h.model = s.model
$$
""",
}


def upgrade() -> None:
    op.execute(TABLES)
    for signature, body in FUNCTIONS.items():
        op.execute(body)
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {APP_ROLE}")


def downgrade() -> None:
    for signature in FUNCTIONS:
        op.execute(f"DROP FUNCTION {signature}")
    op.execute("DROP TABLE model_health")
    op.execute("DROP TABLE model_slots")
