"""INPROOM-344 (story INPROOM-50 AC 4): an item goes with everything below it, and only when no Jira issue
is left behind without it. Its history stays, earlier approvals are stale, and nothing is written to Jira."""

import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text

from app.db import get_engine
from tests import test_breakdown_generation_integration as gen
from tests import test_breakdown_link_decisions_integration as ld
from tests import test_breakdown_links_integration as tl
from tests import test_breakdown_publish_integration as bp
from tests import test_breakdown_review_integration as rv
from tests import test_breakdown_tree_integration as bt
from tests.fakes import jira as fj
from tests.test_documents_integration import member

pytestmark = pytest.mark.integration
env, selected, fake = bt.env, bt.selected, gen.fake
node = ld.node


def below(e, root):
    """The ids of everything under a node, as the page lists them."""
    ids, out = {root}, []
    for n in bt.tree(e)["nodes"]:  # parents come first
        if n["parent_id"] in ids:
            ids.add(n["id"])
            out.append(n["id"])
    return out


def remove(e, n, headers=None, key=None, version=None, **body):
    h = (headers or e.h()) | {"If-Match": f'"{version or n["version"]}"'}
    h |= {"Idempotency-Key": key} if key else {}
    body = {"below": below(e, n["id"]), "reason": "not needed"} | body
    return e.client.post(f"{bt.base(e)}/nodes/{n['id']}/remove", json=body, headers=h)


def titles(e):
    return [n["title"] for n in bt.tree(e)["nodes"]]


def execute(e, sql, **params):
    with get_engine().begin() as conn:
        conn.execute(text(sql), {"t": e.tenant} | params)


def refused(r, status, code, e, before):
    assert (r.status_code, r.json()["code"]) == (status, code), r.text
    assert titles(e) == before
    assert e.q("SELECT count(*) FROM breakdown_nodes WHERE tenant_id=:t AND removed_at IS NOT NULL") == 0
    assert e.q("SELECT count(*) FROM breakdown_link_decisions WHERE tenant_id=:t") == 0


def test_a_draft_story_goes_with_its_subtasks_and_keeps_its_history(selected):
    e = selected
    _, s1, _, t1, t2, _ = bp.six(e)
    r = remove(e, s1)
    assert r.status_code == 200, r.text
    assert r.json() == {"removed": [s1["id"], t1["id"], t2["id"]], "suggestions_closed": 0}
    assert titles(e) == ["Billing portal", "Download a receipt", "PDF layout"]
    assert len(bt.plan(e)["items"]) == 3
    # gone for every change, still there to read back
    assert bt.edit(e, s1["id"], 2, title="Back").json()["code"] == "BREAKDOWN_NODE_NOT_FOUND"
    assert bt.add(e, "subtask", s1["id"]).json()["code"] == "BREAKDOWN_NODE_NOT_FOUND"
    assert remove(e, s1, below=[]).status_code == 404
    revs = e.client.get(f"{bt.base(e)}/nodes/{s1['id']}/revisions", headers=e.h()).json()
    assert [(v["n"], v["cause"], v["title"]) for v in revs] == [
        (1, "user_create", "Pay an invoice"),
        (2, "removed", "Pay an invoice"),
    ]
    kept = "SELECT count(*) FROM breakdown_nodes WHERE tenant_id=:t AND removed_by IS NOT NULL"
    assert e.q(kept + " AND removed_reason='not needed'") == 3
    audits = "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='breakdown.node.removed'"
    assert e.q(audits) == 3 and bt.jira_writes(e) == []


def test_what_goes_is_exactly_the_list_that_was_confirmed(selected):
    e = selected
    _, s1, _, t1, t2, t3 = bp.six(e)
    before = titles(e)
    for seen in ([], [t1["id"]], [t1["id"], t2["id"], t3["id"]]):
        r = remove(e, s1, below=seen)
        refused(r, 409, "SUBTREE_CHANGED", e, before)
        assert set(r.json()["below"]) == {t1["id"], t2["id"]}
    refused(remove(e, s1, version=9), 412, "PRECONDITION_FAILED", e, before)
    refused(remove(e, s1, headers=member(e, "vic", "viewer")), 403, "FORBIDDEN", e, before)


