"""INPROOM-322 (QA of story INPROOM-47): MIGRATION matching honours the central classification cap: no
candidates, no model input and no shown match while the Jira source is over the project's cap; matching works
again once it is restored."""

import pytest

from tests import test_breakdown_generation_integration as g
from tests import test_breakdown_migration_integration as m
from tests.test_breakdown_migration_integration import env, fake, migrated, scan_helpers_mig  # noqa: F401

pytestmark = pytest.mark.integration


def test_322_matching_honours_the_classification_cap_and_resumes_when_restored(migrated, fake):  # noqa: F811
    e = migrated
    node = m.add(e, "epic", "Customer sign-in")
    policy = f"/v1/projects/{e.pid}/sources/jira/{e.jsid}/policy"
    r = e.client.put(
        policy,
        json={"tier": "reference", "classification": "confidential", "reason": "cap"},
        headers=e.h(**{"If-Match": '"0"'}),
    )
    assert r.status_code == 200, r.text
    fake.requests.clear()
    assert m.match(e, node_id=node["id"])["status"] == "succeeded"
    assert g.sent(fake, "You compare proposed") == []  # no Jira issue reaches the model
    after = m.nodes(e)["Customer sign-in"]
    assert not (after["match"] or {}).get("candidates") and not (after["match"] or {}).get("jira_key")
    assert "CLASSIFICATION_EXCEEDS_PROJECT" in m.codes(m.plan(e))
    key = m.key_of(e, "Customer sign-in")
    refused = m.decide(e, after, decision="reuse", jira_key=key)
    assert (refused.status_code, refused.json()["code"]) == (422, "UNKNOWN_JIRA_ISSUE"), refused.text
    # restored: matching works again
    r = e.client.put(
        policy,
        json={"tier": "reference", "classification": "internal", "reason": "restored"},
        headers=e.h(**{"If-Match": f'"{r.json()["version"]}"'}),
    )
    assert r.status_code == 200, r.text
    assert m.match(e, node_id=node["id"])["status"] == "succeeded"
    again = m.nodes(e)["Customer sign-in"]["match"]
    assert (again["classification"], again["jira_key"]) == ("reuse", key)
    assert "CLASSIFICATION_EXCEEDS_PROJECT" not in m.codes(m.plan(e))


def test_322_a_stored_match_is_not_shown_while_the_source_is_over_the_cap(migrated, fake):  # noqa: F811
    e = migrated
    node = m.add(e, "epic", "Customer sign-in")
    assert m.match(e, node_id=node["id"])["status"] == "succeeded"
    assert m.nodes(e)["Customer sign-in"]["match"]["issue"]
    r = e.client.put(
        f"/v1/projects/{e.pid}/sources/jira/{e.jsid}/policy",
        json={"tier": "reference", "classification": "confidential", "reason": "cap"},
        headers=e.h(**{"If-Match": '"0"'}),
    )
    assert r.status_code == 200, r.text
    shown = m.nodes(e)["Customer sign-in"]["match"]
    assert shown["withheld"] is True and shown["issue"] is None and shown["jira_key"] is None
