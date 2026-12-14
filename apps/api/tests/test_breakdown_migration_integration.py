"""INPROOM-315 (story INPROOM-47 AC 2, 6, 7, 9, 10): MIGRATION matching. Proposed Epics and Stories are
matched against the scanned Jira inventory first: an existing Epic is recognized and never duplicated without
an explicit decision; reuse keeps the Jira key and only approved missing children are new; a changed issue, a
stale inventory, a paused source or no write permission blocks the write plan with an actionable reason; and
secured issues never appear as candidates. Nothing reaches Jira."""

import json
import uuid

import pytest

from app.sync import worker
from tests import test_migration_scan_integration as scan_helpers
from tests.fakes import jira as fj
from tests.fakes.models import FakeOpenAI, responder
from tests.test_documents_integration import member
from tests.test_model_api_integration import configure

pytestmark = pytest.mark.integration
env = scan_helpers.env
LATER = "2026-12-10T10:00:00.000+0000"


@pytest.fixture
def fake(monkeypatch):
    server = FakeOpenAI()
    server.script = [{"text": responder}]
    configure(monkeypatch, server)
    yield server
    server.close()


def legacy(
    e, epics=("Customer sign-in", "Billing"), stories=("Sign in with SSO", "Reset a forgotten password")
):
    """The fake LEG project with business titles: Epic 0 and its first Stories, Epic 1."""
    issues = e.legacy.issues
    named = {"Epic 0": epics[0], "Epic 1": epics[1], "Story 0.0": stories[0], "Story 0.1": stories[1]}
    for i in issues:
        i["fields"]["summary"] = named.get(i["fields"]["summary"], i["fields"]["summary"])


def key_of(e, summary):
    return next(i["key"] for i in e.legacy.issues if i["fields"]["summary"] == summary)


def drain(e):
    while worker.run_once("w", transports={"jira": e.jira.transport()}, schedule=False, tenant=e.tenant):
        pass


def migrate(e, before_scan=None):
    """Plan, scan and confirm the baseline; the project becomes ACTIVE and drafts may be written."""
    if before_scan:
        before_scan(e)
    assert scan_helpers.plan(e).status_code == 200
    assert scan_helpers.scan(e)["status"] == "SUCCEEDED"
    version = scan_helpers.state(e)["plan"]["version"]
    r = e.client.post(f"/v1/projects/{e.mpid}/migration/confirm", headers=e.h(**{"If-Match": f'"{version}"'}))
    assert r.status_code == 200, r.text
    drain(e)  # the first knowledge sync of LEG
    e.new_pid, e.pid = e.pid, e.mpid
    current = e.client.get(f"/v1/projects/{e.pid}/settings", headers=e.h()).json()
    r = e.client.put(
        f"/v1/projects/{e.pid}/settings",
        json={"settings": {"write_mode": "draft_only"}},
        headers=e.h(**{"If-Match": f'"{current["version"]}"'}),
    )
    assert r.status_code == 200, r.text
    return e


@pytest.fixture
def migrated(scan_helpers_mig, fake):
    e = scan_helpers_mig
    legacy(e)
    return migrate(e)


scan_helpers_mig = scan_helpers.mig


def base(e):
    return f"/v1/projects/{e.pid}/breakdown"


def add(e, kind, title, parent=None):
    body = {"kind": kind, "title": title} | ({"parent_id": parent} if parent else {})
    r = e.client.post(f"{base(e)}/nodes", json=body, headers=e.h())
    assert r.status_code == 201, r.text
    return r.json()


def match(e, headers=None, **body):
    r = e.client.post(f"{base(e)}/runs", json={"action": "match"} | body, headers=headers or e.h())
    if r.status_code != 202:
        return r
    drain(e)
    return e.client.get(f"{base(e)}/runs/{r.json()['id']}", headers=e.h()).json()


def nodes(e):
    return {n["title"]: n for n in e.client.get(base(e), headers=e.h()).json()["nodes"]}


def decide(e, node, headers=None, **body):
    return e.client.post(
        f"{base(e)}/nodes/{node['id']}/match",
        json=body,
        headers=(headers or e.h()) | {"If-Match": f'"{node["version"]}"'},
    )


def plan(e):
    return e.client.get(f"{base(e)}/plan", headers=e.h()).json()


def codes(p, title=None):
    if title is None:
        return [b["code"] for b in p["blockers"]]
    return [b["code"] for b in next(i for i in p["items"] if i["title"] == title)["blockers"]]


