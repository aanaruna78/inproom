"""INPROOM-345 (story INPROOM-97 AC 1, 3, 4, 7): moving, reordering and copying breakdown items. An item keeps
its kind and its ref, takes everything below it along, and each place it takes is a revision. Illegal parents
are refused and audited. A published item's move reaches Jira only through an approved publish; a copy is a
new draft that never points at the original's Jira issue."""

import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests import test_breakdown_generation_integration as gen
from tests import test_breakdown_link_decisions_integration as ld
from tests import test_breakdown_links_integration as tl
from tests import test_breakdown_publish_integration as bp
from tests import test_breakdown_remove_integration as rm
from tests import test_breakdown_review_integration as rv
from tests import test_breakdown_tree_integration as bt
from tests.test_documents_integration import member

pytestmark = pytest.mark.integration
env, selected, fake = bt.env, bt.selected, gen.fake
node = ld.node


def move(e, n, version=None, headers=None, **body):
    h = (headers or e.h()) | {"If-Match": f'"{version or n["version"]}"'}
    return e.client.post(f"{bt.base(e)}/nodes/{n['id']}/move", json=body, headers=h)


def copy(e, n, key=None, **body):
    h = e.h() | ({"Idempotency-Key": key} if key else {})
    return e.client.post(f"{bt.base(e)}/nodes/{n['id']}/copy", json=body, headers=h)


def shape(e):
    """(title, parent title) in tree order."""
    nodes = bt.tree(e)["nodes"]
    title = {n["id"]: n["title"] for n in nodes}
    return [(n["title"], title.get(n["parent_id"])) for n in nodes]


def revisions(e, n):
    return e.client.get(f"{bt.base(e)}/nodes/{n['id']}/revisions", headers=e.h()).json()


def count(e, sql):
    return e.q(f"SELECT count(*) FROM {sql}")


def test_a_story_moves_with_its_subtasks_and_every_place_is_a_revision(selected):
    e = selected
    epic, s1, s2, t1, t2, _ = bp.six(e)
    reports = bt.add(e, "epic", title="Reports").json()
    r = move(e, s1, parent_id=reports["id"])
    assert r.status_code == 200, r.text
    assert (r.json()["parent_id"], r.json()["ref"], r.json()["version"]) == (reports["id"], s1["ref"], 2)
    assert r.headers["ETag"] == '"2"'
    assert shape(e) == [
        ("Billing portal", None),
        ("Download a receipt", "Billing portal"),
        ("PDF layout", "Download a receipt"),
        ("Reports", None),
        ("Pay an invoice", "Reports"),
        ("Card form", "Pay an invoice"),
        ("3-D Secure", "Pay an invoice"),
    ]
    assert node(e, "Download a receipt")["position"] == 0  # the gap it left is closed
    assert [(v["n"], v["cause"], v["parent_id"], v["position"]) for v in revisions(e, s1)] == [
        (1, "user_create", epic["id"], 0),
        (2, "user_move", reports["id"], 0),
    ]
    # reorder among siblings, and an Epic at the top
    assert move(e, t2, before=t1["id"], parent_id=s1["id"]).status_code == 200
    again = move(e, node(e, "3-D Secure"), before=t1["id"], parent_id=s1["id"])
    assert again.status_code == 422 and again.json()["code"] == "NOTHING_TO_CHANGE"
    assert move(e, reports, before=epic["id"]).status_code == 200
    assert [t for t, _ in shape(e)][:5] == [
        "Reports",
        "Pay an invoice",
        "3-D Secure",
        "Card form",
        "Billing portal",
    ]
    assert [n["position"] for n in bt.tree(e)["nodes"] if n["parent_id"] is None] == [0, 1]
    # each change is one audit event and one draft change event; Jira hears nothing
    assert count(e, "audit_events WHERE tenant_id=:t AND action='breakdown.node.moved'") == 3
    events = e.q(
        "SELECT count(*) FROM outbox_events WHERE tenant_id=:t AND type='breakdown.changed' "
        "AND payload->'causes' = '[\"user_move\"]'::jsonb AND jsonb_array_length(payload->'node_ids') = 1"
    )
    assert events == 3
    assert count(e, "outbox_events WHERE tenant_id=:t AND type='breakdown.changed'") == 7 + 3
    assert bt.jira_writes(e) == [] and s2["parent_id"] == epic["id"]


