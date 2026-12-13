"""Independent retest extensions for INPROOM-288/289/290."""

import uuid

import pytest
import yaml

from app.db import tenant_session
from app.processes import approvals, proposals, runtime
from tests.test_confluence_sources_integration import env  # noqa: F401
from tests.test_model_api_integration import e  # noqa: F401
from tests.test_process_approvals_integration import leads, new_revision, vote
from tests.test_process_definitions_integration import publish, source
from tests.test_process_pins_integration import put
from tests.test_process_proposals_integration import at_check, post, propose  # noqa: F401

pytestmark = pytest.mark.integration


def test_qa_historical_reads_recheck_freshness_and_keep_current_entry_default(at_check):  # noqa: F811
    x = at_check
    p = propose(x).json()
    tl, tl2 = leads(x)
    assert vote(x, tl, p).status_code == 200
    assert vote(x, tl2, p).json()["stage"] == "finished"
    url = x.base + "/proposals/1"
    assert x.client.get(x.base + "/proposals", headers=x.h()).json() == []
    assert x.client.get(url, headers=x.h()).status_code == 404
    before = x.client.get(url, params={"entry": 2}, headers=x.h()).json()
    assert before["sha256"] == p["sha256"]
    assert before["approval"]["status"] == "approved"
    assert sorted(before["approval"]["approvals"]) == ["tl", "tl2"]
    new_revision(x)
    after = x.client.get(url, params={"entry": 2}, headers=x.h()).json()["approval"]
    assert after["status"] == "stale" and after["approvals"] == []
    assert any("changed after revision" in r for r in after["reasons"])
    assert x.client.get(url, params={"entry": 999}, headers=x.h()).status_code == 404
    assert x.client.get(url, params={"entry": 0}, headers=x.h()).status_code == 422
    foreign = url.replace(f"/projects/{x.pid}/", f"/projects/{uuid.uuid4()}/")
    assert x.client.get(foreign, params={"entry": 2}, headers=x.h()).status_code == 404


@pytest.mark.parametrize("field", ["body", "target"])
def test_qa_nested_nul_keys_are_rejected_and_a_corrected_proposal_still_works(at_check, field):  # noqa: F811
    x = at_check
    before_events = x.q("SELECT count(*) FROM outbox_events WHERE tenant_id=:t")
    response = propose(x, **{field: {"nested": [{"bad\x00key": "value"}]}})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "PROPOSAL_INVALID"
    assert any(er["path"].startswith(field) for er in response.json()["errors"])
    assert x.q("SELECT count(*) FROM process_proposals WHERE tenant_id=:t") == 0
    assert x.q("SELECT count(*) FROM outbox_events WHERE tenant_id=:t") == before_events
    corrected = propose(x, body={"nested": ["café ✓ 日本"]})
    assert corrected.status_code == 201, corrected.text
    p = corrected.json()
    assert proposals.intact(p)


def test_qa_nonfinite_proposal_number_is_a_structured_error(at_check):  # noqa: F811
    x = at_check
    raw = b'{"summary":"draft","body":{"nested":[1e400]},"expected_entry":2}'
    response = x.client.post(
        x.base + "/proposals",
        content=raw,
        headers=x.dev | {"Idempotency-Key": uuid.uuid4().hex, "Content-Type": "application/json"},
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "PROPOSAL_INVALID"
    assert response.json()["errors"][0]["path"] == "body.nested[0]"
    assert x.q("SELECT count(*) FROM process_proposals WHERE tenant_id=:t") == 0


def test_qa_lowering_future_quorum_does_not_approve_an_unapproved_historical_proposal(at_check):  # noqa: F811
    x = at_check
    tl, _ = leads(x)
    p = propose(x).json()
    assert vote(x, tl, p).json()["stage"] == "check"  # only one of the required two approvals
    before = x.client.get(x.base + "/proposals/1", params={"entry": 2}, headers=x.h()).json()
    assert before["approval"]["status"] == "pending" and before["approval"]["needed"] == 2
    newer = yaml.safe_load(source(version=2))
    newer["migrates_from"] = {"from_version": 1, "stages": {}}
    next(s for s in newer["stages"] if s["id"] == "check")["approval"]["approvers"] = 1
    assert publish(x, yaml.safe_dump(newer)).status_code == 201
    assert put(x, processes={"sdlc": 1, "stlc": 1, "acme-delivery": 2}).status_code == 200
    base = f"/v1/projects/{x.pid}/process-instances"
    result = post(x, base + "/migrate", {"process": "acme-delivery", "all": True})
    assert result.status_code == 200 and result.json()[0]["result"] == "migrated", result.text
    after = x.client.get(x.base + "/proposals/1", params={"entry": 2}, headers=x.h()).json()
    iid = uuid.UUID(x.base.rsplit("/", 1)[1])
    actor = runtime.Actor(runtime.Principal(user_id="broker", tenant_id=x.tenant), frozenset())
    with tenant_session(x.tenant) as conn:
        row = runtime.load(conn, uuid.UUID(x.pid), iid)
        historical = proposals.get(conn, row, 1, entry=2)
        try:
            usable = approvals.require(conn, actor, row, historical)
        except runtime.ApiError as exc:
            usable = {"code": exc.code}
    assert after["approval"]["status"] != "approved" and usable.get("code") == "APPROVAL_STALE", (
        f"A proposal with one of TWO required approvals was never approved. "
        f"After migration to a future one-approver policy: view={after['approval']}; require={usable}"
    )
