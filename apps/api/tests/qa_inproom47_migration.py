"""INPROOM-47 migration source visibility acceptance check, local fake Jira."""

import json

import pytest

from tests import test_breakdown_generation_integration as g
from tests import test_breakdown_migration_integration as m
from tests.test_breakdown_migration_integration import env, fake, migrated, scan_helpers_mig  # noqa: F401

pytestmark = pytest.mark.integration


def test_migration_matching_respects_source_classification(migrated, fake):  # noqa: F811
    e = migrated
    node = m.add(e, "epic", "Customer sign-in")
    policy = e.client.put(
        f"/v1/projects/{e.pid}/sources/jira/{e.jsid}/policy",
        json={"tier": "reference", "classification": "confidential", "reason": "QA47 cap"},
        headers=e.h(**{"If-Match": '"0"'}),
    )
    assert policy.status_code == 200, policy.text
    key = m.key_of(e, "Customer sign-in")
    source = next(i for i in e.legacy.issues if i["key"] == key)
    seq = e.q(
        "SELECT seq FROM source_revisions r JOIN source_objects o ON o.id=r.object_id "
        "WHERE o.tenant_id=:t AND o.source_kind='jira' AND o.external_id=:ext",
        ext=source["id"],
    )
    assert seq
    raw = e.client.get(
        f"/v1/projects/{e.pid}/content/jira/{e.jsid}/{source['id']}/revisions/{seq}/raw", headers=e.h()
    )
    assert raw.status_code == 409 and raw.json()["reason"] == "CLASSIFICATION_EXCEEDS_PROJECT", raw.text
    fake.requests.clear()
    assert m.match(e, node_id=node["id"])["status"] == "succeeded"
    matches = g.sent(fake, "You compare proposed")
    assert "Customer sign-in" not in json.dumps(matches), matches
    after = m.nodes(e)["Customer sign-in"]
    assert not (after["match"] or {}).get("candidates"), after["match"]
