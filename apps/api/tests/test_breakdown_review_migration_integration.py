"""INPROOM-323 (story INPROOM-48 AC 1): in a MIGRATION project the submitted changes reuse existing issues
without a body, update one with only its changing fields (current next to new), and create new children
under the real Jira parent. Match decisions are locked while in review too."""

import pytest

from tests import test_breakdown_migration_integration as m
from tests.test_breakdown_migration_integration import env, fake, migrated, scan_helpers_mig  # noqa: F401

pytestmark = pytest.mark.integration


def test_reuse_update_and_create_are_submitted_exactly(migrated):  # noqa: F811
    e = migrated
    epic = m.add(e, "epic", "Customer sign-in")
    m.add(e, "story", "Sign in with SSO and MFA", epic["id"])
    m.add(e, "story", "Export invoices as PDF", epic["id"])
    assert m.match(e)["status"] == "succeeded"
    found = m.nodes(e)
    epic_key = found["Customer sign-in"]["match"]["jira_key"]
    mfa = found["Sign in with SSO and MFA"]
    assert m.decide(e, found["Customer sign-in"], decision="reuse", jira_key=epic_key).status_code == 200
    assert m.decide(e, mfa, decision="update", jira_key=mfa["match"]["jira_key"]).status_code == 200
    assert m.plan(e)["ready"] is True, m.plan(e)
    r = e.client.post(f"{m.base(e)}/reviews", headers=e.h())
    assert r.status_code == 201, r.text
    review = r.json()
    items = {i["title"]: i for i in review["items"]}
    assert (
        review["counts"]["reuse"] == 1 and review["counts"]["update"] == 1 and review["counts"]["create"] == 1
    )
    reuse = items["Customer sign-in"]
    assert (reuse["action"], reuse["key"], reuse["fields"]) == ("reuse", epic_key, None)
    update = items["Sign in with SSO and MFA"]
    assert update["action"] == "update" and update["changes"] == ["description"]
    current = update["fields"]["summary"]["current"]
    assert (
        current != "Sign in with SSO and MFA"
        and update["fields"]["summary"]["new"] == "Sign in with SSO and MFA"
    )
    assert update["fields"]["description"]["current"] is None
    create = items["Export invoices as PDF"]
    assert create["action"] == "create" and create["fields"]["parent"] == {"key": epic_key}
    # match decisions wait for the review too
    pdf = m.nodes(e)["Export invoices as PDF"]
    locked = m.decide(e, pdf, decision="create_anyway", reason="x")
    assert (locked.status_code, locked.json()["code"]) == (409, "TREE_IN_REVIEW")
    assert m.jira_writes(e) == []
