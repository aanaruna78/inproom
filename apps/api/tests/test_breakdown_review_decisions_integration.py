"""INPROOM-325 (story INPROOM-48 AC 2, 4, 5, 6, 8): project admins and product owners accept, reject or
request changes on exactly the submission they reviewed, never their own. A request reopens the tree and
resubmitting is the next version. "Approved" counts only while it is still true: INPROOM-43's rules and the
breakdown's own, checked at use. Every decision and denial is audited; retries never duplicate a vote.
Nothing reaches Jira."""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.api_errors import ApiError
from app.auth import Principal
from app.db import tenant_session
from app.db_schema import projects
from app.modules import breakdown_review as br
from app.processes import approvals, proposals, runtime
from tests import test_breakdown_review_integration as rv
from tests import test_breakdown_review_reads_integration as rr
from tests import test_breakdown_tree_integration as bt
from tests.test_breakdown_generation_integration import fake  # noqa: F401
from tests.test_documents_integration import member
from tests.test_requirements_intake_integration import drain

pytestmark = pytest.mark.integration
env, selected = bt.env, bt.selected


def decide(e, review, decision, headers, key=None, **body):
    payload = {
        "decision": decision,
        "submission": review["submission"],
        "proposal_version": review["proposal_version"],
        "proposal_sha256": review["proposal_sha256"],
    } | body
    h = headers | {"Idempotency-Key": key or str(uuid.uuid4())}
    return e.client.post(f"{bt.base(e)}/reviews/{review['id']}/decision", json=payload, headers=h)


def approved(e):
    """INPROOM-49's check, as the project admin."""
    with tenant_session(e.tenant) as conn:
        project = dict(
            conn.execute(select(projects).where(projects.c.id == uuid.UUID(e.pid))).mappings().one()
        )
        actor = runtime.Actor(
            Principal(user_id="owner", tenant_id=e.tenant, roles=frozenset({"tenant_admin"}))
        )
        return br.approved(conn, actor, project)


def stale_reasons(e):
    from app.api_errors import ApiError

    with pytest.raises(ApiError) as caught:
        approved(e)
    assert caught.value.code == "APPROVAL_STALE"
    return caught.value.extra["reasons"]


def denied(e):
    return e.q(
        "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND outcome='DENIED' "
        "AND action IN ('breakdown.review.decide','project.requirements.approve','approval.require')"
    )


def submitted(e):
    epic, story = rv.ready(e)
    dev = member(e, "dave", "developer")
    po = member(e, "paula", "product_owner")
    r = rv.submit(e, dev)
    assert r.status_code == 201, r.text
    return epic, story, dev, po, r.json()


def test_a_product_owner_accepts_and_an_edit_after_approval_makes_it_stale(selected):
    e = selected
    epic, _, dev, po, review = submitted(e)
    key = str(uuid.uuid4())
    ok = decide(e, review, "accept", po, key=key)
    assert ok.status_code == 200, ok.text
    assert decide(e, review, "accept", po, key=key).json() == ok.json()  # a retry answers the same
    body = ok.json()
    assert body["status"] == "approved" and body["versions"][0]["status"] == "approved"
    assert body["versions"][0]["approvals"] == ["paula"]
    assert e.q("SELECT count(*) FROM process_votes WHERE tenant_id=:t") == 1
    assert approved(e)["proposal"]["sha256"] == review["proposal_sha256"]
    again = decide(e, review, "accept", po)
    assert (again.status_code, again.json()["code"]) == (409, "REVIEW_SETTLED")
    # editing the approved tree: the approval no longer counts, here and for INPROOM-49
    epic = next(n for n in bt.tree(e)["nodes"] if n["id"] == epic["id"])
    assert bt.edit(e, epic["id"], epic["version"], title="Sign-in v2").status_code == 200
    read = rr.detail(e, review["id"]).json()["versions"][0]
    assert read["status"] == "stale"
    assert read["reasons"] == [
        "approval stale: the tree changed after this version was submitted: submit it again"
    ]
    assert stale_reasons(e) == ["the tree changed after this version was submitted: submit it again"]
    assert (
        e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='breakdown.review.decided'") == 1
    )
    assert bt.jira_writes(e) == []


