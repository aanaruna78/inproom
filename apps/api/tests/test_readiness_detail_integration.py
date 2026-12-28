"""INPROOM-357 (story INPROOM-52 AC 3, 4, 5, 6): one story's readiness, its override, and what changed since.

The detail of a story with its findings, citations and dependencies; stale after the story changes and after
a cited document is replaced; an override by a product owner (a stale hash refused, the override lapsing when
the story changes, set again, withdrawn), refused to a developer and audited; findings and dependencies on
issues withheld since the run shown only as counts; a withheld story not served at all.
"""

import pytest

from tests import test_readiness_integration as ri
from tests import test_readiness_model_integration as rmi
from tests.sync_helpers import due, run_sync
from tests.test_documents_integration import member
from tests.test_readiness_integration import base, execute, sprint, start, work

pytestmark = pytest.mark.integration
env = ri.env
rdy = ri.rdy
fake = rmi.fake
docs = rmi.docs
OWNER = {"RDY-1": "30401", "RDY-4": "30404", "RDY-7": "30407", "RDY-13": "30413"}


def run(e):
    run_id = start(e, sprint_id=sprint(e)).json()["id"]
    work(e)
    return run_id


def detail(e, issue_id, headers=None):
    return e.client.get(f"{base(e)}/stories/{issue_id}", headers=headers or e.h())


def story(e, issue_id):
    r = detail(e, issue_id)
    assert r.status_code == 200, r.text
    return r.json()


def override(e, issue_id, sha, reason="Agreed with the team in refinement", headers=None):
    return e.client.put(
        f"{base(e)}/stories/{issue_id}/override",
        json={"reason": reason, "revision_sha256": sha},
        headers=headers or e.h(),
    )


def withdraw(e, issue_id, headers=None):
    return e.client.delete(f"{base(e)}/stories/{issue_id}/override", headers=headers or e.h())


def change(e, key, **fields):
    """A person edits the issue in Jira, later than every issue of the fixture (its own clock lags behind)."""
    e.jira.edit(key, **fields)
    _, issue = e.jira.find(key)
    issue["fields"]["updated"] = "2026-12-27T10:00:00.000+0000"


def resync(e):
    due(e.tenant)
    out = run_sync({"jira": e.jira.transport()}, e.tenant)
    assert out is not None and out["source_kind"] == "jira", out


def withhold(e, issue_id):
    execute(
        e,
        "UPDATE jira_issue_facts SET withheld = true, key = NULL, issue_type = NULL, parent_key = NULL, "
        "status = NULL, category = NULL, assignee_id = NULL, assignee_name = NULL, points = NULL, "
        "team = NULL, kind = NULL, links = '[]' WHERE issue_id = :i",
        i=issue_id,
    )


def audits(e, action):
    return e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action=:a", a=action)


def test_a_story_reads_with_its_findings_citations_and_dependencies(rdy):
    e = rdy
    run_id = run(e)
    s = story(e, OWNER["RDY-7"])
    assert (s["key"], s["status"], s["effective_status"]) == ("RDY-7", "review", "review")
    assert s["run"]["id"] == run_id and s["run"]["scope"] == "sprint" and s["source_id"] == e.sid
    assert s["revision_sha256"] and s["revision_sha256"] == s["current_revision_sha256"]
    assert s["stale"] == {"story": False, "documents": 0, "any": False}
    assert s["override"] is None and s["hidden"] == {"findings": 0, "dependencies": 0}
    (blocker,) = [f for f in s["findings"] if f["kind"] == "open_blocker"]
    assert blocker["citations"] == [{"type": "issue", "key": "RDY-8", "relation": "is blocked by"}]
    assert [b["key"] for b in s["dependencies"]["blockers"]] == ["RDY-8"]
    assert s["dependencies"]["blockers"][0]["where"] == "later_sprint"
    cycle = story(e, OWNER["RDY-4"])["dependencies"]["cycle"]
    assert sorted(set(cycle["keys"])) == ["RDY-4", "RDY-5", "RDY-6"] and cycle["hidden"] == 0
    assert detail(e, "99999").status_code == 404  # no result for it
    # the newest run's result is the one read
    newer = run(e)
    assert story(e, OWNER["RDY-7"])["run"]["id"] == newer != run_id


def test_a_story_changed_in_jira_reads_stale(rdy):
    e = rdy
    run(e)
    change(e, "RDY-1", summary="Email the invoice, and a copy to the accountant")
    resync(e)
    s = story(e, OWNER["RDY-1"])
    assert s["stale"] == {"story": True, "documents": 0, "any": True}
    assert s["current_revision_sha256"] != s["revision_sha256"]
    listed = {i["key"]: i for i in ri.every(e, s["run"]["id"])[0]}
    assert listed["RDY-1"]["stale"]["story"] is True and listed["RDY-13"]["stale"]["any"] is False


