"""INPROOM-287 (story INPROOM-43 AC 3, 5): nobody outside an approval stage's scope submits or approves its
proposals. Every refusal is audited, and nothing a refused caller sends counts.

The route x role and cross-tenant cases for the proposal routes are in test_rbac_matrix.py and
test_tenant_isolation.py (their bodies: process_routes.py). The proposer and an admin who submitted are
refused in test_process_approvals_integration.py and test_process_instance_security.py."""

import pytest

from tests import test_confluence_sources_integration as conf
from tests.test_documents_integration import member
from tests.test_model_api_integration import e  # noqa: F401 - fixture
from tests.test_process_approvals_integration import status, vote
from tests.test_process_proposals_integration import at_check, post, propose  # noqa: F401 - fixture

pytestmark = pytest.mark.integration
env = conf.env


def denials(x, action):
    sql = "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND outcome='DENIED' AND action=:a"
    return x.q(sql, a=action)


def votes(x):
    return x.q("SELECT count(*) FROM process_votes WHERE tenant_id=:t")


def test_an_approver_of_another_scope_is_refused(at_check):  # noqa: F811
    x = at_check  # `check` decides plan approvals: tech leads
    v1 = propose(x).json()
    for who, role in (("qa", "qa_lead"), ("po", "product_owner"), ("rm", "release_manager")):
        r = vote(x, member(x, who, role), v1)
        assert (r.status_code, r.json()["code"]) == (403, "FORBIDDEN"), who
    assert denials(x, "approval.decide") == 3
    assert votes(x) == 0 and status(x, 1)["approvals"] == []


def test_a_read_only_caller_neither_submits_nor_approves_whatever_their_project_role(at_check):  # noqa: F811
    x = at_check
    auditor = member(x, "aud", "tech_lead") | x.h("aud", roles=("auditor",))
    v1 = propose(x).json()
    r = vote(x, auditor, v1)
    assert (r.status_code, r.json()["code"]) == (403, "FORBIDDEN")
    submitted = propose(x, auditor, summary="mine")
    assert (submitted.status_code, submitted.json()["code"]) == (403, "PROPOSAL_NOT_ALLOWED")
    assert denials(x, "approval.decide") == 1 and denials(x, "process.propose") == 1
    assert votes(x) == 0
    assert [p["version"] for p in x.client.get(x.base + "/proposals", headers=auditor).json()] == [1]


def test_a_developer_who_did_not_end_the_stage_cannot_submit(at_check):  # noqa: F811
    x = at_check
    other = member(x, "dev2", "developer")
    r = propose(x, other)
    assert (r.status_code, r.json()["code"]) == (403, "PROPOSAL_NOT_ALLOWED")
    assert denials(x, "process.propose") == 1


def test_proposals_and_votes_are_reachable_only_through_their_own_project(at_check):  # noqa: F811
    x = at_check
    tl = member(x, "tl", "tech_lead")
    v1 = propose(x).json()
    ws = x.client.get("/v1/workspaces", headers=x.h()).json()["items"][0]["id"]
    other = x.client.post(
        f"/v1/workspaces/{ws}/projects", json={"key": "OTH", "name": "Other"}, headers=x.h()
    ).json()["id"]
    there = x.base.replace(f"/projects/{x.pid}/", f"/projects/{other}/")
    for path in ("/proposals", "/proposals/1"):
        assert x.client.get(there + path, headers=x.h()).status_code == 404
    body = {"decision": "approve", "expected_entry": 2, "proposal_version": 1}
    body["proposal_sha256"] = v1["sha256"]
    r = post(x, there + "/votes", body, tl)
    assert (r.status_code, r.json()["detail"]) == (404, "Project not found")  # tl is no member there
    r = post(x, there + "/proposals", {"summary": "s", "body": {}, "expected_entry": 2})
    assert (r.status_code, r.json()["code"]) == (404, "PROCESS_INSTANCE_NOT_FOUND")
    assert votes(x) == 0
    assert [p["version"] for p in x.client.get(x.base + "/proposals", headers=x.h()).json()] == [1]
