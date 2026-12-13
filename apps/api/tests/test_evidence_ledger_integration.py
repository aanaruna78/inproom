"""INPROOM-299 (story INPROOM-45 AC 1, 2, 4): every tool write leaves one hash-chained evidence chain, written
with the step it records; scrubbed at write; a ledger failure sends nothing."""

import uuid

import pytest
from sqlalchemy import text

from app.evidence import ledger
from app.tools import writes
from tests import test_confluence_sources_integration as conf
from tests.fakes.tool_writes import FakeWrites
from tests.tool_helpers import approved, post, write

pytestmark = pytest.mark.integration
env = conf.env
selected = conf.selected
TOKEN = "ghp_" + "z" * 36


@pytest.fixture
def fake():
    f = FakeWrites()
    for tool in writes.TARGETS:
        writes.install(tool, f)
    yield f
    for tool in writes.TARGETS:
        writes.install(tool, None)


def target(x):
    return {"source_id": x.sid, "page_id": "101"}


def chain(x, owner_engine):
    """The tenant's one write chain, its effect, and the chain's integrity."""
    with owner_engine.connect() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                text("SELECT * FROM evidence_records WHERE tenant_id=:t ORDER BY seq"), {"t": x.tenant}
            ).mappings()
        ]
        effect = (
            conn.execute(
                text(
                    "SELECT status, sends, key FROM process_effects WHERE tenant_id=:t AND tool IS NOT NULL"
                ),
                {"t": x.tenant},
            )
            .mappings()
            .first()
        )
    assert {r["chain"] for r in rows} <= {effect["key"]}
    return rows, dict(effect), ledger.integrity(rows, dict(effect))


def kinds(rows):
    return [r["kind"] for r in rows]


def test_a_succeeded_write_records_proposal_approval_send_and_result(selected, fake, owner_engine):
    x = selected
    ref = approved(x, target(x), {"text": "approved"})
    assert write(x, "confluence.write", ref).status_code == 200
    rows, effect, integrity = chain(x, owner_engine)
    assert kinds(rows) == ["proposal", "approval", "sent", "result"] and integrity == {
        "ok": True,
        "problems": [],
    }
    proposal, approval, sent, result = (r["payload"] for r in rows)
    assert (proposal["entry"], proposal["version"], proposal["sha256"]) == (2, 1, ref["sha256"])
    assert rows[0]["actor"] == {"kind": "person", "user": "dev"}  # the proposer
    assert approval["approvers"] == ["tl", "tl2"] and approval["scope"] == "plan" and approval["needed"] == 2
    assert {v["voter"] for v in approval["votes"]} == {"tl", "tl2"}
    assert approval["project"]["expiry_hours"] == 72
    assert sent["target"] == target(x) and sent["key"] == effect["key"] and sent["send"] == 1
    assert sent["before"] is None and sent["adapter"] == "FakeWrites"  # a new page: no before receipt
    assert result == {
        "outcome": "succeeded",
        "after": {"id": "W-1", "tool": "confluence.write", "version": 1},
    }
    assert rows[2]["actor"]["kind"] == "person" and rows[2]["actor"]["user"] == "dev"
    assert rows[2]["actor"]["project_roles"] == ["developer"]
    assert [r["prev_sha256"] for r in rows[1:]] == [r["sha256"] for r in rows[:-1]]
    assert rows[0]["prev_sha256"] == "0" * 64


def test_a_reused_result_and_a_replay_append_nothing(selected, fake, owner_engine):
    x = selected
    ref = approved(x, target(x))
    key = uuid.uuid4().hex
    for _ in range(2):
        write(x, "confluence.write", ref, key=key)  # the same request again
    write(x, "confluence.write", ref)  # a new request for the same write
    rows, _, integrity = chain(x, owner_engine)
    assert len(rows) == 4 and integrity["ok"]


def test_before_receipts_are_recorded_when_the_adapter_has_them(selected, fake, owner_engine):
    x = selected
    fake.versions[f"101:{x.sid}"] = 7  # the provider already holds version 7 of the page
    ref = approved(x, target(x))
    assert write(x, "confluence.write", ref).json()["result"]["version"] == 8
    rows, _, _ = chain(x, owner_engine)
    assert rows[2]["payload"]["before"] == {"version": 7}


def test_a_before_receipt_that_fails_never_blocks_the_write(selected, fake, owner_engine):
    x = selected
    fake.before_fails = True
    ref = approved(x, target(x))
    assert write(x, "confluence.write", ref).status_code == 200
    rows, _, integrity = chain(x, owner_engine)
    assert rows[2]["payload"]["before"] is None and rows[2]["payload"]["before_error"] == "ConnectionError"
    assert integrity["ok"]


