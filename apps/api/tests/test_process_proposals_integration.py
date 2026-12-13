"""INPROOM-285 (story INPROOM-43 AC 1, 4, 5): proposals are immutable versions with their sources pinned to
exact revisions and a SHA-256 of their content. Only the proposer of the stage or a project admin submits."""

import threading
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from app.db import tenant_session
from app.processes import proposals
from tests import test_confluence_sources_integration as conf
from tests.test_documents_integration import member
from tests.test_model_api_integration import e  # noqa: F401 - fixture: one uploaded, indexed document
from tests.test_process_definitions_integration import publish, source
from tests.test_process_pins_integration import put

pytestmark = pytest.mark.integration
env = conf.env


def post(x, path, body, headers=None):
    return x.client.post(path, json=body, headers=(headers or x.h()) | {"Idempotency-Key": uuid.uuid4().hex})


@pytest.fixture
def at_check(e):  # noqa: F811
    """acme-delivery at its approval stage `check` (plan scope, 2 approvers); `dev` ended `work`."""
    assert publish(e, source()).status_code == 201
    assert put(e, processes={"sdlc": 1, "stlc": 1, "acme-delivery": 1}).status_code == 200
    base = f"/v1/projects/{e.pid}/process-instances"
    started = post(e, base, {"process": "acme-delivery", "title": "Login"})
    assert started.status_code == 201, started.text
    e.base = f"{base}/{started.json()['id']}"
    e.dev = member(e, "dev", "developer")
    assert (
        post(
            e, e.base + "/evidence", {"kind": "document", "ref": "spec", "expected_entry": 1}, e.dev
        ).status_code
        == 200
    )
    assert (
        post(e, e.base + "/events", {"outcome": "done", "expected_entry": 1}, e.dev).json()["stage"]
        == "check"
    )
    e.doc = e.q("SELECT id FROM source_objects WHERE tenant_id=:t AND title LIKE 'adr-1%'")
    e.rev = e.q("SELECT current_revision_id FROM source_objects WHERE id=:i", i=e.doc)
    return e


def propose(x, headers=None, **changes):
    body = {"summary": "Plan v1", "body": {"steps": ["a", "b"]}, "sources": [str(x.doc)], "expected_entry": 2}
    return post(x, x.base + "/proposals", body | changes, headers or x.dev)


def test_the_proposer_submits_immutable_versions_pinned_to_revisions(at_check):
    x = at_check
    first = propose(x)
    assert first.status_code == 201, first.text
    v1 = first.json()
    assert (v1["version"], v1["stage"], v1["entry"], v1["proposer"]) == (1, "check", 2, "dev")
    assert v1["sources"] == [{"object_id": str(x.doc), "revision_id": str(x.rev)}]
    assert v1["sha256"] == proposals.digest("Plan v1", {"steps": ["a", "b"]}, None, v1["sources"])
    same = propose(x, body={"steps": ["a", "b"]})  # the same content under a new key: no new version
    assert (same.status_code, same.json()) == (200, v1)
    v2 = propose(x, body={"steps": ["a", "b", "c"]}, target={"jira": "ACME"})
    assert (v2.status_code, v2.json()["version"]) == (201, 2)
    assert v2.json()["sha256"] != v1["sha256"]
    listed = x.client.get(x.base + "/proposals", headers=x.h()).json()
    assert [p["version"] for p in listed] == [1, 2]
    one = x.client.get(x.base + "/proposals/1", headers=x.h()).json()
    assert (one | {"approval": None}) == (v1 | {"approval": None})
    assert one["approval"]["status"] == "superseded"  # v2 exists
    missing = x.client.get(x.base + "/proposals/9", headers=x.h())
    assert (missing.status_code, missing.json()["code"]) == (404, "PROPOSAL_NOT_FOUND")
    audited = "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='process.proposed'"
    assert x.q(audited) == 2
    for statement in ("UPDATE process_proposals SET summary='x'", "DELETE FROM process_proposals"):
        with pytest.raises(ProgrammingError, match="permission denied"), tenant_session(x.tenant) as conn:
            conn.execute(text(statement))


def test_only_the_proposer_or_an_admin_submits_and_every_source_must_be_visible(at_check, owner_engine):
    x = at_check
    tl = member(x, "tl", "tech_lead")  # an approver of the scope, not the proposer
    denied = propose(x, tl)
    assert (denied.status_code, denied.json()["code"]) == (403, "PROPOSAL_NOT_ALLOWED")
    assert x.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='process.propose'") == 1
    unknown = propose(x, sources=[str(x.doc), str(uuid.uuid4())])
    assert (unknown.status_code, unknown.json()["code"]) == (422, "PROPOSAL_INVALID")
    assert [er["path"] for er in unknown.json()["errors"]] == ["sources[1]"]
    big = propose(x, body={"blob": "x" * (proposals.MAX_BODY_BYTES + 1)})
    assert (big.status_code, big.json()["errors"][0]["path"]) == (422, "body")
    stale = propose(x, expected_entry=1)
    assert (stale.status_code, stale.json()["code"]) == (409, "PROCESS_STATE_CHANGED")
    with owner_engine.begin() as c:  # the document is withheld from the project
        c.execute(text("UPDATE source_objects SET status='RESTRICTED' WHERE id=:i"), {"i": x.doc})
    withheld = propose(x)
    assert (withheld.status_code, withheld.json()["errors"][0]["path"]) == (422, "sources[0]")
    assert propose(x, x.h(), sources=[]).status_code == 201  # a project admin, without sources
    assert x.q("SELECT count(*) FROM process_proposals WHERE tenant_id=:t") == 1