def test_illegal_moves_are_refused_audited_and_change_nothing(selected, fake):
    e = selected
    epic, s1, s2, t1, _, t3 = bp.six(e)
    empty = bt.add(e, "epic", title="Empty").json()
    before = shape(e)
    tries = [
        (move(e, epic, parent_id=s1["id"]), 422, "INVALID_PARENT"),  # an Epic under a Story
        (move(e, s1), 422, "INVALID_PARENT"),  # a Story at the top
        (move(e, t1, parent_id=epic["id"]), 422, "INVALID_PARENT"),  # a Subtask under an Epic
        (move(e, s1, parent_id=t3["id"]), 422, "INVALID_PARENT"),  # a Story under a Subtask
        (move(e, s1, parent_id=str(uuid.uuid4())), 404, "BREAKDOWN_NODE_NOT_FOUND"),
        (move(e, s1, parent_id=epic["id"], before=t1["id"]), 422, "INVALID_POSITION"),
        (move(e, s1, parent_id=epic["id"], before=s1["id"]), 422, "INVALID_POSITION"),
        (move(e, s1, version=9, parent_id=empty["id"]), 412, "PRECONDITION_FAILED"),
    ]
    for r, status, code in tries:
        assert (r.status_code, r.json()["code"]) == (status, code), r.text
    assert tries[-1][0].json()["current"]["version"] == s1["version"]
    assert shape(e) == before
    refusals = count(e, "audit_events WHERE tenant_id=:t AND action='breakdown.node.move_refused'")
    assert refusals == len(tries) - 1  # the unknown parent is a 404, not a refusal to record
    assert (
        e.q(
            "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='breakdown.node.move_refused' "
            "AND outcome='FAILED' AND reason LIKE 'INVALID_PARENT:%'"
        )
        == 4
    )
    # a removed parent, a generation run, a review
    assert rm.remove(e, empty).status_code == 200
    r = move(e, s1, parent_id=empty["id"])
    assert (r.status_code, r.json()["detail"]) == (422, "That parent was removed; restore it first")
    # a removed item is no longer a sibling to go in front of
    t2 = node(e, "3-D Secure")  # under s1, next to "Card form"
    assert rm.remove(e, t2).status_code == 200
    r = move(e, node(e, "Card form"), parent_id=s1["id"], before=t2["id"])
    assert (r.status_code, r.json()["code"]) == (422, "INVALID_POSITION"), r.text
    bt.write_mode(e, "draft_only")
    queued = e.client.post(
        f"{bt.base(e)}/runs", json={"action": "regenerate", "node_id": s2["id"]}, headers=e.h()
    )
    assert queued.status_code == 202, queued.text
    assert move(e, s2, before=s1["id"], parent_id=epic["id"]).json()["code"] == "RUN_IN_PROGRESS"
    bp.drain(e)
    assert rv.submit(e, member(e, "dave", "developer")).status_code == 201
    assert move(e, s2, before=s1["id"], parent_id=epic["id"]).json()["code"] == "TREE_IN_REVIEW"
    # readers cannot move
    viewer = member(e, "vera", "viewer")
    assert move(e, s2, headers=viewer, parent_id=epic["id"]).status_code == 403


