"""INPROOM-313 (story INPROOM-47 AC 4, 7, 8, 9, 10): the breakdown draft tree. People add Epics, Stories and
Subtasks by hand with legal parents; every change is a revision; human fields and the original description
are kept; nodes are checked against the target Jira project's issue types and required create fields; the
write-plan preview says what publishing would do and why not yet. Nothing is written to Jira."""

import uuid

import pytest

from tests import test_jira_sources_integration as jsrc
from tests.test_documents_integration import member

pytestmark = pytest.mark.integration
env, selected = jsrc.env, jsrc.selected
TEAM = {"fieldId": "customfield_300", "name": "Team", "required": True, "schema": {"type": "option"}}


def base(e):
    return f"/v1/projects/{e.pid}/breakdown"


def add(e, kind, parent=None, headers=None, **body):
    payload = {"kind": kind, "title": f"A {kind}"} | ({"parent_id": parent} if parent else {}) | body
    return e.client.post(f"{base(e)}/nodes", json=payload, headers=headers or e.h())


def edit(e, node, version, headers=None, **body):
    return e.client.patch(
        f"{base(e)}/nodes/{node}", json=body, headers=(headers or e.h()) | {"If-Match": f'"{version}"'}
    )


def tree(e):
    return e.client.get(base(e), headers=e.h()).json()


def plan(e):
    return e.client.get(f"{base(e)}/plan", headers=e.h()).json()


def write_mode(e, mode):
    current = e.client.get(f"/v1/projects/{e.pid}/settings", headers=e.h()).json()
    r = e.client.put(
        f"/v1/projects/{e.pid}/settings",
        json={"settings": {"write_mode": mode}},
        headers=e.h(**{"If-Match": f'"{current["version"]}"'}),
    )
    assert r.status_code == 200, r.text


def jira_writes(e):
    return [c for c in e.jira.calls if c[0] in ("POST", "PUT", "DELETE") and "/search" not in c[1]]


def test_a_contributor_builds_epic_story_subtask_and_every_change_is_a_revision(selected):
    e = selected
    assert tree(e) | {"nodes": None} == tree(e) | {"id": None, "version": 0, "nodes": None}  # nothing yet
    epic = add(e, "epic", title="Sign-in", description="Users sign in with SSO").json()
    story = add(e, "story", epic["id"]).json()
    again = add(e, "subtask", story["id"], headers=e.h(**{"Idempotency-Key": "k1"}))
    sub = add(e, "subtask", story["id"], headers=e.h(**{"Idempotency-Key": "k1"}))
    assert again.status_code == sub.status_code == 201 and again.json()["id"] == sub.json()["id"]
    sub = sub.json()
    t = tree(e)
    assert t["target"]["jira_key"] == "ABC" and t["target"]["pinned_schema_version"] == 1
    assert [(n["kind"], n["parent_id"]) for n in t["nodes"]] == [
        ("epic", None),
        ("story", epic["id"]),
        ("subtask", story["id"]),
    ]
    assert {n["ref"][:2] for n in t["nodes"]} == {"E-", "S-"} and len({n["ref"] for n in t["nodes"]}) == 3
    assert epic["origin"] == "user" and epic["original_description"] == "Users sign in with SSO"
    assert epic["fields"] == {"description": "Users sign in with SSO"} and epic["field_origins"] == {
        "description": "user"
    }
    # an edit marks its fields human, keeps the original description and writes a revision
    r = edit(
        e,
        epic["id"],
        1,
        title="Single sign-on",
        fields={"description": "SSO via the company IdP", "acceptance_criteria": [{"text": "Given ..."}]},
    )
    assert r.status_code == 200, r.text
    done = r.json()
    assert (done["version"], done["revision"], done["title"]) == (2, 2, "Single sign-on")
    assert done["original_description"] == "Users sign in with SSO"
    assert done["field_origins"] == {"description": "user", "acceptance_criteria": "user"}
    assert r.headers["ETag"] == '"2"'
    revs = e.client.get(f"{base(e)}/nodes/{epic['id']}/revisions", headers=e.h()).json()
    assert [(v["n"], v["cause"], v["title"]) for v in revs] == [
        (1, "user_create", "Sign-in"),
        (2, "user_edit", "Single sign-on"),
    ]
    # clearing a field drops it and its origin
    cleared = edit(e, epic["id"], 2, fields={"acceptance_criteria": None}).json()
    assert (
        "acceptance_criteria" not in cleared["fields"]
        and "acceptance_criteria" not in cleared["field_origins"]
    )
    audits = "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action=:a"
    assert (e.q(audits, a="breakdown.node.created"), e.q(audits, a="breakdown.node.updated")) == (3, 2)
    assert jira_writes(e) == []