def test_a_proposal_goes_only_to_an_approval_stage(e):  # noqa: F811
    assert publish(e, source()).status_code == 201
    assert put(e, processes={"sdlc": 1, "stlc": 1, "acme-delivery": 1}).status_code == 200
    iid = post(
        e, f"/v1/projects/{e.pid}/process-instances", {"process": "acme-delivery", "title": "t"}
    ).json()
    body = {"summary": "s", "body": {}, "expected_entry": 1}
    r = post(e, f"/v1/projects/{e.pid}/process-instances/{iid['id']}/proposals", body)
    assert (r.status_code, r.json()["code"]) == (409, "PROCESS_OUTCOME_INVALID")


def test_concurrent_submissions_get_consecutive_versions(at_check):
    x = at_check
    codes = []

    def submit(n):
        codes.append(propose(x, body={"n": n}).status_code)

    threads = [threading.Thread(target=submit, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert codes == [201] * 4
    assert [p["version"] for p in x.client.get(x.base + "/proposals", headers=x.h()).json()] == [1, 2, 3, 4]


@pytest.mark.parametrize("field", ["body", "target"])
def test_numbers_keep_their_hash_through_storage(at_check, field):
    """INPROOM-288: JSONB rewrites numbers (1e20 becomes 100000000000000000000). The hash covers what is
    stored, so the row hashes to its record, replays stay stable and the version can be approved."""
    from tests.test_process_approvals_integration import leads, vote

    x = at_check
    value = {"amount": 1e20, "small": 1e-7, "ratio": 1.5, "big": 12345678901234567890, "list": [2e3, -0.0]}
    first = propose(x, **{field: value})
    assert first.status_code == 201, first.text
    p = first.json()
    assert p["sha256"] == proposals.digest(p["summary"], p["body"], p["target"], p["sources"])
    assert p["approval"]["status"] == "pending"
    again = propose(x, **{field: value})
    assert (again.status_code, again.json()["version"]) == (200, 1)
    same = propose(x, **{field: p[field]})  # the stored form is the same content
    assert (same.status_code, same.json()["version"]) == (200, 1)
    tl, tl2 = leads(x)
    assert vote(x, tl, p).status_code == 200
    assert vote(x, tl2, p).json()["stage"] == "finished"


@pytest.mark.parametrize(
    ("changes", "path"),
    [
        ({"summary": "before\x00after"}, "summary"),
        ({"body": {"draft": {"text": ["ok", "before\x00after"]}}}, "body.draft.text[1]"),
        ({"body": {"bad\x00key": 1}}, "body"),
        ({"target": {"page": "before\x00after"}}, "target.page"),
    ],
)
def test_content_postgresql_cannot_store_is_refused_with_its_path(at_check, changes, path):
    """INPROOM-290: a NUL character anywhere is a 422 with its path, not a 500; nothing is stored, and a
    corrected proposal is accepted afterwards."""
    x = at_check
    r = propose(x, **changes)
    assert (r.status_code, r.json()["code"]) == (422, "PROPOSAL_INVALID"), r.text
    assert path in [err["path"] for err in r.json()["errors"]]
    assert x.q("SELECT count(*) FROM process_proposals WHERE tenant_id=:t") == 0
    sql = "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='process.proposed'"
    assert x.q(sql) == 0
    fixed = propose(x, summary="Plan: café ✓ 日本", body={"draft": "naïve — ok"})
    assert fixed.status_code == 201 and fixed.json()["summary"] == "Plan: café ✓ 日本"


def test_a_number_too_large_to_be_finite_is_refused(at_check):
    x = at_check
    raw = b'{"summary": "s", "body": {"amount": 1e400}, "sources": [], "expected_entry": 2}'
    headers = x.dev | {"Idempotency-Key": uuid.uuid4().hex, "Content-Type": "application/json"}
    r = x.client.post(x.base + "/proposals", content=raw, headers=headers)
    assert (r.status_code, r.json()["code"]) == (422, "PROPOSAL_INVALID"), r.text
    assert r.json()["errors"] == [{"path": "body.amount", "message": "must be a finite number"}]
