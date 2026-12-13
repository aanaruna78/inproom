"""INPROOM-286 (story INPROOM-43 AC 1, 2, 4): an approval applies to the exact proposal version the approver
reviewed, and counts only while it is fresh. A changed or outdated proposal needs fresh approval."""

import uuid

import pytest
from sqlalchemy import text

from app.db import tenant_session
from app.processes import approvals, proposals, runtime
from tests import test_confluence_sources_integration as conf
from tests.test_documents_integration import member
from tests.test_model_api_integration import e  # noqa: F401 - fixture
from tests.test_process_proposals_integration import at_check, post, propose  # noqa: F401 - fixture

pytestmark = pytest.mark.integration
env = conf.env


def vote(x, who, p, decision="approve", entry=2):
    body = {"decision": decision, "expected_entry": entry, "proposal_version": p["version"]}
    return post(x, x.base + "/votes", body | {"proposal_sha256": p["sha256"]}, who)


def status(x, version):
    return x.client.get(f"{x.base}/proposals/{version}", headers=x.h()).json()["approval"]


def leads(x):
    return member(x, "tl", "tech_lead"), member(x, "tl2", "tech_lead")


def new_revision(x):
    """The proposal's source document gets revision 2."""
    doc = x.q("SELECT external_id FROM source_objects WHERE id=:i", i=x.doc)
    url = f"/v1/projects/{x.pid}/documents/{doc}"
    files = {"file": ("adr-1.md", b"# ADR-1 Queues\n\nWe now use the queue named osprey.")}
    r = x.client.put(url, files=files, headers=x.h(**{"If-Match": '"1"'}))
    assert r.status_code == 200 and r.json()["seq"] == 2, r.text


def test_approvals_of_an_older_version_do_not_count(at_check):  # noqa: F811
    x = at_check
    tl, tl2 = leads(x)
    v1 = propose(x).json()
    assert vote(x, tl, v1).json()["stage"] == "check"  # one of two
    v2 = propose(x, body={"steps": ["a", "b", "c"]}).json()
    old = vote(x, tl2, v1)
    assert (old.status_code, old.json()["code"]) == (409, "PROPOSAL_CHANGED")
    assert (old.json()["current_version"], old.json()["current_sha256"]) == (2, v2["sha256"])
    forged = vote(x, tl2, v2 | {"sha256": "0" * 64})
    assert forged.json()["code"] == "PROPOSAL_CHANGED"
    assert status(x, 1)["status"] == "superseded"
    assert vote(x, tl2, v2).json()["stage"] == "check"  # tl's approval was of v1: one fresh of two
    assert status(x, 2) | {"votes": None} == {
        "status": "pending",
        "reasons": ["1 of 2 approvals"],
        "approvals": ["tl2"],
        "needed": 2,
        "votes": None,
    }
    done = vote(x, tl, v2)
    assert (done.json()["stage"], done.json()["status"]) == ("finished", "completed")
    detail = x.client.get(x.base, headers=x.h()).json()
    moved = [s for s in detail["steps"] if s["outcome"] == "approved"][0]
    assert moved["detail"] == {"proposal": 2, "sha256": v2["sha256"], "approvers": ["tl2", "tl"]}


def test_a_changed_or_withheld_source_makes_the_version_stale_until_resubmitted(at_check, owner_engine):  # noqa: F811
    x = at_check
    tl, tl2 = leads(x)
    v1 = propose(x).json()
    assert vote(x, tl, v1).status_code == 200
    new_revision(x)
    stale = vote(x, tl2, v1)
    assert (stale.status_code, stale.json()["code"]) == (409, "PROPOSAL_STALE")
    assert stale.json()["reasons"] == [f"source {x.doc} changed after revision {x.rev}"]
    assert status(x, 1)["status"] == "stale"
    v2 = propose(x).json()  # the same content, resubmitted: it pins the new revision, so it is a new version
    assert v2["version"] == 2 and v2["sources"][0]["revision_id"] != str(x.rev)
    assert vote(x, tl, v2).status_code == 200
    with owner_engine.begin() as c:  # now the document is withheld from the project
        c.execute(text("UPDATE source_objects SET status='RESTRICTED' WHERE id=:i"), {"i": x.doc})
    withheld = vote(x, tl2, v2)
    assert withheld.json()["reasons"] == [f"source {x.doc} is no longer visible to the project"]
    assert x.q("SELECT stage FROM process_instances WHERE tenant_id=:t") == "check"


