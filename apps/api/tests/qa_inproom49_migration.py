"""Independent reuse validation on a local synthetic migration project."""

import pytest

from tests import test_breakdown_publish_integration as bp
from tests import test_breakdown_publish_migration_integration as pm
from tests.test_breakdown_publish_migration_integration import (  # noqa: F401
    env,
    fake,
    migrated,
    scan_helpers_mig,
)

pytestmark = pytest.mark.integration


@pytest.mark.xfail(strict=True, reason="INPROOM-337: reuse does not check the live issue type")
def test_a_reused_epic_that_became_a_story_is_refused(migrated):  # noqa: F811
    e = migrated
    review, po, epic_key, _ = pm.migration_accepted(e)
    live = e.jira.find(epic_key)[1]
    live["fields"]["issuetype"] = {"id": "10001", "name": "Story", "subtask": False}
    started = bp.publish(e, review, po)
    assert started.status_code == 202, started.text
    bp.drain(e)
    receipt = bp.run(e, started.json()["id"])
    reused = next(i for i in receipt["items"] if i["action"] == "reuse")
    assert reused["state"] == "failed", reused
    descendants = [i for i in receipt["items"] if i["parent_ref"] == reused["ref"]]
    assert descendants and all(i["state"] == "blocked" for i in descendants)