def test_a_replaced_document_makes_the_story_that_cites_it_stale(docs, fake):
    e = docs
    run(e)
    s = story(e, OWNER["RDY-13"])
    (conflict,) = [f for f in s["findings"] if f["kind"] == "conflict"]
    (cited,) = [c for c in conflict["citations"] if c["type"] == "document"]
    assert cited["object_id"] and cited["revision_id"] and s["stale"]["any"] is False
    doc = e.q(
        "SELECT external_id FROM source_objects WHERE tenant_id=:t AND id = CAST(:o AS uuid)",
        o=cited["object_id"],
    )
    r = e.client.put(
        f"/v1/projects/{e.pid}/documents/{doc}",
        files={"file": ("refunds.md", rmi.REFUNDS + b"\n\nRefunds under 10 EUR are now automatic.")},
        headers=e.h(**{"If-Match": '"1"'}),
    )
    assert r.status_code == 200, r.text
    s = story(e, OWNER["RDY-13"])
    assert s["stale"] == {"story": False, "documents": 1, "any": True}


def test_an_override_is_bound_to_the_revision_lapses_on_a_change_and_is_withdrawn(rdy):
    e = rdy
    run(e)
    po = member(e, "pat-po", "product_owner")
    s = story(e, OWNER["RDY-7"])
    sha = s["revision_sha256"]
    assert override(e, OWNER["RDY-7"], "0" * 64, headers=po).json()["code"] == "STORY_CHANGED"
    assert override(e, OWNER["RDY-7"], sha, reason="   ", headers=po).status_code == 422
    r = override(e, OWNER["RDY-7"], sha, headers=po)
    assert r.status_code == 200, r.text
    s = r.json()
    assert (s["status"], s["effective_status"]) == ("review", "ready")
    assert s["override"]["set_by"] == "pat-po" and s["override"]["lapsed"] is False
    assert override(e, OWNER["RDY-7"], sha, headers=po).status_code == 200  # the same again: nothing new
    assert audits(e, "readiness.override.set") == 1
    listed = {i["key"]: i for i in ri.every(e, s["run"]["id"])[0]}
    assert listed["RDY-7"]["effective_status"] == "ready" and listed["RDY-1"]["override"] is None

    change(e, "RDY-7", summary="Needs the ledger export first")
    resync(e)
    s = story(e, OWNER["RDY-7"])
    assert s["override"]["lapsed"] is True and s["effective_status"] == "review"
    assert override(e, OWNER["RDY-7"], sha, headers=po).status_code == 409  # the old hash no longer counts
    r = override(e, OWNER["RDY-7"], s["current_revision_sha256"], reason="Checked again", headers=po)
    assert r.json()["effective_status"] == "ready" and r.json()["override"]["reason"] == "Checked again"
    assert e.q("SELECT count(*) FROM readiness_overrides WHERE tenant_id=:t AND withdrawn_at IS NULL") == 1
    assert e.q("SELECT count(*) FROM readiness_overrides WHERE tenant_id=:t") == 2

    assert withdraw(e, OWNER["RDY-7"], headers=po).status_code == 204
    s = story(e, OWNER["RDY-7"])
    assert s["override"] is None and s["effective_status"] == "review"
    assert withdraw(e, OWNER["RDY-7"], headers=po).status_code == 204  # nothing left: same end state
    assert audits(e, "readiness.override.withdrawn") == 1 and audits(e, "readiness.override.set") == 2


def test_a_developer_may_read_but_not_override_and_the_denial_is_audited(rdy):
    e = rdy
    run(e)
    dev = member(e, "dana-dev", "developer")
    sha = story(e, OWNER["RDY-7"])["revision_sha256"]
    assert detail(e, OWNER["RDY-7"], headers=dev).status_code == 200
    for r in (override(e, OWNER["RDY-7"], sha, headers=dev), withdraw(e, OWNER["RDY-7"], headers=dev)):
        assert r.status_code == 403 and r.json()["required_permission"] == "project.requirements.approve"
    denied = e.q(
        "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND actor_id='dana-dev' AND outcome='DENIED' "
        "AND action='project.requirements.approve'"
    )
    assert denied == 2 and e.q("SELECT count(*) FROM readiness_overrides WHERE tenant_id=:t") == 0


def test_what_was_withheld_since_the_run_is_only_counted(rdy):
    e = rdy
    run(e)
    withhold(e, "30408")  # RDY-8, RDY-7's blocker
    s = story(e, OWNER["RDY-7"])
    assert "RDY-8" not in str(s["findings"]) + str(s["dependencies"])
    assert s["hidden"] == {"findings": 1, "dependencies": 1}
    assert s["status"] == "review"  # the stored status still counts the hidden finding
    withhold(e, "30405")  # RDY-5, in RDY-4's cycle
    s = story(e, OWNER["RDY-4"])
    assert "RDY-5" not in str(s["findings"]) + str(s["dependencies"])
    assert s["dependencies"]["cycle"]["hidden"] == 1 and s["hidden"]["findings"] >= 1
    withhold(e, OWNER["RDY-1"])
    assert detail(e, OWNER["RDY-1"]).status_code == 404  # a withheld story itself is not served
    assert override(e, OWNER["RDY-1"], "0" * 64).status_code == 404