def test_an_expired_approval_does_not_count_and_can_be_given_again(at_check, owner_engine):  # noqa: F811
    x = at_check
    tl, tl2 = leads(x)
    v1 = propose(x).json()
    assert vote(x, tl, v1).status_code == 200
    assert vote(x, tl, v1).json()["code"] == "PROCESS_VOTE_DUPLICATE"  # while it is fresh
    with owner_engine.begin() as c:
        c.execute(text("UPDATE process_votes SET expires_at = now() - interval '1 s' WHERE voter='tl'"))
    assert vote(x, tl2, v1).json()["stage"] == "check"  # tl's approval expired: one fresh of two
    a = status(x, 1)
    assert (a["status"], a["approvals"]) == ("stale", ["tl2"])
    assert a["reasons"] == ["the approval by tl expired"]
    done = vote(x, tl, v1)  # tl reviews the same version again
    assert done.json()["stage"] == "finished"


def test_the_default_expiry_is_seven_days_unless_the_stage_sets_one(at_check):  # noqa: F811
    x = at_check
    tl, _ = leads(x)
    assert vote(x, tl, propose(x).json()).status_code == 200
    days = x.q("SELECT extract(epoch FROM expires_at - at) / 86400 FROM process_votes WHERE tenant_id=:t")
    assert round(float(days), 2) == 7.0


def test_an_approver_who_lost_the_right_no_longer_counts(at_check):  # noqa: F811
    x = at_check
    tl, tl2 = leads(x)
    v1 = propose(x).json()
    assert vote(x, tl, v1).status_code == 200
    r = x.client.put(f"/v1/projects/{x.pid}/members/tl", json={"roles": ["developer"]}, headers=x.h())
    assert r.status_code == 200, r.text
    assert vote(x, tl2, v1).json()["stage"] == "check"
    assert status(x, 1)["reasons"] == ["tl may no longer decide plan approvals"]


def test_require_checks_again_before_the_approval_is_used(at_check):  # noqa: F811
    x = at_check
    tl, tl2 = leads(x)
    v1 = propose(x).json()
    vote(x, tl, v1)
    assert vote(x, tl2, v1).json()["stage"] == "finished"
    actor = runtime.Actor(runtime.Principal(user_id="broker", tenant_id=x.tenant), frozenset())

    def require():
        with tenant_session(x.tenant) as conn:
            row = runtime.load(conn, uuid.UUID(x.pid), uuid.UUID(x.base.rsplit("/", 1)[1]))
            p = proposals.versions(conn, row, entry=2)[0]
            return approvals.require(conn, actor, row, p)

    assert require()["approvers"] == ["tl", "tl2"]  # fresh: a tool may act on it
    new_revision(x)
    with pytest.raises(runtime.ApiError) as caught:
        require()
    assert (caught.value.code, caught.value.extra["approval_status"]) == ("APPROVAL_STALE", "stale")
    assert caught.value.extra["reasons"] == [f"source {x.doc} changed after revision {x.rev}"]
    denied = "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action=:a AND outcome='DENIED'"
    assert x.q(denied, a="approval.require") == 1


def test_a_vote_needs_a_proposal_and_the_submitter_cannot_approve(at_check):  # noqa: F811
    x = at_check
    tl, _ = leads(x)
    none = post(
        x,
        x.base + "/votes",
        {"decision": "approve", "expected_entry": 2, "proposal_version": 1, "proposal_sha256": "0" * 64},
        tl,
    )
    assert (none.status_code, none.json()["code"]) == (409, "PROPOSAL_REQUIRED")
    v1 = propose(x, x.h()).json()  # a project admin submits
    own = vote(x, x.h(), v1)
    assert (own.status_code, own.json()["code"]) == (403, "SELF_APPROVAL_FORBIDDEN")


