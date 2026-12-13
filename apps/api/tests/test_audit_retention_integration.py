"""INPROOM-301 (story INPROOM-45 AC 2, 3, 4, 5, 7): each tenant's retention of evidence and audit events, the
daily purge that spares open writes, and tampering, crashes, retries and secrets seen through the API."""

import json
import logging
import threading
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.db import tenant_session
from app.evidence import ledger
from app.modules import audit_retention
from app.sync import worker
from app.tools import writes
from tests import test_confluence_sources_integration as conf
from tests.fakes.tool_writes import FakeWrites
from tests.test_tool_writes_resilience_integration import Blocking
from tests.tool_helpers import approved, post, write

pytestmark = pytest.mark.integration
env = conf.env
selected = conf.selected
PATH = "/v1/tenant/audit-retention"
LONG_AGO = datetime.now(UTC) - timedelta(days=366 * 8)


@pytest.fixture
def fake():
    f = FakeWrites()
    for tool in writes.TARGETS:
        writes.install(tool, f)
    yield f
    for tool in writes.TARGETS:
        writes.install(tool, None)


def target(x, page="101"):
    return {"source_id": x.sid, "page_id": page}


def span():
    now = datetime.now(UTC)
    return {"from": (now - timedelta(days=1)).isoformat(), "to": (now + timedelta(days=1)).isoformat()}


def lines(r):
    return [json.loads(line) for line in r.text.splitlines()]


def owner(owner_engine, sql, **params):
    with owner_engine.begin() as conn:
        return conn.execute(text(sql), params)


def age(owner_engine, tenant, when=LONG_AGO):
    """Make everything the tenant recorded so far old (the owner role bypasses append-only)."""
    owner(owner_engine, "UPDATE evidence_records SET recorded_at=:w WHERE tenant_id=:t", t=tenant, w=when)
    owner(owner_engine, "UPDATE audit_events SET occurred_at=:w WHERE tenant_id=:t", t=tenant, w=when)


def another(x, page):
    """A second instance of the published process, at `apply` with its own approved proposal."""
    base = f"/v1/projects/{x.pid}/process-instances"
    s = post(x, base, {"process": "writing", "title": "t2"}, x.h())
    x.iid, x.url = s.json()["id"], f"{base}/{s.json()['id']}"
    assert post(x, x.url + "/events", {"outcome": "done", "expected_entry": 1}, x.dev).status_code == 200
    proposal = {"summary": "Apply", "body": {"text": "t"}, "target": target(x, page), "expected_entry": 2}
    p = post(x, x.url + "/proposals", proposal, x.dev).json()
    vote = {"decision": "approve", "expected_entry": 2, "proposal_version": 1, "proposal_sha256": p["sha256"]}
    for who in (x.tl, x.tl2):
        assert post(x, x.url + "/votes", vote, who).status_code == 200
    return {"entry": 2, "version": 1, "sha256": p["sha256"]}


def purge(x):
    with tenant_session(x.tenant) as conn:
        return audit_retention.purge_tenant(conn, x.tenant, datetime.now(UTC))


# ---------------------------------------------------------------- the setting


def test_retention_defaults_to_seven_years_and_tenant_admins_change_it(env):
    x = env
    auditor = x.h("aud", roles=("auditor",))
    assert x.client.get(PATH, headers=auditor).json() | {"updated_at": None} == {
        "retention_years": 7,
        "default": True,
        "updated_by": None,
        "updated_at": None,
    }
    put = x.client.put(PATH, json={"retention_years": 3}, headers=x.h())
    assert put.status_code == 200 and put.json()["retention_years"] == 3 and not put.json()["default"]
    assert x.client.put(PATH, json={"retention_years": 3}, headers=x.h()).status_code == 200  # no change
    events = x.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='audit.retention_changed'")
    reason = x.q("SELECT reason FROM audit_events WHERE tenant_id=:t AND action='audit.retention_changed'")
    assert events == 1 and reason == "retention 7 -> 3 years"
    denied = x.client.put(PATH, json={"retention_years": 5}, headers=auditor)
    assert (denied.status_code, denied.json()["required_permission"]) == (
        403,
        "tenant.audit_retention.manage",
    )
    member = x.client.get(PATH, headers=x.h("dev", roles=()))
    assert (member.status_code, member.json()["required_permission"]) == (403, "audit.read")
    assert x.client.get(PATH, headers=auditor).json()["retention_years"] == 3


