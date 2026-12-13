"""INPROOM-302, 303, 304 (QA of story INPROOM-45): integrity reconciles receipts, errors and settlements
with the effect ledger; a write whose evidence is wholly missing is reported, not hidden; a secret keeps one
marker in the effect ledger, the evidence and the export."""

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from app.evidence import redact
from app.tools import writes
from tests import test_confluence_sources_integration as conf
from tests.auth_helpers import bearer
from tests.fakes.tool_writes import FakeWrites
from tests.tool_helpers import approved, post, write

pytestmark = pytest.mark.integration
env = conf.env
selected = conf.selected
NO_EVIDENCE = "the write has no evidence"


@pytest.fixture
def fake():
    f = FakeWrites()
    for tool in writes.TARGETS:
        writes.install(tool, f)
    yield f
    for tool in writes.TARGETS:
        writes.install(tool, None)


def span():
    now = datetime.now(UTC)
    return {"from": (now - timedelta(days=1)).isoformat(), "to": (now + timedelta(days=1)).isoformat()}


def lines(r):
    return [json.loads(line) for line in r.text.splitlines()]


def owner(owner_engine, sql, **params):
    with owner_engine.begin() as conn:
        return conn.execute(text(sql), params)


def views(x, chain):
    """The chain's integrity as the detail, the list and the export each report it."""
    base = f"/v1/projects/{x.pid}/evidence"
    detail = x.client.get(f"{base}/{chain}", headers=x.h())
    listed = [i for i in x.client.get(base, headers=x.h()).json()["items"] if i["chain"] == chain]
    exported = [
        c
        for c in lines(x.client.get(f"{base}/export", params=span(), headers=x.h()))[1:-1]
        if c["chain"] == chain
    ]
    return detail, listed, exported


def key(x):
    return x.q("SELECT key FROM process_effects WHERE tenant_id=:t AND tool IS NOT NULL")


@pytest.mark.parametrize(
    ("mode", "column", "replacement", "problem"),
    [
        ("ok", "result", {"id": "DIFFERENT", "version": 999}, "receipt differs"),
        ("refuse", "error", {"code": "DIFFERENT", "message": "not the recorded error"}, "error differs"),
        ("ok", "error", {"code": "INVENTED"}, "error differs"),
    ],
)
def test_a_receipt_or_error_that_disagrees_is_named_everywhere(
    selected, fake, owner_engine, mode, column, replacement, problem
):
    x = selected
    fake.modes = [mode]
    write(x, "confluence.write", approved(x, {"source_id": x.sid, "page_id": "101"}))
    chain = key(x)
    detail, listed, exported = views(x, chain)
    assert detail.json()["integrity"] == {"ok": True, "problems": []}  # as written, they agree
    owner(
        owner_engine,
        f"UPDATE process_effects SET {column}=CAST(:v AS jsonb) WHERE tenant_id=:t AND tool IS NOT NULL",
        v=json.dumps(replacement),
        t=x.tenant,
    )
    detail, listed, exported = views(x, chain)
    integrity = detail.json()["integrity"]
    assert not integrity["ok"] and any(problem in p for p in integrity["problems"]), integrity
    assert listed[0]["integrity"] == integrity and exported[0]["integrity"] == integrity


def test_legitimate_sequences_stay_intact(selected, fake, owner_engine):
    """not_sent, then unknown and held, settled to send again, then succeeded; and a stopped sender."""
    x = selected
    ref = approved(x, {"source_id": x.sid, "page_id": "101"})
    fake.modes = ["not_sent", "unknown"]
    write(x, "confluence.write", ref)
    assert views(x, key(x))[0].json()["integrity"]["ok"]  # not_sent
    write(x, "confluence.write", ref)
    assert views(x, key(x))[0].json()["integrity"]["ok"]  # unknown, held
    assert (
        post(x, x.url + "/settle", {"decision": "send_again", "reason": "checked"}, x.h()).status_code == 200
    )
    assert views(x, key(x))[0].json()["integrity"]["ok"]  # settled, waiting to be sent again
    assert write(x, "confluence.write", ref).status_code == 200
    detail = views(x, key(x))[0].json()
    assert detail["integrity"]["ok"] and detail["status"] == "succeeded"


def test_a_stopped_sender_is_recorded_alike_in_both_ledgers(selected, fake, owner_engine, monkeypatch):
    from app.evidence import ledger

    x = selected
    ref = approved(x, {"source_id": x.sid, "page_id": "101"})
    real = ledger.append

    def crash(conn, **kw):
        if kw["kind"] == "result":
            raise ledger.EvidenceWriteFailed("the sender died")
        return real(conn, **kw)

    monkeypatch.setattr(ledger, "append", crash)
    write(x, "confluence.write", ref)
    monkeypatch.setattr(ledger, "append", real)
    owner(
        owner_engine,
        "UPDATE process_effects SET sent_at = now() - interval '1 day' "
        "WHERE tenant_id=:t AND tool IS NOT NULL",
        t=x.tenant,
    )
    write(x, "confluence.write", ref)  # finds the stopped sender: held
    assert x.q("SELECT error->>'code' FROM process_effects WHERE tenant_id=:t AND tool IS NOT NULL") == (
        "SENDER_STOPPED"
    )
    assert views(x, key(x))[0].json()["integrity"]["ok"]
    assert post(x, x.url + "/settle", {"decision": "fail", "reason": "checked"}, x.h()).status_code == 200
    assert views(x, key(x))[0].json()["integrity"]["ok"]