def test_a_published_story_moves_in_jira_only_through_the_next_approved_publish(selected):
    e = selected
    keys = tl.published(e)
    writes = len(e.jira.writes)
    reports = bt.add(e, "epic", title="Reports").json()
    old = e.client.get(f"{bt.base(e)}/reviews", headers=e.h()).json()[0]
    assert move(e, node(e, "Pay an invoice"), parent_id=reports["id"]).status_code == 200
    assert len(e.jira.writes) == writes  # a draft until approved
    detail = e.client.get(f"{bt.base(e)}/reviews/{old['id']}", headers=e.h()).json()
    assert detail["versions"][-1]["status"] == "stale"
    review, run = ld.again(e)
    assert run["status"] == "finished", run
    created = next(w for w in e.jira.writes[writes:] if w["method"] == "POST")
    put = [w for w in e.jira.writes[writes:] if w["method"] == "PUT"]
    assert created["fields"]["summary"] == "Reports"
    assert [w["key"] for w in put] == [keys["Pay an invoice"]]
    new_parent = e.jira.find(keys["Pay an invoice"])[1]["fields"]["parent"]["key"]
    assert new_parent == node(e, "Reports")["published_key"] != keys["Billing portal"]
    # the Subtasks stay under their Story, in Jira too
    assert e.jira.find(keys["Card form"])[1]["fields"]["parent"]["key"] == keys["Pay an invoice"]


def test_a_copy_is_a_new_hand_made_draft_and_never_the_original_issue(selected, monkeypatch):
    e = selected
    tl.published(e)
    writes = len(e.jira.writes)
    epic, s1, s2 = node(e, "Billing portal"), node(e, "Pay an invoice"), node(e, "Download a receipt")
    r = copy(e, s1, key="copy-1", parent_id=epic["id"], before=s2["id"], children=True)
    assert r.status_code == 201, r.text
    copies = r.json()["nodes"]
    assert [c["title"] for c in copies] == ["Pay an invoice", "Card form", "3-D Secure"]
    assert {c["origin"] for c in copies} == {"user"}
    assert all(c["published_key"] is None and c["jira_key"] is None for c in copies)
    assert copies[0]["fields"] == s1["fields"] and copies[0]["field_origins"] == s1["field_origins"]
    assert copies[0]["ref"] != s1["ref"] and copies[1]["parent_id"] == copies[0]["id"]
    assert [t for t, p in shape(e) if p == "Billing portal"] == [
        "Pay an invoice",
        "Pay an invoice",
        "Download a receipt",
    ]
    assert [v["cause"] for v in revisions(e, copies[0])] == ["user_copy"]
    # a retry answers the same; publishing creates new issues for the copies and leaves the originals alone
    assert copy(e, s1, key="copy-1", parent_id=epic["id"], before=s2["id"], children=True).json() == r.json()
    alone = copy(e, s2, parent_id=epic["id"])
    assert alone.status_code == 201 and len(alone.json()["nodes"]) == 1
    actions = {
        (i["title"], i["action"]) for i in bt.plan(e)["items"] if i["node_id"] in {c["id"] for c in copies}
    }
    assert actions == {("Pay an invoice", "create"), ("Card form", "create"), ("3-D Secure", "create")}
    assert len(e.jira.writes) == writes
    # a Subtask copied under a Story only; an item written from a hidden source is not copied
    assert copy(e, node(e, "PDF layout"), parent_id=epic["id"]).json()["code"] == "INVALID_PARENT"
    from app.breakdown.seen import Seen

    before = len(bt.tree(e)["nodes"])
    with monkeypatch.context() as m:
        m.setattr(Seen, "why_not", lambda self, refs: "hidden")
        hidden = copy(e, s1, parent_id=epic["id"], children=True)
    assert (hidden.status_code, hidden.json()["code"]) == (409, "SOURCE_HIDDEN")
    assert len(bt.tree(e)["nodes"]) == before
    assert count(e, "audit_events WHERE tenant_id=:t AND action='breakdown.node.copy_refused'") == 2


def test_two_people_moving_the_same_version_never_both_win(selected):
    e = selected
    epic, s1, *_ = bp.six(e)
    a = bt.add(e, "epic", title="A").json()
    b = bt.add(e, "epic", title="B").json()
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda p: move(e, s1, parent_id=p["id"]), (a, b)))
    assert sorted(r.status_code for r in results) == [200, 412]
    winner = next(r.json() for r in results if r.status_code == 200)
    assert node(e, "Pay an invoice")["parent_id"] == winner["parent_id"]
    assert [v["cause"] for v in revisions(e, s1)] == ["user_create", "user_move"]
    assert epic["id"] not in {node(e, "Pay an invoice")["parent_id"]}
