"""INPROOM-346 (story INPROOM-97 AC 6, 9): a removal can be undone, and several changes go together or not at
all. A restore brings back exactly what one removal took out, last among the siblings, once its parent is in
the tree; a published item comes back unlinked, so the next approved review creates a new issue. A bulk
request runs every operation in one transaction, and the first refusal undoes them all."""

import pytest

from tests import test_breakdown_link_decisions_integration as ld
from tests import test_breakdown_links_integration as tl
from tests import test_breakdown_move_integration as mv
from tests import test_breakdown_publish_integration as bp
from tests import test_breakdown_remove_integration as rm
from tests import test_breakdown_tree_integration as bt
from tests.test_documents_integration import member

pytestmark = pytest.mark.integration
env, selected = bt.env, bt.selected
node, shape, count = ld.node, mv.shape, mv.count


def removed(e, title):
    """A removed item as its history last shows it (it is no longer in the tree read)."""
    return e.q(
        "SELECT json_build_object('id', id, 'version', version) FROM breakdown_nodes "
        "WHERE tenant_id=:t AND title=:title AND removed_at IS NOT NULL",
        title=title,
    )


def restore(e, n, version=None, headers=None, key=None):
    h = (headers or e.h()) | {"If-Match": f'"{version or n["version"]}"'}
    h |= {"Idempotency-Key": key} if key else {}
    return e.client.post(f"{bt.base(e)}/nodes/{n['id']}/restore", headers=h)


def batch(e, *operations, key=None, headers=None):
    h = (headers or e.h()) | ({"Idempotency-Key": key} if key else {})
    return e.client.post(f"{bt.base(e)}/batch", json={"operations": list(operations)}, headers=h)


def test_a_removed_story_comes_back_with_its_subtasks_last_among_its_siblings(selected, monkeypatch):
    e = selected
    _, s1, _, t1, t2, _ = bp.six(e)
    assert rm.remove(e, s1).status_code == 200
    r = restore(e, removed(e, "Pay an invoice"))
    assert r.status_code == 200, r.text
    assert r.json() == {"restored": [s1["id"], t1["id"], t2["id"]]}
    assert shape(e) == [
        ("Billing portal", None),
        ("Download a receipt", "Billing portal"),
        ("PDF layout", "Download a receipt"),
        ("Pay an invoice", "Billing portal"),
        ("Card form", "Pay an invoice"),
        ("3-D Secure", "Pay an invoice"),
    ]
    assert [v["cause"] for v in mv.revisions(e, s1)] == ["user_create", "removed", "restored"]
    assert count(e, "audit_events WHERE tenant_id=:t AND action='breakdown.node.restored'") == 3
    newest = e.q(
        "SELECT payload FROM outbox_events WHERE tenant_id=:t AND type='breakdown.changed' "
        "ORDER BY created_at DESC LIMIT 1"
    )
    assert (len(newest["node_ids"]), newest["causes"]) == (3, ["restored"])
    again = restore(e, node(e, "Pay an invoice"))
    assert (again.status_code, again.json()["code"]) == (409, "NOT_REMOVED")
    # any item of a removal brings back all of it
    assert rm.remove(e, node(e, "Pay an invoice")).status_code == 200
    assert restore(e, removed(e, "3-D Secure")).json()["restored"] == [s1["id"], t1["id"], t2["id"]]
    # removals stay apart: a Subtask removed first waits for its Story, and is not brought back with it
    assert rm.remove(e, node(e, "Card form")).status_code == 200
    assert rm.remove(e, node(e, "Pay an invoice")).status_code == 200
    early = restore(e, removed(e, "Card form"))
    assert (early.status_code, early.json()["code"], early.json()["parent_id"]) == (
        409,
        "PARENT_REMOVED",
        s1["id"],
    )
    assert restore(e, removed(e, "Pay an invoice")).json()["restored"] == [s1["id"], t2["id"]]
    stale = restore(e, removed(e, "Card form"), version=1)
    assert (stale.status_code, stale.json()["code"]) == (412, "PRECONDITION_FAILED")
    with monkeypatch.context() as m:
        from app.breakdown.seen import Seen

        m.setattr(Seen, "why_not", lambda self, refs: "hidden")
        hidden = restore(e, removed(e, "Card form"))
    assert (hidden.status_code, hidden.json()["code"]) == (409, "SOURCE_HIDDEN")
    viewer = member(e, "vera", "viewer")
    assert restore(e, removed(e, "Card form"), headers=viewer).status_code == 403
    assert restore(e, removed(e, "Card form")).status_code == 200
    assert [t for t, p in shape(e) if p == "Pay an invoice"] == ["3-D Secure", "Card form"]
    refusals = count(e, "audit_events WHERE tenant_id=:t AND action='breakdown.node.restore_refused'")
    assert refusals == 4 and bt.jira_writes(e) == []


