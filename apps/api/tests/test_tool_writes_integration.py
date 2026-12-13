"""INPROOM-293 (story INPROOM-44 AC 2, 3, 4): a write applies exactly an approved, fresh proposal, on its
target with its body, at most once on its own. An unknown result holds the instance until it is settled."""

import uuid

import pytest

from app.tools import writes
from tests import test_confluence_sources_integration as conf
from tests.fakes.tool_writes import FakeWrites
from tests.tool_helpers import approved, post, write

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


def target(x, **more):
    return {"source_id": x.sid, "page_id": "101"} | more


def effect(x, column="status"):
    return x.q(f"SELECT {column} FROM process_effects WHERE tenant_id=:t AND tool IS NOT NULL")


def test_a_write_applies_exactly_the_approved_proposal_once(selected, fake):
    x = selected
    ref = approved(x, target(x), {"text": "approved text"})
    first = write(x, "confluence.write", ref)
    assert first.status_code == 200, first.text
    out = first.json()
    assert (out["ledger"], out["result"], out["proposal"]) == (
        "sent",
        {"id": "W-1", "tool": "confluence.write", "version": 1},
        {"entry": 2, "version": 1},
    )
    [sent] = fake.attempts
    pid = x.q("SELECT id FROM process_proposals WHERE tenant_id=:t")
    assert sent == {
        "tool": "confluence.write",
        "target": {"source_id": x.sid, "page_id": "101"},
        "body": {"text": "approved text"},
        "key": f"write:{pid}:confluence.write",
        "mode": "ok",
    }
    again = write(x, "confluence.write", ref)  # a new request for the same write
    assert (again.status_code, again.json()["ledger"], again.json()["result"]) == (
        200,
        "reused",
        out["result"],
    )
    assert len(fake.attempts) == 1 and effect(x) == "succeeded"
    assert x.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='tool.write'") == 1
    assert x.q("SELECT count(*) FROM outbox_events WHERE tenant_id=:t AND type='tool.write'") == 1


def test_writes_need_approved_writes_and_the_exact_fresh_proposal(selected, fake):
    x = selected
    ref = approved(x, target(x), write_mode="draft_only")
    refused = write(x, "confluence.write", ref)
    assert (refused.status_code, refused.json()["code"], refused.json()["write_mode"]) == (
        409,
        "WRITES_DISABLED",
        "draft_only",
    )
    from tests.test_process_pins_integration import put

    assert put(x, write_mode="approved_writes").status_code == 200
    cases = [
        (write(x, "confluence.write"), 409, "PROPOSAL_REQUIRED"),
        (write(x, "confluence.write", ref | {"sha256": "0" * 64}), 409, "PROPOSAL_CHANGED"),
        (write(x, "confluence.write", ref | {"version": 2}), 409, "PROPOSAL_REQUIRED"),
        (write(x, "confluence.write", ref, input={"text": "my own"}), 422, "TOOL_INPUT_INVALID"),
        (write(x, "jira.write", ref), 422, "TOOL_TARGET_INVALID"),  # a Confluence target is no Jira target
        (write(x, "confluence.write", ref, headers=member_tester(x)), 403, "PROCESS_ACTOR_NOT_ALLOWED"),
    ]
    for r, status, code in cases:
        assert (r.status_code, r.json()["code"]) == (status, code), r.text
    assert fake.attempts == []
    assert write(x, "confluence.write", ref).status_code == 200  # the exact, fresh proposal


def member_tester(x):
    from tests.test_documents_integration import member

    return member(x, "tester", "tester")


def test_a_target_outside_the_projects_sources_is_refused(selected, fake):
    x = selected
    ref = approved(x, {"source_id": str(uuid.uuid4()), "page_id": "101"})
    r = write(x, "confluence.write", ref)
    assert (r.status_code, r.json()["code"]) == (403, "TOOL_SCOPE_DENIED")
    assert fake.attempts == []


def test_the_project_approval_policy_applies_on_top_of_the_stage(selected, fake):
    x = selected
    ref = approved(
        x, target(x), approvals={"required_scopes": ["plan"], "min_approvers": 3, "expiry_hours": 72}
    )
    r = write(x, "confluence.write", ref)
    assert (r.status_code, r.json()["code"]) == (409, "APPROVAL_STALE")
    assert "2 of 3 approvals" in r.json()["detail"]


def test_an_approval_of_a_scope_the_project_does_not_require_authorizes_no_write(selected, fake):
    x = selected
    ref = approved(
        x, target(x), approvals={"required_scopes": ["release"], "min_approvers": 1, "expiry_hours": 72}
    )
    r = write(x, "confluence.write", ref)
    assert (r.status_code, r.json()["code"]) == (409, "APPROVAL_SCOPE_NOT_REQUIRED")