def test_an_issue_still_in_jira_keeps_the_whole_list(selected):
    e = selected
    keys = tl.published(e)
    before = titles(e)
    e.jira.delete(keys["Pay an invoice"])
    e.jira.delete(keys["Card form"])  # its other Subtask is still there
    r = remove(e, node(e, "Pay an invoice"))
    refused(r, 409, "ISSUE_STILL_LINKED", e, before)
    assert r.json()["jira_key"] == keys["3-D Secure"]
    # an outage, and an account that lost the project (Jira then says "no such issue" too), prove nothing
    e.jira.delete(keys["3-D Secure"])
    e.jira.fault("GET", f"/issue/{keys['Pay an invoice']}", "503", times=10)
    refused(remove(e, node(e, "Pay an invoice")), 503, "TOOL_PROVIDER_UNAVAILABLE", e, before)
    e.jira.faults.clear()
    access = e.jira.users[fj.VALID_TOKEN].access
    had = access.pop("ABC")
    refused(remove(e, node(e, "Pay an invoice")), 503, "TOOL_PROVIDER_UNAVAILABLE", e, before)
    access["ABC"] = had
    writes = len(e.jira.writes)
    assert remove(e, node(e, "Pay an invoice")).status_code == 200
    assert titles(e) == ["Billing portal", "Download a receipt", "PDF layout"]
    assert len(e.jira.writes) == writes


def test_missing_moved_and_unlinked_items_go_and_the_next_review_says_so(selected):
    e = selected
    keys = tl.published(e)
    tl.sync(e, "full")
    old = e.client.get(f"{bt.base(e)}/reviews", headers=e.h()).json()[0]
    other = next(k for k in e.jira.projects if k != "ABC")
    e.jira.users[fj.VALID_TOKEN].access[other] = {"BROWSE_PROJECTS"}
    e.jira.move(keys["Card form"], other)
    e.jira.delete(keys["3-D Secure"])
    e.jira.delete(keys["PDF layout"])
    assert ld.unlink(e, node(e, "3-D Secure")).status_code == 200
    for title in ("Card form", "3-D Secure"):
        assert remove(e, node(e, title)).status_code == 200
    detail = e.client.get(f"{bt.base(e)}/reviews/{old['id']}", headers=e.h()).json()
    assert detail["versions"][-1]["status"] == "stale"  # approved before the removal
    assert remove(e, node(e, "PDF layout")).status_code == 200
    writes = len(e.jira.writes)
    review, run = ld.again(e)
    state = {i["title"]: i["state"] for i in review["diff_since_approved"]["items"]}
    assert {t for t, s in state.items() if s == "removed"} == {"Card form", "3-D Secure", "PDF layout"}
    assert {i["action"] for i in review["items"]} == {"reuse"} and run["status"] == "finished"
    assert len(e.jira.writes) == writes
    # removed items are never checked again, and never counted
    tl.sync(e, "full")
    assert {tl.links(e)[keys[t]]["state"] for t in ("Card form", "3-D Secure", "PDF layout")} == {"unlinked"}
    trace = e.client.get(f"{bt.base(e)}/trace", headers=e.h()).json()
    assert trace["states"] == {"in_sync": 3}


def test_removing_alone_makes_a_published_approval_stale(selected):
    """Nothing else differs: the approval's own runs published the item, so its absence is not compared."""
    e = selected
    _, review, po = bp.accepted(e)
    last = node(e, "PDF layout")
    r = bp.publish(e, review, po, skip=[last["ref"]])
    assert r.status_code == 202, r.text
    bp.drain(e)
    e.jira.delete(node(e, "Card form")["published_key"])
    assert remove(e, node(e, "Card form")).status_code == 200
    r = bp.publish(e, review, po)  # the approval would still send PDF layout
    assert r.status_code == 409 and "removed" in r.text, r.text


def test_the_tree_in_review_or_being_published_or_generated_loses_nothing(selected, fake):
    e = selected
    _, s1, *_ = bp.six(e)
    before = titles(e)
    bt.write_mode(e, "draft_only")
    queued = e.client.post(
        f"{bt.base(e)}/runs", json={"action": "regenerate", "node_id": s1["id"]}, headers=e.h()
    )
    assert queued.status_code == 202, queued.text
    refused(remove(e, s1), 409, "RUN_IN_PROGRESS", e, before)
    bp.drain(e)
    assert rv.submit(e, member(e, "dave", "developer")).status_code == 201
    refused(remove(e, s1), 409, "TREE_IN_REVIEW", e, before)