def sql(e, statement):
    from sqlalchemy import text

    from app.db import get_engine

    with get_engine().begin() as conn:
        conn.execute(text(statement), {"t": e.tenant})


def jira_writes(e):
    return [c for c in e.jira.calls if c[0] in ("POST", "PUT", "DELETE") and "/search" not in c[1]]


def test_an_existing_epic_is_recognized_and_reuse_adds_only_the_new_children(migrated):
    e = migrated
    epic = add(e, "epic", "Customer sign-in")
    add(e, "story", "Sign in with SSO", epic["id"])
    add(e, "story", "Export invoices as PDF", epic["id"])
    add(e, "epic", "Reporting dashboards")
    p = plan(e)
    assert {codes(p, t)[0] for t in nodes(e) if codes(p, t)} == {"MATCH_REQUIRED"}  # not matched yet
    r = match(e)
    assert r["status"] == "succeeded", r
    found = nodes(e)
    assert (
        found["Customer sign-in"]["match"]["classification"],
        found["Customer sign-in"]["match"]["jira_key"],
    ) == (
        "reuse",
        key_of(e, "Customer sign-in"),
    )
    assert found["Sign in with SSO"]["match"]["classification"] == "reuse"
    assert found["Export invoices as PDF"]["match"]["classification"] == "create"
    assert found["Reporting dashboards"]["match"]["classification"] == "create"
    p = plan(e)
    assert not p["ready"] and codes(p, "Customer sign-in") == ["MATCH_DECISION_REQUIRED"]
    assert codes(p, "Export invoices as PDF") == [] and p["counts"]["create"] == 4  # no decision, no reuse
    # an explicit decision per node
    r = decide(e, found["Customer sign-in"], decision="reuse", jira_key=key_of(e, "Customer sign-in"))
    assert r.status_code == 200, r.text
    assert (r.json()["origin"], r.json()["jira_key"], r.json()["match"]["decision"]) == (
        "imported",
        key_of(e, "Customer sign-in"),
        "reuse",
    )
    sso = nodes(e)["Sign in with SSO"]
    assert decide(e, sso, decision="reuse", jira_key=key_of(e, "Sign in with SSO")).status_code == 200
    p = plan(e)
    assert p["ready"] is True, p
    assert p["counts"] == {"create": 2, "update": 0, "reuse": 2}
    pdf = next(i for i in p["items"] if i["title"] == "Export invoices as PDF")
    assert (pdf["action"], pdf["parent_jira_key"]) == ("create", key_of(e, "Customer sign-in"))
    revisions = e.client.get(f"{base(e)}/nodes/{epic['id']}/revisions", headers=e.h()).json()
    assert [r["cause"] for r in revisions] == ["user_create", "match_decision"]
    assert (
        e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='breakdown.match.decided'") == 2
    )
    assert jira_writes(e) == []


def test_update_conflict_and_create_anyway_each_need_a_person(migrated):
    e = migrated
    epic = add(e, "epic", "Customer sign-in")
    add(e, "story", "Sign in with SSO and MFA", epic["id"])
    add(e, "story", "[conflict] Password resets", epic["id"])
    sub = add(e, "subtask", "Wire the IdP", nodes(e)["Sign in with SSO and MFA"]["id"])
    match(e)
    found = nodes(e)
    mfa, clash = found["Sign in with SSO and MFA"], found["[conflict] Password resets"]
    assert (mfa["match"]["classification"], mfa["match"]["differences"]) == ("update", ["description"])
    assert clash["match"]["classification"] == "conflict"
    assert codes(plan(e), "[conflict] Password resets") == ["MATCH_DECISION_REQUIRED"]
    # refusals
    stale = decide(e, mfa | {"version": mfa["version"] + 3}, decision="update", jira_key="LEG-2")
    assert stale.status_code == 412
    r = decide(e, mfa, decision="update")
    assert r.status_code == 422 and r.json()["code"] == "JIRA_KEY_REQUIRED"
    r = decide(e, mfa, decision="reuse", jira_key=key_of(e, "Customer sign-in"))  # an Epic for a Story
    assert r.status_code == 422 and r.json()["code"] == "UNKNOWN_JIRA_ISSUE"
    r = decide(e, mfa, decision="reuse", jira_key="NOPE-1")
    assert r.status_code == 422 and r.json()["code"] == "UNKNOWN_JIRA_ISSUE"
    r = decide(e, clash, decision="create_anyway", reason="  ")
    assert r.status_code == 422 and r.json()["code"] == "REASON_REQUIRED"
    r = decide(e, sub, decision="create_anyway", reason="x")
    assert r.status_code == 422 and r.json()["code"] == "CANNOT_MATCH"
    # decisions
    r = decide(e, mfa, decision="update", jira_key=mfa["match"]["jira_key"])
    assert r.status_code == 200 and r.json()["match"]["changes"] == ["description"]
    assert r.json()["origin"] == "user"  # update keeps the author's origin
    r = decide(e, clash, decision="create_anyway", reason="Resets move to the new identity service")
    assert r.status_code == 200 and r.json()["jira_key"] is None
    p = plan(e)
    actions = {i["title"]: i["action"] for i in p["items"]}
    assert (
        actions["Sign in with SSO and MFA"] == "update" and actions["[conflict] Password resets"] == "create"
    )
    assert codes(p, "Customer sign-in") == ["MATCH_DECISION_REQUIRED"]
    # reuse, then create anyway: the node gets its own origin back
    epic = nodes(e)["Customer sign-in"]
    epic = decide(e, epic, decision="reuse", jira_key=epic["match"]["jira_key"]).json()
    back = decide(e, epic, decision="create_anyway", reason="A new programme").json()
    assert (back["origin"], back["jira_key"]) == ("user", None)
    assert jira_writes(e) == []


