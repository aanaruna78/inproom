"""INPROOM-294 (story INPROOM-44 AC 1, 2, 5): the tool broker cannot be bypassed. Every refusal below reaches
no provider and is audited as `tool.call` (DENIED).

The route x role and cross-tenant cases for the tool routes are in test_rbac_matrix.py and
test_tenant_isolation.py (their bodies: process_routes.py). The check order and the read tools' scope are in
test_tool_broker_integration.py; the write gates in test_tool_writes_integration.py."""

import uuid

import pytest

from app.api_errors import ApiError
from app.authz.guard import NotFound
from app.tools import broker, writes
from tests import test_confluence_sources_integration as conf
from tests.fakes.tool_writes import FakeWrites
from tests.test_documents_integration import member
from tests.test_model_api_integration import e  # noqa: F401 - fixture: one uploaded, indexed document
from tests.test_process_definitions_integration import publish
from tests.test_process_pins_integration import put
from tests.tool_helpers import WRITES, approved, call, denials, post, started, write, write_definition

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


def target(x):
    return {"source_id": x.sid, "page_id": "101"}


def test_a_write_from_a_stage_without_it_is_refused(selected, fake):
    x = selected
    ref = approved(x, target(x))
    other = post(x, f"/v1/projects/{x.pid}/process-instances", {"process": "writing", "title": "2"}, x.h())
    assert other.status_code == 201
    url, x.url = x.url, f"/v1/projects/{x.pid}/process-instances/{other.json()['id']}"
    r = write(x, "confluence.write", ref, entry=1)  # another instance, at `work`: no tools there
    assert (r.status_code, r.json()["code"]) == (403, "TOOL_NOT_ON_STAGE")
    x.url = url
    unlisted = write(x, "ci.read", None)
    assert (unlisted.status_code, unlisted.json()["code"]) == (403, "TOOL_NOT_ON_STAGE")
    assert denials(x) == 2 and fake.attempts == []


def test_a_target_in_another_projects_source_is_refused(selected, fake):
    x = selected
    ws = x.client.post("/v1/workspaces", json={"slug": "two", "name": "Two"}, headers=x.h()).json()
    pid2 = x.client.post(
        f"/v1/workspaces/{ws['id']}/projects", json={"key": "TWO", "name": "Two"}, headers=x.h()
    ).json()["id"]
    r = x.client.put(f"/v1/projects/{pid2}/sources/confluence/{x.cid}:ENG", json=None, headers=x.h())
    assert r.status_code == 200, r.text
    theirs = r.json()["source"]["id"]
    ref = approved(x, {"source_id": theirs, "page_id": "101"})
    refused = write(x, "confluence.write", ref)
    assert (refused.status_code, refused.json()["code"]) == (403, "TOOL_SCOPE_DENIED")
    assert "not one of this project's confluence sources" in refused.json()["detail"]
    assert denials(x, "confluence.write:%") == 1 and fake.attempts == []


def test_a_superseded_or_forged_proposal_is_refused(selected, fake):
    x = selected
    ref = approved(x, target(x))
    forged = [
        (ref | {"sha256": "f" * 64}, "PROPOSAL_CHANGED"),
        (ref | {"entry": 1}, "PROPOSAL_REQUIRED"),  # no proposal at the `work` entry
        (ref | {"entry": 3}, "PROPOSAL_REQUIRED"),  # nor at this one
        (ref | {"version": 9}, "PROPOSAL_REQUIRED"),
    ]
    for bad, code in forged:
        r = write(x, "confluence.write", bad)
        assert (r.status_code, r.json()["code"]) == (409, code), r.text
    assert denials(x) == len(forged) and fake.attempts == []


