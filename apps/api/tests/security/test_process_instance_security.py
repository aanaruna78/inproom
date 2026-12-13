"""INPROOM-282 (story INPROOM-42 AC 7): process instances stay inside their project and tenant, a read-only
caller acts on no stage, and nobody approves their own work. Denials are audited.

Route x role and cross-tenant cases for the 11 routes are in test_rbac_matrix.py and test_tenant_isolation.py
(their bodies: process_routes.py)."""

import uuid

import pytest

from tests import test_confluence_sources_integration as conf
from tests.approval_helpers import proposed
from tests.auth_helpers import bearer
from tests.test_documents_integration import member

pytestmark = pytest.mark.integration
env = conf.env


def post(e, path, body, headers):
    return e.client.post(path, json=body, headers=headers | {"Idempotency-Key": uuid.uuid4().hex})


def start(e, project_id, process="stlc"):
    r = post(e, f"/v1/projects/{project_id}/process-instances", {"process": process, "title": "t"}, e.h())
    assert r.status_code == 201, r.text
    return r.json()["id"]


def denials(e, action):
    sql = "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND outcome='DENIED' AND action=:a"
    return e.q(sql, a=action)


def test_an_instance_is_reachable_only_through_its_own_project(env):
    ws = env.client.get("/v1/workspaces", headers=env.h()).json()["items"][0]["id"]
    other = env.client.post(
        f"/v1/workspaces/{ws}/projects", json={"key": "OTH", "name": "Other"}, headers=env.h()
    ).json()["id"]
    iid = start(env, env.pid)
    there = f"/v1/projects/{other}/process-instances"
    assert env.client.get(f"{there}/{iid}", headers=env.h()).status_code == 404
    assert env.client.get(there, headers=env.h()).json()["items"] == []
    for action, body in (("hold", {"reason": "x"}), ("events", {"outcome": "done", "expected_entry": 1})):
        r = post(env, f"{there}/{iid}/{action}", body, env.h())
        assert (r.status_code, r.json()["code"]) == (404, "PROCESS_INSTANCE_NOT_FOUND")
    mine = env.client.get(f"/v1/projects/{env.pid}/process-instances/{iid}", headers=env.h()).json()
    assert (mine["status"], mine["entry"]) == ("active", 1)


def test_a_read_only_auditor_works_on_no_stage_whatever_their_project_role(env, tokens):
    iid = start(env, env.pid)  # test_planning: qa_lead, evidence test_plan
    assert env.client.get("/v1/me", headers=env.h("aud", roles=("auditor",))).status_code == 200
    r = env.client.put(f"/v1/projects/{env.pid}/members/aud", json={"roles": ["qa_lead"]}, headers=env.h())
    assert r.status_code == 200, r.text
    auditor = bearer(tokens.mint(tenant_id=env.tenant, user_id="aud", roles=["auditor"]))
    base = f"/v1/projects/{env.pid}/process-instances/{iid}"
    assert env.client.get(base, headers=auditor).status_code == 200  # reading is theirs
    evidence = post(env, f"{base}/evidence", {"kind": "test_plan", "ref": "p", "expected_entry": 1}, auditor)
    assert (evidence.status_code, evidence.json()["code"]) == (403, "PROCESS_ACTOR_NOT_ALLOWED")
    qa = member(env, "qa", "qa_lead")
    assert (
        post(env, f"{base}/evidence", {"kind": "test_plan", "ref": "p", "expected_entry": 1}, qa).status_code
        == 200
    )
    ended = post(env, f"{base}/events", {"outcome": "done", "expected_entry": 1}, auditor)
    assert (ended.status_code, ended.json()["code"]) == (403, "PROCESS_ACTOR_NOT_ALLOWED")
    assert denials(env, "process.execute") == 2
    assert env.client.get(base, headers=auditor).json()["entry"] == 1


def test_nobody_approves_the_stage_they_ended(env):
    iid = start(env, env.pid)
    qa, qa2 = member(env, "qa", "qa_lead"), member(env, "qa2", "qa_lead")
    base = f"/v1/projects/{env.pid}/process-instances/{iid}"
    post(env, f"{base}/evidence", {"kind": "test_plan", "ref": "p", "expected_entry": 1}, qa)
    assert post(env, f"{base}/events", {"outcome": "done", "expected_entry": 1}, qa).json()["entry"] == 2
    approve = {"decision": "approve", "expected_entry": 2} | proposed(env.client, base, 2, qa)
    own = post(env, f"{base}/votes", approve, qa)
    assert (own.status_code, own.json()["code"]) == (403, "SELF_APPROVAL_FORBIDDEN")
    tester = member(env, "t", "tester")  # no approval.decide
    assert post(env, f"{base}/votes", approve, tester).status_code == 403
    assert denials(env, "approval.decide") == 2
    assert post(env, f"{base}/votes", approve, qa2).json()["stage"] == "test_design"
