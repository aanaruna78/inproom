"""INPROOM-331 (story INPROOM-49 AC 1, 2, 3, 6, 7): a project admin or product owner publishes the approved
breakdown. Every check runs before anything is written; then each item is one broker write, parents first,
with real keys. Skipped items and their children are never sent; a resume never sends a done item again; the
tree is locked while the run is active. Against the fake Jira."""

import uuid

import pytest
from sqlalchemy import update

from app.db import tenant_session
from app.db_schema import process_instances
from app.sync import worker
from tests import test_breakdown_review_decisions_integration as d
from tests import test_breakdown_review_integration as rv
from tests import test_breakdown_tree_integration as bt
from tests.test_documents_integration import member

pytestmark = pytest.mark.integration
env, selected = bt.env, bt.selected


def settings(e, **values):
    current = e.client.get(f"/v1/projects/{e.pid}/settings", headers=e.h()).json()
    r = e.client.put(
        f"/v1/projects/{e.pid}/settings",
        json={"settings": values},
        headers=e.h(**{"If-Match": f'"{current["version"]}"'}),
    )
    assert r.status_code == 200, r.text


def writable(e):
    settings(e, write_mode="approved_writes", approvals={"required_scopes": ["plan", "requirement"]})


def six(e):
    """An Epic, two Stories and three Subtasks."""
    epic = bt.add(e, "epic", title="Billing portal").json()
    s1 = bt.add(e, "story", epic["id"], title="Pay an invoice").json()
    s2 = bt.add(e, "story", epic["id"], title="Download a receipt").json()
    t1 = bt.add(e, "subtask", s1["id"], title="Card form").json()
    t2 = bt.add(e, "subtask", s1["id"], title="3-D Secure").json()
    t3 = bt.add(e, "subtask", s2["id"], title="PDF layout").json()
    return [epic, s1, s2, t1, t2, t3]


def accepted(e, nodes=None):
    """The tree submitted by a developer and accepted by a product owner. Returns (nodes, review, po)."""
    nodes = nodes or six(e)
    bt.write_mode(e, "draft_only")
    dev = member(e, "dave", "developer")
    po = member(e, "paula", "product_owner")
    r = rv.submit(e, dev)
    assert r.status_code == 201, r.text
    ok = d.decide(e, r.json(), "accept", po)
    assert ok.status_code == 200, ok.text
    writable(e)
    return nodes, ok.json(), po


def publish(e, review, headers, key=None, **body):
    payload = {
        "review_id": review["id"],
        "submission": review["submission"],
        "proposal_sha256": review["proposal_sha256"],
    } | body
    h = headers | {"Idempotency-Key": key or str(uuid.uuid4())}
    return e.client.post(f"{bt.base(e)}/publish", json=payload, headers=h)


def drain(e):
    while worker.run_once("w", transports={"jira": e.jira.transport()}, schedule=False, tenant=e.tenant):
        pass


def run(e, run_id):
    return e.client.get(f"{bt.base(e)}/publish/{run_id}", headers=e.h()).json()


def instance(e, review):
    return e.client.get(
        f"/v1/projects/{e.pid}/process-instances/{review['instance_id']}", headers=e.h()
    ).json()


