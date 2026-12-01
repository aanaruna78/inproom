"""INPROOM-244: a page about connections shows one moment, even if the worker commits while it is read."""

import pytest
from sqlalchemy import text

from app.db import get_engine, tenant_session
from app.modules import connection_health, sync_status
from tests import test_confluence_sources_integration as helpers
from tests.fakes import confluence as fc
from tests.sync_helpers import run_sync

env = helpers.env
selected = helpers.selected
pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("no_content_jobs")]


def break_token(e):
    """The provider rejects the token and the worker's next sync records it, as one commit."""
    e.conf.users[fc.VALID_TOKEN].valid = False
    with get_engine().begin() as conn:  # the sync notices, not a health check
        conn.execute(
            text("DELETE FROM sync_jobs WHERE tenant_id=:t AND source_kind='connection'"), {"t": e.tenant}
        )
        conn.execute(
            text(
                "UPDATE source_sync_state SET next_due_at = now() + "
                "CASE source_kind WHEN 'connection' THEN interval '1 day' ELSE interval '0' END "
                "WHERE tenant_id=:t"
            ),
            {"t": e.tenant},
        )
    out = run_sync({"confluence": e.conf.transport()}, e.tenant)
    assert out["status"] == "FAILED" and out["error"] == "CREDENTIAL_INVALID", out


def attention(e):
    r = e.client.get("/v1/connections/attention", headers=e.h()).json()
    return [(x["status"], [p["code"] for p in x["problems"]]) for x in r]


def sources(e):
    r = e.client.get(f"/v1/connections/{e.cid}/sources", headers=e.h()).json()
    return [(s["freshness"], (s["problem"] or {}).get("code")) for s in r]


def impact(e):
    r = e.client.get(f"/v1/connections/{e.cid}/impact", headers=e.h()).json()
    return [r["status"], *[(s["freshness"], (s["problem"] or {}).get("code")) for s in r["sources"]]]


def status(e):
    r = e.client.get(f"/v1/projects/{e.pid}/sources/sync-status", headers=e.h()).json()
    return [(s["health"], (s["last_error"] or {}).get("code")) for s in r["sources"]]


@pytest.mark.parametrize(
    ("read", "module", "between"),
    [
        (attention, connection_health, "connection_sources"),
        (sources, connection_health, "connection_sources"),
        (impact, connection_health, "connection_sources"),
        (status, sync_status, "_sources"),
    ],
    ids=["attention", "sources", "impact", "sync-status"],
)
def test_a_commit_while_a_page_is_read_does_not_mix_two_moments(selected, monkeypatch, read, module, between):
    e = selected
    run_sync({"confluence": e.conf.transport()}, e.tenant)
    before, real, done = read(e), getattr(module, between), []

    def commit_in_between(*args):
        # connection_sources is the second read; _sources is the first, so the commit comes after it
        found = real(*args) if between == "_sources" else None
        if not done:
            done.append(1)
            break_token(e)
        return found if found is not None else real(*args)

    monkeypatch.setattr(module, between, commit_in_between)
    during = read(e)
    monkeypatch.undo()
    after = read(e)
    assert done and before != after
    assert during == before  # one moment, not a mix of both
    assert during != after


def test_a_consistent_session_is_read_only(selected):
    with pytest.raises(Exception, match="read-only transaction"):
        with tenant_session(selected.tenant, consistent=True) as conn:
            conn.execute(text("UPDATE source_connections SET version = version"))
