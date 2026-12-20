"""INPROOM-341 (story INPROOM-50 AC 1, 2, 5, 8): a requirement is traced to its source passage, nodes,
approval and Jira issue, and back; gaps are named; nothing the reader may not see now is shown. Reads never
call Jira."""

import json

import pytest

from tests import test_breakdown_generation_integration as g
from tests import test_breakdown_links_integration as tl
from tests import test_breakdown_publish_integration as bp
from tests import test_breakdown_review_decisions_integration as d
from tests import test_breakdown_review_integration as rv
from tests import test_breakdown_review_reads_integration as rr
from tests import test_breakdown_tree_integration as bt
from tests.test_breakdown_generation_integration import fake  # noqa: F401
from tests.test_documents_integration import member

pytestmark = pytest.mark.integration
env, selected = bt.env, bt.selected
PRIVATE = "QA50_PRIVATE_REQUIREMENT"
DOC = ("plan.md", f"# Plan\n\n{PRIVATE} records all invoices for seven years.".encode())


def trace(e, headers=None, **params):
    return e.client.get(f"{bt.base(e)}/trace", params=params, headers=headers or e.h())


def traced(e, **params):
    r = trace(e, **params)
    assert r.status_code == 200, r.text
    return r.json()


def cited(e):
    """A tree written from a document, approved and published. Returns (draft id, run, review)."""
    draft = rr.generated(e, [DOC])
    sub = rv.submit(e, member(e, "dave", "developer"))
    assert sub.status_code == 201, sub.text
    po = member(e, "paula", "product_owner")
    ok = d.decide(e, sub.json(), "accept", po)
    assert ok.status_code == 200, ok.text
    bp.writable(e)
    r = bp.publish(e, ok.json(), po)
    assert r.status_code == 202, r.text
    bp.drain(e)
    run = bp.run(e, r.json()["id"])
    assert run["status"] == "finished", run
    return draft, run, ok.json()


def document(e, title="plan.md"):
    return e.q(
        "SELECT external_id FROM source_objects WHERE tenant_id=:t AND source_kind='upload' AND title=:n",
        n=title,
    )


def replace(e, doc, content, title="plan.md"):
    r = e.client.put(
        f"/v1/projects/{e.pid}/documents/{doc}",
        files={"file": (title, content)},
        headers=e.h(**{"If-Match": '"1"'}),
    )
    assert r.status_code == 200, r.text
    bp.drain(e)


def test_a_requirement_is_traced_to_its_issue_and_back(selected, fake):  # noqa: F811
    e = selected
    _, run, review = cited(e)
    calls = len(e.jira.calls)
    t = traced(e)
    assert len(e.jira.calls) == calls  # a read never calls Jira
    req = t["requirements"][0]
    assert PRIVATE in req["text"] and req["withheld"] is False
    passage = req["citations"][0]
    assert passage["document_id"] == document(e) and passage["title"] == "plan.md"
    assert (passage["cited_revision"], passage["current_revision"], passage["changed"]) == (1, 1, False)
    assert passage["kind"] == "section" and PRIVATE in passage["quote"] and passage["anchor"]
    nodes = {n["id"]: n for n in t["nodes"]}
    story = next(nodes[i] for i in req["node_ids"] if nodes[i]["kind"] == "story")
    sent = {i["ref"]: i for i in run["items"]}[story["ref"]]
    assert (story["jira_key"], story["jira_url"]) == (sent["jira_key"], sent["link"])
    assert story["approved_by"] == {
        "review_id": review["id"],
        "submission": review["submission"],
        "publish_run_id": run["id"],
    }
    assert story["link"]["state"] == "in_sync" and t["checked_at"] and t["checking"] is False
    cover = t["coverage"]
    assert (cover["withheld"], cover["without_node"], cover["not_published"]) == (0, [], [])
    back = traced(e, jira_key=story["jira_key"].lower())
    assert [r["requirement_n"] for r in back["requirements"]] == [req["requirement_n"]]
    assert traced(e, jira_key="ABC-99999")["requirements"] == []


