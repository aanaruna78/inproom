"""INPROOM-292 (story INPROOM-44 AC 1, 4, 5): every tool call is checked immediately before it runs. A denied
call reaches no provider and is audited; read tools return only what the project may see."""

import uuid

import pytest

from app.tools import broker
from tests import test_confluence_sources_integration as conf
from tests import test_jira_sources_integration as jira_env
from tests.test_documents_integration import member
from tests.test_model_api_integration import e  # noqa: F401 - fixture: one uploaded, indexed document
from tests.tool_helpers import call, denials, started

pytestmark = pytest.mark.integration
env = conf.env
selected = conf.selected


@pytest.fixture
def jira(db_client, tokens, owner_engine, fake_jira):
    x = jira_env.env.__wrapped__(db_client, tokens, owner_engine, fake_jira)
    return jira_env.selected.__wrapped__(x)


def test_knowledge_tools_answer_from_the_projects_visible_knowledge(e):  # noqa: F811
    url = started(e)
    r = call(e, url, "knowledge.retrieve", {"query": "queue", "mode": "keyword"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["tool"], body["kind"], body["scope"], body["stage"], body["entry"]) == (
        "knowledge.retrieve",
        "read",
        "knowledge",
        "work",
        1,
    )
    assert body["result"]["items"] and all(i["citation"]["kind"] == "upload" for i in body["result"]["items"])
    other = call(e, url, "knowledge.retrieve", {"query": "queue", "source_ids": [str(uuid.uuid4())]})
    assert (other.status_code, other.json()["code"]) == (403, "TOOL_SCOPE_DENIED")
    calls = (
        "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='tool.call' AND outcome='SUCCESS'"
    )
    assert e.q(calls) == 1 and denials(e) == 1


def test_jira_read_reads_only_the_projects_selected_jira_projects(jira):
    x = jira
    url = started(x, ["jira.read"])
    r = call(x, url, "jira.read", {"source_id": x.sid})
    assert r.status_code == 200, r.text
    assert [i["key"] for i in r.json()["result"]["items"]][:2] == ["ABC-1", "ABC-2"]
    before = len(x.jira.calls)
    stranger = call(x, url, "jira.read", {"source_id": str(uuid.uuid4())})
    assert (stranger.status_code, stranger.json()["code"]) == (403, "TOOL_SCOPE_DENIED")
    assert len(x.jira.calls) == before  # refused before any provider call
    x.jira.failures = ["ratelimit"] * 3
    limited = call(x, url, "jira.read", {"source_id": x.sid})
    assert (limited.status_code, limited.json()["code"], limited.json()["retryable"]) == (
        429,
        "TOOL_RATE_LIMITED",
        True,
    )
    x.jira.failures = []
    failed = (
        "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='tool.call' AND outcome='FAILED'"
    )
    assert x.q(failed) == 1
    assert call(x, url, "jira.read", {"source_id": x.sid}).status_code == 200  # still usable


def test_confluence_read_reads_in_scope_pages_of_selected_spaces(selected):
    x = selected
    url = started(x, ["confluence.read"])
    r = call(x, url, "confluence.read", {"source_id": x.sid, "page_id": "101"})
    assert r.status_code == 200, r.text
    assert r.json()["result"]["text"].startswith("# Architecture")
    restricted = call(x, url, "confluence.read", {"source_id": x.sid, "page_id": "103"})
    assert restricted.status_code in (403, 404, 409) and restricted.json()["retryable"] is False
    outside = call(x, url, "confluence.read", {"source_id": str(uuid.uuid4()), "page_id": "101"})
    assert (outside.status_code, outside.json()["code"]) == (403, "TOOL_SCOPE_DENIED")
    bad = call(x, url, "confluence.read", {"source_id": x.sid, "page_id": "abc"})
    assert (bad.status_code, bad.json()["code"]) == (422, "TOOL_INPUT_INVALID")
    assert bad.json()["errors"][0]["path"] == "input.page_id"


def test_git_read_searches_only_selected_repositories(e):  # noqa: F811
    url = started(e)
    r = call(e, url, "git.read", {"q": "main"})
    assert (r.status_code, r.json()["result"]["items"]) == (200, [])
    other = call(e, url, "git.read", {"q": "main", "repository": "someone/else"})
    assert (other.status_code, other.json()["code"]) == (403, "TOOL_SCOPE_DENIED")


def test_every_check_refuses_before_anything_runs_and_is_audited(e):  # noqa: F811
    url = started(e, ["knowledge.retrieve", "ci.read"])
    q = {"query": "queue", "mode": "keyword"}
    cases = [
        (call(e, url, "nope.tool", q), 404, "TOOL_UNKNOWN"),
        (call(e, url, "jira.read", {"source_id": str(uuid.uuid4())}), 403, "TOOL_NOT_ON_STAGE"),
        (call(e, url, "knowledge.retrieve", q, member(e, "t", "tester")), 403, "PROCESS_ACTOR_NOT_ALLOWED"),
        (
            call(
                e,
                url,
                "knowledge.retrieve",
                q,
                member(e, "aud", "developer") | e.h("aud", roles=("auditor",)),
            ),
            403,
            "PROCESS_ACTOR_NOT_ALLOWED",
        ),
    ]
    for r, status, code in cases:
        assert (r.status_code, r.json()["code"]) == (status, code), r.text
    assert denials(e) == 4
    assert (call(e, url, "knowledge.retrieve", q, entry=2).json()["code"]) == "PROCESS_STATE_CHANGED"
    assert call(e, url, "knowledge.retrieve", {"nope": 1}).json()["code"] == "TOOL_INPUT_INVALID"
    assert call(e, url, "knowledge.retrieve", {"query": "a\x00b"}).json()["code"] == "TOOL_INPUT_INVALID"
    unavailable = call(e, url, "ci.read")
    assert (unavailable.status_code, unavailable.json()["code"]) == (503, "TOOL_UNAVAILABLE")
    held = e.client.post(
        f"{url}/hold", json={"reason": "x"}, headers=e.h() | {"Idempotency-Key": uuid.uuid4().hex}
    )
    assert held.status_code == 200
    assert call(e, url, "knowledge.retrieve", q).json()["code"] == "PROCESS_NOT_ACTIVE"
    calls = (
        "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='tool.call' AND outcome='SUCCESS'"
    )
    assert e.q(calls) == 0


def test_a_replayed_call_returns_the_first_answer(e):  # noqa: F811
    url = started(e)
    key = uuid.uuid4().hex
    q = {"query": "queue", "mode": "keyword"}
    first, again = (call(e, url, "knowledge.retrieve", q, key=key) for _ in range(2))
    assert first.status_code == again.status_code == 200 and first.json() == again.json()
    calls = (
        "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='tool.call' AND outcome='SUCCESS'"
    )
    assert e.q(calls) == 1
    assert call(e, url, "knowledge.retrieve", {"query": "other"}, key=key).status_code == 422  # key reused


def test_the_stage_lists_its_tools(e):  # noqa: F811
    url = started(e, ["knowledge.retrieve", "ci.read", "jira.write"])
    r = e.client.get(f"{url}/tools", headers=e.dev)
    assert r.status_code == 200, r.text
    items = {t["tool"]: t for t in r.json()["items"]}
    assert (r.json()["stage"], list(items)) == ("work", ["knowledge.retrieve", "ci.read", "jira.write"])
    assert (items["jira.write"]["kind"], items["jira.write"]["permission"]) == ("write", "process.execute")
    assert (items["ci.read"]["available"], items["knowledge.retrieve"]["available"]) == (False, True)
    assert "query" in items["knowledge.retrieve"]["input_schema"]["properties"]


def test_an_agent_step_calls_tools_as_its_starter_and_only_on_its_agent_stage(e):  # noqa: F811
    url = started(e, ["knowledge.retrieve"], agent_tools=["knowledge.retrieve"], key="agentic")
    starter = broker.runtime.Principal(user_id="alice", tenant_id=e.tenant, roles=frozenset({"tenant_admin"}))
    q = {"query": "queue", "mode": "keyword"}
    out = broker.for_agent(starter, uuid.UUID(e.pid), uuid.UUID(e.iid), "knowledge.retrieve", q, 1, {})
    assert out["stage"] == "research" and out["result"]["items"]
    person = call(e, url, "knowledge.retrieve", q, e.h())  # a project admin, but the stage is the agent's
    assert (person.status_code, person.json()["code"]) == (403, "PROCESS_ACTOR_NOT_ALLOWED")
