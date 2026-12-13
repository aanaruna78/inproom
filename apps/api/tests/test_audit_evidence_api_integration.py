"""INPROOM-300 (story INPROOM-45 AC 1, 3, 6): audit.read holders query and export evidence chains and audit
events, for a project or the tenant; exports are NDJSON over bounded ranges, audited at start and end."""

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from app.tools import writes
from tests import test_confluence_sources_integration as conf
from tests.fakes.tool_writes import FakeWrites
from tests.test_documents_integration import member
from tests.tool_helpers import approved, write

pytestmark = pytest.mark.integration
env = conf.env
selected = conf.selected


@pytest.fixture
def fake():
    f = FakeWrites()
    for tool in writes.TARGETS:
        writes.install(tool, f)
    yield f
    for tool in writes.TARGETS:
        writes.install(tool, None)


@pytest.fixture
def written(selected, fake):
    x = selected
    x.ref = approved(x, {"source_id": x.sid, "page_id": "101"})
    assert write(x, "confluence.write", x.ref).status_code == 200
    x.chain = x.q("SELECT key FROM process_effects WHERE tenant_id=:t AND tool IS NOT NULL")
    return x


def span(days_before=1, days_after=1):
    now = datetime.now(UTC)
    return {
        "from": (now - timedelta(days=days_before)).isoformat(),
        "to": (now + timedelta(days=days_after)).isoformat(),
    }


def lines(r):
    return [json.loads(line) for line in r.text.splitlines()]


def test_a_project_admin_lists_and_reads_a_chain_with_its_integrity(written):
    x = written
    page = x.client.get(f"/v1/projects/{x.pid}/evidence", headers=x.h())
    assert page.status_code == 200, page.text
    [item] = page.json()["items"]
    assert (item["chain"], item["tool"], item["status"], item["rows"]) == (
        x.chain,
        "confluence.write",
        "succeeded",
        4,
    )
    assert item["proposal"] == {"entry": 2, "version": 1, "sha256": x.ref["sha256"]}
    assert item["integrity"] == {"ok": True, "problems": []} and page.json()["next_cursor"] is None
    one = x.client.get(f"/v1/projects/{x.pid}/evidence/{x.chain}", headers=x.h())
    assert one.status_code == 200
    assert [r["kind"] for r in one.json()["records"]] == ["proposal", "approval", "sent", "result"]
    missing = x.client.get(f"/v1/projects/{x.pid}/evidence/write:nope:jira.write", headers=x.h())
    assert (missing.status_code, missing.json()["code"]) == (404, "EVIDENCE_NOT_FOUND")


def test_filters_select_chains(written):
    x = written
    base = f"/v1/projects/{x.pid}/evidence"
    assert len(x.client.get(base, params={"tool": "confluence.write"}, headers=x.h()).json()["items"]) == 1
    assert x.client.get(base, params={"tool": "jira.write"}, headers=x.h()).json()["items"] == []
    assert len(x.client.get(base, params={"status": "succeeded"}, headers=x.h()).json()["items"]) == 1
    assert x.client.get(base, params={"status": "unknown"}, headers=x.h()).json()["items"] == []
    assert len(x.client.get(base, params={"instance": x.iid}, headers=x.h()).json()["items"]) == 1
    old = {"from": "2020-01-01T00:00:00Z", "to": "2020-02-01T00:00:00Z"}
    assert x.client.get(base, params=old, headers=x.h()).json()["items"] == []


def test_an_altered_row_shows_in_integrity(written, owner_engine):
    x = written
    with owner_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE evidence_records SET payload = payload || jsonb_build_object('x', 1) "
                "WHERE tenant_id=:t AND seq=3"
            ),
            {"t": x.tenant},
        )
    item = x.client.get(f"/v1/projects/{x.pid}/evidence", headers=x.h()).json()["items"][0]
    assert item["integrity"] == {
        "ok": False,
        "problems": ["row 3: altered (its hash does not match its content)"],
    }


def test_audit_events_are_filtered_and_paged_with_signed_cursors(written):
    x = written
    base = f"/v1/projects/{x.pid}/audit-events"
    tools = x.client.get(base, params={"action": "tool.*"}, headers=x.h()).json()["items"]
    assert {e["action"] for e in tools} == {"tool.write"}
    first = x.client.get(base, params={"limit": 2}, headers=x.h()).json()
    assert len(first["items"]) == 2 and first["next_cursor"]
    second = x.client.get(base, params={"limit": 2, "cursor": first["next_cursor"]}, headers=x.h()).json()
    assert {e["id"] for e in first["items"]}.isdisjoint({e["id"] for e in second["items"]})
    assert first["items"][-1]["occurred_at"] >= second["items"][0]["occurred_at"]
    forged = first["next_cursor"][:-2] + ("AA" if first["next_cursor"][-2:] != "AA" else "BB")
    bad = x.client.get(base, params={"cursor": forged}, headers=x.h())
    assert (bad.status_code, bad.json()["code"]) == (422, "CURSOR_INVALID")
    tenant = x.client.get("/v1/audit-events", params={"cursor": first["next_cursor"]}, headers=x.h())
    assert tenant.json()["code"] == "CURSOR_INVALID"  # a cursor is bound to its scope