def test_a_change_in_jira_shows_both_values_and_can_be_filtered(selected, fake):  # noqa: F811
    e = selected
    cited(e)
    t = traced(e)
    story = next(n for n in t["nodes"] if n["kind"] == "story")
    e.jira.edit(story["jira_key"], summary="Changed by hand")
    asked = e.client.post(f"{bt.base(e)}/trace/check", headers=e.h())
    assert asked.status_code == 202 and asked.json() == {"queued": True}, asked.text
    assert e.client.post(f"{bt.base(e)}/trace/check", headers=e.h()).json() == {"queued": True}
    queued = "SELECT count(*) FROM sync_jobs WHERE tenant_id=:t AND source_kind=:k AND status='QUEUED'"
    assert e.q(queued, k="breakdown_links") == 1
    assert traced(e)["checking"] is True
    bp.drain(e)
    t = traced(e, state="changed")
    now = next(n for n in t["nodes"] if n["id"] == story["id"])
    (change,) = now["link"]["differences"]
    assert (change["field"], change["published"], change["jira"]) == (
        "summary",
        story["title"],
        "Changed by hand",
    )
    assert change["choices"] == ["take", "keep"] and t["states"]["changed"] == 1
    r = e.client.post(
        f"{bt.base(e)}/nodes/{now['id']}/link/decisions",
        json={"choice": "keep", "fields": {"summary": change["seen_sha256"]}},
        headers=e.h(**{"If-Match": f'"{now["version"]}"'}),
    )
    assert r.status_code == 200, r.text
    assert traced(e, state="changed")["requirements"] == []
    assert traced(e, state="missing")["requirements"] == []


def test_gaps_manual_nodes_and_pages(env, fake):  # noqa: F811
    e = env
    baseline = g.approved_baseline(e)
    g.run(e, action="generate", baseline_id=baseline)
    empty = traced(e)
    total = empty["coverage"]["requirements"]
    assert total >= 2 and len(empty["coverage"]["without_node"]) == total and empty["nodes"] == []
    typed = empty["requirements"][0]["citations"][0]  # written from the draft's own text
    assert (typed["kind"], typed["paragraph"], typed["title"]) == ("text", 1, None)
    assert typed["quote"] and typed["cited_revision"] >= 1 and typed["changed"] is False
    epic, one, _ = g.tree(e)["suggestions"]
    g.decide(e, epic, include_children=False)
    g.decide(e, one)
    mine = g.node(e, "epic", title="Written by hand")
    t = traced(e)
    assert len(t["coverage"]["without_node"]) == total - 1 and len(t["coverage"]["not_published"]) == 1
    assert [n["id"] for n in t["without_requirement"]] == [mine["id"]]
    assert len(traced(e, state="no_node")["requirements"]) == total - 1
    assert len(traced(e, state="not_published")["requirements"]) == 1
    pages, cursor = [], None
    while True:
        p = traced(e, limit=1, **({"cursor": cursor} if cursor else {}))
        pages += [r["requirement_n"] for r in p["requirements"]]
        assert bool(p["without_requirement"]) is (cursor is None)
        if (cursor := p["next_cursor"]) is None:
            break
    assert pages == [r["requirement_n"] for r in t["requirements"]]
    assert [r["requirement_n"] for r in traced(e, requirement=2)["requirements"]] == [2]
    bad = trace(e, cursor="nope")
    assert bad.status_code == 400 and bad.json()["code"] == "INVALID_CURSOR"
    asked = e.client.post(f"{bt.base(e)}/trace/check", headers=e.h())
    assert asked.status_code == 202 and asked.json() == {"queued": False}  # nothing is in Jira


def test_access_lost_between_two_reads_hides_what_it_covered(selected, fake):  # noqa: F811
    e = selected
    cited(e)
    viewer = member(e, "vic", "viewer")
    before = trace(e, viewer)
    assert before.status_code == 200 and PRIVATE in before.text
    assert e.client.post(f"{bt.base(e)}/trace/check", headers=viewer).status_code == 403
    key = next(n["jira_key"] for n in before.json()["nodes"] if n["kind"] == "story")
    e.jira.edit(key, summary="Board secret", security={"id": "1", "name": "Board only"})
    tl.sync(e)
    secured = trace(e, viewer)
    link = next(n["link"] for n in secured.json()["nodes"] if n["jira_key"] == key)
    assert link["state"] == "withheld" and link["differences"] == [] and "Board secret" not in secured.text
    gone = e.client.delete(f"/v1/projects/{e.pid}/documents/{document(e)}", headers=e.h())
    assert gone.status_code == 204
    after = trace(e, viewer)
    body = after.json()
    assert after.status_code == 200 and PRIVATE not in json.dumps(body)
    assert all(r["withheld"] and r["text"] is None and r["citations"] == [] for r in body["requirements"])
    assert all(n["withheld"] and n["link"]["withheld"] for n in body["nodes"] if n["requirements"])
    assert body["coverage"]["withheld"] == body["coverage"]["requirements"]


def test_a_replaced_document_shows_the_revision_that_was_cited(selected, fake):  # noqa: F811
    e = selected
    cited(e)
    doc = document(e)
    replace(e, doc, b"# Plan\n\nInvoices are kept for ten years.")
    (passage,) = traced(e)["requirements"][0]["citations"]
    assert (passage["cited_revision"], passage["current_revision"], passage["changed"]) == (1, 2, True)
