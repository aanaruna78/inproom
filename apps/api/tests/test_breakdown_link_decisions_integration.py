"""INPROOM-340 (story INPROOM-50 AC 3, 4, 6, 7): a contributor decides about each change made in Jira. Taking
Jira's value leaves nothing to send; keeping ours goes through a new review and is refused if Jira changes
again; unlinking needs Jira to confirm the issue is gone. Nothing is ever sent by the decision itself."""

import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests import test_breakdown_links_integration as tl
from tests import test_breakdown_publish_integration as bp
from tests import test_breakdown_review_decisions_integration as d
from tests import test_breakdown_review_integration as rv
from tests import test_breakdown_tree_integration as bt
from tests.test_documents_integration import member

pytestmark = pytest.mark.integration
env, selected = bt.env, bt.selected


def node(e, title):
    return next(n for n in bt.tree(e)["nodes"] if n["title"] == title)


def live_sha(e, key, field):
    from app.modules.breakdown_links import digest, live_value

    return digest(live_value(tl.links(e)[key]["live"], field))


def decide(e, n, choice, headers=None, version=None, key=None, **fields):
    h = (headers or e.h()) | {"If-Match": f'"{version or n["version"]}"'}
    h |= {"Idempotency-Key": key} if key else {}
    body = {"choice": choice, "fields": fields}
    return e.client.post(f"{bt.base(e)}/nodes/{n['id']}/link/decisions", json=body, headers=h)


def unlink(e, n, headers=None):
    h = (headers or e.h()) | {"If-Match": f'"{n["version"]}"'}
    return e.client.post(f"{bt.base(e)}/nodes/{n['id']}/link/unlink", json={"reason": "gone"}, headers=h)


def puts(e):
    return [(w["key"], w["fields"]) for w in e.jira.writes if w["method"] == "PUT"]


def again(e):
    """Submit, accept and publish the tree as it is. Returns (approved review, run)."""
    sub = rv.submit(e, member(e, "dave", "developer"))
    assert sub.status_code == 201, sub.text
    po = member(e, "paula", "product_owner")
    ok = d.decide(e, sub.json(), "accept", po)
    assert ok.status_code == 200, ok.text
    r = bp.publish(e, ok.json(), po)
    assert r.status_code == 202, r.text
    bp.drain(e)
    return ok.json(), bp.run(e, r.json()["id"])


def edited(e, title="Pay an invoice", **fields):
    """The published tree, with one issue edited in Jira and noticed. Returns (keys, its key)."""
    keys = tl.published(e)
    tl.sync(e, "full")
    e.jira.edit(keys[title], **fields)
    tl.sync(e)
    return keys, keys[title]


def test_keep_ours_goes_out_with_the_next_review_replacing_the_value_seen(selected):
    e = selected
    keys, key = edited(e, summary="Pay by card")
    n = node(e, "Pay an invoice")
    r = decide(e, n, "keep", summary=live_sha(e, key, "summary"))
    assert r.status_code == 200 and r.json()["state"] == "in_sync" and r.json()["differences"] == [], r.text
    assert puts(e) == [] and node(e, "Pay an invoice")["revision"] == n["revision"]
    old = e.client.get(f"{bt.base(e)}/reviews", headers=e.h()).json()
    old = old["items"][0] if isinstance(old, dict) else old[0]
    detail = e.client.get(f"{bt.base(e)}/reviews/{old['id']}", headers=e.h()).json()
    assert detail["versions"][-1]["status"] == "stale"  # the approval from before the decision
    review, run = again(e)
    item = next(i for i in review["items"] if i["key"] == key)
    assert item["action"] == "update"
    assert item["fields"] == {"summary": {"current": "Pay by card", "new": "Pay an invoice"}}
    assert run["status"] == "finished" and puts(e) == [(key, {"summary": "Pay an invoice"})]
    assert tl.links(e)[key]["state"] == "in_sync"


def test_another_jira_edit_after_keep_is_a_conflict(selected):
    e = selected
    keys, key = edited(e, summary="Pay by card")
    sha = live_sha(e, key, "summary")
    assert decide(e, node(e, "Pay an invoice"), "keep", summary=sha).status_code == 200
    e.jira.edit(key, summary="Pay by card or transfer")
    _, run = again(e)
    item = next(i for i in run["items"] if i["title"] == "Pay an invoice")
    assert item["state"] == "failed" and item["code"] == "JIRA_CONFLICT" and puts(e) == []
    # seen again: the old value no longer names what is there
    r = decide(e, node(e, "Pay an invoice"), "keep", summary=sha)
    assert r.status_code == 409 and r.json()["code"] == "REMOTE_CHANGED_AGAIN", r.text
    assert r.json()["jira"] == "Pay by card or transfer" and r.json()["seen_sha256"] != sha


