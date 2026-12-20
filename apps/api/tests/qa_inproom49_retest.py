"""Verify that multiple publication cycles preserve the complete published field baseline."""

import json

import pytest

from tests import test_breakdown_publish_integration as bp
from tests import test_breakdown_review_decisions_integration as d
from tests import test_breakdown_review_integration as rv
from tests import test_breakdown_tree_integration as bt
from tests import test_jira_write_integration as jw
from tests.test_breakdown_publish_integration import env, selected  # noqa: F401
from tests.test_documents_integration import member

pytestmark = pytest.mark.integration


def approve_and_publish(e, po):
    dev = member(e, "dave", "developer")
    submitted = rv.submit(e, dev)
    assert submitted.status_code == 201, submitted.text
    accepted = d.decide(e, submitted.json(), "accept", po)
    assert accepted.status_code == 200, accepted.text
    started = bp.publish(e, accepted.json(), po)
    assert started.status_code == 202, started.text
    bp.drain(e)
    return accepted.json(), bp.run(e, started.json()["id"])


@pytest.mark.xfail(strict=True, reason="INPROOM-338: published state keeps only the newest update")
def test_third_review_keeps_unchanged_published_fields_and_human_edits(selected):  # noqa: F811
    e = selected
    nodes, review, po = bp.accepted(e)
    started = bp.publish(e, review, po)
    assert started.status_code == 202, started.text
    bp.drain(e)
    first = bp.run(e, started.json()["id"])
    assert first["status"] == "finished"
    epic_id = nodes[0]["id"]
    epic_key = next(i["jira_key"] for i in first["items"] if i["node_id"] == epic_id)

    epic = next(n for n in bt.tree(e)["nodes"] if n["id"] == epic_id)
    assert bt.edit(e, epic_id, epic["version"], title="Billing portal version 2").status_code == 200
    second, second_run = approve_and_publish(e, po)
    assert second_run["status"] == "finished", second_run
    item = next(i for i in second["items"] if str(i["node_id"]) == epic_id)
    assert item["action"] == "update" and list(item["fields"]) == ["summary"], item

    # A human edits a field that the second publishing did not change.
    human = jw.adf("Keep the person's description from Jira")
    e.jira.edit(epic_key, description=human)
    epic = next(n for n in bt.tree(e)["nodes"] if n["id"] == epic_id)
    assert bt.edit(e, epic_id, epic["version"], title="Billing portal version 3").status_code == 200
    before_puts = len([w for w in e.jira.writes if w["method"] == "PUT"])
    third, third_run = approve_and_publish(e, po)
    proposed = next(i for i in third["items"] if str(i["node_id"]) == epic_id)
    live = e.jira.find(epic_key)[1]["fields"]["description"]
    new_puts = [w for w in e.jira.writes if w["method"] == "PUT"][before_puts:]
    assert live == human and all("description" not in w["fields"] for w in new_puts), json.dumps(
        {
            "third_approved_fields": proposed["fields"],
            "third_run_status": third_run["status"],
            "new_puts": new_puts,
            "live_description_after": live,
            "human_description_before": human,
        }
    )
