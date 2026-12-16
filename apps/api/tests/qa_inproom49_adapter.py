"""Independent update conflict check against the local fake adapter/approved broker path."""

import json

import pytest

from tests import test_jira_write_integration as w
from tests.test_jira_write_integration import env, selected  # noqa: F401

pytestmark = pytest.mark.integration


@pytest.mark.xfail(strict=True, reason="INPROOM-335: one-second updated tolerance")
def test_a_same_second_human_description_edit_is_not_overwritten(selected):  # noqa: F811
    e = selected
    live = e.jira.find("ABC-1")[1]
    live["fields"]["description"] = w.adf("A person's edit after the approval")
    live["fields"]["updated"] = "2026-12-16T10:00:00.600+0000"
    item = {
        "ref": "U1",
        "kind": "epic",
        "action": "update",
        "key": "ABC-1",
        "title": "Approved description",
        "source_refs": [],
        "seen_updated": "2026-12-16T10:00:00.100+0000",
        "fields": {"description": {"current": None, "new": w.adf("Approved description")}},
    }
    approved = w.publish_ready(e, [item])
    response = w.part(e, approved, "U1")
    assert (
        response.status_code == 409 and response.json().get("provider_code") == "JIRA_CONFLICT"
    ), json.dumps(
        {
            "http_status": response.status_code,
            "result": response.json(),
            "live_description_after": e.jira.find("ABC-1")[1]["fields"]["description"],
            "jira_puts": [c for c in e.jira.writes if c["method"] == "PUT"],
        }
    )
