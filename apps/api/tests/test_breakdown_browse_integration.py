"""INPROOM-347 (story INPROOM-97 AC 5, 7, 8): a large tree is read one level, one search or one removed list
at a time, with a fixed number of queries per page; a search never matches text the reader may not see; and a
refused save says what changed since the version the person had, and who changed it."""

import json
import time
import uuid

import pytest
from sqlalchemy import event

from app.db import get_engine
from tests import test_breakdown_link_decisions_integration as ld
from tests import test_breakdown_move_integration as mv
from tests import test_breakdown_publish_integration as bp
from tests import test_breakdown_remove_integration as rm
from tests import test_breakdown_tree_integration as bt
from tests.test_documents_integration import member

pytestmark = pytest.mark.integration
env, selected = bt.env, bt.selected
node = ld.node


def page(e, headers=None, **params):
    r = e.client.get(f"{bt.base(e)}/nodes", params=params, headers=headers or e.h())
    assert r.status_code == 200, r.text
    return r.json()


def every(e, cursor=None, **params):
    """All pages of a list, following the cursor."""
    out = []
    while True:
        p = page(e, **params, **({"cursor": cursor} if cursor else {}))
        out += p["items"]
        if not (cursor := p["next_cursor"]):
            return out


class Queries:
    def __init__(self):
        self.n = 0

    def __call__(self, *args):
        self.n += 1

    def __enter__(self):
        event.listen(get_engine(), "before_cursor_execute", self)
        return self

    def __exit__(self, *exc):
        event.remove(get_engine(), "before_cursor_execute", self)


def big_tree(e, epics=30, stories=10, subtasks=4):
    """epics x stories x subtasks hand-made items, written straight to the table (1,530 by default)."""
    first = bt.add(e, "epic", title="Epic 0").json()
    tree = e.q("SELECT tree_id FROM breakdown_nodes WHERE id=:i", i=first["id"])
    rows = []
    for a in range(epics):
        epic = first["id"] if a == 0 else str(uuid.uuid4())
        if a:
            rows.append((epic, None, "epic", f"Epic {a}", a))
        for b in range(stories):
            story = str(uuid.uuid4())
            rows.append((story, epic, "story", f"Story {a}-{b}", b))
            rows += [(str(uuid.uuid4()), story, "subtask", f"Task {a}-{b}-{c}", c) for c in range(subtasks)]
    values = ", ".join(
        f"(:i{k}, :t, :p, :tree, :parent{k}, :kind{k}, :ref{k}, :pos{k}, 'user', :title{k}, 'seed', 'seed')"
        for k in range(len(rows))
    )
    params = {"p": e.pid, "tree": tree}
    for k, (i, parent, kind, title, pos) in enumerate(rows):
        params |= {f"i{k}": i, f"parent{k}": parent, f"kind{k}": kind, f"ref{k}": f"R-{i[:16]}"}
        params |= {f"pos{k}": pos, f"title{k}": title}
    rm.execute(
        e,
        "INSERT INTO breakdown_nodes (id, tenant_id, project_id, tree_id, parent_id, kind, ref, position, "
        f"origin, title, created_by, updated_by) VALUES {values}",
        **params,
    )
    return 1 + len(rows)