def test_an_item_whose_last_write_is_unknown_stays(selected):
    e = selected
    _, review, po = bp.accepted(e)
    run = bp.publish(e, review, po, skip=[node(e, "PDF layout")["ref"]]).json()
    bp.drain(e)
    # the run ended while Jira's answer for one create was never known
    where = " WHERE tenant_id=:t AND run_id=:r AND node_id=:n"
    ids = {"r": run["id"], "n": node(e, "Card form")["id"]}
    execute(e, "UPDATE breakdown_nodes SET published_key=NULL WHERE tenant_id=:t AND id=:n", n=ids["n"])
    n, before = node(e, "Card form"), titles(e)
    for state, code in (("held", None), ("waiting", "TOOL_WRITE_IN_PROGRESS")):
        execute(e, "UPDATE breakdown_publish_items SET state=:s, code=:c" + where, s=state, c=code, **ids)
        refused(remove(e, n), 409, "PUBLISH_UNSETTLED", e, before)
    execute(e, "UPDATE breakdown_publish_items SET state='failed', code='JIRA_FORBIDDEN'" + where, **ids)
    assert remove(e, n).status_code == 200


def test_a_retry_answers_the_same_and_only_one_of_two_people_removes(selected):
    e = selected
    _, s1, s2, *_ = bp.six(e)
    k = str(uuid.uuid4())
    first = remove(e, s1, key=k)
    second = remove(e, s1, key=k, below=first.json()["removed"][1:])
    assert first.status_code == second.status_code == 200 and first.json() == second.json()
    kids = below(e, s2["id"])
    with ThreadPoolExecutor(2) as pool:
        got = list(pool.map(lambda _: remove(e, s2, below=kids), range(2)))
    assert sorted(r.status_code for r in got) == [200, 404], [r.text for r in got]
    assert e.q("SELECT count(*) FROM breakdown_node_revisions WHERE tenant_id=:t AND cause='removed'") == 5


def test_its_requirements_are_gaps_again_and_generating_makes_a_new_item(env, fake):
    e = env
    baseline = gen.approved_baseline(e)
    gen.run(e, action="generate", baseline_id=baseline)
    epic, *_ = bt.tree(e)["suggestions"]
    assert gen.decide(e, epic).status_code == 200
    stories = [n for n in bt.tree(e)["nodes"] if n["kind"] == "story"]
    assert all(r["covered"] for r in bt.tree(e)["coverage"]["requirements"])
    gen.run(e, action="expand", node_id=stories[0]["id"], baseline_id=baseline)
    pending = bt.tree(e)["suggestions"]
    assert pending
    r = remove(e, stories[0])
    assert r.status_code == 200 and r.json()["suggestions_closed"] == len(pending), r.text
    t = bt.tree(e)
    n = stories[0]["source_refs"][0]["requirement_n"]
    assert t["suggestions"] == [] and [x["n"] for x in t["coverage"]["requirements"] if not x["covered"]] == [
        n
    ]
    trace = e.client.get(f"{bt.base(e)}/trace", headers=e.h()).json()
    assert [x["requirement_n"] for x in trace["coverage"]["without_node"]] == [n]
    asked = len(fake.requests)
    gen.run(e, action="suggest_missing", baseline_id=baseline)
    outline = gen.sent(fake, "You break approved")[-1]
    assert len(fake.requests) > asked and [x["id"] for x in outline["requirements"]] == [n]
    assert stories[0]["title"] not in outline["existing"]  # not model context any more
    for s in [s for s in bt.tree(e)["suggestions"] if not s["parent_suggestion_id"]]:
        assert gen.decide(e, s).status_code == 200
    new = [x for x in bt.tree(e)["nodes"] if x["kind"] == "story" and x["id"] != stories[1]["id"]]
    assert new and stories[0]["ref"] not in {x["ref"] for x in new}


def test_suggestions_under_a_removed_accepted_one_are_closed_too(env, fake):
    e = env
    gen.run(e, action="generate", baseline_id=gen.approved_baseline(e))
    epic, *stories = bt.tree(e)["suggestions"]
    assert gen.decide(e, epic, include_children=False).status_code == 200
    only = bt.tree(e)["nodes"][0]
    r = remove(e, only)
    assert r.status_code == 200 and r.json()["suggestions_closed"] == len(stories) == 2, r.text
    t = bt.tree(e)
    assert t["nodes"] == [] and t["suggestions"] == []
    assert [b["code"] for b in bt.plan(e)["blockers"]].count("EMPTY_TREE") == 1


def test_an_item_from_a_hidden_source_is_not_removed_unseen(env, fake, monkeypatch):
    e = env
    gen.run(e, action="generate", baseline_id=gen.approved_baseline(e))
    assert gen.decide(e, bt.tree(e)["suggestions"][0]).status_code == 200
    root, before = bt.tree(e)["nodes"][0], titles(e)
    from app.breakdown.seen import Seen

    with monkeypatch.context() as m:
        m.setattr(Seen, "why_not", lambda self, refs: "hidden" if refs else None)
        r = remove(e, root)
    refused(r, 409, "SOURCE_HIDDEN", e, before)