def test_an_approver_who_lost_the_right_before_the_write_stops_it(selected, fake):
    x = selected
    ref = approved(x, target(x))
    r = x.client.put(f"/v1/projects/{x.pid}/members/tl", json={"roles": ["developer"]}, headers=x.h())
    assert r.status_code == 200
    stale = write(x, "confluence.write", ref)
    assert (stale.status_code, stale.json()["code"]) == (409, "APPROVAL_STALE")
    assert stale.json()["reasons"] == ["tl may no longer decide plan approvals"]
    assert fake.attempts == []


def test_a_refused_write_is_failed_and_reused(selected, fake):
    x = selected
    ref = approved(x, target(x))
    fake.modes = ["refuse"]
    r = write(x, "confluence.write", ref)
    assert (r.status_code, r.json()["code"], r.json()["retryable"]) == (409, "TOOL_WRITE_FAILED", False)
    again = write(x, "confluence.write", ref)
    assert (again.json()["code"], again.json()["ledger"]) == ("TOOL_WRITE_FAILED", "reused")
    assert len(fake.attempts) == 1 and effect(x) == "failed"
    assert x.q("SELECT status FROM process_instances WHERE tenant_id=:t") == "active"


def test_a_write_that_was_not_sent_is_sent_by_the_next_call(selected, fake):
    x = selected
    ref = approved(x, target(x))
    fake.modes = ["not_sent"]
    r = write(x, "confluence.write", ref)
    assert (r.status_code, r.json()["code"], r.json()["retryable"]) == (
        502,
        "TOOL_PROVIDER_UNAVAILABLE",
        True,
    )
    assert effect(x) == "not_sent"
    assert write(x, "confluence.write", ref).json()["ledger"] == "sent"
    assert len(fake.attempts) == 2 and (effect(x), effect(x, "sends")) == ("succeeded", 2)


def test_an_unknown_result_holds_the_instance_until_an_admin_settles_it(selected, fake):
    x = selected
    ref = approved(x, target(x))
    fake.modes = ["unknown"]
    r = write(x, "confluence.write", ref)
    assert (r.status_code, r.json()["code"]) == (409, "PROCESS_EFFECT_UNKNOWN")
    detail = x.client.get(x.url, headers=x.h()).json()
    assert (detail["status"], detail["hold"]["code"]) == ("held", "PROCESS_EFFECT_UNKNOWN")
    assert write(x, "confluence.write", ref).json()["code"] == "PROCESS_NOT_ACTIVE"
    settled = post(x, x.url + "/settle", {"decision": "send_again", "reason": "checked: not there"}, x.h())
    assert settled.status_code == 200 and settled.json()["stage"] == "apply"  # no stage move
    done = write(x, "confluence.write", ref)
    assert done.status_code == 200 and done.json()["ledger"] == "sent"
    assert [a["key"] for a in fake.attempts] == [fake.attempts[0]["key"]] * 2  # the same idempotency key
    assert len(fake.written) == 1  # the provider kept it once
    assert (effect(x), effect(x, "sends")) == ("succeeded", 2)


def test_settling_an_unknown_write_as_failed_does_not_send_it(selected, fake):
    x = selected
    ref = approved(x, target(x))
    fake.modes = ["unknown"]
    write(x, "confluence.write", ref)
    settled = post(x, x.url + "/settle", {"decision": "fail", "reason": "it is there already"}, x.h())
    assert settled.status_code == 200 and settled.json()["status"] == "active"
    again = write(x, "confluence.write", ref)
    assert (again.json()["code"], again.json()["provider_code"]) == ("TOOL_WRITE_FAILED", "SETTLED_AS_FAILED")
    assert len(fake.attempts) == 1


def test_a_write_without_an_adapter_is_unavailable_after_every_check(selected):
    x = selected
    ref = approved(x, target(x))
    r = write(x, "confluence.write", ref)
    assert (r.status_code, r.json()["code"]) == (503, "TOOL_UNAVAILABLE")
    stale = write(x, "confluence.write", ref | {"sha256": "1" * 64})
    assert stale.json()["code"] == "PROPOSAL_CHANGED"  # the gates come first


def test_a_replayed_request_returns_the_first_answer(selected, fake):
    x = selected
    ref = approved(x, target(x))
    key = uuid.uuid4().hex
    a, b = (write(x, "confluence.write", ref, key=key) for _ in range(2))
    assert a.json() == b.json() and a.json()["ledger"] == "sent"
    assert len(fake.attempts) == 1