def test_one_level_at_a_time_with_child_counts_and_stable_pages(selected):
    e = selected
    epic, s1, *_ = bp.six(e)
    for t in ("B", "C", "D"):
        bt.add(e, "epic", title=t)
    top = page(e, limit=2)
    assert [(n["title"], n["child_count"]) for n in top["items"]] == [("Billing portal", 2), ("B", 0)]
    bt.add(e, "epic", title="E")  # added while paging: comes once, at the end
    rest = every(e, limit=2, cursor=top["next_cursor"])
    assert [n["title"] for n in rest] == ["C", "D", "E"]
    assert [n["title"] for n in page(e, parent=s1["id"])["items"]] == ["Card form", "3-D Secure"]
    assert [n["title"] for n in page(e, kind="story", parent=epic["id"])["items"]] == [
        "Pay an invoice",
        "Download a receipt",
    ]
    viewer = member(e, "vera", "viewer")
    assert len(page(e, headers=viewer)["items"]) == 5  # readers read
    for params, status, code in (
        ({"cursor": "nonsense"}, 400, "INVALID_CURSOR"),
        ({"parent": epic["id"], "q": "x"}, 422, "INVALID_QUERY"),
        ({"parent": str(uuid.uuid4())}, 404, "BREAKDOWN_NODE_NOT_FOUND"),
    ):
        r = e.client.get(f"{bt.base(e)}/nodes", params=params, headers=e.h())
        assert (r.status_code, r.json()["code"]) == (status, code), r.text
    search = page(e, q="Secure")["items"]
    assert [(n["title"], [p["title"] for p in n["path"]]) for n in search] == [
        ("3-D Secure", ["Billing portal", "Pay an invoice"])
    ]
    other = {"q": "a", "cursor": top["next_cursor"]}  # a cursor of another list
    assert e.client.get(f"{bt.base(e)}/nodes", params=other, headers=e.h()).status_code == 400


def test_1500_items_open_and_search_with_a_fixed_number_of_queries(selected):
    e = selected
    total = big_tree(e)
    assert total == 1530
    counts, times = {}, {}
    for name, params in {
        "top": {"limit": 100},
        "epic": {"parent": None},
        "story": {"parent": None},
        "search": {"q": "Task 29-9", "limit": 100},
    }.items():
        if name == "epic":
            params = {"parent": node_id(e, "Epic 17")}
        if name == "story":
            params = {"parent": node_id(e, "Story 17-3")}
        with Queries() as q:
            start = time.perf_counter()
            items = page(e, **params)["items"]
            times[name] = time.perf_counter() - start
        counts[name] = (q.n, len(items))
    assert counts["top"][1] == 30 and counts["epic"][1] == 10 and counts["story"][1] == 4
    assert counts["search"][1] == 4
    # the same number of queries for 10 Stories or 4 Subtasks, one more than the top level (the parent is
    # checked); a search adds its path reads
    assert counts["epic"][0] == counts["story"][0] == counts["top"][0] + 1, counts
    assert counts["search"][0] <= counts["top"][0] + 2, counts
    assert max(times.values()) < 1.5, times
    # paging through every Epic in pages of 7 sees each once
    assert [n["title"] for n in every(e, limit=7)] == [f"Epic {a}" for a in range(30)]


def ai(e, n):
    """Make a hand-made item look AI-written from a baseline requirement (tests then hide that source)."""
    refs = json.dumps([{"baseline_id": str(uuid.uuid4()), "requirement_n": 1}])
    rm.execute(
        e,
        "UPDATE breakdown_nodes SET origin='ai', source_refs=CAST(:r AS jsonb) WHERE id=:i",
        r=refs,
        i=n["id"],
    )


def node_id(e, title):
    return str(e.q("SELECT id FROM breakdown_nodes WHERE tenant_id=:t AND title=:title", title=title))


def test_a_search_never_matches_a_withheld_title_and_removed_items_are_listed(selected, monkeypatch):
    e = selected
    _, s1, _, t1, *_ = bp.six(e)
    ai(e, t1)
    from app.breakdown.seen import Seen

    with monkeypatch.context() as m:
        m.setattr(Seen, "why_not", lambda self, refs: "hidden" if refs else None)
        assert page(e, q="Card form")["items"] == []
        by_ref = page(e, q=t1["ref"][2:])["items"]
        assert [(n["id"], n["withheld"]) for n in by_ref] == [(t1["id"], True)]
        assert by_ref[0]["title"] != "Card form"
    assert [n["id"] for n in page(e, q="card FORM")["items"]] == [t1["id"]]  # seen again, found again
    assert rm.remove(e, s1).status_code == 200
    gone = page(e, removed="true")["items"]
    assert {n["title"] for n in gone} == {"Pay an invoice", "Card form", "3-D Secure"}
    assert all(n["removed_at"] and n["removed_reason"] == "not needed" for n in gone)
    assert len({n["removal_id"] for n in gone}) == 1 and gone[0]["removal_id"]  # removed together
    sub = next(n for n in gone if n["title"] == "3-D Secure")
    assert [p["title"] for p in sub["path"]] == ["Billing portal", "Pay an invoice"]
    assert {n["title"] for n in page(e)["items"]} == {"Billing portal"}


