"""INPROOM-326 (story INPROOM-48 AC 8): races and retries never duplicate a submission version or a counted
vote, and a review whose time runs out leaves a recoverable state: the tree unlocks and the next submission is
the next version."""

import uuid

import pytest
from sqlalchemy import select

from app.db import tenant_session
from app.db_schema import process_instances
from app.processes import engine, runtime
from tests import test_breakdown_review_decisions_integration as dc
from tests import test_breakdown_review_integration as rv
from tests import test_breakdown_review_reads_integration as rr
from tests import test_breakdown_tree_integration as bt
from tests.test_documents_integration import member
from tests.test_process_approval_races_integration import together

pytestmark = pytest.mark.integration
env, selected = bt.env, bt.selected


def count(e, table):
    return e.q(f"SELECT count(*) FROM {table} WHERE tenant_id=:t")


def test_two_first_submissions_at_once_make_one_review_and_one_version(selected):
    e = selected
    rv.ready(e)
    dev = member(e, "dave", "developer")
    a, b = together(lambda: rv.submit(e, dev), lambda: rv.submit(e, dev))
    assert sorted((a.status_code, b.status_code)) == [200, 201], (a.text, b.text)
    assert a.json()["id"] == b.json()["id"] and a.json()["proposal_sha256"] == b.json()["proposal_sha256"]
    assert (count(e, "breakdown_reviews"), count(e, "process_proposals"), count(e, "process_instances")) == (
        1,
        1,
        1,
    )


def test_two_approvers_deciding_at_once_settle_it_once(selected):
    e = selected
    _, _, dev, po, review = dc.submitted(e)
    admin = member(e, "ada", "project_admin")
    a, b = together(
        lambda: dc.decide(e, review, "accept", po),
        lambda: dc.decide(e, review, "request_changes", admin, note="Not yet"),
    )
    codes = sorted((a.status_code, b.status_code))
    assert codes == [200, 409], (a.text, b.text)
    loser = a if a.status_code == 409 else b
    assert loser.json()["code"] == "REVIEW_SETTLED"
    assert count(e, "process_votes") == 1
    assert (
        e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='breakdown.review.decided'") == 1
    )


def test_a_retried_decision_answers_the_same_and_a_reused_key_with_other_content_is_refused(selected):
    e = selected
    _, story, dev, po, review = dc.submitted(e)
    key = str(uuid.uuid4())
    first = dc.decide(e, review, "request_changes", po, key=key, note="Split it")
    again = dc.decide(e, review, "request_changes", po, key=key, note="Split it")
    assert first.status_code == again.status_code == 200 and first.json() == again.json()
    other = dc.decide(e, review, "request_changes", po, key=key, note="Something else")
    assert other.status_code in (409, 422), other.text
    assert count(e, "process_votes") == 1


def test_a_review_whose_time_runs_out_unlocks_the_tree_and_resubmits_as_the_next_version(selected):
    e = selected
    epic, _, dev, po, review = dc.submitted(e)
    with tenant_session(e.tenant) as conn:  # what the process worker does when the review stage is due
        row = runtime.load(conn, uuid.UUID(e.pid), uuid.UUID(review["instance_id"]), lock=True)
        d = runtime.definition_of(conn, row)
        runtime.move(conn, runtime.system_actor(e.tenant), row, d, engine.Event("timeout", system=True))
        stage = conn.execute(
            select(process_instances.c.stage).where(process_instances.c.id == row["id"])
        ).scalar_one()
    assert stage == "prepare"
    assert rr.reviews(e).json()[0]["awaiting_decision"] is False
    late = dc.decide(e, review, "accept", po)
    assert (late.status_code, late.json()["code"]) == (409, "REVIEW_SETTLED")
    assert "ran out" in late.json()["detail"]
    epic = next(n for n in bt.tree(e)["nodes"] if n["id"] == epic["id"])
    assert bt.edit(e, epic["id"], epic["version"], title="Sign-in again").status_code == 200
    again = rv.submit(e, dev)
    assert again.status_code == 201, again.text
    assert (again.json()["id"], again.json()["submission"]) == (review["id"], 2)
    versions = rr.detail(e, review["id"]).json()["versions"]
    assert [(v["submission"], v["status"]) for v in versions] == [(1, "superseded"), (2, "pending")]
    assert dc.decide(e, again.json(), "accept", po).status_code == 200