def test_the_approved_tree_is_published_parents_first_once_each_and_the_stage_ends(selected):
    e = selected
    nodes, review, po = accepted(e)
    assert instance(e, review)["stage"] == "publish"
    key = str(uuid.uuid4())
    r = publish(e, review, po, key=key)
    assert r.status_code == 202, r.text
    body = r.json()
    assert publish(e, review, po, key=key).json() == body  # a retry answers the same
    assert body["status"] == "running" and body["counts"]["pending"] == 6
    assert [c["check"] for c in body["checks"] if c["ok"]] == [
        "approval",
        "process",
        "write_mode",
        "approval_policy",
        "connection",
        "jira_project",
        "issue_types",
        "required_fields",
        "jira_permissions",
    ]
    assert e.jira.created() == []  # nothing is written before the job runs
    # the tree is locked while the run is active
    locked = bt.add(e, "epic", title="More")
    assert locked.status_code == 409 and locked.json()["code"] in ("PUBLISH_IN_PROGRESS", "TREE_IN_REVIEW")
    drain(e)
    out = run(e, body["id"])
    assert out["status"] == "finished", out
    assert out["counts"] | {"total": 0} == {
        "created": 6,
        "updated": 0,
        "reused": 0,
        "skipped": 0,
        "failed": 0,
        "blocked": 0,
        "pending": 0,
        "waiting": 0,
        "held": 0,
        "total": 0,
    }
    created = e.jira.created()
    assert len(created) == 6
    keys = {i["ref"]: i["jira_key"] for i in out["items"]}
    assert all(k and k.startswith("ABC-") for k in keys.values()) and len(set(keys.values())) == 6
    by_ref = {n["ref"]: n for n in nodes}
    # each child was created after its parent, with the parent's real key
    order = [w["key"] for w in created]
    for item in out["items"]:
        if item["parent_ref"]:
            parent_key = keys[item["parent_ref"]]
            write = next(w for w in created if w["key"] == item["jira_key"])
            assert write["fields"]["parent"] == {"key": parent_key}
            assert order.index(parent_key) < order.index(item["jira_key"])
        assert item["link"] and item["link"].endswith(item["jira_key"])
        assert item["node_id"] == by_ref[item["ref"]]["id"]
    tree = {n["ref"]: n for n in bt.tree(e)["nodes"]}
    assert {r: tree[r]["published_key"] for r in keys} == keys
    # the publish stage ended; the approval still counts (published_key is not content)
    assert instance(e, review)["stage"] == "published"
    assert d.approved(e)["proposal"]["sha256"] == review["proposal_sha256"]
    # posting again: done, nothing sent again
    again = publish(e, review, po)
    assert again.status_code in (200, 409), again.text
    drain(e)
    assert len(e.jira.created()) == 6
    actions = e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='breakdown.publish.item'")
    assert actions == 6
    assert e.q("SELECT count(*) FROM process_effects WHERE tenant_id=:t AND status='succeeded'") == 6


def test_skipped_items_and_their_children_are_never_sent(selected):
    e = selected
    nodes, review, po = accepted(e)
    s1 = nodes[1]
    r = publish(e, review, po, skip=[s1["ref"]])
    assert r.status_code == 202, r.text
    drain(e)
    out = run(e, r.json()["id"])
    states = {i["ref"]: i["state"] for i in out["items"]}
    assert [states[n["ref"]] for n in nodes] == ["done", "skipped", "done", "skipped", "skipped", "done"]
    assert [i["ref"] for i in out["items"]][:2] == [nodes[0]["ref"], s1["ref"]]  # tree order
    assert out["status"] == "finished" and out["counts"]["skipped"] == 3 and out["counts"]["created"] == 3
    assert len(e.jira.created()) == 3
    # not every item is in Jira: the publish stage stays open
    assert instance(e, review)["stage"] == "publish"
    # skipping something already in Jira is refused
    r = publish(e, review, po, skip=[nodes[0]["ref"]])
    assert (r.status_code, r.json()["code"]) == (409, "ITEM_ALREADY_PUBLISHED"), r.text
    # a later run without the skip sends only the skipped ones
    r = publish(e, review, po)
    assert r.status_code == 202, r.text
    drain(e)
    out = run(e, r.json()["id"])
    assert out["status"] == "finished" and out["counts"]["created"] == 6
    assert len(e.jira.created()) == 6
    assert instance(e, review)["stage"] == "published"


def test_a_refused_item_blocks_its_children_and_a_resume_starts_there(selected):
    e = selected
    nodes, review, po = accepted(e)
    e.jira.fault("POST", "/issue", "400")  # the epic is refused
    r = publish(e, review, po)
    drain(e)
    out = run(e, r.json()["id"])
    assert out["status"] == "finished_with_failures", out
    states = [i["state"] for i in out["items"]]
    assert states == ["failed", "blocked", "blocked", "blocked", "blocked", "blocked"]
    assert out["items"][0]["code"] == "JIRA_FIELD_INVALID" and out["items"][0]["reason"]
    assert {i["code"] for i in out["items"][1:]} == {"PARENT_FAILED"}
    assert e.jira.created() == []
    # resume: the same run, from the failed item, nothing sent twice
    again = publish(e, review, po)
    assert again.status_code == 202 and again.json()["id"] == out["id"], again.text
    drain(e)
    out = run(e, out["id"])
    assert out["status"] == "finished" and out["counts"]["created"] == 6, [
        (i["state"], i["code"], i["reason"]) for i in out["items"]
    ]
    assert len(e.jira.created()) == 6
    assert (
        e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='breakdown.publish.resumed'")
        == 1
    )