def test_request_changes_reopens_the_tree_and_the_next_version_shows_exactly_the_edits(selected):
    e = selected
    epic, story, dev, po, review = submitted(e)
    no_note = decide(e, review, "request_changes", po)
    assert (no_note.status_code, no_note.json()["code"]) == (422, "NOTE_REQUIRED")
    unknown = decide(e, review, "request_changes", po, note="x", comments=[{"ref": "NOPE", "text": "?"}])
    assert (unknown.status_code, unknown.json()["code"]) == (422, "COMMENT_REF_UNKNOWN")
    r = decide(
        e,
        review,
        "request_changes",
        po,
        note="Split the story",
        comments=[{"ref": story["ref"], "text": "Too big"}],
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "changes_requested"
    assert [(c["ref"], c["text"], c["submission"]) for c in r.json()["comments"]] == [
        (story["ref"], "Too big", 1)
    ]
    # the tree is editable again: change one node only, then resubmit
    story = next(n for n in bt.tree(e)["nodes"] if n["id"] == story["id"])
    assert bt.edit(e, story["id"], story["version"], title="SSO login").status_code == 200
    v2 = rv.submit(e, dev)
    assert v2.status_code == 201, v2.text
    v2 = v2.json()
    assert (v2["id"], v2["submission"], v2["status"]) == (review["id"], 2, "in_review")
    d = rr.detail(e, review["id"]).json()
    prev = d["diff_since_previous"]
    assert prev["previous_submission"] == 1
    assert prev["counts"] == {"added": 0, "removed": 0, "changed": 1, "unchanged": 2, "withheld": 0}
    assert [i["ref"] for i in prev["items"] if i["state"] == "changed"] == [story["ref"]]
    # deciding the old version is refused; the new one is accepted; the old rejection stays
    old = decide(e, review, "accept", po)
    assert (old.status_code, old.json()["code"]) == (409, "APPROVAL_STALE")
    ok = decide(e, v2, "accept", po)
    assert ok.status_code == 200, ok.text
    assert [(v["submission"], v["status"]) for v in ok.json()["versions"]] == [
        (1, "rejected"),
        (2, "approved"),
    ]
    assert approved(e)["review"]["submission"] == 2


def test_reject_closes_the_review_and_a_new_submission_is_a_new_review(selected):
    e = selected
    epic, _, dev, po, review = submitted(e)
    r = decide(e, review, "reject", po, note="Out of scope")
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert e.q("SELECT status FROM process_instances WHERE id=:i", i=review["instance_id"]) == "cancelled"
    assert bt.add(e, "epic", title="Billing").status_code == 201  # editable again
    fresh = rv.submit(e, dev)
    assert fresh.status_code == 201 and fresh.json()["id"] != review["id"]
    assert stale_reasons(e) == ["the breakdown has no approved review"]


def test_only_other_approvers_decide_and_every_denial_is_audited(selected):
    e = selected
    rv.ready(e)
    po = member(e, "paula", "product_owner")
    review = rv.submit(e, po).json()  # a product owner submits ...
    before = denied(e)
    own = decide(e, review, "accept", po)  # ... and cannot approve it
    assert (own.status_code, own.json()["code"]) == (403, "SELF_APPROVAL_FORBIDDEN")
    for role in ("developer", "tech_lead", "viewer"):
        r = decide(e, review, "accept", member(e, f"u-{role}", role))
        assert r.status_code == 403, (role, r.text)
    assert denied(e) >= before + 4
    admin = member(e, "ada", "project_admin")
    assert decide(e, review, "accept", admin).status_code == 200


def test_a_blocked_plan_or_a_superseded_version_is_refused(selected):
    e = selected
    _, _, dev, po, review = submitted(e)
    bt.write_mode(e, "read_only")
    blocked = decide(e, review, "accept", po)
    assert (blocked.status_code, blocked.json()["code"]) == (409, "REVIEW_OUTDATED")
    assert "PROJECT_READ_ONLY" in blocked.json()["reasons"][0]
    bt.write_mode(e, "draft_only")
    other = decide(e, review | {"proposal_sha256": "0" * 64}, "accept", po)
    assert (other.status_code, other.json()["code"]) == (409, "APPROVAL_STALE")
    assert other.json()["current_sha256"] == review["proposal_sha256"]
    assert e.q("SELECT count(*) FROM process_votes WHERE tenant_id=:t") == 0


def test_a_decision_on_an_earlier_submission_never_decides_an_unchanged_resubmission(selected):
    """INPROOM-327: versions restart at each stage entry, so an unchanged resubmission has the same version
    and hash as the submission before it. Only its number tells them apart, and the decision must name it."""
    e = selected
    _, _, dev, po, first = submitted(e)
    assert decide(e, first, "request_changes", po, note="Look again").status_code == 200
    second = rv.submit(e, dev).json()
    assert second["submission"] == 2
    assert (second["proposal_version"], second["proposal_sha256"]) == (
        first["proposal_version"],
        first["proposal_sha256"],
    )
    stale = decide(e, first, "accept", po)
    assert (stale.status_code, stale.json()["code"]) == (409, "APPROVAL_STALE")
    assert stale.json()["current_submission"] == 2
    assert e.q("SELECT status FROM breakdown_reviews WHERE id=:r", r=first["id"]) == "in_review"
    assert e.q("SELECT count(*) FROM process_votes WHERE tenant_id=:t AND decision='approve'") == 0
    missing = decide(e, second | {"submission": None}, "accept", po)
    assert missing.status_code == 422
    ok = decide(e, second, "accept", po)
    assert (ok.status_code, ok.json()["status"]) == (200, "approved")


def test_a_newer_review_replaces_an_older_approval_whatever_its_outcome(selected):
    """INPROOM-328: once a newer review of the tree exists, the older approval never counts again, while the
    newer one waits and after it is rejected. Only the newer review's own acceptance does."""
    e = selected
    _, _, dev, po, first = submitted(e)
    assert decide(e, first, "accept", po).status_code == 200
    assert approved(e)["review"]["id"] == uuid.UUID(first["id"])
    second = rv.submit(e, dev)  # unchanged content, but the approved review is closed: a new review
    assert second.status_code == 201 and second.json()["id"] != first["id"]
    second = second.json()
    before = denied(e)
    with pytest.raises(ApiError) as caught:
        approved(e)
    assert caught.value.code == "APPROVAL_STALE"
    assert caught.value.extra["approval_status"] == "superseded"
    assert caught.value.extra["review_id"] == second["id"]
    assert denied(e) == before + 1
    old = e.client.get(f"{bt.base(e)}/reviews/{first['id']}", headers=e.h()).json()
    assert old["versions"][-1]["status"] == "stale"
    assert "a newer review of the breakdown (in review) replaces it" in old["versions"][-1]["reasons"][0]
    assert decide(e, second, "reject", po, note="Not now").status_code == 200
    assert "the newest review of the breakdown is rejected" in stale_reasons(e)[0]  # no fall back
    third = rv.submit(e, dev).json()
    assert decide(e, third, "accept", po).status_code == 200
    assert approved(e)["review"]["id"] == uuid.UUID(third["id"])


def test_expiry_and_a_lost_role_make_an_approval_stale(selected, monkeypatch):
    e = selected
    _, _, dev, po, review = submitted(e)
    assert decide(e, review, "accept", po).status_code == 200
    later = approvals.now() + timedelta(days=8)
    monkeypatch.setattr(approvals, "now", lambda: later)
    assert any("expired" in r for r in stale_reasons(e))
    monkeypatch.undo()
    member(e, "paula", "viewer")
    assert any("may no longer decide" in r for r in stale_reasons(e))
    assert rr.detail(e, review["id"]).json()["versions"][0]["status"] == "stale"


def test_a_hidden_source_makes_an_approval_stale(selected, fake):  # noqa: F811
    e = selected
    rr.generated(e, [("plan.md", b"# Plan\n\nInvoices are kept for seven years.")])
    dev = member(e, "dave", "developer")
    po = member(e, "paula", "product_owner")
    review = rv.submit(e, dev).json()
    assert decide(e, review, "accept", po).status_code == 200
    external = e.q(
        "SELECT external_id FROM source_objects WHERE tenant_id=:t AND source_kind='upload' "
        "AND title='plan.md'"
    )
    assert e.client.delete(f"/v1/projects/{e.pid}/documents/{external}", headers=e.h()).status_code == 204
    reasons = stale_reasons(e)
    assert any("no longer visible" in r or "changed" in r for r in reasons), reasons


def test_the_cited_revision_is_pinned_and_a_replaced_document_refuses_the_submission(selected, fake):  # noqa: F811
    """INPROOM-329: the proposal pins the revision the cited requirements were written from, not the
    document's current one. A replaced document makes the approval stale, and a submission after it is
    refused."""
    e = selected
    rr.generated(e, [("spec.md", b"# Spec\n\nRetention is seven years.")])
    dev = member(e, "dave", "developer")
    po = member(e, "paula", "product_owner")
    review = rv.submit(e, dev).json()
    pinned = (
        "SELECT r.seq FROM process_proposals p, jsonb_array_elements(p.sources) s "
        "JOIN source_revisions r ON r.id=(s->>'revision_id')::uuid WHERE p.instance_id=:i"
    )
    assert e.q(pinned, i=review["instance_id"]) == 1
    doc = e.q("SELECT external_id FROM source_objects WHERE tenant_id=:t AND source_kind='upload'")
    replaced = e.client.put(
        f"/v1/projects/{e.pid}/documents/{doc}",
        files={"file": ("spec.md", b"# Spec\n\nRetention is thirty days.")},
        headers=e.h(**{"If-Match": '"1"'}),
    )
    assert replaced.status_code == 200, replaced.text
    drain(e)
    stale = decide(e, review, "accept", po)
    assert (stale.status_code, stale.json()["code"]) == (409, "APPROVAL_STALE")
    assert any("changed" in r for r in stale.json()["reasons"]), stale.json()
    again = rv.submit(e, dev)
    assert (again.status_code, again.json()["code"]) == (409, "SOURCE_CHANGED")
    assert again.json()["sources"] == [{"document_id": doc, "title": "spec.md", "seq": 1, "current_seq": 2}]
    assert "spec.md (cited revision 1, now revision 2)" in again.json()["detail"]
    # The pin is the cited revision even when the document moved on, and only the object's own revision.
    obj = e.q("SELECT id FROM source_objects WHERE tenant_id=:t AND source_kind='upload'")
    first, second = (
        e.q("SELECT id FROM source_revisions WHERE object_id=:o AND seq=:n", o=obj, n=n) for n in (1, 2)
    )
    with tenant_session(e.tenant) as conn:
        pins = proposals.pin_at(conn, uuid.UUID(e.pid), [(obj, first)])
        assert pins == [{"object_id": str(obj), "revision_id": str(first)}] and first != second
        with pytest.raises(ApiError) as caught:
            proposals.pin_at(conn, uuid.UUID(e.pid), [(uuid.uuid4(), first)])
        assert caught.value.status == 422