def test_an_item_removed_before_migration_0055_comes_back_with_what_went_with_it(selected):
    e = selected
    bp.six(e)
    assert rm.remove(e, node(e, "Card form")).status_code == 200  # earlier, on its own
    assert rm.remove(e, node(e, "Pay an invoice")).status_code == 200
    rm.execute(e, "UPDATE breakdown_nodes SET removal_id = NULL WHERE tenant_id=:t")
    r = restore(e, removed(e, "Pay an invoice"))
    assert r.status_code == 200, r.text
    assert [t for t, p in shape(e) if p == "Pay an invoice"] == ["3-D Secure"]  # not the earlier removal
    assert removed(e, "Card form") is not None


def test_a_restored_published_item_is_created_again_after_approval(selected):
    e = selected
    keys = tl.published(e)
    e.jira.delete(keys["3-D Secure"])
    assert rm.remove(e, node(e, "3-D Secure")).status_code == 200
    writes = len(e.jira.writes)
    assert restore(e, removed(e, "3-D Secure")).status_code == 200
    assert node(e, "3-D Secure")["published_key"] is None and len(e.jira.writes) == writes
    item = next(i for i in bt.plan(e)["items"] if i["title"] == "3-D Secure")
    assert item["action"] == "create"
    _, run = ld.again(e)
    assert run["status"] == "finished", run
    created = [w for w in e.jira.writes[writes:] if w["method"] == "POST"]
    assert [w["fields"]["summary"] for w in created] == ["3-D Secure"]
    assert created[0]["fields"]["parent"]["key"] == keys["Pay an invoice"]
    assert node(e, "3-D Secure")["published_key"] not in (None, keys["3-D Secure"])


def test_a_batch_applies_every_operation_or_none(selected):
    e = selected
    epic, s1, s2, t1, _, t3 = bp.six(e)
    reports = bt.add(e, "epic", title="Reports").json()
    events = count(e, "outbox_events WHERE tenant_id=:t AND type='breakdown.changed'")
    operations = [
        {"op": "move", "node_id": s1["id"], "version": 1, "parent_id": reports["id"]},
        {"op": "edit", "node_id": s2["id"], "version": 1, "title": "Download receipts"},
        {"op": "edit", "node_id": s2["id"], "version": 2, "fields": {"description": "As a PDF"}},
        {"op": "remove", "node_id": t3["id"], "version": 1, "below": [], "reason": "later"},
    ]
    ok = batch(e, *operations, key="b-1")
    assert ok.status_code == 200, ok.text
    assert [(d["op"], d["version"]) for d in ok.json()["results"]] == [
        ("move", 2),
        ("edit", 2),
        ("edit", 3),
        ("remove", None),
    ]
    assert shape(e) == [
        ("Billing portal", None),
        ("Download receipts", "Billing portal"),
        ("Reports", None),
        ("Pay an invoice", "Reports"),
        ("Card form", "Pay an invoice"),
        ("3-D Secure", "Pay an invoice"),
    ]
    assert count(e, "outbox_events WHERE tenant_id=:t AND type='breakdown.changed'") == events + 1
    replay = batch(e, *operations, key="b-1")
    assert (replay.status_code, replay.json()) == (200, ok.json())
    reused = batch(e, {"op": "restore", "node_id": t3["id"], "version": 2}, key="b-1")
    assert (reused.status_code, reused.json()["code"]) == (422, "IDEMPOTENCY_KEY_REUSED")
    # the first refusal undoes everything before it, and says which operation it was
    before = shape(e)
    bad = batch(
        e,
        {"op": "restore", "node_id": t3["id"], "version": 2},
        {"op": "edit", "node_id": s2["id"], "version": 3, "title": "Changed"},
        {"op": "move", "node_id": t1["id"], "version": 1, "parent_id": epic["id"]},
    )
    assert (bad.status_code, bad.json()["code"], bad.json()["operation"]) == (
        422,
        "INVALID_PARENT",
        2,
    ), bad.text
    assert bad.json()["detail"].startswith("Operation 2 (move): ")
    assert shape(e) == before and removed(e, "PDF layout") is not None
    assert count(e, "audit_events WHERE tenant_id=:t AND action='breakdown.batch_refused'") == 1
    assert count(e, "audit_events WHERE tenant_id=:t AND action='breakdown.batch.applied'") == 1
    # limits and roles
    too_many = [{"op": "restore", "node_id": t3["id"], "version": 2}] * 201
    assert batch(e, *too_many).status_code == 422
    assert batch(e, {"op": "rename", "node_id": t3["id"], "version": 2}).status_code == 422
    viewer = member(e, "vera", "viewer")
    assert batch(e, {"op": "restore", "node_id": t3["id"], "version": 2}, headers=viewer).status_code == 403
    assert batch(e, {"op": "restore", "node_id": t3["id"], "version": 2}).status_code == 200
    assert bt.jira_writes(e) == []