def test_a_refused_save_says_what_changed_and_who_changed_it(selected, monkeypatch):
    e = selected
    epic, s1, s2, *_ = bp.six(e)
    dev = member(e, "dave", "developer")
    assert bt.edit(e, s1["id"], 1, title="Pay invoices").status_code == 200
    late = bt.edit(e, s1["id"], 1, headers=dev, fields={"description": "By card"})
    assert late.status_code == 412, late.text
    body = late.json()
    owner = mv.revisions(e, s1)[-1]["created_by"]
    assert body["changed"] == [{"field": "title", "was": "Pay an invoice", "now": "Pay invoices"}]
    assert (body["changed_by"], body["current"]["version"]) == ([owner], 2)
    # apply mine on top: the same change on the current version keeps both
    mine = bt.edit(e, s1["id"], 2, headers=dev, fields={"description": "By card"})
    assert mine.status_code == 200 and mine.json()["title"] == "Pay invoices"
    assert mine.json()["fields"]["description"] == "By card"
    # a move shows the new parent and place
    reports = bt.add(e, "epic", title="Reports").json()
    assert mv.move(e, node(e, "Download a receipt"), parent_id=reports["id"]).status_code == 200
    stale = mv.move(e, s2, headers=dev, before=s1["id"], parent_id=epic["id"])
    changed = {c["field"]: (c["was"], c["now"]) for c in stale.json()["changed"]}
    assert changed == {"parent_id": (epic["id"], reports["id"]), "position": (1, 0)}
    # what the reader may not see is named without its value
    ai(e, s1)
    from app.breakdown.seen import Seen

    with monkeypatch.context() as m:
        m.setattr(Seen, "why_not", lambda self, refs: "hidden" if refs else None)
        hidden = bt.edit(e, s1["id"], 1, headers=dev, title="Mine").json()
    assert {c["field"]: (c["was"], c["now"]) for c in hidden["changed"]} == {
        "title": (None, None),
        "fields.description": (None, "By card"),
    }
    assert "Pay invoices" not in str(hidden)
    # a version from before migration 0055 is not on record: the current node only
    rm.execute(e, "UPDATE breakdown_node_revisions SET node_version = NULL WHERE node_id=:i", i=s1["id"])
    old = bt.edit(e, s1["id"], 1, headers=dev, title="Mine").json()
    assert (old["changed"], old["current"]["version"]) == (None, 3)


def test_the_page_reads_one_item_every_parent_choice_and_the_tree_without_its_items(selected):
    """INPROOM-348: what the Breakdown page needs besides one level at a time."""
    e = selected
    _, _, s2, t1, *_ = bp.six(e)
    one = e.client.get(f"{bt.base(e)}/nodes/{t1['id']}", headers=e.h()).json()
    assert (one["title"], [p["title"] for p in one["path"]], one["child_count"]) == (
        "Card form",
        ["Billing portal", "Pay an invoice"],
        0,
    )
    stories = page(e, kind="story")["items"]
    assert [(n["title"], [p["title"] for p in n["path"]]) for n in stories] == [
        ("Pay an invoice", ["Billing portal"]),
        ("Download a receipt", ["Billing portal"]),
    ]
    slim = e.client.get(bt.base(e), params={"include_nodes": "false"}, headers=e.h()).json()
    full = bt.tree(e)
    assert slim["nodes"] == [] and len(full["nodes"]) == 6
    assert {k: v for k, v in slim.items() if k != "nodes"} == {k: v for k, v in full.items() if k != "nodes"}
    assert rm.remove(e, s2).status_code == 200
    gone = e.client.get(f"{bt.base(e)}/nodes/{s2['id']}", headers=e.h())
    assert (gone.status_code, gone.json()["code"]) == (404, "BREAKDOWN_NODE_NOT_FOUND")
