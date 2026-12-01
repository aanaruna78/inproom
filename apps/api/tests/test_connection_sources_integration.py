"""INPROOM-245: the attention list reads only what each connection needs. Rows are counted, not timed."""

import uuid

import pytest
from sqlalchemy import event, text

from app.db import get_engine, tenant_session
from app.modules import connection_health
from tests import test_confluence_sources_integration as helpers
from tests.sync_helpers import run_sync

env = helpers.env
selected = helpers.selected
pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("no_content_jobs")]


def read(e):
    """(the connection's sources, sync-state rows the database returned for them)"""
    counted = []

    def count(conn, cursor, statement, parameters, context, executemany):
        if "FROM source_sync_state" in statement:
            counted.append(cursor.rowcount)

    with tenant_session(e.tenant) as conn:
        stmt = text("SELECT * FROM source_connections WHERE id=:c")
        row = conn.execute(stmt, {"c": e.cid}).mappings().one()
        event.listen(get_engine(), "after_cursor_execute", count)
        try:
            found = connection_health.connection_sources(conn, e.tenant, dict(row))
        finally:
            event.remove(get_engine(), "after_cursor_execute", count)
    return found, sum(counted)


def add_other_states(e, n):
    """Sync states of other connections' sources, all of the same provider."""
    with get_engine().begin() as conn:
        for _ in range(n):
            conn.execute(
                text(
                    "INSERT INTO source_sync_state (tenant_id, project_id, source_kind, source_id) "
                    "VALUES (:t, :p, 'confluence', :s)"
                ),
                {"t": e.tenant, "p": e.pid, "s": uuid.uuid4()},
            )


def test_other_connections_do_not_add_rows_or_change_the_result(selected):
    e = selected
    assert run_sync({"confluence": e.conf.transport()}, e.tenant)["status"] == "SUCCEEDED"
    before, rows = read(e)
    assert rows == 1 and before[0]["freshness"] == "fresh" and before[0]["data_as_of"]
    add_other_states(e, 25)
    after, rows = read(e)
    assert after == before and rows == 1


def test_a_connection_without_sources_reads_no_states(selected):
    e = selected
    add_other_states(e, 3)
    e.cid = e.connect(name="Unused").json()["id"]
    assert read(e) == ([], 0)