@pytest.mark.parametrize(
    "body",
    [
        {"retention_years": 0},
        {"retention_years": 11},
        {"retention_years": "7"},
        {"retention_years": 7.5},
        {"retention_years": True},
        {},
        {"retention_years": 7, "other": 1},
    ],
)
def test_retention_outside_one_to_ten_years_is_refused(env, body):
    x = env
    r = x.client.put(PATH, json=body, headers=x.h())
    assert (r.status_code, r.json()["code"]) == (422, "RETENTION_INVALID") and "1 to 10" in r.json()["detail"]
    assert x.client.get(PATH, headers=x.h()).json()["default"]


def test_the_cutoff_handles_29_february():
    leap = datetime(2028, 2, 29, 12, tzinfo=UTC)
    assert audit_retention.cutoff(leap, 1) == datetime(2027, 2, 28, 12, tzinfo=UTC)
    assert audit_retention.cutoff(leap, 4) == datetime(2024, 2, 29, 12, tzinfo=UTC)


# ---------------------------------------------------------------- the purge


def test_old_finished_chains_and_events_go_and_open_or_newer_ones_stay(selected, fake, owner_engine):
    x = selected
    done = approved(x, target(x))
    assert write(x, "confluence.write", done).status_code == 200  # succeeded
    age(owner_engine, x.tenant)
    kept = x.q("SELECT key FROM process_effects WHERE tenant_id=:t AND tool IS NOT NULL")
    newer = another(x, "102")
    fake.modes = ["unknown"]
    write(x, "confluence.write", newer)  # held: unknown, newer
    open_chain = x.q("SELECT key FROM process_effects WHERE tenant_id=:t AND status='unknown'")
    owner(  # make the open one old too: it must still stay
        owner_engine, "UPDATE evidence_records SET recorded_at=:w WHERE chain=:c", w=LONG_AGO, c=open_chain
    )
    result = purge(x)
    assert (result["retention_years"], result["chains"], result["records"]) == (7, 1, 4)
    assert result["events"] > 0
    left = {
        r.chain
        for r in owner(owner_engine, "SELECT chain FROM evidence_records WHERE tenant_id=:t", t=x.tenant)
    }
    assert left == {open_chain} and kept != open_chain
    old = x.q(
        "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND occurred_at < now() - interval '1 year'"
    )
    assert old == 0 and x.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t") > 0  # the newer ones


@pytest.mark.parametrize("status", ["started", "unknown", "not_sent", "settled"])
def test_a_chain_whose_write_is_open_is_never_purged(selected, fake, owner_engine, status):
    x = selected
    assert write(x, "confluence.write", approved(x, target(x))).status_code == 200
    owner(
        owner_engine,
        "UPDATE process_effects SET status=:s WHERE tenant_id=:t AND tool IS NOT NULL",
        s=status,
        t=x.tenant,
    )
    age(owner_engine, x.tenant)
    assert purge(x)["chains"] == 0
    assert (
        owner(owner_engine, "SELECT count(*) FROM evidence_records WHERE tenant_id=:t", t=x.tenant).scalar()
        == 4
    )


def test_a_chain_is_judged_by_its_last_row_and_each_tenant_by_its_own_years(selected, fake, owner_engine):
    x = selected
    assert write(x, "confluence.write", approved(x, target(x))).status_code == 200
    owner(  # every row old but the last: the chain stays whole
        owner_engine,
        "UPDATE evidence_records SET recorded_at=:w WHERE tenant_id=:t AND seq < 4",
        t=x.tenant,
        w=LONG_AGO,
    )
    assert purge(x)["chains"] == 0
    other = uuid.uuid4()
    owner(owner_engine, "INSERT INTO tenants (id, name) VALUES (:i, 'other')", i=other)
    owner(
        owner_engine,
        "INSERT INTO audit_events (tenant_id, actor_id, action, target_type, outcome, occurred_at) "
        "VALUES (:t, 'x', 'probe', 'tenant', 'SUCCESS', :w)",
        t=other,
        w=LONG_AGO,
    )
    age(owner_engine, x.tenant)
    assert x.client.put(PATH, json={"retention_years": 10}, headers=x.h()).status_code == 200
    owner(owner_engine, "UPDATE audit_events SET occurred_at=:w WHERE tenant_id=:t", t=x.tenant, w=LONG_AGO)
    assert purge(x) | {"cutoff": None} == {
        "retention_years": 10,
        "cutoff": None,
        "chains": 0,
        "records": 0,
        "events": 0,
    }  # eight years old is inside ten
    assert x.client.put(PATH, json={"retention_years": 2}, headers=x.h()).status_code == 200
    assert purge(x)["chains"] == 1
    probe = owner(owner_engine, "SELECT count(*) FROM audit_events WHERE tenant_id=:t", t=other).scalar()
    assert probe == 1  # another tenant's purge is its own