def test_jira_changes_a_stale_inventory_a_paused_source_and_no_write_permission_block_the_plan(migrated):
    e = migrated
    epic = add(e, "epic", "Customer sign-in")
    match(e)
    epic = nodes(e)["Customer sign-in"]
    decide(e, epic, decision="reuse", jira_key=epic["match"]["jira_key"])
    assert plan(e)["ready"] is True
    # Jira changes the reused Epic; knowledge syncs it: the inventory is stale and the issue changed
    issue = next(i for i in e.legacy.issues if i["key"] == epic["match"]["jira_key"])
    issue["fields"] |= {"updated": LATER, "description": "Now with passkeys"}
    from app.db import tenant_session
    from app.sync import queue

    with tenant_session(e.tenant) as conn:
        queue.enqueue(conn, e.tenant, uuid.UUID(e.mpid), "jira", uuid.UUID(e.jsid), "manual")
    drain(e)
    p = plan(e)
    assert "INVENTORY_STALE" in codes(p) and not p["ready"]
    assert codes(p, "Customer sign-in") == []  # the inventory still has the old `updated` until a rescan
    assert scan_helpers.scan(e)["status"] == "SUCCEEDED"
    p = plan(e)
    assert "INVENTORY_STALE" not in codes(p) and codes(p, "Customer sign-in") == ["REMOTE_CHANGED"]
    epic = nodes(e)["Customer sign-in"]
    assert decide(e, epic, decision="reuse", jira_key=epic["jira_key"]).status_code == 200  # matched again
    assert plan(e)["ready"] is True
    # an inventory from before security levels were recorded cannot be trusted
    sql(e, "UPDATE migration_runs SET scanned_as = scanned_as - 'security_levels' WHERE tenant_id=:t")
    assert "INVENTORY_STALE" in codes(plan(e))
    marked = """scanned_as || '{"security_levels": true}'"""
    sql(e, f"UPDATE migration_runs SET scanned_as = {marked} WHERE tenant_id=:t")
    # a paused (excluded) source: matching marks what it would match unverified
    add(e, "epic", "Billing")
    e.client.post(f"/v1/projects/{e.pid}/sources/jira/{e.jsid}/exclude", headers=e.h())
    match(e)
    billing = nodes(e)["Billing"]
    assert (
        billing["match"]["classification"] == "unverified" and "SOURCE_PAUSED" in billing["match"]["blockers"]
    )
    p = plan(e)
    assert "SOURCE_PAUSED" in codes(p) and codes(p, "Billing") == ["MATCH_REQUIRED"]
    e.client.post(f"/v1/projects/{e.pid}/sources/jira/{e.jsid}/include", headers=e.h())
    # no write permission: rediscovery records it
    e.jira.users[fj.VALID_TOKEN].access["LEG"] = set(fj.BROWSE_ONLY)
    e.client.post(f"/v1/projects/{e.pid}/sources/jira/{e.jsid}/discover", headers=e.h())
    assert "NO_WRITE_PERMISSION" in codes(plan(e))
    assert jira_writes(e) == []


