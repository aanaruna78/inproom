"""A process whose stages use tools, for the tool broker's tests (INPROOM-44)."""

import uuid

import yaml

from tests.test_documents_integration import member
from tests.test_process_definitions_integration import publish
from tests.test_process_pins_integration import put

READS = ["knowledge.search", "knowledge.retrieve", "jira.read", "confluence.read", "git.read", "ci.read"]


def definition(tools: list[str], key: str = "tooling", agent_tools: list[str] | None = None) -> str:
    stages = [
        {"id": "work", "name": "Work", "kind": "human", "roles": ["developer"], "tools": tools},
        {"id": "finished", "name": "Finished", "kind": "human", "roles": ["developer"]},
    ]
    transitions = [{"from": "work", "to": "finished", "outcome": "done"}]
    start = "work"
    if agent_tools is not None:
        stages.insert(
            0,
            {
                "id": "research",
                "name": "Research",
                "kind": "agent",
                "agent": {"task": "knowledge.answer@1"},
                "tools": agent_tools,
            },
        )
        transitions += [
            {"from": "research", "to": "work", "outcome": "done"},
            {"from": "research", "to": "work", "outcome": "failed"},
        ]
        start = "research"
    d = {
        "schema": "inproom.process/v1",
        "key": key,
        "version": 1,
        "name": "Tooling",
        "start": start,
        "end": ["finished"],
        "stages": stages,
        "transitions": transitions,
    }
    return yaml.safe_dump(d)


def started(e, tools: list[str] = READS, agent_tools: list[str] | None = None, key: str = "tooling") -> str:
    """Publish and pin the process, start one instance, and return its URL. `e.dev` works on `work`."""
    r = publish(e, definition(tools, key, agent_tools))
    assert r.status_code == 201, r.text
    assert put(e, processes={"sdlc": 1, "stlc": 1, key: 1}).status_code == 200
    base = f"/v1/projects/{e.pid}/process-instances"
    body = {"process": key, "title": "t"}
    if agent_tools is not None:
        body["inputs"] = {"research": {"question": "Which queue do we use?"}}
    s = e.client.post(base, json=body, headers=e.h() | {"Idempotency-Key": uuid.uuid4().hex})
    assert s.status_code == 201, s.text
    e.dev = member(e, "dev", "developer")
    e.iid = s.json()["id"]
    return f"{base}/{e.iid}"


def call(
    e, url: str, tool: str, input: dict | None = None, headers=None, entry: int = 1, key: str | None = None
):
    body = {"expected_entry": entry, "input": input or {}}
    h = (headers or e.dev) | {"Idempotency-Key": key or uuid.uuid4().hex}
    return e.client.post(f"{url}/tools/{tool}", json=body, headers=h)


def denials(e, reason_like: str = "%") -> int:
    sql = (
        "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='tool.call' AND outcome='DENIED' "
        "AND reason LIKE :r"
    )
    return e.q(sql, r=reason_like)
