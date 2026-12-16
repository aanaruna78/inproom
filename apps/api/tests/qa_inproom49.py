"""Independent ordinary publishing recovery tests; all writes target local fake Jira."""

import json

import pytest

from tests import test_breakdown_publish_integration as bp
from tests import test_breakdown_review_decisions_integration as d
from tests import test_breakdown_review_integration as rv
from tests import test_breakdown_tree_integration as bt
from tests.test_breakdown_publish_integration import env, selected  # noqa: F401
from tests.test_documents_integration import member

pytestmark = pytest.mark.integration


@pytest.mark.xfail(strict=True, reason="INPROOM-334: a later review lists published nodes as creates")
def test_edit_and_resubmit_recovers_a_partly_published_tree(selected):  # noqa: F811
    e = selected
    _, first, po = bp.accepted(e)
    e.jira.fault("POST", "/issue", "400", after=2)
    started = bp.publish(e, first, po)
    assert started.status_code == 202, started.text
    bp.drain(e)
    receipt = bp.run(e, started.json()["id"])
    assert receipt["status"] == "finished_with_failures" and len(e.jira.created()) == 5
    failed = next(i for i in receipt["items"] if i["state"] == "failed")
    node = next(n for n in bt.tree(e)["nodes"] if n["id"] == failed["node_id"])
    assert bt.edit(e, node["id"], node["version"], title=node["title"] + " corrected").status_code == 200
    dev = member(e, "dave", "developer")
    next_review = rv.submit(e, dev)
    assert next_review.status_code == 201, next_review.text
    approved = d.decide(e, next_review.json(), "accept", po)
    assert approved.status_code == 200, approved.text
    again = bp.publish(e, approved.json(), po)
    assert again.status_code == 202, again.text
    bp.drain(e)
    assert bp.run(e, again.json()["id"])["status"] == "finished"
    assert len(e.jira.created()) == 6


@pytest.mark.xfail(strict=True, reason="INPROOM-336: Retry-After pauses only one subtree")
def test_project_rate_limit_pauses_all_later_items(selected):  # noqa: F811
    e = selected
    _, review, po = bp.accepted(e)
    e.jira.fault("POST", "/issue", "429", retry_after=120, after=1)
    started = bp.publish(e, review, po)
    assert started.status_code == 202, started.text
    bp.drain(e)
    receipt = bp.run(e, started.json()["id"])
    assert receipt["status"] == "waiting"
    assert len(e.jira.created()) == 1, json.dumps(
        {
            "states": [(i["title"], i["state"]) for i in receipt["items"]],
            "created_after_project_rate_limit": [i["key"] for i in e.jira.created()[1:]],
        }
    )
