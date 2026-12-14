"""INPROOM-324 (story INPROOM-48 AC 1, 3, 5, 7): an approver reads a breakdown review: every submission with
its INPROOM-43 status, the exact Jira changes of the chosen one, what changed since the last approved review,
item by item and field by field, and the requirement diff when the baseline moved. Hidden-source content is
withheld in payloads, diffs and comments; the stored proposal never changes."""

import json
import uuid

import pytest
from sqlalchemy import insert, update

from app.auth import Principal
from app.db import tenant_session
from app.db_schema import breakdown_review_comments, breakdown_reviews
from app.processes import runtime
from tests import test_breakdown_generation_integration as g
from tests import test_breakdown_review_integration as rv
from tests import test_breakdown_tree_integration as bt
from tests.test_breakdown_generation_integration import fake  # noqa: F401
from tests.test_documents_integration import member
from tests.test_requirements_intake_integration import drain, put_files

pytestmark = pytest.mark.integration
env, selected = bt.env, bt.selected
PRIVATE = "QA48_PRIVATE_REQUIREMENT"


def reviews(e, headers=None):
    return e.client.get(f"{bt.base(e)}/reviews", headers=headers or e.h())


def detail(e, review_id, version=None, headers=None):
    q = f"?version={version}" if version else ""
    return e.client.get(f"{bt.base(e)}/reviews/{review_id}{q}", headers=headers or e.h())


def approve_in_db(e, review_id):
    """Stands in for an accepted review (the decision route is INPROOM-325)."""
    with tenant_session(e.tenant) as conn:
        conn.execute(
            update(breakdown_reviews)
            .where(breakdown_reviews.c.id == uuid.UUID(review_id))
            .values(status="approved")
        )


def reject_vote(e, review, voter="paula"):
    """A product owner's rejection through the runtime: the review stage goes back to prepare."""
    with tenant_session(e.tenant) as conn:
        row = runtime.load(conn, uuid.UUID(e.pid), uuid.UUID(review["instance_id"]), lock=True)
        actor = runtime.Actor(Principal(user_id=voter, tenant_id=e.tenant), frozenset({"product_owner"}))
        runtime.vote(
            conn,
            actor,
            row,
            "reject",
            row["entry"],
            "needs work",
            proposal_version=review["proposal_version"],
            proposal_sha256=review["proposal_sha256"],
        )


def comment(e, review_id, submission, ref, text):
    with tenant_session(e.tenant) as conn:
        conn.execute(
            insert(breakdown_review_comments).values(
                tenant_id=e.tenant,
                review_id=uuid.UUID(review_id),
                proposal_version=submission,
                ref=ref,
                text=text,
                author="paula",
            )
        )


def test_the_second_review_shows_only_what_changed_since_the_approved_one(selected):
    e = selected
    epic, story = rv.ready(e)
    first = rv.submit(e).json()
    d = detail(e, first["id"]).json()
    assert d["diff_since_approved"]["approved_review_id"] is None  # nothing approved before: all added
    assert d["diff_since_approved"]["counts"]["added"] == 3 and d["requirement_diff"] == []
    assert [(v["submission"], v["status"], v["reasons"]) for v in d["versions"]] == [
        (1, "pending", ["0 of 1 approvals"])
    ]
    approve_in_db(e, first["id"])
    story = next(n for n in bt.tree(e)["nodes"] if n["id"] == story["id"])
    assert bt.edit(e, story["id"], story["version"], title="SSO with MFA").status_code == 200
    bt.add(e, "subtask", story["id"], title="Enrol a factor")
    second = rv.submit(e)
    assert second.status_code == 201, second.text
    second = second.json()
    assert second["id"] != first["id"] and second["submission"] == 1
    listed = reviews(e).json()
    assert [(r["id"], r["status"]) for r in listed] == [
        (second["id"], "in_review"),
        (first["id"], "approved"),
    ]
    diff = detail(e, second["id"]).json()["diff_since_approved"]
    assert (diff["approved_review_id"], diff["approved_submission"]) == (first["id"], 1)
    assert diff["counts"] == {"added": 1, "removed": 0, "changed": 1, "unchanged": 2, "withheld": 0}
    by_ref = {i["ref"]: i for i in diff["items"]}
    changed = by_ref[story["ref"]]
    assert changed["state"] == "changed"
    fields = {c["field"]: (c["before"], c["after"]) for c in changed["changes"]}
    assert fields["title"] == ("SSO", "SSO with MFA")
    assert fields["fields.summary"] == ("SSO", "SSO with MFA")
    assert by_ref[epic["ref"]]["state"] == "unchanged" and by_ref[epic["ref"]]["changes"] == []
    assert [i["title"] for i in diff["items"] if i["state"] == "added"] == ["Enrol a factor"]
    # a reader sees it; another project's id is not found
    viewer = member(e, "vera", "viewer")
    assert detail(e, second["id"], headers=viewer).status_code == 200
    assert reviews(e, viewer).status_code == 200
    assert detail(e, str(uuid.uuid4())).json()["code"] == "REVIEW_NOT_FOUND"