def test_an_evidence_export_streams_header_chains_and_trailer_and_is_audited(written):
    x = written
    r = x.client.get(f"/v1/projects/{x.pid}/evidence/export", params=span(), headers=x.h())
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-ndjson")
    header, chain, trailer = lines(r)
    assert (header["scope"], header["kind"], header["export"]) == (
        x.pid,
        "evidence",
        r.headers["X-Export-Id"],
    )
    assert chain["chain"] == x.chain and len(chain["records"]) == 4 and chain["integrity"]["ok"]
    body = "".join(line + "\n" for line in r.text.splitlines()[:-1]).encode()
    assert trailer == {"export": header["export"], "count": 1, "sha256": hashlib.sha256(body).hexdigest()}
    started = x.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='audit.export'")
    ended = x.q("SELECT reason FROM audit_events WHERE tenant_id=:t AND action='audit.exported'")
    assert started == 1 and f"1 lines, sha256 {trailer['sha256']}" in ended


def test_an_audit_export_and_the_tenant_routes(written):
    x = written
    r = x.client.get(f"/v1/projects/{x.pid}/audit-events/export", params=span(), headers=x.h())
    events = lines(r)[1:-1]
    assert events and all(e["project_id"] == x.pid for e in events)
    tenant = x.client.get("/v1/audit-events/export", params=span(), headers=x.h())
    assert lines(tenant)[-1]["count"] >= len(events)
    chains = x.client.get("/v1/evidence/export", params=span(), headers=x.h())
    assert lines(chains)[-1]["count"] == 1
    assert x.client.get("/v1/audit-events", params={"project": x.pid}, headers=x.h()).status_code == 200


@pytest.mark.parametrize(
    ("params", "why"),
    [
        ({}, "needs both"),
        ({"from": "2026-01-01T00:00:00Z"}, "needs both"),
        ({"from": "2026-02-01T00:00:00Z", "to": "2026-01-01T00:00:00Z"}, "must be before"),
        ({"from": "2026-01-01T00:00:00Z", "to": "2026-06-01T00:00:00Z"}, "at most 93 days"),
        ({"from": "2026-01-01T00:00:00", "to": "2026-02-01T00:00:00Z"}, "needs a time zone"),
    ],
)
def test_export_ranges_are_bounded(written, params, why):
    x = written
    r = x.client.get(f"/v1/projects/{x.pid}/evidence/export", params=params, headers=x.h())
    assert (r.status_code, r.json()["code"]) == (422, "EXPORT_RANGE_INVALID") and why in r.json()["detail"]
    assert x.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='audit.export'") == 0


def test_who_may_read(written):
    x = written
    auditor = x.h("aud", roles=("auditor",))
    assert x.client.get(f"/v1/projects/{x.pid}/evidence", headers=auditor).status_code == 200
    assert x.client.get("/v1/evidence/export", params=span(), headers=auditor).status_code == 200
    padmin = member(x, "padmin", "project_admin")
    assert x.client.get(f"/v1/projects/{x.pid}/evidence", headers=padmin).status_code == 200
    tenant = x.client.get("/v1/audit-events", headers=padmin)
    assert (tenant.status_code, tenant.json()["code"]) == (
        403,
        "FORBIDDEN",
    )  # a project admin is not tenant-wide
    for who in (x.dev, x.tl):
        r = x.client.get(f"/v1/projects/{x.pid}/evidence/{x.chain}", headers=who)
        assert (r.status_code, r.json()["code"]) == (403, "FORBIDDEN")
    denied = x.q(
        "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND outcome='DENIED' AND action='audit.read'"
    )
    assert denied == 3


def test_a_project_sees_only_its_own_evidence_and_events(written, owner_engine):
    """Another project's chain and events in the same tenant never appear in this project's routes
    (a break-round survivor, INPROOM-301)."""
    x = written
    other = str(uuid.uuid4())
    with owner_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO evidence_records (id, tenant_id, project_id, chain, instance_id, seq, kind, "
                "actor, payload, prev_sha256, sha256, recorded_at) SELECT gen_random_uuid(), tenant_id, :p, "
                "'write:elsewhere', instance_id, seq, kind, actor, payload, prev_sha256, sha256, "
                "recorded_at FROM evidence_records WHERE tenant_id=:t"
            ),
            {"t": x.tenant, "p": other},
        )
        conn.execute(
            text(
                "INSERT INTO audit_events (tenant_id, project_id, actor_id, action, target_type, outcome) "
                "VALUES (:t, :p, 'x', 'elsewhere.probe', 'project', 'SUCCESS')"
            ),
            {"t": x.tenant, "p": other},
        )
    base = f"/v1/projects/{x.pid}"
    chains = x.client.get(f"{base}/evidence", headers=x.h()).json()["items"]
    assert [c["chain"] for c in chains] == [x.chain]
    exported = lines(x.client.get(f"{base}/evidence/export", params=span(), headers=x.h()))
    assert [c["chain"] for c in exported[1:-1]] == [x.chain]
    assert x.client.get(f"{base}/evidence/write:elsewhere", headers=x.h()).status_code == 404
    events = x.client.get(f"{base}/audit-events", params={"limit": 100}, headers=x.h()).json()["items"]
    assert events and "elsewhere.probe" not in {e["action"] for e in events}
    dumped = lines(x.client.get(f"{base}/audit-events/export", params=span(), headers=x.h()))[1:-1]
    assert "elsewhere.probe" not in {e["action"] for e in dumped}
    tenant = lines(x.client.get("/v1/evidence/export", params=span(), headers=x.h()))
    assert {c["chain"] for c in tenant[1:-1]} == {x.chain, "write:elsewhere"}  # the tenant sees both