def test_take_jiras_summary_and_description_leaves_nothing_to_send(selected):
    from tests.test_jira_write_integration import adf

    e = selected
    human = adf("Cards only, agreed with finance")
    keys, key = edited(e, summary="Pay by card", description=human)
    n = node(e, "Pay an invoice")
    shas = {f: live_sha(e, key, f) for f in ("summary", "description")}
    r = decide(e, n, "take", **shas)
    assert r.status_code == 200 and r.json()["state"] == "in_sync", r.text
    taken = node(e, "Pay by card")
    assert taken["id"] == n["id"] and taken["revision"] == n["revision"] + 1
    assert taken["fields"] == n["fields"]  # its own sections stay
    review, run = again(e)
    assert {i["action"] for i in review["items"]} == {"reuse"} and puts(e) == []
    tl.sync(e, "full")
    assert tl.links(e)[key]["state"] == "in_sync"
    # editing a section proposes the node's description again, over exactly the text taken
    r = bt.edit(e, n["id"], taken["version"], fields={"description": "Cards and transfers"})
    assert r.status_code == 200, r.text
    review, run = again(e)
    change = next(i for i in review["items"] if i["key"] == key)["fields"]
    assert set(change) == {"description"} and change["description"]["current"] == human
    assert run["status"] == "finished" and [set(f) for _, f in puts(e)] == [{"description"}]


def test_a_parent_changed_in_jira_moves_the_node_or_is_put_back(selected):
    e = selected
    keys = tl.published(e)
    tl.sync(e, "full")
    other = keys["Download a receipt"]
    for title in ("Card form", "3-D Secure"):
        e.jira.edit(keys[title], parent={"key": other})
    tl.sync(e)
    a, b = node(e, "Card form"), node(e, "3-D Secure")
    r = decide(e, a, "take", parent=live_sha(e, keys["Card form"], "parent"))
    assert r.status_code == 200, r.text
    assert node(e, "Card form")["parent_id"] == node(e, "Download a receipt")["id"]
    r = decide(e, b, "keep", parent=live_sha(e, keys["3-D Secure"], "parent"))
    assert r.status_code == 200, r.text
    review, run = again(e)
    assert [i["title"] for i in review["items"] if i["action"] == "update"] == ["3-D Secure"]
    assert run["status"] == "finished"
    assert puts(e) == [(keys["3-D Secure"], {"parent": {"key": keys["Pay an invoice"]}})]
    assert {x["state"] for x in tl.links(e).values()} == {"in_sync"}


def test_jiras_parent_outside_the_breakdown_can_stand(selected):
    e = selected
    keys, key = edited(e, title="Card form", parent={"key": "ABC-1"})
    n = node(e, "Card form")
    assert decide(e, n, "take", parent=live_sha(e, key, "parent")).status_code == 200
    assert node(e, "Card form")["parent_id"] == n["parent_id"]
    review, _ = again(e)
    assert {i["action"] for i in review["items"]} == {"reuse"} and puts(e) == []


def test_what_cannot_be_taken_or_decided_here_is_refused(selected):
    e = selected
    keys, key = edited(e, summary="Pay by card", issuetype={"id": "10003", "name": "Task", "subtask": False})
    n = node(e, "Pay an invoice")
    r = decide(e, n, "keep", issuetype=live_sha(e, key, "issuetype"))
    assert r.status_code == 422 and r.json()["code"] == "FIX_IN_JIRA"
    r = decide(e, n, "take", description=live_sha(e, key, "description"))
    assert r.status_code == 409 and r.json()["code"] == "NO_DIFFERENCE"
    r = decide(e, node(e, "Card form"), "take", summary="0" * 64)
    assert r.status_code == 409 and r.json()["code"] == "NO_DIFFERENCE"
    sha = live_sha(e, key, "summary")
    viewer = member(e, "vic", "viewer")
    assert decide(e, n, "take", headers=viewer, summary=sha).status_code == 403
    e.jira.edit(key, summary="x" * 301)
    tl.sync(e)
    r = decide(e, n, "take", summary=live_sha(e, key, "summary"))
    assert r.status_code == 422 and r.json()["code"] == "VALUE_NOT_SUPPORTED"
    assert node(e, "Pay an invoice")["version"] == n["version"]
    assert e.q("SELECT count(*) FROM breakdown_link_decisions WHERE tenant_id=:t") == 0


def test_the_tree_in_review_takes_no_decision(selected):
    e = selected
    keys, key = edited(e, summary="Pay by card")
    n = node(e, "Download a receipt")
    assert bt.edit(e, n["id"], n["version"], title="Get a receipt").status_code == 200
    assert rv.submit(e, member(e, "dave", "developer")).status_code == 201
    n = node(e, "Pay an invoice")
    r = decide(e, n, "take", summary=live_sha(e, key, "summary"))
    assert r.status_code == 409 and r.json()["code"] == "TREE_IN_REVIEW", r.text