def test_preflight_refuses_before_anything_is_written(selected):
    e = selected
    nodes, review, po = accepted(e)
    # the wrong submission or hash names a different approval
    r = publish(e, review, po, proposal_sha256="0" * 64)
    assert (r.status_code, r.json()["code"]) == (409, "PUBLISH_PREFLIGHT_FAILED"), r.text
    assert {c["check"]: c["ok"] for c in r.json()["checks"]}["approval"] is False
    # an unknown skip
    r = publish(e, review, po, skip=["nope"])
    assert {c["check"]: c["ok"] for c in r.json()["checks"]}["skip"] is False
    # writes are off
    settings(e, write_mode="draft_only")
    r = publish(e, review, po)
    assert {c["check"]: c["ok"] for c in r.json()["checks"]}["write_mode"] is False
    settings(e, write_mode="read_only")
    assert {c["check"]: c["ok"] for c in publish(e, review, po).json()["checks"]}["write_mode"] is False
    # the policy does not take requirement approvals for writes
    settings(e, write_mode="approved_writes", approvals={"required_scopes": ["plan"]})
    r = publish(e, review, po)
    assert {c["check"]: c["ok"] for c in r.json()["checks"]}["approval_policy"] is False
    writable(e)
    # Jira: a required field appeared, and the account lost CREATE_ISSUES
    e.jira.projects["ABC"].required_fields["10003"] = [bt.TEAM]
    r = publish(e, review, po)
    checks = {c["check"]: c for c in r.json()["checks"]}
    assert (
        checks["required_fields"]["ok"] is False and "customfield_300" in checks["required_fields"]["reason"]
    )
    e.jira.projects["ABC"].required_fields.clear()
    user = next(iter(e.jira.users.values()))
    user.access["ABC"].discard("CREATE_ISSUES")
    r = publish(e, review, po)
    assert {c["check"]: c["ok"] for c in r.json()["checks"]}["jira_permissions"] is False
    user.access["ABC"].add("CREATE_ISSUES")
    assert e.jira.created() == []
    assert e.q("SELECT count(*) FROM breakdown_publish_runs WHERE tenant_id=:t") == 0
    # readers and developers may not publish
    for who in (member(e, "rita", "viewer"), member(e, "dave", "developer")):
        r = publish(e, review, who)
        assert r.status_code == 403, r.text
    # an edit after approval: stale, refused
    epic = next(n for n in bt.tree(e)["nodes"] if n["id"] == nodes[0]["id"])
    assert bt.edit(e, epic["id"], epic["version"], title="Billing v2").status_code == 200
    r = publish(e, review, po)
    assert {c["check"]: c["ok"] for c in r.json()["checks"]}["approval"] is False
    assert e.jira.created() == []


def test_a_review_approved_on_the_first_version_cannot_publish(selected):
    e = selected
    _, review, po = accepted(e)
    with tenant_session(e.tenant) as conn:
        pi = process_instances.c
        conn.execute(
            update(process_instances)
            .where(pi.id == uuid.UUID(review["instance_id"]))
            .values(process_version=1)
        )
    r = publish(e, review, po)
    assert r.status_code == 409, r.text
    checks = {c["check"]: c["ok"] for c in r.json()["checks"]}
    assert checks["process"] is False


def test_the_generic_tool_route_never_writes_for_a_reserved_process(selected):
    e = selected
    _, review, po = accepted(e)
    admin = e.h()
    r = e.client.post(
        f"/v1/projects/{e.pid}/process-instances/{review['instance_id']}/tools/jira.write",
        json={
            "expected_entry": instance(e, review)["entry"],
            "proposal": {"entry": 2, "version": 1, "sha256": review["proposal_sha256"], "part": "x"},
        },
        headers=admin | {"Idempotency-Key": str(uuid.uuid4())},
    )
    assert (r.status_code, r.json()["code"]) == (409, "PROCESS_RESERVED"), r.text
    assert e.jira.created() == []