def test_the_daily_job_purges_and_audits_once_per_tenant(selected, fake, owner_engine, monkeypatch):
    x = selected
    assert write(x, "confluence.write", approved(x, target(x))).status_code == 200
    age(owner_engine, x.tenant)
    monkeypatch.setattr(audit_retention, "AUTO_SCHEDULE", True)
    assert worker.schedule_tick(x.tenant)["audit_purges"] == 1
    assert worker.schedule_tick(x.tenant)["audit_purges"] == 0  # coalesced, and not due for a day
    for _ in range(10):
        out = worker.run_once(schedule=False, tenant=x.tenant)
        if out is None:
            break
    job = x.q("SELECT status FROM sync_jobs WHERE tenant_id=:t AND source_kind='audit_purge'")
    assert job == "SUCCEEDED"
    purged = owner(
        owner_engine,
        "SELECT actor_id, reason FROM audit_events WHERE tenant_id=:t AND action='audit.purged'",
        t=x.tenant,
    ).all()
    assert len(purged) == 1 and "1 evidence chains (4 records)" in purged[0].reason
    assert (
        owner(owner_engine, "SELECT count(*) FROM evidence_records WHERE tenant_id=:t", t=x.tenant).scalar()
        == 0
    )


def test_nothing_else_can_delete_evidence_or_purge_recent_records(selected, fake):
    x = selected
    assert write(x, "confluence.write", approved(x, target(x))).status_code == 200
    for sql in (
        "DELETE FROM evidence_records",
        "DELETE FROM audit_events",
        "UPDATE evidence_records SET seq=9",
    ):
        with pytest.raises(DBAPIError, match="permission denied"), tenant_session(x.tenant) as conn:
            conn.execute(text(sql))
    for cutoff in (datetime.now(UTC), datetime.now(UTC) - timedelta(days=300), None):
        with pytest.raises(DBAPIError, match="audit purge refused"), tenant_session(x.tenant) as conn:
            conn.execute(text("SELECT * FROM purge_audit_evidence(:t, :c)"), {"t": x.tenant, "c": cutoff})
    assert x.q("SELECT count(*) FROM evidence_records WHERE tenant_id=:t") == 4


# ---------------------------------------------------------------- tampering, seen through the API


@pytest.mark.parametrize(
    ("tamper", "problem"),
    [
        (
            "UPDATE evidence_records SET payload = payload || jsonb_build_object('x', 1) WHERE {w} AND seq=2",
            "row 2: altered",
        ),
        ("DELETE FROM evidence_records WHERE {w} AND seq=2", "expected sequence"),
        (
            "INSERT INTO evidence_records (id, tenant_id, project_id, chain, instance_id, seq, kind, actor, "
            "payload, prev_sha256, sha256, recorded_at) SELECT gen_random_uuid(), tenant_id, project_id, "
            "chain, instance_id, 5, 'sent', actor, payload, sha256, sha256, recorded_at "
            "FROM evidence_records WHERE {w} AND seq=4",
            "row 5",
        ),
        (
            "UPDATE evidence_records SET seq=99 WHERE {w} AND seq=3; "
            "UPDATE evidence_records SET seq=3 WHERE {w} AND seq=4; "
            "UPDATE evidence_records SET seq=4 WHERE {w} AND seq=99",
            "row 3",
        ),
    ],
    ids=["altered", "deleted", "extra", "swapped"],
)
def test_tampering_is_named_in_the_chain_and_in_the_export(selected, fake, owner_engine, tamper, problem):
    x = selected
    assert write(x, "confluence.write", approved(x, target(x))).status_code == 200
    chain = x.q("SELECT key FROM process_effects WHERE tenant_id=:t AND tool IS NOT NULL")
    for statement in tamper.format(w="tenant_id=:t").split("; "):
        owner(owner_engine, statement, t=x.tenant)
    one = x.client.get(f"/v1/projects/{x.pid}/evidence/{chain}", headers=x.h()).json()["integrity"]
    exported = lines(x.client.get(f"/v1/projects/{x.pid}/evidence/export", params=span(), headers=x.h()))[1]
    assert not one["ok"] and any(problem in p for p in one["problems"]), one
    assert exported["integrity"] == one


# ---------------------------------------------------------------- crashes, retries, secrets


