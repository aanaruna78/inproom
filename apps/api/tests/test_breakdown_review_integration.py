"""INPROOM-323 (story INPROOM-48 AC 1, 6, 8): a contributor submits the breakdown as the exact Jira changes it
would cause. It is an INPROOM-43 proposal on the reserved breakdown-review process: the same content is the
same version, and the tree is locked while it awaits a decision. Nothing is written to Jira."""

import pytest

from tests import test_breakdown_tree_integration as bt
from tests.test_documents_integration import member

pytestmark = pytest.mark.integration
env, selected = bt.env, bt.selected


def ready(e):
    epic = bt.add(e, "epic", title="Sign-in").json()
    story = bt.add(e, "story", epic["id"], title="SSO").json()
    bt.add(e, "subtask", story["id"], title="Callback")
    bt.write_mode(e, "draft_only")
    assert bt.plan(e)["ready"] is True
    return epic, story


def submit(e, headers=None, key=None):
    h = headers or e.h()
    return e.client.post(f"{bt.base(e)}/reviews", headers=h | ({"Idempotency-Key": key} if key else {}))


def test_a_contributor_submits_the_exact_jira_changes_and_the_tree_is_locked(selected):
    e = selected
    epic, story = ready(e)
    dev = member(e, "dave", "developer")
    r = submit(e, dev)
    assert r.status_code == 201, r.text
    review = r.json()
    assert (review["status"], review["submission"], review["proposal_version"]) == ("in_review", 1, 1)
    assert review["counts"] | {"fields_changed": 0} == {
        "create": 3,
        "update": 0,
        "reuse": 0,
        "fields_changed": 0,
    }
    items = review["items"]
    assert [(i["kind"], i["action"], i["fields"]["issuetype"]["id"]) for i in items] == [
        ("epic", "create", "10000"),
        ("story", "create", "10001"),
        ("subtask", "create", "10003"),
    ]
    assert items[1]["fields"]["parent"] == {"ref": epic["ref"]}
    assert items[2]["fields"]["parent"] == {"ref": story["ref"]}
    assert (
        items[0]["fields"]["project"] == {"key": "ABC"} and items[0]["fields"]["description"]["type"] == "doc"
    )
    # the same content again is the same version
    again = submit(e, dev)
    assert again.status_code == 200 and again.json()["proposal_sha256"] == review["proposal_sha256"]
    # an INPROOM-43 proposal on the review stage of the reserved process, proposed by the submitter
    inst = e.client.get(
        f"/v1/projects/{e.pid}/process-instances/{review['instance_id']}", headers=e.h()
    ).json()
    assert (inst["process"].split("@")[0], inst["stage"]) == ("breakdown-review", "review")
    p = e.client.get(
        f"/v1/projects/{e.pid}/process-instances/{review['instance_id']}/proposals/1", headers=e.h()
    ).json()
    assert p["sha256"] == review["proposal_sha256"] and p["proposer"] == "dave"
    # locked while in review: every write to the tree
    t = bt.tree(e)
    for r in (
        bt.add(e, "epic", title="More"),
        bt.edit(e, epic["id"], epic["version"], title="Renamed"),
        e.client.put(
            f"{bt.base(e)}/target",
            json={"jira_source_id": e.sid},
            headers=e.h(**{"If-Match": f'"{t["version"]}"'}),
        ),
        e.client.post(f"{bt.base(e)}/runs", json={"action": "expand", "node_id": epic["id"]}, headers=e.h()),
    ):
        assert (r.status_code, r.json()["code"]) == (409, "TREE_IN_REVIEW"), r.text
    assert (
        e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='breakdown.review.submitted'")
        == 1
    )
    assert bt.jira_writes(e) == []


def test_only_a_ready_plan_is_submitted_by_a_contributor(selected):
    e = selected
    empty = submit(e)
    assert (empty.status_code, empty.json()["code"]) == (409, "EMPTY_TREE")
    bt.add(e, "epic", title="Sign-in")
    blocked = submit(e)  # the project's Jira write mode is read-only by default
    assert (blocked.status_code, blocked.json()["code"]) == (409, "PLAN_BLOCKED")
    assert "PROJECT_READ_ONLY" in [b["code"] for b in blocked.json()["blockers"]]
    bt.write_mode(e, "draft_only")
    viewer = member(e, "vera", "viewer")
    assert submit(e, viewer).status_code == 403
    assert e.q("SELECT count(*) FROM breakdown_reviews WHERE tenant_id=:t") == 0


def test_an_idempotent_retry_answers_the_same_and_another_submission_waits(selected):
    e = selected
    ready(e)
    first = submit(e, key="k1")
    retry = submit(e, key="k1")
    assert (first.status_code, retry.status_code) == (201, 201) and retry.json() == first.json()
    assert e.q("SELECT count(*) FROM process_proposals WHERE tenant_id=:t") == 1


def test_the_review_process_is_reserved_for_the_breakdown(selected):
    e = selected
    ready(e)
    review = submit(e).json()
    listed = {p["key"] for p in e.client.get("/v1/process-definitions", headers=e.h()).json()}
    assert "breakdown-review" not in listed
    base = f"/v1/projects/{e.pid}/process-instances"
    started = e.client.post(
        base, json={"process": "breakdown-review", "title": "x"}, headers=e.h(**{"Idempotency-Key": "s1"})
    )
    assert (started.status_code, started.json()["code"]) == (409, "PROCESS_RESERVED")
    po = member(e, "paula", "product_owner")
    vote = e.client.post(
        f"{base}/{review['instance_id']}/votes",
        json={
            "decision": "approve",
            "expected_entry": 2,
            "proposal_version": 1,
            "proposal_sha256": review["proposal_sha256"],
        },
        headers=po | {"Idempotency-Key": "v1"},
    )
    assert (vote.status_code, vote.json()["code"]) == (409, "PROCESS_RESERVED")
    propose = e.client.post(
        f"{base}/{review['instance_id']}/proposals",
        json={"summary": "x", "body": {}, "expected_entry": 2},
        headers=e.h(**{"Idempotency-Key": "p1"}),
    )
    assert (propose.status_code, propose.json()["code"]) == (409, "PROCESS_RESERVED")
    current = e.client.get(f"/v1/projects/{e.pid}/settings", headers=e.h()).json()
    pinned = current["settings"]["processes"] | {"breakdown-review": 1}
    r = e.client.put(
        f"/v1/projects/{e.pid}/settings",
        json={"settings": {"processes": pinned}},
        headers=e.h(**{"If-Match": f'"{current["version"]}"'}),
    )
    assert r.status_code == 422 and "cannot be pinned" in r.text