def test_failed_not_sent_and_unknown_then_settled_chains(selected, fake, owner_engine):
    x = selected
    ref = approved(x, target(x))
    fake.modes = ["not_sent", "unknown"]
    write(x, "confluence.write", ref)  # not sent
    write(x, "confluence.write", ref)  # sent, result unknown: held
    settled = post(x, x.url + "/settle", {"decision": "send_again", "reason": "checked"}, x.h())
    assert settled.status_code == 200
    assert write(x, "confluence.write", ref).status_code == 200
    rows, effect, integrity = chain(x, owner_engine)
    assert kinds(rows) == [
        "proposal",
        "approval",
        "sent",
        "result",
        "sent",
        "result",
        "settled",
        "sent",
        "result",
    ]
    assert [r["payload"].get("outcome") for r in rows if r["kind"] == "result"] == [
        "not_sent",
        "unknown",
        "succeeded",
    ]
    assert [r["payload"]["send"] for r in rows if r["kind"] == "sent"] == [1, 2, 3] and effect["sends"] == 3
    assert rows[6]["payload"] == {"decision": "send_again", "reason": "checked"}
    assert rows[6]["actor"]["user"] == "alice" and integrity["ok"]


def test_a_refused_write_and_one_settled_as_failed(selected, fake, owner_engine):
    x = selected
    ref = approved(x, target(x))
    fake.modes = ["refuse"]
    write(x, "confluence.write", ref)
    rows, _, integrity = chain(x, owner_engine)
    assert rows[-1]["payload"]["outcome"] == "failed" and integrity["ok"]
    assert rows[-1]["payload"]["error"]["code"] == "PROVIDER_REFUSED"


def test_settling_as_failed_ends_the_chain(selected, fake, owner_engine):
    x = selected
    ref = approved(x, target(x))
    fake.modes = ["timeout"]
    write(x, "confluence.write", ref)
    post(x, x.url + "/settle", {"decision": "fail", "reason": "it is there"}, x.h())
    rows, effect, integrity = chain(x, owner_engine)
    assert kinds(rows)[-2:] == ["result", "settled"] and effect["status"] == "failed" and integrity["ok"]


def test_secrets_in_receipts_errors_and_reasons_are_never_stored(selected, fake, owner_engine):
    x = selected
    ref = approved(x, target(x))

    def leaky(call, tool, target, body, key):
        raise TimeoutError(f"gave up; Authorization: Bearer {TOKEN}")

    fake.send = leaky
    write(x, "confluence.write", ref)
    post(x, x.url + "/settle", {"decision": "fail", "reason": f"token was {TOKEN}"}, x.h())
    with owner_engine.connect() as conn:
        for table in (
            "evidence_records",
            "process_effects",
            "audit_events",
            "process_steps",
            "outbox_events",
        ):
            dump = conn.execute(
                text(f"SELECT t::text FROM {table} t WHERE tenant_id=:t"), {"t": x.tenant}
            ).all()
            assert TOKEN not in str(dump), table
    rows, _, _ = chain(x, owner_engine)
    assert "[redacted:" in rows[3]["payload"]["error"]["message"]


def test_a_ledger_failure_sends_nothing_and_a_retry_works(selected, fake, owner_engine, monkeypatch):
    x = selected
    ref = approved(x, target(x))
    real = ledger.append

    def broken(conn, **kw):
        if kw["kind"] == "sent":
            raise ledger.EvidenceWriteFailed("disk full")
        return real(conn, **kw)

    monkeypatch.setattr(ledger, "append", broken)
    r = write(x, "confluence.write", ref)
    assert (r.status_code, r.json()["code"], r.json()["retryable"]) == (503, "EVIDENCE_WRITE_FAILED", True)
    assert fake.attempts == []
    assert x.q("SELECT count(*) FROM process_effects WHERE tenant_id=:t AND tool IS NOT NULL") == 0
    assert x.q("SELECT count(*) FROM evidence_records WHERE tenant_id=:t") == 0  # rolled back with it
    monkeypatch.setattr(ledger, "append", real)
    assert write(x, "confluence.write", ref).status_code == 200
    rows, _, integrity = chain(x, owner_engine)
    assert len(rows) == 4 and integrity["ok"] and len(fake.attempts) == 1


def test_a_result_that_cannot_be_recorded_is_never_sent_again(selected, fake, owner_engine, monkeypatch):
    x = selected
    ref = approved(x, target(x))
    real = ledger.append

    def broken(conn, **kw):
        if kw["kind"] == "result":
            raise ledger.EvidenceWriteFailed("disk full")
        return real(conn, **kw)

    monkeypatch.setattr(ledger, "append", broken)
    r = write(x, "confluence.write", ref)
    assert (r.status_code, r.json()["code"], r.json()["retryable"]) == (503, "EVIDENCE_WRITE_FAILED", False)
    monkeypatch.setattr(ledger, "append", real)
    again = write(x, "confluence.write", ref)
    assert again.json()["code"] == "TOOL_WRITE_IN_PROGRESS"  # still `started`: in flight, then held
    assert len(fake.attempts) == 1


def test_an_agent_write_records_the_agent_for_its_starter(selected, fake, owner_engine, monkeypatch):
    from tests.qa_inproom44_retest_extension import test_approved_agent_write_uses_the_same_once_only_ledger

    test_approved_agent_write_uses_the_same_once_only_ledger(selected, fake, monkeypatch)
    rows, _, integrity = chain(selected, owner_engine)
    sent = rows[2]
    assert sent["actor"]["kind"] == "agent" and sent["actor"]["on_behalf_of"] == "alice"
    assert sent["actor"]["stage"] == "apply" and sent["actor"]["task"] == "knowledge.answer@1"
    assert "model_call" in sent["actor"] and integrity["ok"]