def test_older_submissions_stay_readable_with_their_status(selected):
    e = selected
    epic, _ = rv.ready(e)
    member(e, "paula", "product_owner")
    first = rv.submit(e).json()
    comment(e, first["id"], 1, epic["ref"], "Name the IdP")
    reject_vote(e, first)
    epic = next(n for n in bt.tree(e)["nodes"] if n["id"] == epic["id"])
    assert bt.edit(e, epic["id"], epic["version"], title="Sign-in with SSO").status_code == 200
    again = rv.submit(e)
    assert again.status_code == 201, again.text
    assert (again.json()["id"], again.json()["submission"]) == (first["id"], 2)
    d = detail(e, first["id"]).json()
    assert [(v["submission"], v["status"]) for v in d["versions"]] == [(1, "rejected"), (2, "pending")]
    assert d["versions"][0]["votes"][0] | {"at": None, "expires_at": None} == {
        "voter": "paula",
        "decision": "reject",
        "comment": "needs work",
        "at": None,
        "expires_at": None,
        "fresh": True,
        "reasons": [],
    }
    assert d["selected"] == 2 and d["items"][0]["title"] == "Sign-in with SSO"
    old = detail(e, first["id"], version=1).json()
    assert (old["selected"], old["items"][0]["title"]) == (1, "Sign-in")
    assert old["selected_sha256"] == first["proposal_sha256"] != d["selected_sha256"]
    assert [(c["submission"], c["ref"], c["text"]) for c in old["comments"]] == [
        (1, epic["ref"], "Name the IdP")
    ]
    missing = detail(e, first["id"], version=3)
    assert (missing.status_code, missing.json()["code"]) == (404, "REVIEW_VERSION_NOT_FOUND")


def generated(e, files):
    """A tree accepted from a document-only baseline, ready to submit. Returns the baseline's draft id."""
    baseline = g.approved_baseline(e, text="", files=files)
    assert g.run(e, action="generate", baseline_id=baseline)["status"] == "succeeded"
    assert g.decide(e, g.tree(e)["suggestions"][0]).status_code == 200
    bt.write_mode(e, "draft_only")
    plan = bt.plan(e)
    assert plan["ready"] is True, json.dumps(plan)[:2000]
    return e.q("SELECT draft_id FROM requirement_baselines WHERE id=:b", b=baseline)


def revise(e, draft, files):
    """A newer revision of the draft's baseline: new documents, analysed, confirmed and approved."""
    reqs = f"/v1/projects/{e.pid}/requirements"
    assert put_files(e, draft, *files).status_code == 200
    drain(e)
    revision = e.client.get(f"{reqs}/{draft}", headers=e.h()).json()["revision"]
    queued = e.client.post(f"{reqs}/{draft}/analyses", json={"revision": revision}, headers=e.h())
    assert queued.status_code == 202, queued.text
    drain(e)
    a = e.client.get(f"{reqs}/{draft}/analyses/{queued.json()['id']}", headers=e.h()).json()
    for item in a["requirements"]:
        e.client.patch(
            f"{reqs}/{draft}/analyses/{a['id']}/items/{item['id']}",
            json={"review": "confirmed"},
            headers=e.h(**{"If-Match": f'"{item["version"]}"'}),
        )
    version = e.client.get(f"{reqs}/{draft}", headers=e.h()).json()["version"]
    r = e.client.post(f"{reqs}/{draft}/approve", headers=e.h(**{"If-Match": f'"{version}"'}))
    assert r.status_code == 201, r.text
    return r.json()


def test_a_newer_baseline_shows_the_requirement_diff_and_hidden_sources_are_withheld(selected, fake):  # noqa: F811
    e = selected
    doc = ("plan.md", f"# Plan\n\n{PRIVATE} records all invoices for seven years.".encode())
    draft = generated(e, [doc])
    review = rv.submit(e)
    assert review.status_code == 201, review.text
    review = review.json()
    assert all(i["source_refs"] for i in review["items"] if i["kind"] != "subtask")
    revised = revise(e, draft, [("more.md", b"# More\n\nInvoices are exported monthly as CSV.")])
    d = detail(e, review["id"]).json()
    newer = [r for r in d["requirement_diff"] if r["against"] == "newer_revision"]
    assert len(newer) == 1 and newer[0]["revision"] < newer[0]["against_revision"] == revised["revision"]
    assert newer[0]["against_baseline_id"] == revised["id"]
    assert newer[0]["counts"]["added"] >= 1 and newer[0]["withheld"] == []
    item = review["items"][0]
    comment(e, review["id"], 1, item["ref"], f"Quote: {PRIVATE}")
    # the document goes: what it wrote is withheld, in the payload, the diff, the comments and requirements
    external = e.q(
        "SELECT external_id FROM source_objects WHERE tenant_id=:t AND source_kind='upload' "
        "AND title='plan.md'"
    )
    assert e.client.delete(f"/v1/projects/{e.pid}/documents/{external}", headers=e.h()).status_code == 204
    after = detail(e, review["id"])
    assert after.status_code == 200 and PRIVATE not in after.text
    body = after.json()
    assert body["items"][0]["withheld"] is True and body["items"][0]["fields"] is None
    assert body["items"][0]["withheld_reason"]
    assert body["diff_since_approved"]["counts"]["withheld"] >= 1
    assert body["comments"][0] | {"id": None, "created_at": None} == {
        "id": None,
        "created_at": None,
        "submission": 1,
        "ref": item["ref"],
        "text": None,
        "withheld": True,
        "author": "paula",
    }
    assert body["requirement_diff"][0]["withheld"]
    assert PRIVATE not in json.dumps(body["requirement_diff"])
    # the stored proposal is untouched
    assert PRIVATE in e.q(
        "SELECT body::text FROM process_proposals WHERE tenant_id=:t AND instance_id=:i",
        i=review["instance_id"],
    )