def test_a_crash_after_sending_shows_in_flight_then_unknown_then_settled(
    selected, fake, owner_engine, monkeypatch
):
    x = selected
    ref = approved(x, target(x))
    real = ledger.append

    def crash(conn, **kw):
        if kw["kind"] == "result":
            raise ledger.EvidenceWriteFailed("the sender died")
        return real(conn, **kw)

    monkeypatch.setattr(ledger, "append", crash)
    assert write(x, "confluence.write", ref).status_code == 503
    monkeypatch.setattr(ledger, "append", real)
    chain = x.q("SELECT key FROM process_effects WHERE tenant_id=:t AND tool IS NOT NULL")
    url = f"/v1/projects/{x.pid}/evidence/{chain}"
    flight = x.client.get(url, headers=x.h()).json()
    assert [r["kind"] for r in flight["records"]][-1] == "sent" and flight["integrity"]["ok"]  # in flight
    owner(  # the sender's time is up
        owner_engine,
        "UPDATE process_effects SET sent_at = now() - interval '1 day' "
        "WHERE tenant_id=:t AND tool IS NOT NULL",
        t=x.tenant,
    )
    assert write(x, "confluence.write", ref).json()["code"] != "TOOL_WRITE_IN_PROGRESS"
    rows = x.client.get(url, headers=x.h()).json()["records"]
    assert rows[-1]["payload"]["outcome"] == "unknown"
    assert rows[-1]["payload"]["error"]["code"] == "SENDER_STOPPED"
    assert post(x, x.url + "/settle", {"decision": "fail", "reason": "checked"}, x.h()).status_code == 200
    final = x.client.get(url, headers=x.h()).json()
    assert final["records"][-1]["kind"] == "settled" and final["integrity"]["ok"]
    assert len(fake.attempts) == 1  # never sent again


def test_two_calls_at_once_and_a_replay_write_one_sent_row(selected, owner_engine):
    x = selected
    ref = approved(x, target(x))
    slow = Blocking()
    writes.install("confluence.write", slow)
    try:
        out = {}
        key = uuid.uuid4().hex
        first = threading.Thread(target=lambda: out.update(a=write(x, "confluence.write", ref, key=key)))
        first.start()
        assert slow.inside.wait(10)
        second = write(x, "confluence.write", ref)
        slow.release.set()
        first.join(10)
        replay = write(x, "confluence.write", ref, key=key)
        reused = write(x, "confluence.write", ref)
    finally:
        writes.install("confluence.write", None)
    assert second.status_code == 409 and out["a"].status_code == 200
    assert replay.json() == out["a"].json() and reused.status_code == 200
    kinds = [
        r.kind
        for r in owner(
            owner_engine, "SELECT kind FROM evidence_records WHERE tenant_id=:t ORDER BY seq", t=x.tenant
        )
    ]
    assert kinds == ["proposal", "approval", "sent", "result"] and len(slow.attempts) == 1


SECRETS = {
    "bearer": "Bearer abcdefghijklmnopqrstuvwxyz0123456789",
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
    "key": "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----",
    "github": "ghp_" + "q" * 36,
    "url": "https://deploy:hunter2secret@git.example.com/repo.git",
}


def test_no_secret_reaches_the_database_the_exports_or_the_logs(selected, fake, owner_engine, caplog):
    x = selected
    caplog.set_level(logging.DEBUG)
    leak = " | ".join(SECRETS.values())

    def before(call, tool, target):
        return {"version": 1, "note": leak}

    def leaky(call, tool, target, body, key):
        raise TimeoutError(f"gave up: {leak}")

    fake.before, fake.send = before, leaky
    ref = approved(x, target(x))
    write(x, "confluence.write", ref)
    assert post(x, x.url + "/settle", {"decision": "fail", "reason": f"saw {leak}"}, x.h()).status_code == 200
    exports = [
        x.client.get(f"/v1/projects/{x.pid}/{kind}/export", params=span(), headers=x.h()).text
        for kind in ("evidence", "audit-events")
    ]
    with owner_engine.connect() as conn:
        stored = [
            str(conn.execute(text(f"SELECT t::text FROM {t} t WHERE tenant_id=:t"), {"t": x.tenant}).all())
            for t in ("evidence_records", "process_effects", "audit_events")
        ]
    for name, secret in SECRETS.items():
        needle = (
            secret.split("\n")[1] if name == "key" else secret.split(" ")[-1].split("@")[0].split(":")[-1]
        )
        for where, blob in (
            [("db", s) for s in stored] + [("export", e) for e in exports] + [("logs", caplog.text)]
        ):
            assert needle not in blob, (name, where)
    assert "[redacted:" in exports[0]