def test_a_stored_version_changed_behind_the_api_no_longer_counts(at_check, owner_engine):  # noqa: F811
    """The application role cannot change a proposal. If someone with the owner's rights does, the hash no
    longer matches and every approval of that version stops counting."""
    x = at_check
    tl, tl2 = leads(x)
    v1 = propose(x).json()
    assert vote(x, tl, v1).status_code == 200
    with owner_engine.begin() as c:
        edit = "UPDATE process_proposals SET summary='Plan v1 (edited)' WHERE tenant_id=:t"
        c.execute(text(edit), {"t": x.tenant})
    a = status(x, 1)
    assert (a["status"], a["approvals"]) == ("stale", [])
    assert a["reasons"] == ["version 1 no longer matches its SHA-256"]
    r = vote(x, tl2, v1)
    assert (r.status_code, r.json()["code"]) == (409, "PROPOSAL_STALE")
    assert x.q("SELECT stage FROM process_instances WHERE tenant_id=:t") == "check"


def test_an_approved_proposal_stays_readable_by_its_entry_after_the_stage_moves(at_check):  # noqa: F811
    """INPROOM-289: reads default to the current stage entry; `entry` reads an earlier one, so an approved,
    rejected or superseded version stays inspectable with its votes and its freshness now."""
    x = at_check
    tl, tl2 = leads(x)
    rejected = propose(x).json()
    assert vote(x, tl, rejected, decision="reject").json()["stage"] == "work"  # entry 3
    evidence = {"kind": "document", "ref": "spec-2", "expected_entry": 3}
    assert post(x, x.base + "/evidence", evidence, x.dev).status_code == 200
    ended = post(x, x.base + "/events", {"outcome": "done", "expected_entry": 3}, x.dev)
    assert ended.json()["entry"] == 4, ended.text
    approved = propose(x, expected_entry=4, body={"steps": ["a", "b", "c"]}).json()
    assert approved["version"] == 1  # each entry numbers its versions from 1
    assert vote(x, tl, approved, entry=4).status_code == 200
    assert vote(x, tl2, approved, entry=4).json()["stage"] == "finished"

    def read(path, **params):
        return x.client.get(x.base + path, params=params, headers=x.h())

    assert read("/proposals").json() == []  # the current entry (finished) has none
    assert read("/proposals/1").json()["code"] == "PROPOSAL_NOT_FOUND"
    two, four = read("/proposals/1", entry=2).json(), read("/proposals/1", entry=4).json()
    assert (two["sha256"], two["approval"]["status"]) == (rejected["sha256"], "rejected")
    assert (four["sha256"], four["approval"]["status"]) == (approved["sha256"], "approved")
    assert four["approval"]["approvals"] == ["tl", "tl2"] and len(four["approval"]["votes"]) == 2
    assert [p["version"] for p in read("/proposals", entry=4).json()] == [1]
    new_revision(x)
    later = read("/proposals/1", entry=4).json()["approval"]
    assert later["status"] == "stale"
    assert later["reasons"] == [f"source {x.doc} changed after revision {x.rev}"]
    assert read("/proposals/1", entry=9).status_code == 404


