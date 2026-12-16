"""INPROOM-332 (story INPROOM-49 AC 4, 5): publishing in a MIGRATION project. Reuse keeps the key, an update
sends only the approved fields, and a conflict (a person edited the issue in Jira) fails only that item with
the live and approved values; a reused parent that was deleted or moved fails its subtree. The rest go on."""

import pytest

from tests import test_breakdown_migration_integration as m
from tests import test_breakdown_publish_integration as bp
from tests import test_breakdown_review_decisions_integration as d
from tests.test_breakdown_migration_integration import env, fake, migrated, scan_helpers_mig  # noqa: F401
from tests.test_documents_integration import member

pytestmark = pytest.mark.integration


def migration_accepted(e):
    epic = m.add(e, "epic", "Customer sign-in")
    m.add(e, "story", "Sign in with SSO and MFA", epic["id"])
    m.add(e, "story", "Export invoices as PDF", epic["id"])
    assert m.match(e)["status"] == "succeeded"
    found = m.nodes(e)
    epic_key = found["Customer sign-in"]["match"]["jira_key"]
    mfa = found["Sign in with SSO and MFA"]
    assert m.decide(e, found["Customer sign-in"], decision="reuse", jira_key=epic_key).status_code == 200
    assert m.decide(e, mfa, decision="update", jira_key=mfa["match"]["jira_key"]).status_code == 200
    r = e.client.post(f"{m.base(e)}/reviews", headers=e.h())
    assert r.status_code == 201, r.text
    po = member(e, "paula", "product_owner")
    ok = d.decide(e, r.json(), "accept", po)
    assert ok.status_code == 200, ok.text
    bp.writable(e)
    return ok.json(), po, epic_key, mfa["match"]["jira_key"]


def test_migration_reuses_updates_and_creates_under_the_real_parent(migrated):  # noqa: F811
    e = migrated
    review, po, epic_key, mfa_key = migration_accepted(e)
    r = bp.publish(e, review, po)
    assert r.status_code == 202, r.text
    bp.drain(e)
    out = bp.run(e, r.json()["id"])
    assert out["status"] == "finished", out
    by_action = {i["action"]: i for i in out["items"]}
    assert by_action["reuse"]["jira_key"] == epic_key and by_action["update"]["jira_key"] == mfa_key
    assert out["counts"]["reused"] == 1 and out["counts"]["updated"] == 1 and out["counts"]["created"] == 1
    creates = e.jira.created()
    assert len(creates) == 1 and creates[0]["fields"]["parent"] == {"key": epic_key}
    puts = [w for w in e.jira.writes if w["method"] == "PUT"]
    approved = next(i for i in review["items"] if i["action"] == "update")
    assert len(puts) == 1 and puts[0]["key"] == mfa_key
    assert puts[0]["fields"] == {k: v["new"] for k, v in approved["fields"].items()}  # only the approved


def test_a_human_edit_fails_only_that_update_with_both_values(migrated):  # noqa: F811
    e = migrated
    review, po, epic_key, mfa_key = migration_accepted(e)
    e.jira.edit(mfa_key, description=None, summary="Edited by a person")
    r = bp.publish(e, review, po)
    bp.drain(e)
    out = bp.run(e, r.json()["id"])
    upd = next(i for i in out["items"] if i["action"] == "update")
    assert upd["state"] == "failed" and upd["code"] == "JIRA_CONFLICT", upd
    assert upd["details"]["conflicts"]
    assert out["status"] == "finished_with_failures"
    assert len(e.jira.created()) == 1  # the rest went on
    assert e.jira.find(mfa_key)[1]["fields"]["summary"] == "Edited by a person"


def test_a_moved_or_deleted_reused_parent_fails_its_subtree(migrated):  # noqa: F811
    e = migrated
    review, po, epic_key, mfa_key = migration_accepted(e)
    e.jira.delete(epic_key)
    r = bp.publish(e, review, po)
    bp.drain(e)
    out = bp.run(e, r.json()["id"])
    reuse = next(i for i in out["items"] if i["action"] == "reuse")
    assert reuse["state"] == "failed" and reuse["code"] in ("ISSUE_NOT_FOUND", "ISSUE_MOVED"), reuse
    children = [i for i in out["items"] if i["parent_ref"] == reuse["ref"]]
    assert children and {i["state"] for i in children} == {"blocked"}
    assert e.jira.created() == []