def test_a_retry_answers_the_same_and_two_people_cannot_both_decide(selected):
    e = selected
    keys, key = edited(e, summary="Pay by card")
    n, sha = node(e, "Pay an invoice"), live_sha(e, key, "summary")
    with ThreadPoolExecutor(2) as pool:
        got = list(pool.map(lambda c: decide(e, n, c, summary=sha), ("take", "keep")))
    assert sorted(r.status_code for r in got) == [200, 412], [r.text for r in got]
    assert e.q("SELECT count(*) FROM breakdown_link_decisions WHERE tenant_id=:t") == 1
    e.jira.edit(key, summary="Pay online")
    tl.sync(e)
    n = next(x for x in bt.tree(e)["nodes"] if x["id"] == n["id"])
    k, sha = str(uuid.uuid4()), live_sha(e, key, "summary")
    first, second = (decide(e, n, "take", key=k, summary=sha) for _ in range(2))
    assert first.status_code == second.status_code == 200 and first.json() == second.json()
    assert e.q("SELECT count(*) FROM breakdown_link_decisions WHERE tenant_id=:t") == 2


def test_unlinking_needs_jira_to_confirm_and_then_creates_exactly_one_issue(selected):
    e = selected
    keys = tl.published(e)
    tl.sync(e, "full")
    story = node(e, "Pay an invoice")
    key = keys["Pay an invoice"]
    r = unlink(e, story)
    assert r.status_code == 409 and r.json()["code"] == "ISSUE_STILL_LINKED", r.text
    e.jira.delete(key)
    e.jira.fault("GET", f"/issue/{key}", "503", times=10)
    r = unlink(e, story)
    assert r.status_code == 503 and node(e, "Pay an invoice")["published_key"] == key, r.text
    e.jira.faults.clear()
    r = unlink(e, story)
    assert r.status_code == 200 and r.json()["state"] == "unlinked", r.text
    assert node(e, "Pay an invoice")["published_key"] is None
    assert unlink(e, node(e, "Pay an invoice")).status_code == 404
    before = len(e.jira.created())
    review, run = again(e)
    assert run["status"] == "finished" and len(e.jira.created()) == before + 1
    new = node(e, "Pay an invoice")["published_key"]
    assert new != key and tl.links(e)[new]["state"] == "in_sync" and key not in tl.links(e)
    # its Subtasks, still under the deleted Story, are put under the new one
    assert puts(e) == [(keys[t], {"parent": {"key": new}}) for t in ("Card form", "3-D Secure")]
    review, _ = again_unchanged(e)
    assert {i["action"] for i in review["items"]} == {"reuse"}


def again_unchanged(e):
    n = node(e, "PDF layout")
    assert bt.edit(e, n["id"], n["version"], title="PDF layout").status_code == 200
    sub = rv.submit(e, member(e, "dave", "developer"))
    assert sub.status_code == 201, sub.text
    return sub.json(), None


def test_a_decision_reads_jira_first_and_a_refusal_shows_the_newer_value(selected):
    """INPROOM-343: an edit in Jira after the last check, and before the decision, is never decided unseen."""
    e = selected
    keys, key = edited(e, summary="Pay by card")
    n, sha = node(e, "Pay an invoice"), live_sha(e, key, "summary")
    e.jira.edit(key, summary="Pay by card or transfer")  # no sync: nothing but the decision can notice
    r = decide(e, n, "take", summary=sha)
    assert r.status_code == 409 and r.json()["code"] == "REMOTE_CHANGED_AGAIN", r.text
    assert r.json()["jira"] == "Pay by card or transfer"
    assert node(e, "Pay an invoice")["version"] == n["version"]
    assert e.q("SELECT count(*) FROM breakdown_link_decisions WHERE tenant_id=:t") == 0
    # what the page reads next is the newer value, so the person decides on what Jira holds
    assert tl.links(e)[key]["live"]["summary"] == "Pay by card or transfer"
    r = decide(e, n, "take", summary=r.json()["seen_sha256"])
    assert r.status_code == 200 and r.json()["state"] == "in_sync", r.text
    assert node(e, "Pay by card or transfer")["id"] == n["id"] and puts(e) == []


def test_jira_unreachable_or_put_back_decides_nothing(selected):
    e = selected
    keys, key = edited(e, summary="Pay by card")
    n, sha = node(e, "Pay an invoice"), live_sha(e, key, "summary")
    e.jira.fault("GET", f"/issue/{key}", "503", times=10)
    r = decide(e, n, "keep", summary=sha)
    assert r.status_code == 503 and r.json()["code"] == "TOOL_PROVIDER_UNAVAILABLE", r.text
    assert tl.links(e)[key]["state"] == "changed"  # the last known state, kept
    e.jira.faults.clear()
    e.jira.edit(key, summary="Pay an invoice")  # a person put it back by hand
    r = decide(e, n, "keep", summary=sha)
    assert r.status_code == 409 and r.json()["code"] == "NO_DIFFERENCE", r.text
    assert tl.links(e)[key]["state"] == "in_sync"
    assert e.q("SELECT count(*) FROM breakdown_link_decisions WHERE tenant_id=:t") == 0