def test_a_superseded_proposal_authorizes_no_write(selected, fake):
    x = selected
    assert publish(x, write_definition(WRITES)).status_code == 201
    assert (
        put(x, processes={"sdlc": 1, "stlc": 1, "writing": 1}, write_mode="approved_writes").status_code
        == 200
    )
    s = post(x, f"/v1/projects/{x.pid}/process-instances", {"process": "writing", "title": "t"}, x.h())
    x.url = f"/v1/projects/{x.pid}/process-instances/{s.json()['id']}"
    x.dev, tl, tl2 = (
        member(x, u, r) for u, r in (("dev", "developer"), ("tl", "tech_lead"), ("tl2", "tech_lead"))
    )
    assert post(x, x.url + "/events", {"outcome": "done", "expected_entry": 1}, x.dev).status_code == 200

    def propose(text):
        body = {"summary": "Apply", "body": {"text": text}, "target": target(x), "expected_entry": 2}
        p = post(x, x.url + "/proposals", body, x.dev)
        assert p.status_code == 201, p.text
        return p.json()

    def approve(who, p):
        v = {"decision": "approve", "expected_entry": 2, "proposal_version": p["version"]}
        assert post(x, x.url + "/votes", v | {"proposal_sha256": p["sha256"]}, who).status_code == 200

    v1 = propose("first")
    approve(tl, v1)
    v2 = propose("second")  # supersedes v1 before its quorum
    approve(tl, v2)
    approve(tl2, v2)  # v2 approved: the instance moves to `apply`
    old = write(x, "confluence.write", {"entry": 2, "version": 1, "sha256": v1["sha256"]})
    assert (old.status_code, old.json()["code"]) == (409, "APPROVAL_STALE"), old.text
    assert fake.attempts == []
    ok = write(x, "confluence.write", {"entry": 2, "version": 2, "sha256": v2["sha256"]})
    assert ok.status_code == 200 and [a["body"] for a in fake.attempts] == [{"text": "second"}]


def test_a_read_only_caller_writes_nothing_whatever_their_role(selected, fake):
    x = selected
    ref = approved(x, target(x))
    auditor = member(x, "aud", "developer") | x.h("aud", roles=("auditor",))
    r = write(x, "confluence.write", ref, headers=auditor)
    assert (r.status_code, r.json()["code"]) == (403, "PROCESS_ACTOR_NOT_ALLOWED")
    assert denials(x) == 1 and fake.attempts == []


def test_a_caller_who_lost_their_role_after_the_approval_writes_nothing(selected, fake):
    x = selected
    ref = approved(x, target(x))
    r = x.client.put(f"/v1/projects/{x.pid}/members/dev", json={"roles": ["tester"]}, headers=x.h())
    assert r.status_code == 200
    refused = write(x, "confluence.write", ref)
    assert (refused.status_code, refused.json()["code"]) == (403, "PROCESS_ACTOR_NOT_ALLOWED")
    assert x.client.delete(f"/v1/projects/{x.pid}/members/dev", headers=x.h()).status_code == 204
    gone = write(x, "confluence.write", ref)
    assert gone.status_code == 404  # no longer a member: the project is not visible
    assert fake.attempts == []
    assert x.q("SELECT count(*) FROM process_effects WHERE tenant_id=:t") == 0


def test_an_agent_whose_starter_lost_access_calls_nothing(e):  # noqa: F811
    started(e, ["knowledge.retrieve"], agent_tools=["knowledge.retrieve"], key="agentic")
    bob = member(e, "bob", "developer")
    assert bob
    starter = broker.runtime.Principal(user_id="bob", tenant_id=e.tenant, roles=frozenset())
    q = {"query": "queue", "mode": "keyword"}
    ok = broker.for_agent(starter, uuid.UUID(e.pid), uuid.UUID(e.iid), "knowledge.retrieve", q, 1, {})
    assert ok["stage"] == "research"
    assert e.client.delete(f"/v1/projects/{e.pid}/members/bob", headers=e.h()).status_code == 204
    with pytest.raises(NotFound):  # masked: the project is no longer visible to them
        broker.for_agent(starter, uuid.UUID(e.pid), uuid.UUID(e.iid), "knowledge.retrieve", q, 1, {})
    assert (
        e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND outcome='DENIED' AND actor_id='bob'")
        >= 1
    )
    url = f"/v1/projects/{e.pid}/process-instances/{e.iid}"
    person = call(e, url, "knowledge.retrieve", q, e.dev)  # a developer, but the stage is the agent's
    assert person.json()["code"] == "PROCESS_ACTOR_NOT_ALLOWED"


def test_an_agent_step_never_acts_as_a_read_only_starter(e):  # noqa: F811
    started(e, ["knowledge.retrieve"], agent_tools=["knowledge.retrieve"], key="agentic")
    member(e, "aud", "developer")
    auditor = broker.runtime.Principal(user_id="aud", tenant_id=e.tenant, roles=frozenset({"auditor"}))
    q = {"query": "queue", "mode": "keyword"}
    with pytest.raises(ApiError) as refused:  # the agent stage needs no role: only this check stops it
        broker.for_agent(auditor, uuid.UUID(e.pid), uuid.UUID(e.iid), "knowledge.retrieve", q, 1, {})
    assert refused.value.code == "PROCESS_ACTOR_NOT_ALLOWED"
    assert denials(e, "%read-only%") == 1