def test_secured_issues_are_never_candidates(scan_helpers_mig, fake):
    e = scan_helpers_mig
    legacy(e, epics=("Payroll secrets", "Billing"))

    def secure(e):
        payroll = next(i for i in e.legacy.issues if i["fields"]["summary"] == "Payroll secrets")
        payroll["fields"]["security"] = {"id": "10", "name": "Staff"}

    migrate(e, before_scan=secure)
    secured = key_of(e, "Payroll secrets")
    stored = e.q("SELECT security_level FROM migration_issues WHERE tenant_id=:t AND key=:k", k=secured)
    assert stored == "Staff"
    add(e, "epic", "Payroll secrets")
    add(e, "epic", "Billing")  # the control: an unsecured issue is a candidate
    match(e)
    m = nodes(e)["Payroll secrets"]["match"]
    assert secured not in m["candidates"] and m["classification"] == "create"
    r = decide(e, nodes(e)["Payroll secrets"], decision="reuse", jira_key=secured)
    assert r.status_code == 422 and r.json()["code"] == "UNKNOWN_JIRA_ISSUE"
    sent = [
        c["key"]
        for _, _, body in fake.requests
        if body
        for i in json.loads(body["messages"][-1]["content"]).get("items", [])
        for c in i["candidates"]
    ]
    assert key_of(e, "Billing") in sent and secured not in sent  # the model saw candidates, never this one


def test_an_empty_jira_project_makes_everything_new_without_a_model_call(scan_helpers_mig, fake):
    e = scan_helpers_mig

    def empty(e):
        e.legacy.issues.clear()

    migrate(e, before_scan=empty)
    add(e, "epic", "Customer sign-in")
    r = match(e)
    assert r["status"] == "succeeded" and r["calls"] == []
    assert nodes(e)["Customer sign-in"]["match"]["classification"] == "create"
    assert plan(e)["ready"] is True
    again = match(e)
    assert again.status_code == 409 and again.json()["code"] == "NOTHING_TO_MATCH"
    one = match(e, node_id=nodes(e)["Customer sign-in"]["id"])  # asked for by id: matched again
    assert one["status"] == "succeeded"


def test_generation_in_a_migration_project_matches_what_it_proposes(scan_helpers_mig, fake):
    from tests.test_breakdown_generation_integration import approved_baseline

    e = scan_helpers_mig
    legacy(e, epics=("Core capability", "Billing"))
    migrate(e)
    baseline = approved_baseline(e)
    r = e.client.post(f"{base(e)}/runs", json={"action": "generate", "baseline_id": baseline}, headers=e.h())
    assert r.status_code == 202, r.text
    drain(e)
    run = e.client.get(f"{base(e)}/runs/{r.json()['id']}", headers=e.h()).json()
    assert run["status"] == "succeeded" and run["calls"][-1]["step"] == "match:0", run
    suggestions = e.client.get(base(e), headers=e.h()).json()["suggestions"]
    epic = next(s for s in suggestions if s["payload"]["kind"] == "epic")
    assert (epic["match"]["classification"], epic["match"]["jira_key"]) == (
        "reuse",
        key_of(e, "Core capability"),
    )
    assert all(s["match"] for s in suggestions if s["payload"]["kind"] in ("epic", "story"))
    accepted = e.client.post(
        f"{base(e)}/suggestions/{epic['id']}/decision",
        json={"action": "accept", "include_children": False},
        headers=e.h(**{"If-Match": f'"{epic["version"]}"'}),
    )
    assert accepted.status_code == 200, accepted.text
    node = nodes(e)["Core capability"]
    assert (
        node["match"]["classification"] == "reuse" and node["jira_key"] is None
    )  # not until a person decides
    assert codes(plan(e), "Core capability") == ["MATCH_DECISION_REQUIRED"]


def test_matching_is_for_contributors_of_migration_projects(migrated):
    e = migrated
    epic = add(e, "epic", "Customer sign-in")
    match(e)
    epic = nodes(e)["Customer sign-in"]
    reader = member(e, "rita", "viewer")
    r = match(e, headers=reader)
    assert r.status_code == 403
    r = decide(e, epic, headers=reader, decision="reuse", jira_key=epic["match"]["jira_key"])
    assert r.status_code == 403
    r = e.client.get(base(e), headers=reader)
    assert r.status_code == 200 and r.json()["nodes"][0]["match"]["classification"] == "reuse"
    # a NEW project has nothing to match against
    e.pid = e.new_pid
    r = match(e)
    assert r.status_code == 409 and r.json()["code"] == "NOT_A_MIGRATION_PROJECT"
    other = add(e, "epic", "Elsewhere")
    r = decide(e, other, decision="create_anyway", reason="x")
    assert r.status_code == 409 and r.json()["code"] == "NOT_A_MIGRATION_PROJECT"