def test_text_postgresql_cannot_store_is_a_422_not_a_500(at_check):  # noqa: F811
    """INPROOM-290, for every process instance input: a NUL character or a non-finite number is refused
    before anything is written."""
    x = at_check
    x.client._transport.raise_server_exceptions = False
    try:
        nul = "a\x00b"
        p = propose(x).json()
        tl, _ = leads(x)
        base = f"/v1/projects/{x.pid}/process-instances"
        ballot = {"decision": "approve", "expected_entry": 2, "proposal_version": 1, "comment": nul}
        cases = [
            (x.base + "/votes", ballot | {"proposal_sha256": p["sha256"]}, tl),
            (x.base + "/hold", {"reason": nul}, x.h()),
            (base, {"process": "acme-delivery", "title": nul}, x.h()),
            (base, {"process": "acme-delivery", "title": "t", "inputs": {"research": {"q": nul}}}, x.h()),
            (x.base + "/evidence", {"kind": "document", "ref": nul, "expected_entry": 2}, x.dev),
        ]
        for path, body, headers in cases:
            r = post(x, path, body, headers)
            assert r.status_code == 422, (path, r.status_code, r.text)
        raw = b'{"process": "acme-delivery", "title": "t", "inputs": {"research": {"n": 1e400}}}'
        headers = x.h() | {"Idempotency-Key": uuid.uuid4().hex, "Content-Type": "application/json"}
        assert x.client.post(base, content=raw, headers=headers).status_code == 422
    finally:
        x.client._transport.raise_server_exceptions = True
    assert x.q("SELECT count(*) FROM process_votes WHERE tenant_id=:t") == 0
    assert x.q("SELECT count(*) FROM process_instances WHERE tenant_id=:t") == 1
    assert x.q("SELECT status FROM process_instances WHERE tenant_id=:t") == "active"


def test_a_migration_never_approves_an_earlier_entrys_proposal(at_check):  # noqa: F811
    """INPROOM-291: a proposal is assessed against the approval policy of the definition version it was
    submitted under. Migrating to a version with a lower quorum leaves a one-of-two proposal pending, and
    `require` refuses it; the new entry needs its own proposal and approvals."""
    import yaml

    from tests.test_process_definitions_integration import publish, v2
    from tests.test_process_pins_integration import put

    x = at_check
    tl, tl2 = leads(x)
    old = propose(x).json()
    assert vote(x, tl, old).json()["stage"] == "check"  # one of two
    newer = yaml.safe_load(v2())
    next(s for s in newer["stages"] if s["id"] == "check")["approval"]["approvers"] = 1
    assert publish(x, yaml.safe_dump(newer)).status_code == 201
    assert put(x, processes={"sdlc": 1, "stlc": 1, "acme-delivery": 2}).status_code == 200
    iid = x.base.rsplit("/", 1)[1]
    everything = {"process": "acme-delivery", "all": True}
    migrated = post(x, f"/v1/projects/{x.pid}/process-instances/migrate", everything)
    assert [(m["id"], m["result"], m["stage"]) for m in migrated.json()] == [(iid, "migrated", "check")]

    before = x.client.get(x.base + "/proposals/1", params={"entry": 2}, headers=x.h()).json()
    assert before["process_version"] == 1
    a = before["approval"]
    assert (a["status"], a["needed"], a["approvals"]) == ("pending", 2, ["tl"])
    actor = runtime.Actor(runtime.Principal(user_id="broker", tenant_id=x.tenant), frozenset())
    with tenant_session(x.tenant) as conn, pytest.raises(runtime.ApiError) as caught:
        row = runtime.load(conn, uuid.UUID(x.pid), uuid.UUID(iid))
        approvals.require(conn, actor, row, proposals.get(conn, row, 1, entry=2))
    assert (caught.value.code, caught.value.extra["approval_status"]) == ("APPROVAL_STALE", "pending")

    assert x.client.get(x.base + "/proposals", headers=x.h()).json() == []  # entry 3 has none
    assert vote(x, tl2, old, entry=3).json()["code"] == "PROPOSAL_REQUIRED"
    fresh = propose(x, expected_entry=3).json()  # the proposer carries over the migration
    assert (fresh["entry"], fresh["version"], fresh["process_version"]) == (3, 1, 2)
    done = vote(x, tl2, fresh, entry=3)
    assert done.json()["stage"] == "finished", done.text  # v2 needs one approval
    assert (
        x.client.get(x.base + "/proposals/1", params={"entry": 2}, headers=x.h()).json()["approval"]["status"]
        == "pending"
    )