def test_parents_follow_the_jira_hierarchy_and_stale_edits_conflict(selected):
    e = selected
    epic = add(e, "epic").json()
    story = add(e, "story", epic["id"]).json()
    refused = [
        add(e, "story"),  # a Story needs an Epic
        add(e, "subtask", epic["id"]),  # a Subtask sits under a Story, never an Epic
        add(e, "epic", story["id"]),
        add(e, "story", story["id"]),
    ]
    assert [(r.status_code, r.json()["code"]) for r in refused] == [(422, "INVALID_PARENT")] * 4
    assert add(e, "story", str(uuid.uuid4())).json()["code"] == "BREAKDOWN_NODE_NOT_FOUND"
    assert edit(e, story["id"], 1, title="New").status_code == 200
    stale = edit(e, story["id"], 1, title="Lost update")
    assert stale.status_code == 412 and stale.json()["current"]["title"] == "New"
    missing = e.client.patch(f"{base(e)}/nodes/{story['id']}", json={"title": "x"}, headers=e.h())
    assert missing.status_code == 428
    assert edit(e, story["id"], 2).json()["code"] == "NOTHING_TO_CHANGE"
    for body in ({"fields": {"owner": "x"}}, {"title": ""}, {"fields": {"tests": {"smoke": []}}}):
        assert edit(e, story["id"], 2, **body).status_code == 422
    other = e.client.post(f"/v1/projects/{uuid.uuid4()}/breakdown/nodes", json={}, headers=e.h())
    assert other.status_code == 422  # body checked before the project; the security suites cover access


def test_nodes_are_checked_against_the_jira_schema_and_the_plan_says_why_not_yet(selected):
    e = selected
    epic = add(e, "epic").json()
    story = add(e, "story", epic["id"]).json()
    add(e, "subtask", story["id"])
    assert all(n["validation"] == [] for n in tree(e)["nodes"])
    p = plan(e)
    assert [b["code"] for b in p["blockers"]] == ["PROJECT_READ_ONLY"]  # the project's default
    assert p["counts"] == {"create": 3, "update": 0, "reuse": 0} and p["jira_writes"] == 0
    assert [(i["issue_type"], i["action"]) for i in p["items"]] == [
        ("Epic", "create"),
        ("Story", "create"),
        ("Sub-task", "create"),
    ]
    write_mode(e, "draft_only")
    assert plan(e)["ready"] is True
    # Jira starts requiring a Team on Stories: rediscovery is drift, the Story is flagged, the plan waits
    e.jira.projects["ABC"].required_fields["10001"] = [TEAM]
    r = e.client.post(f"/v1/projects/{e.pid}/sources/jira/{e.sid}/discover", headers=e.h()).json()
    assert r["changed"] and r["diff"]["create_fields"] == {"changed": [{"id": "10001", "name": "Story"}]}
    [flag] = next(n for n in tree(e)["nodes"] if n["kind"] == "story")["validation"]
    assert (flag["code"], flag["field"]) == ("REQUIRED_FIELD_UNFILLED", "customfield_300")
    p = plan(e)
    assert [b["code"] for b in p["blockers"]] == ["SCHEMA_CHANGED"] and not p["ready"]
    filled = edit(e, story["id"], 1, fields={"jira_fields": {"customfield_300": "Core"}}).json()
    assert filled["validation"] == []
    t = tree(e)
    assert t["target"]["schema_version"] == 2 and t["target"]["pinned_schema_version"] == 1
    r = e.client.put(
        f"{base(e)}/target",
        json={"jira_source_id": e.sid},
        headers=e.h(**{"If-Match": f'"{t["version"]}"'}),
    )
    assert r.status_code == 200 and r.json()["target"]["pinned_schema_version"] == 2
    assert plan(e)["ready"] is True
    # create metadata that cannot be read leaves the type unknown rather than failing discovery
    e.jira.createmeta_down = True
    e.client.post(f"/v1/projects/{e.pid}/sources/jira/{e.sid}/discover", headers=e.h())
    codes = {f["code"] for n in tree(e)["nodes"] for f in n["validation"]}
    assert codes == {"REQUIRED_FIELDS_UNKNOWN"}
    assert jira_writes(e) == []


def test_without_a_jira_project_the_tree_has_no_target(env):
    e = env
    epic = add(e, "epic").json()
    assert epic["validation"][0]["code"] == "NO_JIRA_SCHEMA"
    p = plan(e)
    assert [b["code"] for b in p["blockers"]] == ["NO_TARGET"] and p["items"][0]["blockers"] == []
    stale = e.client.put(
        f"{base(e)}/target", json={"jira_source_id": None}, headers=e.h(**{"If-Match": '"0"'})
    )
    assert stale.status_code == 412  # the tree exists now (version 1)
    unknown = e.client.put(
        f"{base(e)}/target", json={"jira_source_id": str(uuid.uuid4())}, headers=e.h(**{"If-Match": '"1"'})
    )
    assert unknown.json()["code"] == "JIRA_SOURCE_NOT_FOUND"


def test_contributors_change_readers_read_and_archived_projects_are_read_only(env):
    e = env
    dev = member(e, "dev", "developer")
    tester = member(e, "tess", "tester")
    epic = add(e, "epic", headers=dev)
    assert epic.status_code == 201
    assert add(e, "epic", headers=tester).status_code == 403
    assert e.client.get(base(e), headers=tester).status_code == 200
    assert edit(e, epic.json()["id"], 1, headers=tester, title="x").status_code == 403
    assert e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND outcome='DENIED'") == 2
    for action in ("activate", "archive"):
        r = e.client.post(f"/v1/projects/{e.pid}/lifecycle", json={"action": action}, headers=e.h())
        assert r.status_code == 200, r.text
    assert add(e, "epic", headers=dev).json()["code"] == "PROJECT_ARCHIVED"
    assert e.client.get(f"{base(e)}/plan", headers=tester).status_code == 200