def test_a_settlement_the_effect_ledger_contradicts_is_named(selected, fake, owner_engine):
    x = selected
    ref = approved(x, {"source_id": x.sid, "page_id": "101"})
    fake.modes = ["timeout"]
    write(x, "confluence.write", ref)
    assert post(x, x.url + "/settle", {"decision": "fail", "reason": "checked"}, x.h()).status_code == 200
    owner(
        owner_engine,
        "UPDATE process_effects SET status='settled' WHERE tenant_id=:t AND tool IS NOT NULL",
        t=x.tenant,
    )
    integrity = views(x, key(x))[0].json()["integrity"]
    assert integrity["problems"] == ["mismatch: settled as fail, the effect ledger says settled"]


def test_a_wholly_missing_chain_is_reported_in_the_detail_the_list_and_the_export(
    selected, fake, owner_engine
):
    x = selected
    assert (
        write(x, "confluence.write", approved(x, {"source_id": x.sid, "page_id": "101"})).status_code == 200
    )
    chain = key(x)
    owner(owner_engine, "DELETE FROM evidence_records WHERE tenant_id=:t", t=x.tenant)
    detail, listed, exported = views(x, chain)
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["records"] == [] and body["status"] == "succeeded" and body["rows"] == 0
    assert body["integrity"] == {"ok": False, "problems": [NO_EVIDENCE]}
    assert listed and listed[0]["integrity"] == body["integrity"] and listed[0]["tool"] == "confluence.write"
    assert exported and exported[0]["integrity"] == body["integrity"]
    tenant = lines(x.client.get("/v1/evidence/export", params=span(), headers=x.h()))
    assert [c["chain"] for c in tenant[1:-1]] == [chain]
    other = x.client.get(f"/v1/projects/{x.pid}/evidence/write:nothing:confluence.write", headers=x.h())
    assert other.status_code == 404  # no write and no evidence: nothing to report


def test_a_missing_chain_is_shown_only_in_its_own_project_and_tenant(selected, fake, owner_engine, tokens):
    x = selected
    assert (
        write(x, "confluence.write", approved(x, {"source_id": x.sid, "page_id": "101"})).status_code == 200
    )
    chain = key(x)
    owner(owner_engine, "DELETE FROM evidence_records WHERE tenant_id=:t", t=x.tenant)
    other = uuid.uuid4()
    owner(
        owner_engine,
        "INSERT INTO projects (id, tenant_id, workspace_id, key, name, mode, status, owner_id) "
        "SELECT :o, tenant_id, workspace_id, 'OTHER', 'Other', mode, status, owner_id "
        "FROM projects WHERE id=:p",
        o=other,
        p=x.pid,
    )
    owner(owner_engine, "UPDATE process_instances SET project_id=:o WHERE tenant_id=:t", o=other, t=x.tenant)
    mine = x.client.get(f"/v1/projects/{x.pid}/evidence", headers=x.h()).json()["items"]
    assert chain not in {i["chain"] for i in mine}
    assert x.client.get(f"/v1/projects/{x.pid}/evidence/{chain}", headers=x.h()).status_code == 404
    theirs = x.client.get(f"/v1/projects/{other}/evidence", headers=x.h()).json()["items"]
    assert [i["chain"] for i in theirs] == [chain]
    foreign = bearer(tokens.mint(tenant_id=uuid.uuid4(), user_id="m", roles=["tenant_admin"]))
    r = x.client.get("/v1/evidence/export", params=span(), headers=foreign)
    assert r.status_code == 200 and chain not in r.text


def test_a_write_older_than_retention_with_no_chain_was_purged_not_lost(selected, fake, owner_engine):
    x = selected
    assert (
        write(x, "confluence.write", approved(x, {"source_id": x.sid, "page_id": "101"})).status_code == 200
    )
    chain = key(x)
    owner(owner_engine, "DELETE FROM evidence_records WHERE tenant_id=:t", t=x.tenant)
    owner(
        owner_engine,
        "UPDATE process_effects SET finished_at = now() - interval '8 years', "
        "sent_at = now() - interval '8 years', created_at = now() - interval '8 years' "
        "WHERE tenant_id=:t AND tool IS NOT NULL",
        t=x.tenant,
    )
    detail, listed, _ = views(x, chain)
    assert detail.status_code == 404 and listed == []  # beyond 7 years: retention purged it
    assert (
        x.client.put("/v1/tenant/audit-retention", json={"retention_years": 10}, headers=x.h()).status_code
        == 200
    )
    detail, listed, _ = views(x, chain)
    assert detail.json()["integrity"]["problems"] == [NO_EVIDENCE]  # within 10 years: a gap


def test_a_secret_keeps_one_marker_in_the_effect_the_evidence_and_the_export(selected, fake):
    x = selected
    secret = "synthetic-only-secret-for-regression"
    fake.before = lambda call, tool, target: {"token": secret}
    fake.send = lambda call, tool, target, body, key: {"id": "W-1", "token": secret}
    r = write(x, "confluence.write", approved(x, {"source_id": x.sid, "page_id": "101"}))
    expected = redact.marker(secret)
    assert r.json()["result"]["token"] == expected
    effect = x.q("SELECT result->>'token' FROM process_effects WHERE tenant_id=:t AND tool IS NOT NULL")
    detail, _, exported = views(x, key(x))
    records = {r["kind"]: r["payload"] for r in detail.json()["records"]}
    assert effect == records["sent"]["before"]["token"] == records["result"]["after"]["token"] == expected
    line = {r["kind"]: r["payload"] for r in exported[0]["records"]}
    assert line["sent"]["before"]["token"] == line["result"]["after"]["token"] == expected
    assert detail.json()["integrity"]["ok"]  # the effect's receipt and the evidence agree
